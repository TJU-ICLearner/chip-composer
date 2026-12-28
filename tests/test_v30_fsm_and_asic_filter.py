import json
from copy import deepcopy
from textwrap import dedent
from types import SimpleNamespace

from rtl_studio.checker.fsm import extract_fsms_from_file, extract_fsms_from_source, extract_project_fsms
from rtl_studio.core.models import ModuleDefinition
from rtl_studio.core.project import Project
from rtl_studio.parser.primitive_filter import (
    PrimitiveFilterConfig,
    filter_hierarchy_dict,
    should_filter_primitive,
)


TWO_PROCESS = dedent("""\
    module sequencer(input logic clk, rst_n, start, done);
      // typedef enum { WRONG } ignored_t;
      typedef enum logic [1:0] {IDLE = 2'd0, ACTIVE, WAIT} state_t;
      state_t state, next_state;
      always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) state <= IDLE;
        else state <= next_state;
      end
      always_comb begin
        next_state = state;
        unique case (state)
          IDLE:   if (start /* one cycle */) next_state = ACTIVE;
          ACTIVE: if (done) next_state = WAIT;
          WAIT:   next_state = IDLE;
          default: next_state = IDLE;
        endcase
      end
    endmodule
    """)


def _edges(fsm):
    return [(edge.src, edge.dst, edge.condition) for edge in fsm.transitions]


def test_two_process_enum_graph():
    fsm, = extract_fsms_from_source(TWO_PROCESS, source_file="sequencer.sv")

    assert (fsm.module_name, fsm.fsm_name, fsm.state_var, fsm.next_state_var) == (
        "sequencer", "state", "state", "next_state",
    )
    assert fsm.reset_state == "IDLE"
    assert [state.name for state in fsm.states] == ["IDLE", "ACTIVE", "WAIT"]
    assert [state.name for state in fsm.states if state.is_reset] == ["IDLE"]
    assert all(state.is_reachable and not state.is_deadlock for state in fsm.states)
    assert _edges(fsm) == [("IDLE", "ACTIVE", "start"), ("ACTIVE", "WAIT", "done"), ("WAIT", "IDLE", "")]
    assert fsm.issues == []
    assert fsm.source_file == "sequencer.sv"
    assert fsm.line == 11
    assert [edge.line for edge in fsm.transitions] == [12, 13, 14]
    assert [state.line for state in fsm.states] == [3, 3, 3]
    assert json.loads(json.dumps(fsm.to_dict()))["transitions"][0] == fsm.transitions[0].to_dict()


def test_common_guard_preserves_full_conditions_and_distinct_local_conditions():
    guarded = TWO_PROCESS.replace("unique case (state)", """\
        if (dcls_trip) next_state = IDLE;
        else if (!en_i) next_state = IDLE;
        else if ((armed || (retry && ready))) unique case (state)""").replace("if (start /* one cycle */)", "if ((~(~start)))")
    fsm, = extract_fsms_from_source(guarded)

    assert fsm.common_guard == "!dcls_trip && en_i && (armed || (retry && ready))"
    assert _edges(fsm) == [
        ("IDLE", "ACTIVE", "start"), ("ACTIVE", "WAIT", "done"), ("WAIT", "IDLE", "always"),
    ]
    full = [f"{fsm.common_guard} && start", f"{fsm.common_guard} && done", fsm.common_guard]
    assert [edge.full_condition for edge in fsm.transitions] == full
    serialized = fsm.to_dict()
    assert serialized["common_guard"] == fsm.common_guard
    assert [edge["fullCondition"] for edge in serialized["transitions"]] == full


def test_common_guard_only_removes_leading_top_level_terms():
    guarded = TWO_PROCESS.replace("if (start /* one cycle */)", "if (go && (start || (force_req && retry)))")
    guarded = guarded.replace("if (done)", "if (go && done)").replace("WAIT:   next_state", "WAIT:   if (go) next_state")
    fsm, = extract_fsms_from_source(guarded)

    assert fsm.common_guard == "go"
    assert [edge.condition for edge in fsm.transitions] == ["start || (force_req && retry)", "done", "always"]
    assert fsm.transitions[0].full_condition == "go && (start || (force_req && retry))"

    unguarded = guarded.replace("WAIT:   if (go)", "WAIT:  ")
    fsm, = extract_fsms_from_source(unguarded)
    assert fsm.common_guard == ""
    assert [edge.full_condition for edge in fsm.transitions] == [edge.condition for edge in fsm.transitions]


