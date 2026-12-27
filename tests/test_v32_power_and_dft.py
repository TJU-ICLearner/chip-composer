import json
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

from rtl_studio.checker.power_domain import PowerDomainReport, PowerDomainSpec, analyze_power_domains
from rtl_studio.core.dft_wiring import broadcast_dft_signal, discover_dft_pins
from rtl_studio.core.models import ModuleDefinition, PortDirection, PortInfo
from rtl_studio.core.project import Project
from rtl_studio.parser.slang_parser import parse_files
from rtl_studio.server.yaml_spec import load_spec, render_wrapper


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def _power_project(tmp_path, rtl, placements):
    source = tmp_path / "blocks.sv"
    source.write_text(dedent(rtl), encoding="utf-8")
    parsed = parse_files([source])
    assert not parsed.diagnostics
    project = Project()
    project.modules.update(parsed.modules)
    for module, instance in placements:
        project.add_instance(module, instance)
    return project


def test_power_crossing_needs_both_cells_then_combined_cell_protects_it(tmp_path):
    project = _power_project(tmp_path, """
        (* soc_pwr = "PD_CORE" *) module producer(output logic data);
            assign data = 1'b1;
        endmodule
        (* chip_power_domain = "PD_AON" *) module consumer(input logic data);
        endmodule
        (* chip_pwr = "PD_AON" *)
        (* chip_iso = "clamp0", chip_level_shift = "low2high" *)
        module isolation_level_shifter(input logic din, output logic dout);
            assign dout = din;
        endmodule
    """, [("producer", "u_core"), ("consumer", "u_aon")])
    domains = [PowerDomainSpec("PD_CORE", 0.75), PowerDomainSpec("PD_AON", 1.2, always_on=True)]
    engine = project.connection_engine
    direct = engine.connect("u_core.data", "u_aon.data")
    report = analyze_power_domains(project, domains)
    crossing, = report.crossings
    assert (crossing.src_domain, crossing.dst_domain) == ("PD_CORE", "PD_AON")
    assert (crossing.src_voltage, crossing.dst_voltage) == (0.75, 1.2)
    assert crossing.needs_iso and crossing.needs_ls
    assert crossing.classification == "unprotected" and crossing.protected_kind is None
    assert report.summary["warnings"] == 2
    assert {(issue["code"], issue["severity"]) for issue in report.issues} == {
        ("PWR_MISSING_ISOLATION", "WARNING"),
        ("PWR_LEVEL_SHIFTER_NEEDED", "WARNING"),
    }

    project.add_instance("isolation_level_shifter", "u_bridge")
    engine.disconnect(direct.conn_id)
    engine.connect("u_core.data", "u_bridge.din")
    engine.connect("u_bridge.dout", "u_aon.data")
    report = analyze_power_domains(project, domains)
    crossing, = report.crossings
    assert crossing.dst_endpoint == "u_bridge.din"
    assert crossing.needs_iso and crossing.needs_ls
    assert (crossing.classification, crossing.protected_kind) == ("protected", "isolation+level_shifter")
    assert report.summary["warnings"] == 0
    assert [issue["severity"] for issue in report.issues] == ["INFO"]
    assert PowerDomainReport.from_dict(json.loads(json.dumps(report.to_dict()))) == report
    assert all(spec.instances == [] for spec in domains)


def test_port_protection_covers_only_its_own_requirement_and_sink(tmp_path):
    project = _power_project(tmp_path, """
        (* chip_pwr = "PD_CORE" *) module producer(output logic data);
        endmodule
        (* chip_pwr = "PD_PERI" *) module receiver (
            (* chip_iso = "clamp0" *) input logic protected_data,
            input logic plain_data
        ); endmodule
        (* chip_pwr = "PD_AON" *) module legacy (data);
            (* chip_level_shift = "low2high" *) input data;
        endmodule
    """, [("producer", "u_core"), ("receiver", "u_peri"), ("legacy", "u_aon")])
    for sink in ["u_peri.protected_data", "u_peri.plain_data", "u_aon.data"]:
        project.connection_engine.connect("u_core.data", sink)
    report = analyze_power_domains(project, [
        PowerDomainSpec("PD_PERI", 1.0), PowerDomainSpec("PD_AON", 1.2, always_on=True),
    ])
    by_sink = {crossing.dst_endpoint: crossing for crossing in report.crossings}
    assert by_sink["u_peri.protected_data"].protected_kind == "isolation"
    assert by_sink["u_peri.plain_data"].protected_kind is None
    assert by_sink["u_aon.data"].protected_kind == "level_shifter"
    assert all(crossing.classification == "unprotected" for crossing in by_sink.values())
    assert {(issue["dst_endpoint"], issue["code"]) for issue in report.issues} == {
        ("u_peri.protected_data", "PWR_LEVEL_SHIFTER_NEEDED"),
        ("u_peri.plain_data", "PWR_LEVEL_SHIFTER_NEEDED"),
        ("u_peri.plain_data", "PWR_MISSING_ISOLATION"),
        ("u_aon.data", "PWR_MISSING_ISOLATION"),
    }


