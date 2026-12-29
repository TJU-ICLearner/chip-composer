"""Exercise synchronizer insertion through the domain checker and real RTL toolchain."""

import subprocess
from pathlib import Path
from shutil import copytree
from textwrap import dedent

import pytest

from rtl_studio.checker.cdc import ResetDomainInfo, analyze_domains
from rtl_studio.core.cdc_fixer import generate_synchronizer_rtl, insert_synchronizer, plan_insert_synchronizer
from rtl_studio.core.models import WidthMapping
from rtl_studio.core.project import Project
from rtl_studio.generator.wrapper_gen import WrapperGenerator
from rtl_studio.parser.domain_attrs import parse_module_domain_attrs
from rtl_studio.parser.slang_parser import parse_files
from rtl_studio.server.yaml_spec import dump_stitch_yaml, load_spec


DEMO = Path(__file__).resolve().parents[1] / "examples" / "v30_chip_composer_demo"
DEMO_NET = "raw_status_err"
DEMO_SRC = "u_ctrl_fsm.raw_status_err"
DEMO_DST = "u_uart.ext_err_in"


def _lint(tmp_path, *sources, options=()):
    result = subprocess.run(
        ["verilator", "--lint-only", "-Wall", *options, *map(str, sources)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "%Warning" not in output, output


@pytest.mark.parametrize(("kind", "module", "pins"), [
    ("2ff_sync", "chip_sync_2ff", {"dst_clk", "dst_rst_n", "din", "dout"}),
    ("async_fifo", "chip_async_fifo", {
        "wr_clk", "wr_rst_n", "wr_valid", "wr_ready", "wr_data",
        "rd_clk", "rd_rst_n", "rd_valid", "rd_ready", "rd_data",
    }),
    ("reset_sync", "chip_reset_sync", {"dst_clk", "async_rst_n", "sync_rst_n"}),
    ("handshake", "chip_sync_handshake", {"src_clk", "src_rst_n", "dst_clk", "dst_rst_n", "src_data", "dst_data"}),
])
def test_synchronizer_templates_pass_verilator_wall(tmp_path, kind, module, pins):
    name, text, path = generate_synchronizer_rtl(kind)
    assert name == module and path is None
    attrs = parse_module_domain_attrs(text)[name]
    assert attrs.cdc_kind == kind
    assert set(attrs.ports) == pins
    assert not attrs.diagnostics

    path = tmp_path / f"{module}.sv"
    assert generate_synchronizer_rtl(kind, tmp_path) == (module, text, path)
    assert path.read_text(encoding="utf-8") == text
    _lint(tmp_path, path)
    if kind == "async_fifo":
        _lint(tmp_path, path, options=("-GDEPTH=2", "-GDATA_W=1"))


def _demo():
    return load_spec(DEMO / "chip_core_top.chip.yaml").project


def _assert_resolved(project, result, target):
    report = analyze_domains(project)
    cdc = [crossing for crossing in report.cdc_crossings if crossing.classification == "unplanned"]
    rdc = [crossing for crossing in report.rdc_crossings if crossing.classification == "unplanned"]
    assert not any(crossing.target_endpoint == target for crossing in cdc)
    assert not any(crossing.dst_endpoint == target for crossing in rdc)
    assert report.instance_cdc_kinds[result.instance_name] == result.sync_kind
    assert (result.remaining_unplanned_cdc, result.remaining_unplanned_rdc) == (len(cdc), len(rdc))
    return report


def test_demo_insert_lint_save_and_undo(tmp_path):
    demo = tmp_path / "demo"
    copytree(DEMO, demo)
    manifest = demo / "chip_core_top.chip.yaml"
    project = load_spec(manifest).project
    original = analyze_domains(project)
    cdc, = [crossing for crossing in original.cdc_crossings if crossing.net_name == DEMO_NET]
    rdc, = [crossing for crossing in original.rdc_crossings if crossing.net_name == DEMO_NET]
    assert (cdc.source_endpoint, cdc.target_endpoint, cdc.classification) == (DEMO_SRC, DEMO_DST, "unplanned")
    assert (cdc.source_domain, cdc.target_domain) == ("clk_core", "clk_peri")
    assert (rdc.src_reset_domain, rdc.dst_reset_domain, rdc.classification) == (
        ResetDomainInfo("rst_core_n", "active_low"), ResetDomainInfo("rst_peri_n", "active_low"), "unplanned",
    )

    result = insert_synchronizer(project, net_name=DEMO_NET, rtl_output_dir=tmp_path)
    assert result.to_dict() == {
        "instance_name": "u_sync_raw_status_err", "module_name": "chip_sync_2ff", "sync_kind": "2ff_sync",
        "rtl_path": str((tmp_path / "chip_sync_2ff.sv").resolve()),
        "split_net_in": DEMO_NET, "split_net_out": "raw_status_err_sync",
        "wired_clocks": {"dst_clk": "clk_peri"}, "wired_resets": {"dst_rst_n": "rst_peri_n"},
        "width": 1, "remaining_unplanned_cdc": 2, "remaining_unplanned_rdc": 2,
    }
    fixed = _assert_resolved(project, result, DEMO_DST)
    planned, = [crossing for crossing in fixed.cdc_crossings if crossing.net_name == DEMO_NET]
    assert planned.classification == "planned" and planned.target_endpoint == "u_sync_raw_status_err.din"
    assert not any(crossing.net_name == DEMO_NET for crossing in fixed.rdc_crossings)
    source_net = project.find_net_by_driver(DEMO_SRC)
    assert source_net.net_id == cdc.net_id and source_net.sinks == ["u_sync_raw_status_err.din"]

    wrapper = tmp_path / "chip_core_top.sv"
    wrapper.write_text(WrapperGenerator.generate(project), encoding="utf-8")
    assert str(result.rtl_path) in project.ordered_rtl_files()
    _lint(tmp_path, *project.ordered_rtl_files(), wrapper, options=("--top-module", "chip_core_top"))

    saved = demo / "fixed.chip.yaml"
    saved.write_text(dump_stitch_yaml(project, base_dir=demo), encoding="utf-8")
    _assert_resolved(load_spec(saved).project, result, DEMO_DST)
    assert project.undo() == "Insert chip_sync_2ff on raw_status_err"
    assert result.instance_name not in project.instances
    assert analyze_domains(project) == original
    assert project.redo()
    _assert_resolved(project, result, DEMO_DST)


def _project(tmp_path, source, placements):
    rtl = tmp_path / "blocks.sv"
    rtl.write_text(dedent(source).strip() + "\n", encoding="utf-8")
    parsed = parse_files([rtl])
    assert not parsed.diagnostics
    project = Project()
    project.settings.wrapper_language = "sv"
    project.modules.update(parsed.modules)
    for module, instance in placements:
        project.add_instance(module, instance)
    return project


def _root(project, pin, *targets, invert=False):
    project.add_top_port(pin, "INPUT")
    for target in targets:
        project.connection_engine.connect(f"TOP:{pin}", target, invert=invert)


def test_only_the_selected_sink_moves_and_retains_its_width_mapping(tmp_path, monkeypatch):
    project = _project(tmp_path, """
        module tx(
            input logic clk,
            (* chip_clk = "clk" *) output logic [5:0] payload
        ); endmodule
        module rx(
            input logic clk,
            (* chip_clk = "clk" *) input logic [2:0] payload
        ); endmodule
    """, [("tx", "u_tx"), ("rx", "u_local"), ("rx", "u_remote"), ("rx", "u_other")])
    _root(project, "clk_tx", "u_tx.clk", "u_local.clk")
    _root(project, "clk_rx", "u_remote.clk", "u_other.clk", invert=True)
    connect = project.connection_engine.connect
    local = connect("u_tx.payload", "u_local.payload", WidthMapping.PART_SELECT, 2, 0)
    other = connect("u_tx.payload", "u_other.payload", WidthMapping.PART_SELECT, 4, 2)
    remote = connect("u_tx.payload", "u_remote.payload", WidthMapping.PART_SELECT, 5, 3, invert=True)
    project.add_top_port("payload_sync", "INPUT")
    project.add_top_port("u_sync_payload", "INPUT")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    plan = plan_insert_synchronizer(project, net_name="payload", dst_endpoint=remote.destination)
    assert plan["instance_name"] == "u_sync_payload_2" and plan["split_net_out"] == "payload_sync_2"
    assert plan["tie_offs"] == {"dst_rst_n": "1'b1"}
    assert plan["inverted_timing_pins"] == ["dst_clk"]
    assert not (tmp_path / "cache").exists()
    result = insert_synchronizer(project, net_name="payload", dst_endpoint=remote.destination)
    instance = project.instances[result.instance_name]
    assert result.rtl_path.is_file() and str(result.rtl_path) in project.ordered_rtl_files()
    assert instance.parameter_overrides == {"DATA_W": "6"}
    for old in (local, other):
        assert project.connections[old.conn_id] == old
    original = project.nets[local.net_id]
    assert original.sinks == [local.destination, other.destination, f"{result.instance_name}.din"]
    moved, = [conn for conn in project.connections.values() if conn.destination == remote.destination]
    assert (moved.source, moved.width_mapping, moved.mapping_msb, moved.mapping_lsb, moved.invert) == (
        f"{result.instance_name}.dout", WidthMapping.PART_SELECT, 5, 3, True,
    )
    assert project.nets[moved.net_id].net_name == "payload_sync_2"
    _assert_resolved(project, result, remote.destination)
    assert result.remaining_unplanned_cdc == 1 and result.remaining_unplanned_rdc == 0


@pytest.mark.parametrize(("kind", "clocks", "resets"), [
    ("async_fifo", {"wr_clk": "clk_core", "rd_clk": "clk_peri"},
     {"wr_rst_n": "rst_core_n", "rd_rst_n": "rst_peri_n"}),
    ("handshake", {"src_clk": "clk_core", "dst_clk": "clk_peri"},
     {"src_rst_n": "rst_core_n", "dst_rst_n": "rst_peri_n"}),
])
def test_dual_clock_insertion(tmp_path, kind, clocks, resets):
    project = _demo()
    result = insert_synchronizer(project, net_name=DEMO_NET, sync_kind=kind, rtl_output_dir=tmp_path)
    report = _assert_resolved(project, result, DEMO_DST)
    assert result.wired_clocks == clocks and result.wired_resets == resets
    assert report.instance_clock_domains[result.instance_name] == ["clk_core", "clk_peri"]
    if kind == "async_fifo":
        assert project.instances[result.instance_name].parameter_overrides == {"DATA_W": "1"}
        assert {ref: value for ref, value in project.tie_offs.items() if ref.startswith(result.instance_name)} == {
            f"{result.instance_name}.wr_valid": "1'b1", f"{result.instance_name}.rd_ready": "1'b1",
        }
        assert {f"{result.instance_name}.wr_ready", f"{result.instance_name}.rd_valid"} <= project.floating_outputs
        assert {c.net_name for c in report.cdc_crossings if c.classification == "planned"} >= {
            result.split_net_in, result.split_net_out,
        }
    wrapper = tmp_path / "chip_core_top.sv"
    wrapper.write_text(WrapperGenerator.generate(project), encoding="utf-8")
    _lint(tmp_path, *project.ordered_rtl_files(), wrapper, options=("--top-module", "chip_core_top"))


def test_reset_synchronizer_inserts_on_rdc_only_crossing(tmp_path):
    project = _project(tmp_path, """
        module launch(
            input logic clk, rst_n,
            (* chip_clk = "clk", chip_rstn = "rst_n" *) output logic released
        ); endmodule
        module capture(
            input logic clk, rst_n,
            (* chip_clk = "clk", chip_rstn = "rst_n" *) input logic release_enable
        ); endmodule
    """, [("launch", "u_tx"), ("capture", "u_rx")])
    _root(project, "clk", "u_tx.clk", "u_rx.clk")
    _root(project, "rst_src_n", "u_tx.rst_n")
    _root(project, "rst_dst_n", "u_rx.rst_n")
    project.connection_engine.connect("u_tx.released", "u_rx.release_enable")
    before = analyze_domains(project)
    assert not before.cdc_crossings
    crossing, = before.rdc_crossings
    assert crossing.classification == "unplanned"

    result = insert_synchronizer(project, net_name="released", sync_kind="reset_sync", rtl_output_dir=tmp_path)
    _assert_resolved(project, result, "u_rx.release_enable")
    assert result.wired_clocks == {"dst_clk": "clk"}
    assert result.wired_resets == {}
    assert project.find_net_by_driver("u_tx.released").sinks == [f"{result.instance_name}.async_rst_n"]


_CUSTOM_RTL = """\
(* chip_cdc = "custom" *)
module user_bridge #(
    parameter int DATA_W = 1
) (
    input logic receive_tick, clear,
    (* chip_clk = "async", chip_rst = "none" *) input logic [DATA_W-1:0] value_in,
    (* chip_clk = "receive_tick", chip_rst = "clear" *) output logic [DATA_W-1:0] value_out
);
    logic [DATA_W-1:0] meta_q;
    always_ff @(posedge receive_tick or posedge clear) begin
        if (clear) begin
            meta_q <= '0;
            value_out <= '0;
        end else begin
            meta_q <= value_in;
            value_out <= meta_q;
        end
    end
endmodule
"""


def _custom(project, tmp_path, text=_CUSTOM_RTL):
    path = tmp_path / "user_bridge.sv"
    path.write_text(text, encoding="utf-8")
    parsed = parse_files([path])
    assert not parsed.diagnostics
    project.modules.update(parsed.modules)
    return path


def test_custom_module_and_pure_preview(tmp_path):
    project = _demo()
    source = _custom(project, tmp_path)
    before = project.to_dict(), project.dirty, project.undo_label, project.redo_label
    plan = plan_insert_synchronizer(project, net_name=DEMO_NET, custom_module="user_bridge",
                                    instance_name="u_customer_sync")
    assert (project.to_dict(), project.dirty, project.undo_label, project.redo_label) == before
    assert sorted(tmp_path.iterdir()) == [source]
    assert plan["dst_endpoint"] == DEMO_DST
    assert plan["data_in"] == "value_in" and plan["data_out"] == "value_out"
    assert plan["wired_clocks"] == {"receive_tick": "clk_peri"}
    assert plan["wired_resets"] == {"clear": "rst_peri_n"}
    assert plan["inverted_timing_pins"] == ["clear"]

    result = insert_synchronizer(project, net_name=DEMO_NET, custom_module="user_bridge",
                                 instance_name=plan["instance_name"], rtl_output_dir=tmp_path / "unused")
    assert result.module_name == "user_bridge" and result.rtl_path == source.resolve()
    assert not (tmp_path / "unused").exists()
    _assert_resolved(project, result, DEMO_DST)
    clear, = [conn for conn in project.connections.values() if conn.destination == "u_customer_sync.clear"]
    assert clear.source == "TOP:rst_peri_n" and clear.invert


def test_failed_post_check_rolls_back_project(tmp_path):
    project = _demo()
    source = _CUSTOM_RTL.replace('chip_clk = "async", chip_rst = "none"', 'chip_clk = "async", chip_rst = "clear"')
    source = source.replace('chip_clk = "receive_tick", chip_rst = "clear"',
                            'chip_clk = "receive_tick", chip_rst = "none"')
    _custom(project, tmp_path, source)
    before = project.to_dict(), project.dirty, project.undo_label, project.redo_label
    with pytest.raises(ValueError, match="leaves an unplanned crossing"):
        insert_synchronizer(project, net_name=DEMO_NET, custom_module="user_bridge")
    assert (project.to_dict(), project.dirty, project.undo_label, project.redo_label) == before