def test_one_process_verilog_flags_unreachable_and_self_loop_deadlock():
    source = """
    module watchdog(clk, rst, expire);
      input clk, rst, expire;
      localparam [1:0] S_IDLE = 0, S_HALT = 1, S_SECRET = 2, WIDTH = 3;
      reg [1:0] state;
      always @(posedge clk) begin
        if (rst) state <= S_IDLE;
        else begin
          casez (state)
            S_IDLE: if (expire) state <= S_HALT;
            S_HALT: state <= state;
            S_SECRET: state <= S_IDLE;
            default: state <= S_IDLE;
          endcase
        end
      end
    endmodule
    """
    fsm, = extract_fsms_from_source(source)
    states = {state.name: state for state in fsm.states}

    assert fsm.reset_state == "S_IDLE"
    assert fsm.next_state_var is None
    assert list(states) == ["S_IDLE", "S_HALT", "S_SECRET"]
    assert _edges(fsm) == [("S_IDLE", "S_HALT", "expire"), ("S_HALT", "S_HALT", ""), ("S_SECRET", "S_IDLE", "")]
    assert states["S_HALT"].is_reachable and states["S_HALT"].is_deadlock
    assert not states["S_SECRET"].is_reachable and not states["S_SECRET"].is_deadlock
    assert {(issue.code, issue.severity, issue.state) for issue in fsm.issues} == {
        ("FSM_UNREACHABLE_STATE", "WARNING", "S_SECRET"),
        ("FSM_DEADLOCK_STATE", "WARNING", "S_HALT"),
    }


def test_missing_reset_does_not_treat_a_load_enable_as_reset():
    source = TWO_PROCESS.replace("!rst_n", "start").replace(" or negedge rst_n", "")
    fsm, = extract_fsms_from_source(source)

    assert fsm.reset_state is None
    assert len(fsm.issues) == 1
    assert fsm.issues[0].code == "FSM_MISSING_RESET"
    assert fsm.issues[0].severity == "ERROR"
    assert not any(state.is_reset for state in fsm.states)


def test_non_fsm_decoder_and_counter():
    source = """
    module decoder(input clk, rst, input [1:0] op, output reg valid, decoded);
      parameter OP_LOAD = 1, OP_STORE = 2;
      reg [7:0] count;
      reg [1:0] opcode;
      always @(posedge clk) count <= count + 1;
      always @(posedge clk) begin
        if (rst) opcode <= OP_LOAD;
        else begin
          opcode <= op;
          case (opcode)
            OP_LOAD: valid <= 1'b1;
            default: valid <= 1'b0;
          endcase
        end
      end
      always @* begin
        case (op)
          OP_LOAD, OP_STORE: decoded = 1'b1;
          default: decoded = 1'b0;
        endcase
      end
    endmodule
    """
    assert extract_fsms_from_source(source) == []


def test_two_process_fsm_can_have_no_explicit_transitions():
    source = """
    module stalled(input logic clk, rst, output logic active);
      typedef enum {IDLE, BUSY} state_t;
      state_t current, next_state;
      always_ff @(posedge clk) if (rst) current <= IDLE; else current <= next_state;
      always_comb begin
        next_state = current;
        case (current)
          IDLE: active = 0;
          BUSY: active = 1;
        endcase
      end
    endmodule
    """
    fsm, = extract_fsms_from_source(source)

    assert fsm.next_state_var == "next_state"
    assert fsm.transitions == []
    assert [(issue.code, issue.state) for issue in fsm.issues] == [
        ("FSM_DEADLOCK_STATE", "IDLE"), ("FSM_UNREACHABLE_STATE", "BUSY"),
    ]


def test_inline_enum_default_guard_and_deduplication():
    source = """
    module vector_ctrl(input clk, rst_n, start, err);
      enum logic [1:0] {A, B, C, D} cur, nxt;
      always @(posedge clk) if (~rst_n) cur <= A; else cur <= nxt;
      always @(*) begin
        nxt = cur;
        casex ((cur))
          A: begin
            if (start) nxt = B;
            if (start) nxt = B;
            else nxt = C;
          end
          B, C: nxt = err ? D : A;
          default: nxt = A;
        endcase
      end
    endmodule
    """
    fsm, = extract_fsms_from_source(source)

    assert fsm.reset_state == "A"
    assert fsm.next_state_var == "nxt"
    assert [state.name for state in fsm.states] == ["A", "B", "C", "D"]
    assert _edges(fsm) == [
        ("A", "B", "start"), ("A", "C", "!start"), ("B", "D", "err"), ("B", "A", "!err"),
        ("C", "D", "err"), ("C", "A", "!err"), ("D", "A", "default"),
    ]
    assert fsm.issues == []


