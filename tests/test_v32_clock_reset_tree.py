import json
from pathlib import Path
from textwrap import dedent

import pytest

from rtl_studio.checker.clock_reset_tree import build_clock_reset_trees
from rtl_studio.core.models import Connection
from rtl_studio.core.project import Project
from rtl_studio.parser.slang_parser import parse_files
from rtl_studio.server.yaml_spec import load_spec


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def _project(tmp_path, rtl, placements, *, top=None):
    source = tmp_path / "timing.sv"
    source.write_text(dedent(rtl).strip() + "\n", encoding="utf-8")
    parsed = parse_files([source])
    assert not parsed.diagnostics
    project = Project()
    project.modules.update(parsed.modules)
    if top is not None:
        project.settings.top_module_name = top
    for module, instance in placements:
        project.add_instance(module, instance)
    return project


def _connect_input(project, port, *sinks):
    project.add_top_port(port, "INPUT")
    return [project.connection_engine.connect(f"TOP:{port}", sink) for sink in sinks]


def _consumers(node):
    if node.kind == "consumer_ip":
        return {node.id}
    return set().union(*(_consumers(child) for child in node.children))


@pytest.mark.parametrize(("manifest", "clocks", "resets"), [
    (
        "v30_chip_composer_demo/chip_core_top.chip.yaml",
        {
            "clk_core": {"u_ctrl_fsm.clk_core", "u_dma.clk_core", "u_cdc_fifo.wr_clk"},
            "clk_peri": {"u_cdc_fifo.rd_clk", "u_uart.clk_peri"},
        },
        {
            "rst_core_n": {"u_ctrl_fsm.rst_core_n", "u_dma.rst_core_n", "u_cdc_fifo.wr_rst_n"},
            "rst_peri_n": {"u_cdc_fifo.rd_rst_n", "u_uart.rst_peri_n"},
        },
    ),
    (
        "subsys_demo/peri_subsys_top.stitch.yaml",
        {"clk_in": {f"u_{ip}.sys_clk" for ip in ("apb_xbar", "dma", "uart", "spi", "sram")}},
        {"arst_n": {f"u_{ip}.sys_rst_n" for ip in ("apb_xbar", "dma", "uart", "spi", "sram")}},
    ),
])
def test_real_example_roots_and_consumers(manifest, clocks, resets):
    report = build_clock_reset_trees(load_spec(EXAMPLES / manifest).project)
    assert {tree.label: _consumers(tree) for tree in report.clock_trees} == clocks
    assert {tree.label: _consumers(tree) for tree in report.reset_trees} == resets
    assert all(tree.kind == "top_port" for tree in report.clock_trees + report.reset_trees)
    assert all(tree.polarity == "active_low" for tree in report.reset_trees)
    assert report.issues == []
    if manifest.endswith("peri_subsys_top.stitch.yaml"):
        clk_stage, = report.clock_trees[0].children
        rst_stage, = report.reset_trees[0].children
        assert (clk_stage.id, clk_stage.kind) == ("u_clk_rst.sys_clk", "gate_or_div")
        assert (rst_stage.id, rst_stage.kind, rst_stage.polarity) == ("u_clk_rst.sys_rst_n", "sync_ip", "active_low")


def test_pll_gate_and_reset_sync_chain(tmp_path):
    project = _project(tmp_path, """
        module pll(input logic refclk, output logic clk_pll); endmodule
        module icg(input logic clk, output logic clk_gated); endmodule
        (* chip_cdc = "reset_sync" *) module filter_reset(
            input logic clk, arst_n, output logic rst_n
        ); endmodule
        module peripheral(input logic pclk, presetn); endmodule
    """, [("pll", "u_pll"), ("icg", "u_gate"), ("filter_reset", "u_sync"), ("peripheral", "u_ip")])
    _connect_input(project, "clk0", "u_pll.refclk")
    _connect_input(project, "arst_n", "u_sync.arst_n")
    connect = project.connection_engine.connect
    connect("u_pll.clk_pll", "u_gate.clk")
    connect("u_gate.clk_gated", "u_ip.pclk")
    connect("u_gate.clk_gated", "u_sync.clk")
    connect("u_sync.rst_n", "u_ip.presetn")

    report = build_clock_reset_trees(project)
    clock, = report.clock_trees
    pll, = clock.children
    gate, = pll.children
    assert (clock.id, pll.id, gate.id) == ("TOP:clk0", "u_pll.clk_pll", "u_gate.clk_gated")
    assert (clock.kind, pll.kind, gate.kind) == ("top_port", "source_ip", "gate_or_div")
    assert gate.domain == "clk_gated"
    assert {child.id: child.domain for child in gate.children} == {
        "u_ip.pclk": "clk_gated", "u_sync.clk": "clk_gated",
    }
    reset, = report.reset_trees
    sync, = reset.children
    sink, = sync.children
    assert (reset.id, sync.id, sink.id) == ("TOP:arst_n", "u_sync.rst_n", "u_ip.presetn")
    assert (reset.kind, sync.kind, sink.kind) == ("top_port", "sync_ip", "consumer_ip")
    assert reset.polarity == sync.polarity == sink.polarity == "active_low"
    assert (sink.domain, sink.instance_name, sink.port_name) == ("rst_n", "u_ip", "presetn")
    assert not report.issues

    project.connection_engine.disconnect_endpoint("u_pll.refclk")
    roots = build_clock_reset_trees(project).clock_trees
    assert {root.id for root in roots} == {"TOP:clk0", "u_pll.clk_pll"}


