import os
import subprocess
from textwrap import dedent

import pytest

from rtl_studio.checker.cdc import ResetDomainInfo, analyze_clock_domains, analyze_domains, analyze_rdc
from rtl_studio.checker.drc import DrcChecker, DrcSeverity
from rtl_studio.core.project import Project
from rtl_studio.parser.domain_attrs import PortDomainAttr, parse_file_domain_attrs, parse_module_domain_attrs
from rtl_studio.parser.slang_parser import parse_files


def test_parse_domain_attributes_on_ansi_and_non_ansi_ports(tmp_path):
    source = tmp_path / "blocks.sv"
    source.write_text(
        """
        typedef struct packed { logic valid; logic [6:0] payload; } packet_t;
        interface channel_if;
            logic data;
            modport consumer(input data);
        endinterface
        // (* chip_cdc = "custom" *) module ignored;
        (* chip_cdc = "async_fifo" *)
        module blocks # (parameter WIDTH = 8) (
            (* chip_role = "clk" *) input logic clk,
            (* soc_role = "rst" *) input logic rst_n,
            input logic reset,
            (* chip_clk = "clk",
               chip_rstn = "rst_n" *) input logic [WIDTH-1:0] raw,
            (* airtl_clock = "clk" *) (* airtl_reset = "~rst_n" *) channel_if.consumer bus,
            (* airtl_clk = "clk", airtl_rstn = "rst_n" *) output packet_t packet,
            (* soc_clk = "clk", chip_rst = "reset" *) output struct packed { logic a; logic b; } pair,
            (* chip_clk = "clk", soc_domain = "comb", airtl_rst = "none" *) inout wire pad,
            (* airtl_domain = "static", chip_rst = "!rst_n" *) input logic strap
        );
            (* chip_clk = "missing" *) logic ignored_internal_signal;
        endmodule
        (* airtl_cdc = "pulse" *)
        module legacy (clk, a, b);
            input clk;
            (* soc_clk = "clk" *) input a, b;
        endmodule
        """,
        encoding="utf-8",
    )
    modules = parse_file_domain_attrs(source)
    assert set(modules) == {"blocks", "legacy"}
    parsed = modules["blocks"]
    assert parsed.cdc_kind == "async_fifo"
    assert parsed.diagnostics == []
    assert parsed.ports == {
        "clk": PortDomainAttr(role="clock"),
        "rst_n": PortDomainAttr(role="reset"),
        "raw": PortDomainAttr("clk", "rst_n", "active_low"),
        "bus": PortDomainAttr("clk", "rst_n", "active_low"),
        "packet": PortDomainAttr("clk", "rst_n", "active_low"),
        "pair": PortDomainAttr("clk", "reset", "active_high"),
        "pad": PortDomainAttr("clk", "none", domain="combinational"),
        "strap": PortDomainAttr(reset="rst_n", reset_polarity="active_low", domain="static"),
    }
    assert modules["legacy"].cdc_kind == "pulse"
    assert modules["legacy"].ports == {"a": PortDomainAttr(clock="clk"), "b": PortDomainAttr(clock="clk")}
    assert parse_module_domain_attrs(source.read_text(encoding="utf-8"), "legacy") == {"legacy": modules["legacy"]}