def test_parameter_header_and_empty_state_branch():
    source = """
    module control #(parameter IDLE = 0, HALT = 1)(input clk, rst_n);
      reg state;
      always @(posedge clk) begin
        if (rst_n) case (state)
          IDLE: state <= HALT;
          HALT: ;
        endcase
        else state <= IDLE;
      end
    endmodule
    """
    fsm, = extract_fsms_from_source(source)

    assert fsm.reset_state == "IDLE"
    assert _edges(fsm) == [("IDLE", "HALT", "")]
    assert [(issue.code, issue.state) for issue in fsm.issues] == [("FSM_DEADLOCK_STATE", "HALT")]


def test_file_and_project_include_only_catalog_modules_from_readable_sources(tmp_path):
    source = tmp_path / "shared.sv"
    source.write_text(TWO_PROCESS + "module datapath; endmodule\n", encoding="utf-8")
    project = Project(path=tmp_path / "project.json")
    project.modules = {
        "sequencer": ModuleDefinition("sequencer", source_file="shared.sv"),
        "datapath": ModuleDefinition("datapath", source_file="shared.sv"),
        "missing": ModuleDefinition("missing", source_file="missing.sv"),
    }
    expected = extract_fsms_from_file(source, module_name="sequencer")

    assert len(expected) == 1
    assert extract_fsms_from_file(source, module_name="other") == []
    assert extract_project_fsms(project) == {"sequencer": expected, "datapath": []}
    library = SimpleNamespace(ip_library={"sequencer": {"source_file": str(source)}})
    assert extract_project_fsms(library) == {"sequencer": expected}


def test_primitive_config_roundtrip_and_match_precedence():
    config = PrimitiveFilterConfig.from_dict({
        "presets": ["icg", "stdcell_buf"],
        "patterns": ["MYCELL_[12]*"],
        "exclude_patterns": ["icg_keep", "MYCELL_22_KEEP"],
    })

    assert config.enabled
    assert PrimitiveFilterConfig.from_dict(json.loads(json.dumps(config.to_dict()))) == config
    assert all(should_filter_primitive(name, config) for name in ("CKLNQD4", "pll_icg", "buffd2", "TIEH_X1", "MYCELL_21"))
    assert all(not should_filter_primitive(name, config) for name in ["ICG_KEEP", "MYCELL_22_keep", "fifo", "SDFFHQ"])
    assert not should_filter_primitive("CKLNQD4", PrimitiveFilterConfig.from_dict({}))
    assert not should_filter_primitive("CKLNQD4", PrimitiveFilterConfig(enabled=False, presets=["icg"]))
    assert not should_filter_primitive("CKLNQD4", None)
    assert not should_filter_primitive("buffd2", PrimitiveFilterConfig(presets=["stdcell_buf"], case_sensitive=True))


def test_primitive_hierarchy_pruning_counts_instances_and_copies_tree():
    root = {
        "module_name": "chip_top",
        "children": [
            {"module_name": "BUFFD1"},
            {"module_name": "cpu", "parameters": {"COUNT": "2"}, "children": [
                {"module_name": "CKLNQD2", "children": [{"module_name": "internal_cell"}]},
                {"module_name": "CKLNQD2"},
                {"module_name": "ICG_KEEP"},
                {"module_name": "fifo", "children": [{"module_name": "TIEL_X1"}]},
            ]},
        ],
    }
    before = deepcopy(root)
    config = PrimitiveFilterConfig(presets=["icg", "stdcell_buf"], exclude_patterns=["ICG_KEEP"])

    filtered, count = filter_hierarchy_dict(root, config)

    assert count == 5
    assert filtered == {"module_name": "chip_top", "children": [
        {"module_name": "cpu", "parameters": {"COUNT": "2"}, "children": [
            {"module_name": "ICG_KEEP"}, {"module_name": "fifo", "children": []},
        ]},
    ]}
    filtered["children"][0]["parameters"]["COUNT"] = "3"
    assert root == before
    disabled_tree, disabled_count = filter_hierarchy_dict(root, None)
    assert (disabled_tree, disabled_count) == (root, 0)
    assert disabled_tree["children"] is not root["children"]
