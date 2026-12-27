"""Tests for the Chip Composer v3.3 visual architecture diff engine."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from rtl_studio.checker.power_domain import PowerDomainSpec
from rtl_studio.core.arch_diff import (
    ArchitectureDiffReport,
    CrossingDiff,
    InstanceDiff,
    NetDiff,
    PortDiff,
    compute_architecture_diff,
    diff_spec_against_git_ref,
    list_git_refs_for_spec,
)
from rtl_studio.core.bit_slice import apply_bit_slice_connection
from rtl_studio.core.models import (
    InterfaceBinding,
    ModuleDefinition,
    ParameterInfo,
    PortDirection,
    PortInfo,
)
from rtl_studio.core.project import Project
from rtl_studio.server.yaml_spec import load_spec

DEMO_DIR = Path(__file__).resolve().parents[1] / "examples" / "v30_chip_composer_demo"
DEMO_MANIFEST = DEMO_DIR / "chip_core_top.chip.yaml"


def _make_module(
    name: str,
    ports: list[tuple[str, PortDirection, int]],
    params: list[tuple[str, str]] | None = None,
) -> ModuleDefinition:
    return ModuleDefinition(
        module_name=name,
        parameters=[
            ParameterInfo(name=p_name, default_value=p_val, overridable=True)
            for p_name, p_val in (params or [])
        ],
        ports=[
            PortInfo(port_name=p_name, direction=direction, width=width)
            for p_name, direction, width in ports
        ],
    )


def _build_synthetic_pair() -> tuple[Project, Project]:
    base = Project("synth_top")
    head = Project("synth_top")

    mod_proc = _make_module(
        "proc_ip",
        [
            ("clk", PortDirection.INPUT, 1),
            ("mode", PortDirection.INPUT, 1),
            ("cfg", PortDirection.INPUT, 1),
            ("data_out", PortDirection.OUTPUT, 8),
            ("status_out", PortDirection.OUTPUT, 1),
            ("aux_out", PortDirection.OUTPUT, 1),
        ],
        params=[("DATA_W", "8")],
    )
    mod_sink = _make_module(
        "sink_ip",
        [
            ("clk", PortDirection.INPUT, 1),
            ("data_in", PortDirection.INPUT, 8),
            ("alt_in", PortDirection.INPUT, 4),
            ("en", PortDirection.INPUT, 1),
        ],
    )
    mod_legacy = _make_module(
        "legacy_ip",
        [("clk", PortDirection.INPUT, 1), ("flag", PortDirection.OUTPUT, 1)],
    )
    mod_sync = _make_module(
        "sync_2ff",
        [("clk", PortDirection.INPUT, 1), ("din", PortDirection.INPUT, 1), ("dout", PortDirection.OUTPUT, 1)],
        params=[("DATA_W", "1")],
    )

    for proj in (base, head):
        for mod in (mod_proc, mod_sink, mod_legacy, mod_sync):
            proj.modules[mod.module_name] = ModuleDefinition.from_dict(mod.to_dict())
        proj.add_top_port("clk", PortDirection.INPUT, width=1)
        proj.add_top_port("bus_out", PortDirection.OUTPUT, width=8)
        proj.add_instance("proc_ip", "u_proc")
        proj.add_instance("sink_ip", "u_sink")
        proj.instances["u_proc"].parameter_overrides = {"DATA_W": "8"}

    # Base-only setup
    base.add_top_port("old_flag", PortDirection.OUTPUT, width=1)
    base.add_instance("legacy_ip", "u_legacy")
    base.regions = [
        {"id": "reg_core", "label": "Core", "nodes": ["u_proc", "u_legacy"]},
        {"id": "reg_peri", "label": "Peri", "nodes": ["u_sink"]},
    ]
    base.power_domains = [
        PowerDomainSpec("PD_CORE", 0.8, False, ["u_proc", "u_legacy"]),
        PowerDomainSpec("PD_PERI", 1.1, True, ["u_sink"]),
    ]
    base.connection_engine.connect("TOP:clk", "u_proc.clk")
    base.connection_engine.connect("TOP:clk", "u_sink.clk")
    base.connection_engine.connect("u_proc.data_out", "u_sink.data_in")
    base.connection_engine.connect("u_legacy.flag", "TOP:old_flag")
    apply_bit_slice_connection(
        base, src_endpoint="u_proc.data_out", dst_endpoint="u_sink.alt_in",
        src_slice="[3:0]", net_name="net_slice",
    )
    base.connection_engine.set_tie_off("u_proc.mode", "1'b0")
    base.connection_engine.set_tie_off("u_proc.cfg", "1'b1")
    base.set_floating_output("u_proc.aux_out", True)
    base.interface_bindings["if_apb"] = InterfaceBinding(
        "if_apb", "apb_if", "u_apb", "u_proc.m_apb", "u_sink.s_apb", "master", "slave",
    )
    base.interface_bindings["if_old"] = InterfaceBinding(
        "if_old", "axi_if", "u_old_if", "u_legacy.m_axi", "u_sink.s_axi", "master", "slave",
    )

    # Head modifications
    head.edit_top_port("bus_out", width=16)
    head.add_top_port("dbg_en", PortDirection.INPUT, width=1)
    head.add_instance("sync_2ff", "u_sync")
    head.instances["u_proc"].parameter_overrides = {"DATA_W": "16"}
    head.regions = [
        {"id": "reg_core", "label": "Core", "nodes": ["u_sync"]},
        {"id": "reg_peri", "label": "Peri", "nodes": ["u_proc", "u_sink"]},
    ]
    head.power_domains = [
        PowerDomainSpec("PD_CORE", 0.8, False, ["u_sync"]),
        PowerDomainSpec("PD_PERI", 1.1, True, ["u_proc", "u_sink"]),
    ]
    head.connection_engine.connect("TOP:clk", "u_proc.clk")
    head.connection_engine.connect("TOP:clk", "u_sink.clk")
    head.connection_engine.connect("TOP:clk", "u_sync.clk")
    conn_data = head.connection_engine.connect("u_proc.data_out", "u_sink.data_in")
    conn_data.invert = True
    head.connection_engine.connect("TOP:dbg_en", "u_sync.din")
    apply_bit_slice_connection(
        head, src_endpoint="u_proc.data_out", dst_endpoint="u_sink.alt_in",
        src_slice="[7:4]", net_name="net_slice",
    )
    head.connection_engine.set_tie_off("u_proc.mode", "1'b1")
    head.connection_engine.set_tie_off("u_sink.en", "1'b1")
    head.set_floating_output("u_proc.status_out", True)
    head.interface_bindings["if_apb"] = InterfaceBinding(
        "if_apb", "apb_if", "u_apb", "u_proc.m_apb", "u_sink.s_apb", "master", "slave",
        params={"ADDR_W": "32"},
    )
    head.interface_bindings["if_new"] = InterfaceBinding(
        "if_new", "axis_if", "u_new_if", "u_proc.m_axis", "u_sink.s_axis", "master", "slave",
    )
    return base, head


def test_identical_projects_have_zero_diff():
    base = load_spec(DEMO_MANIFEST).project
    head = load_spec(DEMO_MANIFEST).project
    report = compute_architecture_diff(base, head, base_label="v1", head_label="v1")

    assert isinstance(report, ArchitectureDiffReport)
    assert report.base_label == "v1"
    assert report.head_label == "v1"
    assert report.instance_diffs == []
    assert report.net_diffs == []
    assert report.top_port_diffs == []
    assert report.interface_diffs == []
    assert report.tie_off_diffs == []
    assert report.floating_diffs == []
    assert report.crossing_diffs == []
    assert report.summary["totalChanges"] == 0
    assert report.node_statuses["u_ctrl_fsm"] == "unchanged"
    assert report.node_statuses["u_dma"] == "unchanged"
    assert report.node_statuses["u_cdc_fifo"] == "unchanged"
    assert report.node_statuses["u_uart"] == "unchanged"
    assert report.node_statuses["TOP_IN"] == "unchanged"
    assert report.node_statuses["TOP_OUT"] == "unchanged"
    assert report.edge_statuses["u_apb"] == "unchanged"
    assert report.edge_statuses["u_axis"] == "unchanged"
    assert report.edge_statuses["raw_status_err"] == "unchanged"
    assert json.loads(json.dumps(report.to_dict())) == report.to_dict()


def test_synthetic_architecture_diff_covers_all_entities():
    base, head = _build_synthetic_pair()
    report = compute_architecture_diff(base, head, base_label="base", head_label="head")

    inst_by_name = {d.instance_name: d for d in report.instance_diffs}
    assert set(inst_by_name) == {"u_sync", "u_legacy", "u_proc"}
    assert inst_by_name["u_sync"] == InstanceDiff("u_sync", "added", "sync_2ff")
    assert inst_by_name["u_legacy"] == InstanceDiff("u_legacy", "removed", "legacy_ip")
    assert inst_by_name["u_proc"].status == "modified"
    assert inst_by_name["u_proc"].param_changes == {"DATA_W": ("8", "16")}
    assert inst_by_name["u_proc"].region_change == ("reg_core", "reg_peri")
    assert inst_by_name["u_proc"].power_domain_change == ("PD_CORE", "PD_PERI")

    assert report.node_statuses == {
        "u_legacy": "removed",
        "u_proc": "modified",
        "u_sink": "unchanged",
        "u_sync": "added",
        "TOP_IN": "modified",
        "TOP_OUT": "modified",
    }

    port_by_name = {p.port_name: p for p in report.top_port_diffs}
    assert set(port_by_name) == {"bus_out", "dbg_en", "old_flag"}
    assert port_by_name["dbg_en"].status == "added"
    assert port_by_name["old_flag"].status == "removed"
    assert port_by_name["bus_out"].status == "modified"
    assert "8 -> 16" in port_by_name["bus_out"].detail

    net_by_name = {n.net_name: n for n in report.net_diffs}
    assert net_by_name["clk"].status == "modified"
    assert net_by_name["clk"].added_endpoints == ["u_sync.clk"]
    assert net_by_name["data_out"].status == "modified"
    assert "invert" in net_by_name["data_out"].detail
    assert net_by_name["net_slice"].status == "modified"
    assert "[3:0]" in net_by_name["net_slice"].detail and "[7:4]" in net_by_name["net_slice"].detail
    assert net_by_name["dbg_en"].status == "added"
    assert net_by_name["old_flag"].status == "removed"

    iface_by_name = {d["name"]: d for d in report.interface_diffs}
    assert iface_by_name["u_apb"]["status"] == "modified"
    assert iface_by_name["u_new_if"]["status"] == "added"
    assert iface_by_name["u_old_if"]["status"] == "removed"
    assert report.edge_statuses["u_apb"] == "modified"
    assert report.edge_statuses["u_new_if"] == "added"
    assert report.edge_statuses["u_old_if"] == "removed"
    assert report.edge_statuses["dbg_en"] == "added"
    assert report.edge_statuses["old_flag"] == "removed"
    assert report.edge_statuses["data_out"] == "modified"

    tie_by_ep = {d["endpoint"]: d for d in report.tie_off_diffs}
    assert tie_by_ep["u_proc.mode"]["status"] == "modified"
    assert (tie_by_ep["u_proc.mode"]["old_value"], tie_by_ep["u_proc.mode"]["new_value"]) == ("1'b0", "1'b1")
    assert tie_by_ep["u_proc.cfg"]["status"] == "removed"
    assert tie_by_ep["u_sink.en"]["status"] == "added"

    float_by_ep = {d["endpoint"]: d for d in report.floating_diffs}
    assert float_by_ep["u_proc.status_out"]["status"] == "added"
    assert float_by_ep["u_proc.aux_out"]["status"] == "removed"

    assert report.summary["addedInstances"] == 1
    assert report.summary["removedInstances"] == 1
    assert report.summary["modifiedInstances"] == 1
    assert report.summary["addedNets"] == 1
    assert report.summary["removedNets"] == 1
    assert report.summary["modifiedNets"] == 3
    assert report.summary["totalChanges"] == (
        len(report.instance_diffs) + len(report.net_diffs) + len(report.top_port_diffs)
        + len(report.interface_diffs) + len(report.tie_off_diffs)
        + len(report.floating_diffs) + len(report.crossing_diffs)
    )
    assert json.loads(json.dumps(report.to_dict())) == report.to_dict()


_SYNC_2FF_SV = """\
(* chip_cdc = "2ff_sync" *)
module sync_2ff #(
    parameter int DATA_W = 1
) (
    (* chip_role = "clock" *) input logic dst_clk,
    (* chip_role = "reset" *) input logic dst_rst_n,
    (* chip_clk = "async", chip_rst = "none" *) input logic [DATA_W-1:0] din,
    (* chip_clk = "dst_clk", chip_rstn = "dst_rst_n" *) output logic [DATA_W-1:0] dout
);
    (* async_reg = "true" *) logic [DATA_W-1:0] meta_q;
    always_ff @(posedge dst_clk or negedge dst_rst_n) begin
        if (!dst_rst_n) begin
            meta_q <= '0;
            dout <= '0;
        end else begin
            meta_q <= din;
            dout <= meta_q;
        end
    end