@pytest.mark.parametrize("inversion", [None, "connection", "net"])
def test_polarity_mismatch_and_inversion(tmp_path, inversion):
    project = _project(tmp_path, "module ip(input logic rst); endmodule", [("ip", "u_ip")])
    project.add_top_port("rst_n", "INPUT")
    connection = project.connection_engine.connect("TOP:rst_n", "u_ip.rst", invert=inversion == "connection")
    net = project.nets[connection.net_id]
    if inversion == "net":
        net.inverted = True

    report = build_clock_reset_trees(project)
    source, = report.reset_trees
    sink, = source.children
    assert (source.polarity, sink.polarity) == ("active_low", "active_high")
    if inversion is not None:
        assert report.issues == []
    else:
        issue, = report.issues
        assert (issue.code, issue.severity, issue.net_name, issue.endpoints) == (
            "RESET_POLARITY_MISMATCH", "ERROR", net.net_name, ["TOP:rst_n", "u_ip.rst"],
        )


def test_attribute_roles_and_polarity_override_names(tmp_path):
    project = _project(tmp_path, """
        module wrapper(
            (* chip_clk *) input logic oscillator,
            (* chip_role = "rst" *) input logic rst_n,
            (* chip_clk = "oscillator", chip_rst = "rst_n" *) output logic probe
        ); endmodule
        module ip(
            (* chip_role = "clk" *) input logic tick,
            (* chip_rstn *) input logic clear,
            (* chip_clk = "tick", chip_rst = "!clear" *) output logic probe
        ); endmodule
    """, [("ip", "u_ip")], top="wrapper")
    _connect_input(project, "oscillator", "u_ip.tick")
    _connect_input(project, "rst_n", "u_ip.clear")

    report = build_clock_reset_trees(project)
    clock, = report.clock_trees
    reset, = report.reset_trees
    assert (clock.id, _consumers(clock)) == ("TOP:oscillator", {"u_ip.tick"})
    assert reset.polarity == "active_high"
    assert reset.children[0].polarity == "active_low"
    issue, = report.issues
    assert (issue.code, issue.endpoints) == ("RESET_POLARITY_MISMATCH", ["TOP:rst_n", "u_ip.clear"])