def test_invalid_attributes_report_diagnostics_and_keep_valid_metadata():
    parsed = parse_module_domain_attrs("""
        (* soc_cdc = "bogus" *) module invalid (
            input logic clk, rst_n,
            (* chip_clk = "clk", chip_rst = "rst_n", chip_rstn = "rst_n" *) input logic conflict,
            (* soc_clk = "undeclared", chip_rstn = "also_undeclared" *) input logic missing,
            (* chip_clk = "", airtl_role = 2, chip_domain = "invalid" *) input logic empty,
            (* chip_clk = "clk" *) (* airtl_clk = "clk" *) output logic good
        ); endmodule
    """)["invalid"]
    assert parsed.cdc_kind is None
    assert parsed.ports == {
        "conflict": PortDomainAttr(clock="clk"),
        "good": PortDomainAttr(clock="clk"),
    }
    assert {(diag.port_name, diag.attribute, diag.code) for diag in parsed.diagnostics} == {
        (None, "soc_cdc", "INVALID_VALUE"),
        ("conflict", "chip_rstn", "CONFLICTING_ATTRIBUTES"),
        ("missing", "soc_clk", "INVALID_PORT_REFERENCE"),
        ("missing", "chip_rstn", "INVALID_PORT_REFERENCE"),
        ("empty", "chip_clk", "EMPTY_VALUE"),
        ("empty", "airtl_role", "INVALID_VALUE"),
        ("empty", "chip_domain", "INVALID_VALUE"),
    }
    assert all(diag.module_name == "invalid" and diag.line > 0 and diag.message for diag in parsed.diagnostics)


def _project(tmp_path, rtl, placements):
    source = tmp_path / "blocks.sv"
    source.write_text(dedent(rtl).strip() + "\n", encoding="utf-8")
    parsed = parse_files([source])
    assert not parsed.diagnostics
    project = Project()
    project.modules.update(parsed.modules)
    for module, name in placements:
        project.add_instance(module, name)
    return project, source


def _connect_root(project, root, *sinks):
    project.add_top_port(root, "INPUT")
    for sink in sinks:
        project.connection_engine.connect(f"TOP:{root}", sink)


def test_planned_cdc_marker_async_port_and_legacy_warning(tmp_path):
    project, _ = _project(tmp_path, """
        module producer((* chip_role = "clock" *) input logic tick, output logic data); endmodule
        (* chip_cdc = "async_fifo" *)
        module cdc_sync_fifo(
            input logic write_clk, read_clk,
            (* chip_clk = "write_clk" *) input logic control,
            (* chip_clk = "read_clk" *) input logic din,
            (* chip_clk = "read_clk" *) output logic dout
        ); endmodule
        module consumer(
            input logic clk,
            (* airtl_domain = "async" *) input logic asynchronous,
            input logic synchronous
        ); endmodule
    """, [("producer", "u_tx"), ("cdc_sync_fifo", "u_fifo"), ("consumer", "u_rx")])
    _connect_root(project, "clk_fast", "u_tx.tick", "u_fifo.write_clk")
    _connect_root(project, "clk_slow", "u_fifo.read_clk", "u_rx.clk")
    connect = project.connection_engine.connect
    connect("u_tx.data", "u_fifo.control")
    connect("u_tx.data", "u_fifo.din")
    connect("u_tx.data", "u_rx.asynchronous")
    connect("u_fifo.dout", "u_rx.synchronous")

    report = analyze_domains(project)
    assert report.instance_clock_domains == {
        "u_tx": ["clk_fast"], "u_fifo": ["clk_fast", "clk_slow"], "u_rx": ["clk_slow"],
    }
    assert report.multi_clock_instances == {"u_fifo": ["clk_fast", "clk_slow"]}
    assert report.port_clock_domains["u_fifo.control"] == "clk_fast"
    assert report.port_clock_domains["u_fifo.din"] == "clk_slow"
    assert report.port_clock_domains["u_rx.asynchronous"] == "async"
    assert {crossing.target_endpoint: (crossing.classification, crossing.cdc_kind) for crossing in report.cdc_crossings} == {
        "u_fifo.din": ("planned", "async_fifo"),
        "u_rx.asynchronous": ("planned", "async_port"),
    }
    assert all(crossing.reason for crossing in report.cdc_crossings)
    drc = DrcChecker.run(project)
    assert drc.error_count == drc.warning_count == 0
    assert [(f.rule_id, f.severity) for f in drc.findings] == [("CDC_PLANNED", DrcSeverity.INFO)] * 2

    connect("u_tx.data", "u_rx.synchronous", replace_existing=True)
    project.add_top_port("discard", "OUTPUT")
    connect("u_fifo.dout", "TOP:discard")
    report = analyze_clock_domains(project)
    crossing = next(crossing for crossing in report.crossings if crossing.target_endpoint == "u_rx.synchronous")
    assert (crossing.classification, crossing.cdc_kind) == ("unplanned", None)
    finding, = [finding for finding in DrcChecker.run(project).findings if finding.rule_id == "CDC_CROSSING"]
    assert finding.severity == DrcSeverity.WARNING
    assert "unplanned" in finding.detail.lower()
    project.add_waiver("CDC_CROSSING", "u_rx", "synchronous", reason="Reviewed crossing")
    finding, = [finding for finding in DrcChecker.run(project).findings if finding.rule_id == "CDC_CROSSING"]
    assert (finding.severity, finding.original_severity) == (DrcSeverity.WAIVED, DrcSeverity.WARNING)


