
"""Regression tests for the ASIC sign-off checkers and handoff generators."""

import json
import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from textwrap import dedent

import pytest
from rtl_studio.checker.cdc import analyze_domains
from rtl_studio.checker.clock_reset_tree import build_clock_reset_trees
from rtl_studio.checker.drc import DrcChecker, DrcSeverity
from rtl_studio.checker.fsm import extract_project_fsms
from rtl_studio.checker.power_domain import PowerDomainSpec, analyze_power_domains
from rtl_studio.core.address_map import AddressRegion
from rtl_studio.core.cdc_fixer import generate_synchronizer_rtl, insert_synchronizer, plan_insert_synchronizer
from rtl_studio.core.io_pad_ring import auto_generate_pad_ring, validate_pad_ring
from rtl_studio.core.naming import classify_timing
from rtl_studio.core.project import Project
from rtl_studio.generator.pad_wrapper import generate_pad_wrapper, write_pad_ring_pack
from rtl_studio.generator.review_pack import ReviewPackOptions, build_review_pack, write_review_pack
from rtl_studio.generator.sdc_upf import build_sdc_upf, generate_sdc, generate_upf
from rtl_studio.parser.slang_parser import parse_files
from rtl_studio.server.yaml_spec import load_spec


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def _project(tmp_path, rtl, placements, *, includes=(), defines=()):
    source = tmp_path / "blocks.sv"
    source.write_text(dedent(rtl).strip() + "\n", encoding="utf-8")
    parsed = parse_files([source], includes, defines)
    assert not parsed.diagnostics, parsed.diagnostics
    project = Project()
    project.settings.top_module_name = "signoff_top"
    project.settings.include_paths = list(includes)
    project.settings.defines = list(defines)
    project.modules.update(parsed.modules)
    for module, instance in placements:
        project.add_instance(module, instance)
    return project, source


def _top_input(project, name, *targets):
    project.add_top_port(name, "INPUT")
    for target in targets:
        project.connection_engine.connect(f"TOP:{name}", target)


@pytest.fixture
def tapeout():
    return load_spec(EXAMPLES / "v34_asic_tapeout_demo" / "tapeout_chip_top.chip.yaml").project


@pytest.fixture
def data_crossing(tmp_path):
    project, _ = _project(tmp_path, """
        module source_ip(input wire clk, rst_n, output wire [3:0] payload);
            assign payload = 4'h0;
        endmodule
        module sink_ip(input wire clk, rst_n, input wire [3:0] payload); endmodule
    """, [("source_ip", "u_src"), ("sink_ip", "u_dst")])
    _top_input(project, "clk_sys", "u_src.clk")
    _top_input(project, "clk_peri", "u_dst.clk")
    _top_input(project, "rst_sys_n", "u_src.rst_n")
    _top_input(project, "rst_peri_n", "u_dst.rst_n")
    project.connection_engine.connect("u_src.payload", "u_dst.payload")
    return project