endmodule
"""


def _copy_demo(dest: Path) -> Path:
    shutil.copytree(DEMO_DIR, dest)
    (dest / "rtl" / "sync_2ff.sv").write_text(_SYNC_2FF_SV, encoding="utf-8")
    return dest / "chip_core_top.chip.yaml"


def test_v30_demo_clone_resolves_cdc_and_tracks_arch_changes(tmp_path: Path):
    work = tmp_path / "demo_clone"
    manifest = _copy_demo(work)
    base_project = load_spec(manifest).project

    updated_yaml = """\
top: chip_core_top
language: sv
ansi: true
output: chip_core_top.sv

ips:
  u_ctrl_fsm:
    from: [rtl/chip_interfaces.sv, rtl/ctrl_fsm_ip.sv]
    top: ctrl_fsm_ip
  u_cdc_fifo:
    from: rtl/cdc_sync_fifo.sv
    top: cdc_sync_fifo
    params:
      ADDR_W: 4
  u_uart:
    from: [rtl/chip_interfaces.sv, rtl/cdc_sync_fifo.sv, rtl/peri_uart.sv]
    top: peri_uart
  u_sync:
    from: rtl/sync_2ff.sv
    top: sync_2ff
    params:
      DATA_W: 1

top_ports:
  - {name: clk_core, dir: INPUT, width: 1}
  - {name: rst_core_n, dir: INPUT, width: 1}
  - {name: clk_peri, dir: INPUT, width: 1}
  - {name: rst_peri_n, dir: INPUT, width: 1}
  - {name: dma_irq, dir: OUTPUT, width: 1}
  - {name: uart_tx, dir: OUTPUT, width: 1}