def test_multi_source_and_unsynchronized_reset_json(tmp_path):
    project = _project(tmp_path, """
        module ip(input logic clk, rst_n); endmodule
        module rst_ctrl(input logic arst_n, output logic rst_n); endmodule
    """, [("ip", "u_a"), ("ip", "u_b"), ("ip", "u_c"), ("rst_ctrl", "u_sync")])
    clock_a, = _connect_input(project, "clk_a", "u_a.clk")
    clock_b, _ = _connect_input(project, "clk_b", "u_b.clk", "u_c.clk")
    raw_reset, *_ = _connect_input(project, "arst_n", "u_a.rst_n", "u_b.rst_n", "u_sync.arst_n")
    project.connection_engine.connect("u_sync.rst_n", "u_c.rst_n")

    # The editor prevents multiple drivers. Construct a conflicting net as it
    # can appear in a project loaded from serialized data.
    project.add_top_port("clk_other", "INPUT")
    clock_net = project.nets[clock_a.net_id]
    project.connections["extra_driver"] = Connection("extra_driver", "TOP:clk_other", "u_a.clk", clock_net.net_id)
    report = build_clock_reset_trees(Project.from_dict(project.to_dict()))
    multi, = report.issues
    assert (multi.code, multi.severity, multi.net_name, multi.endpoints) == (
        "CLOCK_MULTI_SOURCE", "WARNING", clock_net.net_name, ["TOP:clk_a", "TOP:clk_other"],
    )

    del project.connections["extra_driver"]
    report = build_clock_reset_trees(project)
    unsync, = report.issues
    assert (unsync.code, unsync.severity, unsync.net_name, unsync.endpoints) == (
        "UNSYNC_ASYNC_RESET", "WARNING", project.nets[raw_reset.net_id].net_name,
        ["TOP:arst_n", "u_a.rst_n", "u_b.rst_n"],
    )
    assert "clk_a, clk_b" in unsync.message
    assert report.summary == {"clock_roots": 3, "reset_roots": 1, "errors": 0, "warnings": 1}
    assert json.loads(json.dumps(report.to_dict())) == report.to_dict()

    project.connection_engine.disconnect(clock_b.conn_id)
    assert build_clock_reset_trees(project).issues == []


def test_clock_cycle_keeps_reachable_consumers(tmp_path):
    project = _project(tmp_path, """
        module clock_buffer(input logic clk, output logic clk_out); endmodule
        module ip(input logic clk); endmodule
    """, [("clock_buffer", "u_one"), ("clock_buffer", "u_two"), ("ip", "u_ip")])
    connect = project.connection_engine.connect
    connect("u_one.clk_out", "u_two.clk")
    connect("u_two.clk_out", "u_one.clk")
    connect("u_two.clk_out", "u_ip.clk")

    root, = build_clock_reset_trees(project).clock_trees
    assert root.id == "u_one.clk_out"
    assert _consumers(root) == {"u_ip.clk"}
    assert json.loads(json.dumps(root.to_dict())) == root.to_dict()


def test_active_high_names_ending_in_n_and_non_reset_control_pins(tmp_path):
    project = _project(tmp_path, """
        module ip(input logic pclk, input logic rst_n, input logic rst_en, output logic reset_done);
        endmodule
    """, [("ip", "u_ip")])
    _connect_input(project, "pclk", "u_ip.pclk")
    _connect_input(project, "rst_main", "u_ip.rst_n")
    _connect_input(project, "rst_en", "u_ip.rst_en")

    report = build_clock_reset_trees(project)
    assert [tree.label for tree in report.clock_trees] == ["pclk"]
    assert [tree.label for tree in report.reset_trees] == ["rst_main"]
    root, = report.reset_trees
    assert root.polarity == "active_high"
    assert root.children[0].polarity == "active_low"
    issue, = report.issues
    assert (issue.code, issue.severity, issue.endpoints) == (
        "RESET_POLARITY_MISMATCH", "ERROR", ["TOP:rst_main", "u_ip.rst_n"],
    )


def test_reset_sync_across_multiple_domains_suppresses_unsync_warning(tmp_path):
    project = _project(tmp_path, """
        module ip(input logic clk, input logic rst_n); endmodule
        module reset_sync(input logic clk, input logic arst_n, output logic rst_n); endmodule
    """, [("ip", "u_a"), ("ip", "u_b"), ("reset_sync", "u_sync_a"), ("reset_sync", "u_sync_b")])
    _connect_input(project, "aclk", "u_a.clk", "u_sync_a.clk")
    _connect_input(project, "hclk", "u_b.clk", "u_sync_b.clk")
    _connect_input(project, "aresetn", "u_sync_a.arst_n", "u_sync_b.arst_n")
    project.connection_engine.connect("u_sync_a.rst_n", "u_a.rst_n")
    project.connection_engine.connect("u_sync_b.rst_n", "u_b.rst_n")

    report = build_clock_reset_trees(project)
    assert {tree.label for tree in report.clock_trees} == {"aclk", "hclk"}
    rst_root, = report.reset_trees
    assert (rst_root.label, rst_root.polarity) == ("aresetn", "active_low")
    assert {child.id: child.kind for child in rst_root.children} == {
        "u_sync_a.rst_n": "sync_ip",
        "u_sync_b.rst_n": "sync_ip",
    }
    assert _consumers(rst_root) == {"u_a.rst_n", "u_b.rst_n"}
    assert report.issues == []