def test_special_domains_skip_same_clock_and_untimed_nets(tmp_path):
    project, _ = _project(tmp_path, """
        module launch(input clk, output data, (* chip_domain = "comb" *) output combinational_data);
        endmodule
        module receive(
            input clk,
            (* chip_domain = "static" *) input strap,
            (* chip_clk = "comb" *) input combination,
            (* chip_clk = "async" *) input asynchronous
        ); endmodule
    """, [("launch", "u_tx"), ("receive", "u_rx")])
    _connect_root(project, "clk_main", "u_tx.clk", "u_rx.clk")
    connect = project.connection_engine.connect
    connect("u_tx.data", "u_rx.strap")
    connect("u_tx.combinational_data", "u_rx.combination")
    connect("u_tx.data", "u_rx.asynchronous")
    assert not analyze_domains(project).cdc_crossings

    project.add_top_port("clk_other", "INPUT")
    connect("TOP:clk_other", "u_rx.clk", replace_existing=True)
    crossings = analyze_domains(project).cdc_crossings
    assert {(crossing.target_endpoint, crossing.classification) for crossing in crossings} == {
        ("u_rx.strap", "planned"), ("u_rx.asynchronous", "planned"),
    }


@pytest.mark.parametrize("planned", [False, True])
@pytest.mark.parametrize("resetless_source", [False, True])
def test_rdc_shared_clock_planning_and_waivers(tmp_path, planned, resetless_source):
    marker = '(* soc_cdc = "reset_sync" *)' if planned else ""
    source_reset = "none" if resetless_source else "reset_pin"
    project, _ = _project(tmp_path, f"""
        {marker}
        module launch(
            input logic clk, input logic reset_pin,
            (* chip_clk = "clk", chip_rstn = "{source_reset}" *) output logic data
        ); endmodule
        module receive(
            input logic clk, input logic clear,
            (* chip_clk = "clk", chip_rst = "!clear" *) input logic data
        ); endmodule
    """, [("launch", "u_tx"), ("receive", "u_rx")])
    _connect_root(project, "clk_main", "u_tx.clk", "u_rx.clk")
    _connect_root(project, "rst_a_n", "u_tx.reset_pin")
    _connect_root(project, "rst_b_n", "u_rx.clear")
    connection = project.connection_engine.connect("u_tx.data", "u_rx.data")

    domains = analyze_domains(project)
    crossing, = domains.rdc_crossings
    assert analyze_rdc(project) == [crossing]
    assert not domains.cdc_crossings
    source_domain = "none" if resetless_source else ResetDomainInfo("rst_a_n", "active_low")
    target_domain = ResetDomainInfo("rst_b_n", "active_low")
    assert (crossing.src_reset_domain, crossing.dst_reset_domain) == (source_domain, target_domain)
    assert (crossing.src_endpoint, crossing.dst_endpoint, crossing.net_name, crossing.clock_domain) == (
        "u_tx.data", "u_rx.data", project.nets[connection.net_id].net_name, "clk_main",
    )
    assert domains.port_reset_domains["u_tx.data"] == source_domain
    assert domains.instance_reset_domains["u_rx"] == [target_domain]
    assert crossing.classification == ("planned" if planned else "unplanned")
    assert not crossing.waived

    drc = DrcChecker.run(project)
    assert drc.error_count == 0
    assert drc.warning_count == (0 if planned else 1)
    if not planned:
        finding, = drc.findings
        assert (finding.rule_id, finding.severity, finding.net_id) == (
            "RDC_CROSSING", DrcSeverity.WARNING, connection.net_id,
        )
        project.add_waiver("RDC_CROSSING", "u_rx", "data", reason="Reset sequence verified")
        waived, = analyze_rdc(project)
        assert waived.classification == "planned"
        assert waived.waived and waived.waiver_reason == "Reset sequence verified"
        finding, = DrcChecker.run(project).findings
        assert (finding.severity, finding.original_severity, finding.waiver_reason) == (
            DrcSeverity.WAIVED, DrcSeverity.WARNING, "Reset sequence verified",
        )


