"""End-to-end server, YAML layout persistence, Git Arch Diff RPC, and full ASIC demo tests for v3.3.0."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from rtl_studio.checker.drc import DrcChecker
from rtl_studio.generator.review_pack import ReviewPackOptions, build_review_pack
from rtl_studio.parser.ipxact import parse_ipxact_file
from rtl_studio.server.protocol import build_canvas_state
from rtl_studio.server.rpc_server import _message
from rtl_studio.server.yaml_spec import dump_stitch_yaml, load_spec

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
DEMO_DIR = EXAMPLES / "v33_full_asic_demo"
V33_METHODS = {"project.computeArchDiff", "project.listGitRefs", "project.saveLayout", "project.clearLayout"}


def rpc(method: str, *, expect_error: int | None = None, **params):
    response = _message({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if expect_error is not None:
        assert response.get("error", {}).get("code") == expect_error, response
        return response["error"]
    assert response.get("error") is None, response
    return response["result"]


def _run_git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed:\n{proc.stderr}\n{proc.stdout}"


def _verilator_lint_wall(wrapper: Path, rtl_files: list[str], top: str) -> None:
    proc = subprocess.run(
        ["verilator", "--lint-only", "-Wall", "--top-module", top, *rtl_files, str(wrapper)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "%Warning" not in (proc.stdout + proc.stderr), proc.stdout + proc.stderr


@pytest.mark.parametrize("method", ["ping", "backend.capabilities"])
def test_rpc_advertises_v33_p2_methods(method):
    assert V33_METHODS <= set(rpc(method)["methods"])


@pytest.mark.parametrize("suffix", ["chip.yaml", "soc.yaml"])
def test_port_order_and_edge_waypoints_roundtrip_and_zero_rtl_touch(tmp_path, suffix):
    work = tmp_path / "asic_demo"
    shutil.copytree(DEMO_DIR, work)
    spec = work / f"asic_chip_top.{suffix}"
    if suffix != "chip.yaml":
        shutil.copyfile(work / "asic_chip_top.chip.yaml", spec)
    wrapper = work / "asic_chip_top.sv"
    wrapper_before = wrapper.read_bytes()
    wrapper_mtime_before = wrapper.stat().st_mtime_ns

    loaded0 = rpc("project.load", filePath=str(spec), bundleBuses=False)
    assert loaded0["state"]["portOrder"] == {}
    assert loaded0["state"]["edgeWaypoints"] == {}
    target_edge = next(e for e in loaded0["state"]["edges"] if e["sourceEndpoint"] == "u_cpu.raw_alarm")

    # 1. Save positions + portOrder + edgeWaypoints in layout-only fast path
    positions = {"u_cpu": {"x": 140.0, "y": 110.0}, "u_dma": {"x": 520.0, "y": 110.0}}
    port_order = {
        "u_cpu": ["u_cpu.clk_sys", "u_cpu.rst_sys_n", "u_cpu.irq_lo", "u_cpu.raw_alarm"],
    }
    edge_waypoints = {
        target_edge["id"]: [{"x": 360.0, "y": 240.0}, {"x": 640.0, "y": 240.0}],
    }
    saved = rpc(
        "project.saveLayout",
        filePath=str(spec),
        positions=positions,
        portOrder=port_order,
        edgeWaypoints=edge_waypoints,
        bundleBuses=False,
    )
    assert saved["state"]["savedPositions"] == positions
    assert saved["state"]["portOrder"] == port_order
    assert saved["state"]["edgeWaypoints"] == edge_waypoints
    assert "port_order:" in saved["yamlText"]
    assert "edge_waypoints:" in saved["yamlText"]

    # Verify RTL wrapper on disk is byte-for-byte untouched
    assert wrapper.read_bytes() == wrapper_before
    assert wrapper.stat().st_mtime_ns == wrapper_mtime_before

    # Write updated YAML and verify load_spec + dump_stitch_yaml round-trip
    spec.write_text(saved["yamlText"], encoding="utf-8")
    reloaded = load_spec(spec)
    assert reloaded.project.saved_positions == positions
    assert reloaded.project.port_order == port_order
    assert reloaded.project.edge_waypoints == edge_waypoints

    dumped = dump_stitch_yaml(reloaded.project)
    reloaded2 = load_spec(spec, text_override=dumped)
    assert reloaded2.project.saved_positions == positions
    assert reloaded2.project.port_order == port_order
    assert reloaded2.project.edge_waypoints == edge_waypoints

    # 2. Position-only saveLayout preserves existing portOrder and edgeWaypoints
    moved = rpc(
        "project.saveLayout",
        filePath=str(spec),
        positions={"u_uart": {"x": 920.0, "y": 280.0}},
        bundleBuses=False,
    )
    assert moved["state"]["savedPositions"]["u_cpu"] == {"x": 140.0, "y": 110.0}
    assert moved["state"]["savedPositions"]["u_uart"] == {"x": 920.0, "y": 280.0}
    assert moved["state"]["portOrder"] == port_order
    assert moved["state"]["edgeWaypoints"] == edge_waypoints

    # 3. Resetting edgeWaypoints to {} clears waypoints while preserving positions & portOrder
    reset_wp = rpc(
        "project.saveLayout",
        filePath=str(spec),
        text=moved["yamlText"],
        positions={},
        edgeWaypoints={},
        bundleBuses=False,
    )
    assert reset_wp["state"]["edgeWaypoints"] == {}
    assert reset_wp["state"]["portOrder"] == port_order
    assert reset_wp["state"]["savedPositions"]["u_uart"] == {"x": 920.0, "y": 280.0}

    # 4. Invalid portOrder / edgeWaypoints rejected cleanly with -32602
    rpc("project.saveLayout", filePath=str(spec), positions={}, portOrder={"u_cpu": [123]}, expect_error=-32602)
    rpc(
        "project.saveLayout",
        filePath=str(spec),
        positions={},
        edgeWaypoints={"e1": [{"x": "bad", "y": 1}]},
        expect_error=-32602,
    )

    # 5. clearLayout clears positions, portOrder, and edgeWaypoints
    cleared = rpc("project.clearLayout", filePath=str(spec), text=moved["yamlText"], bundleBuses=False)
    assert cleared["state"]["savedPositions"] == {}
    assert cleared["state"]["portOrder"] == {}
    assert cleared["state"]["edgeWaypoints"] == {}
    assert "layout:" not in cleared["yamlText"]
    assert wrapper.read_bytes() == wrapper_before


def test_git_arch_diff_rpc_against_two_commit_repo_and_graceful_non_git(tmp_path):
    # 1. Non-git directory and unsaved draft never crash
    non_git = tmp_path / "no_git"
    shutil.copytree(DEMO_DIR, non_git)
    non_git_spec = non_git / "asic_chip_top.chip.yaml"
    assert rpc("project.listGitRefs", filePath=str(non_git_spec)) == {"gitRefs": []}
    non_git_diff = rpc("project.computeArchDiff", filePath=str(non_git_spec), gitRef="HEAD")
    assert non_git_diff["gitRefs"] == []
    assert "error" in non_git_diff["diff"] and "Git" in non_git_diff["diff"]["error"]

    unsaved_diff = rpc("project.computeArchDiff", filePath=str(tmp_path / "unsaved_draft.chip.yaml"), gitRef="HEAD")
    assert unsaved_diff["gitRefs"] == []
    assert "error" in unsaved_diff["diff"] and unsaved_diff["diff"]["error"]

    # 2. Real 2-commit Git repository
    repo = tmp_path / "git_asic"
    shutil.copytree(DEMO_DIR, repo)
    spec = repo / "asic_chip_top.chip.yaml"
    _run_git(repo, "init", "-b", "main")
    _run_git(repo, "config", "user.email", "qa@chip-composer.test")
    _run_git(repo, "config", "user.name", "Chip Composer QA")
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "v1 baseline asic_chip_top")

    # Commit 2: broadcast DFT scan_mode (adds top port + net, removes 2 tie-offs)
    dft_res = rpc(
        "project.broadcastDft",
        filePath=str(spec),
        signalKind="scan_mode",
        topPortName="scan_mode",
        replaceTieOffs=True,
    )
    assert dft_res["result"]["applied"] is True
    _run_git(repo, "add", ".")
    _run_git(repo, "commit", "-m", "v2 broadcast DFT scan_mode")

    # Working tree edit: insert 2-FF synchronizer on raw_alarm (resolves unplanned CDC!)
    loaded_v2 = rpc("project.load", filePath=str(spec), bundleBuses=False)
    alarm_edge = next(e for e in loaded_v2["state"]["edges"] if e["sourceEndpoint"] == "u_cpu.raw_alarm")
    sync_res = rpc(
        "project.insertSynchronizer",
        filePath=str(spec),
        netName=alarm_edge["netName"],
        syncKind="2ff_sync",
    )
    assert sync_res["result"]["remaining_unplanned_cdc"] == 0

    refs_res = rpc("project.listGitRefs", filePath=str(spec))
    refs = refs_res["gitRefs"]
    assert any(item["ref"] == "HEAD" for item in refs)
    assert any(item["ref"] == "main" for item in refs)
    assert len(refs) >= 3  # HEAD + main + commits

    # CanvasState exposes gitRefs when backed by Git
    state_in_git = rpc("project.load", filePath=str(spec), bundleBuses=False)["state"]
    assert state_in_git.get("gitRefs")
    assert state_in_git["gitRefs"][0]["ref"] == "HEAD"

    # Diff working tree against HEAD~1 (captures DFT broadcast + synchronizer insertion!)
    diff_res = rpc("project.computeArchDiff", filePath=str(spec), gitRef="HEAD~1", bundleBuses=False)
    diff = diff_res["diff"]
    assert "error" not in diff
    assert diff["baseLabel"] == "HEAD~1"
    assert diff["headLabel"] == "working"
    assert diff["summary"]["addedInstances"] >= 1
    assert diff["summary"]["addedTopPorts"] >= 1
    assert diff["summary"]["tieOffChanges"] == 2
    assert diff["summary"]["resolvedCrossings"] >= 1
    assert any(item["status"] == "added" for item in diff["instanceDiffs"])
    assert any(item["name"] == "scan_mode" and item["status"] == "added" for item in diff["topPortDiffs"])
    assert len(diff["tieOffDiffs"]) == 2
    assert any(item["kind"] == "cdc" and item["status"] == "resolved" for item in diff["crossingDiffs"])
    assert any(status == "added" for status in diff["nodeStatuses"].values())
    assert any(status in ("added", "modified") for status in diff["edgeStatuses"].values())

    # Unknown ref returns graceful error payload (never crashes)
    bad_ref = rpc("project.computeArchDiff", filePath=str(spec), gitRef="nonexistent-tag-xyz")
    assert "error" in bad_ref["diff"] and bad_ref["diff"]["error"]
    assert bad_ref["gitRefs"]


def test_v33_full_asic_demo_end_to_end_signoff_ipxact_review_pack_and_verilator(tmp_path):
    spec = DEMO_DIR / "asic_chip_top.chip.yaml"
    loaded = load_spec(spec)
    project = loaded.project
    drc = DrcChecker.run(project)
    assert drc.error_count == 0
    assert drc.warning_count == 2  # Deliberate unplanned CDC + RDC on u_uart.ext_alarm_in

    state = build_canvas_state(loaded, drc, bundle_buses=False)
    assert state["topModule"] == "asic_chip_top"
    assert state["stats"]["ips"] == 5

    # Clock/Reset Trees
    trees = state["clockResetTrees"]
    assert len(trees["clockTrees"]) == 2
    assert len(trees["resetTrees"]) == 2
    assert all(tree["polarity"] == "active_low" for tree in trees["resetTrees"])

    # Address Map & Bus Matrix (zero overlap / alignment errors)
    addr = state["addressMap"]
    assert len(addr["regions"]) == 4
    assert not any(issue["severity"] == "ERROR" for issue in addr["issues"])
    assert not any(issue["code"] == "ADDR_OVERLAP" for issue in addr["issues"])
    assert set(addr["matrix"]["masters"]) >= {"u_cpu", "u_dma"}

    # Power Domains
    pwr = state["powerSummary"]
    assert {d["name"] for d in pwr["domains"]} == {"PD_CORE", "PD_AON"}
    assert pwr["unprotectedCount"] >= 1
    nodes_by_id = {n["id"]: n for n in state["nodes"]}
    assert nodes_by_id["u_cpu"]["powerDomain"] == "PD_CORE"
    assert nodes_by_id["u_uart"]["powerDomain"] == "PD_AON"

    # DFT Pins
    dft_pins = state["dftPins"]
    assert {p["endpoint"] for p in dft_pins} == {"u_cpu.scan_mode", "u_dma.scan_mode"}
    assert all(p["tieOff"] == "1'b0" and p["connected"] is False for p in dft_pins)

    # FSM (u_cpu has deadlock state ST_FAULT_TRAP)
    cpu_fsms = nodes_by_id["u_cpu"]["fsms"]
    assert len(cpu_fsms) >= 1
    assert any(issue["code"] == "FSM_DEADLOCK_STATE" for fsm in cpu_fsms for issue in fsm["issues"])

    # Bit-Slice fanout [7:0] and [15:8]
    slice_edges = [e for e in state["edges"] if e.get("srcSlice")]
    assert {e["srcSlice"] for e in slice_edges} == {"[7:0]", "[15:8]"}

    # Intentional NC on u_uart.rx_ovf
    uart_pins = [pin for group in nodes_by_id["u_uart"]["busGroups"] for pin in group["pins"]]
    rx_ovf = next(pin for pin in uart_pins if pin["portName"] == "rx_ovf")
    assert rx_ovf["isFloating"] is True

    # IP-XACT 1685-2014 asic_wdt component parses cleanly with memoryMaps at 0x4000_2000
    wdt_xml = DEMO_DIR / "ipxact" / "asic_wdt_1685_2014.xml"
    comp = parse_ipxact_file(wdt_xml)
    assert comp.vlnv.name == "asic_wdt"
    assert any(m.base_address == 0x4000_2000 and m.range_bytes == 0x1000 for m in comp.memory_maps)

    # Import IP-XACT into a temporary copy via RPC
    copy_dir = tmp_path / "demo_ipxact"
    shutil.copytree(DEMO_DIR, copy_dir)
    imported = rpc(
        "project.importIpxact",
        filePath=str(copy_dir / "asic_chip_top.chip.yaml"),
        xmlPath=str(copy_dir / "ipxact" / "asic_wdt_1685_2014.xml"),
        place=False,
    )
    assert imported["moduleName"] == "asic_wdt"
    assert imported["portCount"] >= 8

    # Review Pack (EN + ZH, solid wires only, Tie 值 invariant)
    for lang in ("en", "zh"):
        pack = build_review_pack(project, ReviewPackOptions(lang=lang))
        assert "stroke-dasharray" not in pack.svg
        assert "PD_CORE" in pack.markdown and "PD_AON" in pack.markdown
        assert "0x40000000" in pack.markdown
        if lang == "zh":
            assert "Tie 值" in pack.markdown and "绑值" not in pack.markdown
            assert "Tie 值" in pack.html and "绑值" not in pack.html

    # Verilator 5.050 --lint-only -Wall exit 0
    _verilator_lint_wall(DEMO_DIR / "asic_chip_top.sv", project.ordered_rtl_files(), "asic_chip_top")