def test_power_manifest_metadata_and_assignment_precedence(tmp_path):
    (tmp_path / "producer.sv").write_text(
        '(* chip_pwr = "PD_RTL" *) module producer(output wire data); endmodule\n',
        encoding="utf-8",
    )
    (tmp_path / "consumer.sv").write_text("module consumer(input wire data); endmodule\n", encoding="utf-8")
    manifest = tmp_path / "soc.chip.yaml"
    manifest.write_text(dedent("""
        top: soc
        ips:
          u_src: {from: producer.sv, top: producer}
          u_dst: {from: consumer.sv, top: consumer}
        connect:
          - pin: u_src.data -> u_dst.data
        power_domains:
          PD_SRC: {voltage: 0.8, always_on: true, instances: [u_src]}
    """), encoding="utf-8")
    project = load_spec(manifest).project
    report = analyze_power_domains(project)
    assert report.instance_domains == {"u_src": "PD_SRC", "u_dst": "PD_DEFAULT"}
    crossing, = report.crossings
    assert not crossing.needs_iso and not crossing.needs_ls
    assert report.summary["warnings"] == 0

    project.power_domains = [
        {"name": "PD_SRC", "voltage": 0.8, "always_on": True, "instances": ["u_src"]},
        PowerDomainSpec("PD_DST", 0.801, always_on=True, instances=["u_dst"]),
    ]
    report = analyze_power_domains(project, [PowerDomainSpec("PD_OVERRIDE", 0.8, True, ["u_src"])])
    assert report.instance_domains == {"u_src": "PD_OVERRIDE", "u_dst": "PD_DST"}
    crossing, = report.crossings
    assert not crossing.needs_iso and not crossing.needs_ls
    assert report.summary["warnings"] == 0


def test_power_analysis_is_quiet_without_domains():
    project = load_spec(EXAMPLES / "subsys_demo" / "peri_subsys_top.stitch.yaml").project
    assert project.instances and project.nets
    report = analyze_power_domains(project)
    assert not (report.domains or report.instance_domains or report.crossings or report.issues)
    assert report.summary["warnings"] == 0