def test_watchdog_reset_roles_dual_domain_and_data_warnings(tmp_path):
    project, _ = _project(tmp_path, """
        module watchdog(input wire clk, rst_n, win_viol_rst_i, pulse_i,
                        input wire [3:0] cfg_load_val, cfg_win_low, cfg_grace_val);
        endmodule
        module host(input wire clk, rst_n, output wire [3:0] cfg_load_val, cfg_win_low, cfg_grace_val);
            assign cfg_load_val = 4'h1;
            assign cfg_win_low = cfg_load_val;
            assign cfg_grace_val = cfg_load_val;
        endmodule
        module apb_wdt_pulse_sync(input wire src_clk, src_rstn, dst_clk, dst_rstn, src_pulse,
                                  output reg dst_pulse);
            reg pending;
            always @(posedge src_clk or negedge src_rstn)
                if (!src_rstn) pending <= 0; else pending <= src_pulse;
            always @(posedge dst_clk or negedge dst_rstn)
                if (!dst_rstn) dst_pulse <= 0; else dst_pulse <= pending;
        endmodule
    """, [("watchdog", "u_core"), ("host", "u_apb"), ("apb_wdt_pulse_sync", "u_sync_rst_fired")])
    _top_input(project, "pclk", "u_apb.clk", "u_sync_rst_fired.src_clk")
    _top_input(project, "wdt_clk", "u_core.clk", "u_sync_rst_fired.dst_clk")
    _top_input(project, "presetn", "u_apb.rst_n", "u_sync_rst_fired.src_rstn")
    _top_input(project, "wdt_rstn", "u_core.rst_n", "u_sync_rst_fired.dst_rstn")
    _top_input(project, "win_viol_rst_i", "u_core.win_viol_rst_i")
    project.connection_engine.set_tie_off("u_sync_rst_fired.src_pulse", "1'b0")
    project.connection_engine.connect("u_sync_rst_fired.dst_pulse", "u_core.pulse_i")
    for name in ("cfg_load_val", "cfg_win_low", "cfg_grace_val"):
        project.connection_engine.connect(f"u_apb.{name}", f"u_core.{name}")

    trees = build_clock_reset_trees(project)
    assert {root.id for root in trees.reset_trees} == {"TOP:presetn", "TOP:wdt_rstn"}
    assert not trees.issues
    for name in ("win_viol_rst_i", "dst_pulse", "rst_fired", "rst_req_i", "rst_en",
                 "chip_rst_active", "foo_rst_val", "reset_irq", "reset_err"):
        assert classify_timing(name) is None, name
    domains = analyze_domains(project)
    assert domains.port_clock_domains["u_sync_rst_fired.dst_pulse"] == "clk_wdt"
    assert "u_core.win_viol_rst_i" in domains.port_clock_domains
    expected = {"cfg_load_val", "cfg_win_low", "cfg_grace_val"}
    assert {c.net_name for c in domains.cdc_crossings if c.classification == "unplanned"} == expected
    assert {c.net_name for c in domains.rdc_crossings if c.classification == "unplanned"} == expected
    project.connection_engine.disconnect_endpoint("u_core.rst_n")
    project.connection_engine.connect("TOP:presetn", "u_core.rst_n")
    unsync, = build_clock_reset_trees(project).issues
    assert unsync.code == "UNSYNC_ASYNC_RESET"
    assert set(unsync.endpoints) == {
        "TOP:presetn", "u_apb.rst_n", "u_core.rst_n", "u_sync_rst_fired.src_rstn",
    }


def test_axi_apb_bridge_detected_and_content_hash_invalidates_annotations(tmp_path):
    project, source = _project(tmp_path, """
        module sender(input wire clk, output reg data);
            always @(posedge clk) data <= 1'b1;
        endmodule
        module axi_apb_bridge(input wire aclk, pclk, data, output reg q_a, q_p);
            always @(posedge aclk) q_a <= 1'b0;
            always @(posedge pclk) q_p <= data;
        endmodule
    """, [("sender", "u_sender"), ("axi_apb_bridge", "u_bridge")])
    _top_input(project, "clk_a", "u_sender.clk", "u_bridge.aclk")
    _top_input(project, "clk_b", "u_bridge.pclk")
    project.connection_engine.connect("u_sender.data", "u_bridge.data")
    crossing, = analyze_domains(project).crossings
    assert crossing.classification == "unplanned"

    original = source.read_text()
    stale = original.replace("module axi_apb_bridge", '(* xxx_cdc = "custom" *) module axi_apb_bridge')
    source.write_text(stale)
    assert analyze_domains(project).crossings[0].classification == "unplanned"
    stat = source.stat()
    source.write_text(stale.replace("xxx_cdc", "chip_cdc").replace(' "custom"', '"custom"'))
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert source.stat().st_size == stat.st_size
    assert source.stat().st_mtime_ns == stat.st_mtime_ns
    assert analyze_domains(project).crossings[0].classification == "planned"