def test_domain_attribute_cache_reloads_after_source_edit(tmp_path):
    project, source = _project(tmp_path, """
        module unit(input clk, (* chip_clk = "missing" *) output data); endmodule
    """, [("unit", "u0")])
    _connect_root(project, "clk_main", "u0.clk")
    assert analyze_domains(project).attr_diagnostics[0].code == "INVALID_PORT_REFERENCE"

    previous = source.stat()
    source.write_text(source.read_text(encoding="utf-8").replace('"missing"', '"comb"'), encoding="utf-8")
    os.utime(source, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000_000))
    report = analyze_domains(project)
    assert report.attr_diagnostics == []
    assert report.port_clock_domains["u0.data"] == "combinational"


def test_heuristic_reset_domains_follow_connection_polarity(tmp_path):
    project, _ = _project(tmp_path, """
        module launch(input clk, input rst_n, output data); endmodule
        module receive(input clk, input rst, input data); endmodule
    """, [("launch", "u_tx"), ("receive", "u_rx")])
    _connect_root(project, "clk_main", "u_tx.clk", "u_rx.clk")
    _connect_root(project, "rst_root_n", "u_tx.rst_n", "u_rx.rst")
    connect = project.connection_engine.connect
    connect("u_tx.data", "u_rx.data")
    crossing, = analyze_rdc(project)
    assert crossing.src_reset_domain == ResetDomainInfo("rst_root_n", "active_low")
    assert crossing.dst_reset_domain == ResetDomainInfo("rst_root_n", "active_high")

    project.connection_engine.disconnect_endpoint("u_rx.rst")
    connect("TOP:rst_root_n", "u_rx.rst", invert=True)
    report = analyze_domains(project)
    assert report.port_reset_domains["u_rx.data"] == ResetDomainInfo("rst_root_n", "active_low")
    assert not report.rdc_crossings


def test_verilator_accepts_ieee_domain_attributes_without_warnings(tmp_path):
    source = tmp_path / "annotated_sync.sv"
    source.write_text(
        dedent("""
        (* chip_cdc = "2ff_sync" *)
        module annotated_sync (
            input logic clk,
            input logic rst_n,
            (* chip_domain = "async" *) input logic async_in,
            (* chip_clk = "clk", chip_rstn = "rst_n" *) output logic synced_out
        );
            logic first_stage;
            always_ff @(posedge clk or negedge rst_n) begin
                if (!rst_n) begin
                    first_stage <= 1'b0;
                    synced_out <= 1'b0;
                end else begin
                    first_stage <= async_in;
                    synced_out <= first_stage;
                end
            end
        endmodule
        """).strip() + "\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["verilator", "--lint-only", "-Wall", str(source)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30, check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "%Warning" not in output, output