def test_showcase_scan_mode_broadcast_clears_tie_and_lints(tmp_path):
    project = load_spec(EXAMPLES / "v30_chip_composer_demo" / "chip_core_top.chip.yaml").project
    pin, = discover_dft_pins(project, ["scan_mode"])
    assert (pin.instance_name, pin.module_name, pin.port_name) == ("u_ctrl_fsm", "ctrl_fsm_ip", "scan_mode")
    assert (pin.direction, pin.width, pin.current_status, pin.current_detail) == ("INPUT", 1, "tied", "1'b0")

    result = broadcast_dft_signal(project)
    assert result.applied
    assert result.top_port_name == result.net_name == "scan_mode"
    assert result.connected_pins == result.cleared_tie_offs == ["u_ctrl_fsm.scan_mode"]
    assert not result.skipped_pins
    assert "u_ctrl_fsm.scan_mode" not in project.tie_offs
    assert project.top_ports["scan_mode"].direction == PortDirection.INPUT
    assert project.top_ports["scan_mode"].width == 1
    assert project.find_net_by_driver("TOP:scan_mode").sinks == ["u_ctrl_fsm.scan_mode"]
    assert discover_dft_pins(project, "scan_mode")[0].current_detail == "scan_mode"

    wrapper = tmp_path / "chip_core_top.sv"
    wrapper.write_text(render_wrapper(project), encoding="utf-8")
    lint = subprocess.run(
        ["verilator", "--lint-only", "-Wall", "--top-module", "chip_core_top",
         *project.ordered_rtl_files(), str(wrapper)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert lint.returncode == 0, lint.stderr
    assert "%Warning" not in lint.stdout + lint.stderr


def test_dft_multi_ip_broadcast_preview_history_and_reuse():
    project = Project()
    scans = ["scan_mode", "dft_scan_mode", "I_SCAN_MODE"]
    tests = ["test_mode", "test_en", "tm"]
    for i, (scan, test) in enumerate(zip(scans, tests, strict=True)):
        name = f"block_{i}"
        project.modules[name] = ModuleDefinition(name, ports=[
            PortInfo(scan, "input", width=1), PortInfo(test, "input", width=1),
        ])
        project.add_instance(name, f"u_{i}")
    scan_refs = [f"u_{i}.{scan}" for i, scan in enumerate(scans)]
    test_refs = [f"u_{i}.{test}" for i, test in enumerate(tests)]
    project.connection_engine.set_tie_off(scan_refs[0], "1'b0")
    project.connection_engine.set_tie_off(scan_refs[2], "1'b1")
    baseline = project.to_dict()
    undo_label, redo_label, dirty = project.undo_label, project.redo_label, project.dirty

    preview = broadcast_dft_signal(project, dry_run=True)
    assert not preview.applied
    assert preview.net_name == "scan_mode"
    assert preview.connected_pins == scan_refs
    assert preview.cleared_tie_offs == [scan_refs[0], scan_refs[2]]
    assert project.to_dict() == baseline
    assert (project.undo_label, project.redo_label, project.dirty) == (undo_label, redo_label, dirty)

    scan = broadcast_dft_signal(project)
    assert scan.applied and scan.connected_pins == preview.connected_pins
    assert scan.cleared_tie_offs == preview.cleared_tie_offs
    assert project.find_net_by_driver("TOP:scan_mode").sinks == scan_refs
    assert project.undo() and project.to_dict() == baseline
    assert project.redo() and project.find_net_by_driver("TOP:scan_mode").sinks == scan_refs

    first = broadcast_dft_signal(project, signal_kind="test_mode", top_port_name="global_test", targets=test_refs[:1])
    second = broadcast_dft_signal(project, signal_kind="test_mode", top_port_name="global_test")
    assert first.applied and first.connected_pins == test_refs[:1]
    assert second.applied and second.connected_pins == test_refs[1:]
    assert second.skipped_pins == test_refs[:1] and second.net_name == first.net_name
    assert project.find_net_by_driver("TOP:global_test").sinks == test_refs
    again = broadcast_dft_signal(project, signal_kind="test_mode", top_port_name="global_test")
    assert not again.applied and again.skipped_pins == test_refs


def test_dft_broadcast_preserves_existing_wiring_and_optional_ties():
    project = Project()
    project.modules["block"] = ModuleDefinition("block", ports=[
        PortInfo("dft_scan_en", "input", width=1), PortInfo("se", "input", width=1),
        PortInfo("i_scan_en", "input", width=2), PortInfo("scan_en", "output", width=1),
        PortInfo("cg_en", "input", width=1), PortInfo("bist_en", "input", width=1),
    ])
    project.add_instance("block", "u_ip")
    project.add_top_port("functional_enable", "input")
    conn = project.connection_engine.connect("TOP:functional_enable", "u_ip.dft_scan_en")
    project.connection_engine.set_tie_off("u_ip.se", "1'b0")
    assert {pin.signal_kind for pin in discover_dft_pins(project)} == {"scan_en", "cg_bypass", "mbist_en"}

    previous = project.to_dict()
    blocked = broadcast_dft_signal(project, signal_kind="scan_en", replace_tie_offs=False)
    assert not blocked.applied
    assert set(blocked.skipped_pins) == {"u_ip.dft_scan_en", "u_ip.se", "u_ip.i_scan_en"}
    assert project.to_dict() == previous
    project.add_top_port("invalid_for_dft", "output")
    with pytest.raises(ValueError, match="one-bit top-level input"):
        broadcast_dft_signal(project, signal_kind="scan_en", top_port_name="invalid_for_dft")
    result = broadcast_dft_signal(project, signal_kind="scan_en")
    assert result.applied and result.connected_pins == ["u_ip.se"]
    assert set(result.skipped_pins) == {"u_ip.dft_scan_en", "u_ip.i_scan_en"}
    assert project.connections[conn.conn_id] == conn
    assert project.nets[conn.net_id].sinks == ["u_ip.dft_scan_en"]