def test_vector_2ff_warning_and_opt_ins(data_crossing, tmp_path):
    kwargs = {"net_name": "payload"}
    assert "handshake" in analyze_domains(data_crossing).crossings[0].suggestion
    warning, = plan_insert_synchronizer(data_crossing, **kwargs)["warnings"]
    assert "4-bit" in warning and "handshake" in warning and "async_fifo" in warning
    assert plan_insert_synchronizer(data_crossing, **kwargs, independent_bits=True)["warnings"] == []
    assert plan_insert_synchronizer(data_crossing, **kwargs, gray_coded=True)["warnings"] == []
    result = insert_synchronizer(data_crossing, **kwargs, rtl_output_dir=tmp_path, language="verilog")
    assert result.warnings == [warning]
    assert result.rtl_path.suffix == ".v"


@pytest.mark.parametrize("kind", ["2ff_sync", "async_fifo", "handshake", "reset_sync"])
def test_verilog_2001_sync_templates(tmp_path, kind):
    module, text, path = generate_synchronizer_rtl(kind, tmp_path, language="verilog")
    assert path.suffix == ".v" and "always_ff" not in text and "$clog2" not in text
    compiler = shutil.which("iverilog")
    if compiler:
        result = subprocess.run([compiler, "-g2001", "-tnull", "-s", module, str(path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    else:
        assert not parse_files([path]).diagnostics


def test_bound_interfaces_checked_across_clock_reset_and_power_domains(tapeout):
    tapeout.waivers.clear()
    drc = DrcChecker.run(tapeout)
    assert not [f for f in drc.findings if f.rule_id in {"UNRESOLVED_TYPE", "UNCONNECTED_INOUT"}]
    report = analyze_domains(tapeout)
    axis = [c for c in report.crossings if c.net_name == "u_axis"]
    assert {(c.source_domain, c.target_domain, c.classification) for c in axis} == {
        ("clk_sys", "clk_peri", "unplanned"), ("clk_peri", "clk_sys", "unplanned"),
    }
    assert any(c.net_name == "u_axis" for c in report.rdc_crossings)
    assert not any(c.net_name == "u_apb" for c in report.crossings)
    power = analyze_power_domains(tapeout)
    assert any(c.net_name == "u_axis" and c.src_voltage == 0.75 and c.dst_voltage == 1.2 and c.needs_ls
               for c in power.crossings)
    key = next(k for k, b in tapeout.interface_bindings.items() if b.instance_name == "u_axis")
    tapeout.interface_bindings[key] = replace(tapeout.interface_bindings[key], interface_type="apb_if")
    assert any(f.rule_id == "INVALID_INTERFACE_BINDING" and f.severity == DrcSeverity.ERROR
               for f in DrcChecker.run(tapeout).findings)
    del tapeout.interface_bindings[key]
    assert any(f.rule_id == "UNCONNECTED_INOUT" and f.severity == DrcSeverity.ERROR
               for f in DrcChecker.run(tapeout).findings)


def test_power_and_cdc_traverse_concat_and_inout(tmp_path):
    project, _ = _project(tmp_path, """
        module sender(input wire clk, output wire hi, lo, inout wire pad);
            assign hi = 1'b0;
            assign lo = 1'b0;
        endmodule
        module receiver(input wire clk, input wire [1:0] bits_in, inout wire pad); endmodule
    """, [("sender", "u_src"), ("receiver", "u_dst")])
    _top_input(project, "clk_a", "u_src.clk")
    _top_input(project, "clk_b", "u_dst.clk")
    project.connection_engine.set_concat("u_dst.bits_in", ["u_src.hi", "u_src.lo"])
    project.connection_engine.connect("u_src.pad", "u_dst.pad")
    project.power_domains = [
        PowerDomainSpec("PD_A", 0.8, True, ["u_src"]),
        PowerDomainSpec("PD_B", 0.8, True, ["u_dst"]),
    ]
    expected = {("u_src.hi", "u_dst.bits_in"), ("u_src.lo", "u_dst.bits_in"),
                ("u_src.pad", "u_dst.pad"), ("u_dst.pad", "u_src.pad")}
    assert {(c.source_endpoint, c.target_endpoint) for c in analyze_domains(project).crossings} == expected
    power = analyze_power_domains(project)
    assert {(c.src_endpoint, c.dst_endpoint) for c in power.crossings} == expected
    assert power.summary["unprotected"] == 0 and power.summary["not_required"] == 4
    assert all(c.classification == "not_required" for c in power.crossings)


def test_preprocessor_enables_fsm_timing_evidence_and_protection(tmp_path):
    include = tmp_path / "include"
    include.mkdir()
    (include / "seq.svh").write_text(dedent("""
        typedef enum logic {IDLE, RUN} state_t;
        state_t state;
        always_ff @(posedge tick or negedge clear_b) begin
            if (!clear_b) begin
                state <= IDLE;
                q <= 0;
            end else case (state)
                IDLE: begin state <= RUN; q <= 1; end
                RUN: begin state <= IDLE; q <= 0; end
                default: state <= IDLE;
            endcase
        end
    """))
    (include / "power.svh").write_text('`define CLAMP_ATTR (* chip_iso = "clamp1", chip_ls *)\n')
    project, _ = _project(tmp_path, """
        `ifdef ENABLE_LOGIC
            `include "power.svh"
            (* chip_pwr = "PD_TX" *) module sender(input logic tick, clear_b, output logic q);
                `include "seq.svh"
            endmodule
            (* chip_pwr = "PD_RX" *) module receiver(`CLAMP_ATTR input logic d); endmodule
        `endif
    """, [("sender", "u_send"), ("receiver", "u_receive")], includes=[str(include)], defines=["ENABLE_LOGIC"])
    project.power_domains = [PowerDomainSpec("PD_TX", 0.8), PowerDomainSpec("PD_RX", 1.2)]
    _top_input(project, "oscillator", "u_send.tick")
    _top_input(project, "power_good", "u_send.clear_b")
    project.connection_engine.connect("u_send.q", "u_receive.d")
    fsm, = extract_project_fsms(project)["sender"]
    assert fsm.reset_state == "IDLE" and not fsm.issues
    trees = build_clock_reset_trees(project)
    assert [root.id for root in trees.clock_trees] == ["TOP:oscillator"]
    assert [(root.id, root.children[0].polarity) for root in trees.reset_trees] == [("TOP:power_good", "active_low")]
    power = analyze_power_domains(project)
    crossing, = power.crossings
    assert (crossing.classification, crossing.protected_kind, crossing.clamp_value) == (
        "protected", "isolation+level_shifter", "1",
    )
    upf, counts, _ = generate_upf(project)
    assert "create_power_domain PD_TOP -include_scope" in upf
    assert "set_port_attributes -elements {u_receive} -ports {d} -clamp_value 1" in upf
    assert counts["iso_rule_count"] == counts["ls_rule_count"] == 0


def test_review_signoff_includes_power_pad_map_and_partial_import(data_crossing, tapeout):
    # The checks that feed sign-off still run with the DRC and CDC tables hidden.
    project = Project()
    project.settings.top_module_name = "blank_top"
    assert build_review_pack(project).summary["signoff_status"] == "PASS"
    project.partial_import = True
    review = build_review_pack(project)
    assert review.summary["signoff_status"] == "WARNING"
    assert "PARTIAL_IMPORT" in review.markdown and "PARTIAL_IMPORT" in review.html
    project.partial_import = False
    project.address_map = [AddressRegion("a", base_addr=0x1000, size_bytes=64),
                           AddressRegion("b", base_addr=0x1010, size_bytes=64)]
    review = build_review_pack(project)
    assert review.summary["signoff_status"] == "BLOCKED"
    assert "ADDR_OVERLAP" in review.markdown

    options = ReviewPackOptions(include_drc=False, include_cdc=False)
    data_crossing.power_domains = [
        PowerDomainSpec("PD_X", 0.8, False, ["u_src"]), PowerDomainSpec("PD_Y", 1.2, True, ["u_dst"]),
    ]
    review = build_review_pack(data_crossing, options)
    assert review.summary["signoff_status"] == "WARNING"
    assert review.summary["power_unprotected_count"] == 1
    entries = tapeout.io_pad_ring.entries
    entries[1].pin_number = entries[0].pin_number
    review = build_review_pack(tapeout)
    assert review.summary["signoff_status"] == "BLOCKED"
    assert "PAD_DUPLICATE_PIN" in review.markdown


def test_review_checklist_excludes_handwritten_glue(tmp_path):
    project, _ = _project(tmp_path, """
        module glue_endpoint(input wire from_glue, output wire to_glue);
            assign to_glue = from_glue;
        endmodule
    """, [("glue_endpoint", "u_glue")])
    project.source_glue_inputs["u_glue.from_glue"] = "handwritten driver"
    project.source_glue_outputs["u_glue.to_glue"] = "handwritten consumer"
    pack = build_review_pack(project)
    assert pack.summary["unconnected_count"] == 0
    assert "- [ ] `u_glue.from_glue`" not in pack.markdown
    assert "- [ ] `u_glue.to_glue`" not in pack.markdown


def test_review_export_keeps_all_old_files_if_publish_is_interrupted(tmp_path, monkeypatch):
    project = Project("empty")
    directory = tmp_path / "pack"
    paths = write_review_pack(project, directory, ReviewPackOptions(title="Before"))
    old = {key: path.read_text() for key, path in paths.items()}
    real_replace = os.replace

    def interrupted(source, target):
        if target.name == "current":
            raise OSError("publish interrupted")
        return real_replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupted)
        with pytest.raises(OSError, match="publish interrupted"):
            write_review_pack(project, directory, ReviewPackOptions(title="After"))
    assert {key: path.read_text() for key, path in paths.items()} == old
    assert write_review_pack(project, directory, ReviewPackOptions(title="After")) == paths
    assert "After" in paths["markdown"].read_text()
    assert "After" in paths["html"].read_text()


def test_missing_reset_pad_blocks_export_and_preview_leaves_it_open(data_crossing, tmp_path):
    config = auto_generate_pad_ring(data_crossing)
    config.entries = [e for e in config.entries if e.port_name != "rst_sys_n"]
    report = validate_pad_ring(data_crossing, config)
    issue, = report.issues
    assert issue.code == "PAD_MISSING_TIMING_PAD" and issue.severity == "ERROR"
    with pytest.raises(ValueError, match="PAD_MISSING_TIMING_PAD"):
        write_pad_ring_pack(data_crossing, tmp_path / "blocked", config)
    assert not (tmp_path / "blocked").exists()
    preview, _, _ = generate_pad_wrapper(data_crossing, config, preview=True)
    assert ".rst_sys_n()" in preview and ".rst_sys_n(1'b0)" not in preview
    data_crossing.add_top_port("wide_data", "OUTPUT", width=43)
    assert auto_generate_pad_ring(data_crossing).package_name == "QFN64"


def test_sdc_scope_upf_templates_and_tcl_syntax(tapeout, tmp_path):
    for name in ("scan_en", "scan_mode", "test_mode"):
        tapeout.add_top_port(name, "INPUT")
    result = build_sdc_upf(tapeout)
    sdc = result.sdc_text
    manifest = EXAMPLES.parent / "vscode-ext" / "package.json"
    version = json.loads(manifest.read_text())["version"]
    assert f"Chip Composer v{version}" in sdc
    max_delays = [line for line in sdc.splitlines() if line.startswith("set_max_delay")]
    assert max_delays and all("-through [get_pins {u_cdc_fifo/*}]" in line for line in max_delays)
    assert "TODO [UNPLANNED CDC]: raw_alarm" in sdc
    assert "set_false_path -from [get_ports {rst_" not in sdc and "recovery/removal" in sdc
    for name in ("scan_en", "scan_mode", "test_mode"):
        assert f"set_case_analysis 0 [get_ports {{{name}}}]" in sdc
    assert "upf_version 2.1" in result.upf_text
    assert "ground == {FULL_ON 0}" in result.upf_text and "-simstate NORMAL" in result.upf_text
    assert all(f"# {command}" in result.upf_text
               for command in ("create_power_switch", "create_pst", "set_port_attributes"))
    tclsh = shutil.which("tclsh")
    if tclsh:
        upf = tmp_path / "chip.upf"
        upf.write_text(result.upf_text, encoding="utf-8")
        check = tmp_path / "check.tcl"
        check.write_text(dedent("""
            foreach command {upf_version set_design_top create_power_domain create_supply_port
                create_supply_net connect_supply_net set_domain_supply_net add_power_state create_logic_port
                set_isolation set_level_shifter set_port_attributes} {
                proc $command {args} {}
            }
            source chip.upf
        """))
        execution = subprocess.run([tclsh, str(check)], cwd=tmp_path, capture_output=True, text=True)
        assert execution.returncode == 0, execution.stderr


def test_generated_clock_hint(tmp_path):
    project, _ = _project(tmp_path, """
        module clk_div(input wire clk, output reg clk_out);
            always @(posedge clk) clk_out <= ~clk_out;
        endmodule
        module consumer(input wire clk); endmodule
    """, [("clk_div", "u_div"), ("consumer", "u_ip")])
    _top_input(project, "clk_sys", "u_div.clk")
    project.connection_engine.connect("u_div.clk_out", "u_ip.clk")
    sdc, _, _ = generate_sdc(project)
    assert "# create_generated_clock" in sdc
    assert "-source [get_ports {clk_sys}] -divide_by 1 [get_pins {u_div/clk_out}]" in sdc


def test_opensta_loads_scoped_constraints(tapeout, tmp_path):
    sta = shutil.which("sta")
    if not sta:
        pytest.skip("OpenSTA is unavailable")
    tapeout.add_top_port("scan_en", "INPUT")
    (tmp_path / "chip.sdc").write_text(generate_sdc(tapeout)[0], encoding="utf-8")
    (tmp_path / "chip.v").write_text(dedent("""
        module cdc(input wr_clk, rd_clk, wr_valid, input [7:0] wr_data, output rd_valid);
            assign rd_valid = wr_valid;
        endmodule
        module tapeout_chip_top(input clk_sys, clk_peri, rst_sys_n, rst_peri_n, scan_en,
                                input [3:0] ext_irq, output dma_irq, uart_tx, uart_overflow);
            cdc u_cdc_fifo(.wr_clk(clk_sys), .rd_clk(clk_peri), .wr_valid(ext_irq[0]),
                           .wr_data({4'b0, ext_irq}), .rd_valid(uart_tx));
        endmodule
    """))
    (tmp_path / "load.tcl").write_text(dedent("""
        read_verilog chip.v
        link_design tapeout_chip_top
        read_sdc chip.sdc
        puts SDC_LOADED
    """))
    result = subprocess.run([sta, "-no_init", "-exit", "load.tcl"], cwd=tmp_path,
                            capture_output=True, text=True, timeout=30)
    output = result.stdout + result.stderr
    assert result.returncode == 0 and "SDC_LOADED" in output, output
    assert "Error:" not in output and "no pins match" not in output.lower(), output