connect:
  - clk: TOP:clk_core -> [u_ctrl_fsm.clk_core, u_cdc_fifo.wr_clk]
  - rst: TOP:rst_core_n -> [u_ctrl_fsm.rst_core_n, u_cdc_fifo.wr_rst_n]
  - clk: TOP:clk_peri -> [u_cdc_fifo.rd_clk, u_uart.clk_peri, u_sync.dst_clk]
  - rst: TOP:rst_peri_n -> [u_cdc_fifo.rd_rst_n, u_uart.rst_peri_n, u_sync.dst_rst_n]
  - pin: u_ctrl_fsm.fifo_tx_data -> u_cdc_fifo.wr_data
  - pin: u_ctrl_fsm.fifo_tx_valid -> u_cdc_fifo.wr_valid
  - pin: u_cdc_fifo.wr_ready -> u_ctrl_fsm.fifo_tx_ready
  - pin: u_cdc_fifo.rd_data -> u_uart.fifo_rx_data
  - pin: u_cdc_fifo.rd_valid -> u_uart.fifo_rx_valid
  - pin: u_uart.fifo_rx_ready -> u_cdc_fifo.rd_ready
  - pin: u_ctrl_fsm.raw_status_err -> u_sync.din
    net: raw_status_err
  - pin: u_sync.dout -> u_uart.ext_err_in
    net: sync_err_out
  - tie: u_ctrl_fsm.scan_mode = 1'b1

float:
  - u_uart.rx_ovf
  - u_uart.uart_tx

regions:
  - id: core_domain
    label: Core Domain Subsystem
    nodes: [u_ctrl_fsm]
  - id: cdc_bridge
    label: CDC Bridge
    nodes: [u_cdc_fifo, u_sync]
  - id: peri_domain
    label: Peripheral Domain Subsystem
    nodes: [u_uart]
"""
    head_project = load_spec(manifest, text_override=updated_yaml).project
    report = compute_architecture_diff(base_project, head_project, base_label="demo_base", head_label="demo_fixed")

    assert report.node_statuses == {
        "u_cdc_fifo": "modified",
        "u_ctrl_fsm": "unchanged",
        "u_dma": "removed",
        "u_sync": "added",
        "u_uart": "unchanged",
        "TOP_IN": "unchanged",
        "TOP_OUT": "unchanged",
    }
    inst_by_name = {d.instance_name: d for d in report.instance_diffs}
    assert inst_by_name["u_cdc_fifo"].param_changes == {"ADDR_W": (None, "4")}
    assert inst_by_name["u_sync"].status == "added"
    assert inst_by_name["u_dma"].status == "removed"

    assert report.edge_statuses["sync_err_out"] == "added"
    assert report.edge_statuses["raw_status_err"] == "modified"
    assert report.edge_statuses["dma_irq"] == "removed"
    assert report.edge_statuses["u_apb"] == "removed"
    assert report.edge_statuses["u_axis"] == "removed"

    assert report.tie_off_diffs == [{
        "endpoint": "u_ctrl_fsm.scan_mode",
        "status": "modified",
        "old_value": "1'b0",
        "new_value": "1'b1",
        "detail": "1'b0 -> 1'b1",
    }]
    assert report.floating_diffs == [{
        "endpoint": "u_uart.uart_tx",
        "status": "added",
        "detail": "Marked u_uart.uart_tx as intentional NC",
    }]

    cdc_resolved = [c for c in report.crossing_diffs if c.kind == "cdc" and c.status == "resolved"]
    rdc_resolved = [c for c in report.crossing_diffs if c.kind == "rdc" and c.status == "resolved"]
    assert len(cdc_resolved) == 1
    assert cdc_resolved[0].net_name == "raw_status_err"
    assert len(rdc_resolved) == 1
    assert rdc_resolved[0].net_name == "raw_status_err"
    assert report.summary["addedInstances"] == 1
    assert report.summary["removedInstances"] == 1
    assert report.summary["modifiedInstances"] == 1
    assert report.summary["introducedCrossings"] == 0
    assert report.summary["resolvedCrossings"] == 2

    # Reverse diff must detect the reintroduced unplanned CDC & RDC crossings.
    reverse_report = compute_architecture_diff(head_project, base_project, base_label="fixed", head_label="raw")
    assert reverse_report.summary["introducedCrossings"] == 2
    assert reverse_report.summary["resolvedCrossings"] == 0
    assert any(c.kind == "cdc" and c.status == "introduced" and c.net_name == "raw_status_err"
               for c in reverse_report.crossing_diffs)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return proc.stdout.rstrip("\r\n")


def test_git_diff_and_list_refs_in_temp_repo(tmp_path: Path):
    repo = tmp_path / "git_demo_repo"
    manifest = _copy_demo(repo)

    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Chip Composer Test")
    _git(repo, "config", "user.email", "test@chipcomposer.local")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial v1 chip architecture")

    # Commit 2: change tie-off and add parameter override on u_cdc_fifo.
    v1_text = manifest.read_text(encoding="utf-8")
    v2_text = v1_text.replace(
        "  u_cdc_fifo:\n    from: rtl/cdc_sync_fifo.sv\n    top: cdc_sync_fifo\n",
        "  u_cdc_fifo:\n    from: rtl/cdc_sync_fifo.sv\n    top: cdc_sync_fifo\n    params:\n      ADDR_W: 4\n",
    ).replace(
        "  - tie: u_ctrl_fsm.scan_mode = 1'b0",
        "  - tie: u_ctrl_fsm.scan_mode = 1'b1",
    )
    assert v2_text != v1_text
    manifest.write_text(v2_text, encoding="utf-8")
    _git(repo, "add", "chip_core_top.chip.yaml")
    _git(repo, "commit", "-m", "Bump FIFO ADDR_W and flip scan_mode tie")

    # Working-tree edit (uncommitted): add u_sync and resolve raw_status_err CDC/RDC.
    v3_text = v2_text.replace(
        "  u_uart:\n    from: [rtl/chip_interfaces.sv, rtl/cdc_sync_fifo.sv, rtl/peri_uart.sv]\n    top: peri_uart\n",
        "  u_uart:\n    from: [rtl/chip_interfaces.sv, rtl/cdc_sync_fifo.sv, rtl/peri_uart.sv]\n    top: peri_uart\n"
        "  u_sync:\n    from: rtl/sync_2ff.sv\n    top: sync_2ff\n",
    ).replace(
        "  - clk: TOP:clk_peri -> [u_cdc_fifo.rd_clk, u_uart.clk_peri]",
        "  - clk: TOP:clk_peri -> [u_cdc_fifo.rd_clk, u_uart.clk_peri, u_sync.dst_clk]",
    ).replace(
        "  - rst: TOP:rst_peri_n -> [u_cdc_fifo.rd_rst_n, u_uart.rst_peri_n]",
        "  - rst: TOP:rst_peri_n -> [u_cdc_fifo.rd_rst_n, u_uart.rst_peri_n, u_sync.dst_rst_n]",
    ).replace(
        "  - pin: u_ctrl_fsm.raw_status_err -> u_uart.ext_err_in",
        "  - pin: u_ctrl_fsm.raw_status_err -> u_sync.din\n    net: raw_status_err\n"
        "  - pin: u_sync.dout -> u_uart.ext_err_in\n    net: sync_err_out",
    )
    assert v3_text != v2_text
    manifest.write_text(v3_text, encoding="utf-8")

    # Verify list_git_refs_for_spec returns HEAD, main branch, and both commits.
    refs = list_git_refs_for_spec(manifest, limit=10)
    assert len(refs) >= 3
    ref_ids = [item["ref"] for item in refs]
    assert "HEAD" in ref_ids
    assert "main" in ref_ids
    commit_subjects = [item["subject"] for item in refs if item["kind"] == "commit"]
    assert "Initial v1 chip architecture" in commit_subjects
    assert "Bump FIFO ADDR_W and flip scan_mode tie" in commit_subjects
    assert all(isinstance(k, str) and isinstance(v, str) for item in refs for k, v in item.items())

    files_before = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts)

    # Diff working tree against HEAD~1 (spans both commits + working changes).
    diff_h1 = diff_spec_against_git_ref(manifest, "HEAD~1")
    assert diff_h1.base_label == "HEAD~1"
    assert diff_h1.head_label == "working"
    assert diff_h1.node_statuses["u_sync"] == "added"
    assert diff_h1.node_statuses["u_cdc_fifo"] == "modified"
    assert diff_h1.edge_statuses["sync_err_out"] == "added"
    assert diff_h1.tie_off_diffs == [{
        "endpoint": "u_ctrl_fsm.scan_mode",
        "status": "modified",
        "old_value": "1'b0",
        "new_value": "1'b1",
        "detail": "1'b0 -> 1'b1",
    }]
    assert diff_h1.summary["addedInstances"] == 1
    assert diff_h1.summary["modifiedInstances"] == 1
    assert diff_h1.summary["resolvedCrossings"] == 2

    # Diff working tree against HEAD (only working-tree u_sync + CDC fix).
    diff_head = diff_spec_against_git_ref(manifest, "HEAD")
    assert diff_head.base_label == "HEAD"
    assert diff_head.summary["addedInstances"] == 1
    assert diff_head.summary["modifiedInstances"] == 0
    assert diff_head.tie_off_diffs == []
    assert diff_head.summary["resolvedCrossings"] == 2

    # Verify every listed ref can be diffed cleanly without leaving temp files.
    for entry in refs:
        ref_report = diff_spec_against_git_ref(manifest, entry["ref"])
        assert ref_report.base_label == entry["ref"]
        assert ref_report.head_label == "working"

    # Verify ZERO leftover temporary or untracked files in the repository!
    files_after = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*") if ".git" not in p.parts)
    assert files_after == files_before
    status_lines = _git(repo, "status", "--porcelain").splitlines()
    assert status_lines == [" M chip_core_top.chip.yaml"]

    # Invalid refs and missing spec in a commit raise clean ValueError.
    with pytest.raises(ValueError, match="Invalid or unknown git ref"):
        diff_spec_against_git_ref(manifest, "nonexistent-branch-xyz")
    with pytest.raises(ValueError, match="Invalid git ref"):
        diff_spec_against_git_ref(manifest, "--bad-option")
    with pytest.raises(ValueError, match="Invalid git ref"):
        diff_spec_against_git_ref(manifest, "   ")

    untracked = repo / "new_untracked.chip.yaml"
    untracked.write_text(v3_text, encoding="utf-8")
    with pytest.raises(ValueError, match="does not exist at git ref"):
        diff_spec_against_git_ref(untracked, "HEAD")


def test_non_git_directory_graceful_fallback(tmp_path: Path):
    outside = tmp_path / "plain_dir"
    manifest = _copy_demo(outside)

    assert list_git_refs_for_spec(manifest) == []
    assert list_git_refs_for_spec(outside / "missing.chip.yaml") == []
    assert list_git_refs_for_spec(manifest, limit=0) == []

    with pytest.raises(ValueError, match="not inside a Git repository"):
        diff_spec_against_git_ref(manifest, "HEAD")


def test_module_swap_and_nested_subdir_git_spec(tmp_path: Path):
    base = Project("swap_top")
    head = Project("swap_top")
    mod_a = _make_module("ip_v1", [("clk", PortDirection.INPUT, 1)])
    mod_b = _make_module("ip_v2", [("clk", PortDirection.INPUT, 1)])
    base.modules["ip_v1"] = mod_a
    head.modules["ip_v2"] = mod_b
    base.add_instance("ip_v1", "u_core")
    head.add_instance("ip_v2", "u_core")

    swap_report = compute_architecture_diff(base, head)
    assert len(swap_report.instance_diffs) == 1
    assert swap_report.instance_diffs[0].status == "modified"
    assert swap_report.instance_diffs[0].module_name == "ip_v2"
    assert swap_report.instance_diffs[0].old_module_name == "ip_v1"
    assert swap_report.node_statuses == {"u_core": "modified"}

    # Nested spec inside a subdirectory of a git repo.
    repo = tmp_path / "nested_repo"
    repo.mkdir()
    manifest = _copy_demo(repo / "sub" / "chip")
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Chip Composer Test")
    _git(repo, "config", "user.email", "test@chipcomposer.local")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Add nested chip spec")

    nested_refs = list_git_refs_for_spec(manifest)
    assert any(item["ref"] == "HEAD" for item in nested_refs)
    nested_diff = diff_spec_against_git_ref(manifest, "HEAD")
    assert nested_diff.summary["totalChanges"] == 0
    assert _git(repo, "status", "--porcelain") == ""
