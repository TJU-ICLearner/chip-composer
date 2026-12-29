"""Exercise the v3 showcase through the real backend, review exporter, and toolchain."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from rtl_studio.generator.review_pack import ReviewPackOptions, build_review_pack
from rtl_studio.parser.primitive_filter import PrimitiveFilterConfig
from rtl_studio.server.yaml_spec import dump_stitch_yaml, load_spec


DEMO = Path(__file__).resolve().parents[1] / "examples" / "v30_chip_composer_demo"
MANIFEST = DEMO / "chip_core_top.chip.yaml"


def _rpc(*requests):
    result = subprocess.run(
        [sys.executable, "-m", "rtl_studio.server.rpc_server"],
        input="".join(json.dumps({"jsonrpc": "2.0", "id": index, "method": method, "params": params}) + "\n"
                      for index, (method, params) in enumerate(requests)),
        text=True, capture_output=True, check=True, timeout=60,
    )
    messages = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    replies = sorted((message for message in messages if "id" in message), key=lambda reply: reply["id"])
    assert len(replies) == len(requests), result.stderr
    assert all("result" in reply for reply in replies), replies
    return [reply["result"] for reply in replies]


def _modules(nodes):
    for node in nodes:
        yield node["module"]
        yield from _modules(node["children"])


def test_showcase_loads_and_wires_v3_canvas_state():
    scan, inspection, snapshot = _rpc(
        ("workspace.scan", {"workspaceRoot": str(DEMO)}),
        ("workspace.inspectTargets", {
            "scanId": "v30", "targets": [{"path": str(MANIFEST), "kind": "file", "explicit": True}], "limits": {},
        }),
        ("project.load", {"filePath": str(MANIFEST)}),
    )
    assert str(MANIFEST) in scan["projects"]
    assert any(candidate["kind"] == "project" and candidate["path"] == str(MANIFEST)
               for candidate in inspection["candidates"])
    state = snapshot["state"]
    assert snapshot["lossless"] and state["topModule"] == "chip_core_top"
    nodes = {node["id"]: node for node in state["nodes"]}
    fifo = nodes["u_cdc_fifo"]
    assert fifo["clockDomains"] == ["clk_core", "clk_peri"]
    assert fifo["resetDomains"] == ["rst_core_n", "rst_peri_n"]
    assert fifo["cdcSyncKind"] == "async_fifo"

    fifo_edges = [edge for edge in state["edges"] if edge.get("cdcKind") == "async_fifo"]
    assert {("u_cdc_fifo" in (edge["sourceNode"], edge["targetNode"]), edge["cdcClassification"])
            for edge in fifo_edges} == {(True, "planned")}
    assert {edge["clockDomain"] for edge in fifo_edges} == {"clk_core", "clk_peri"}
    by_net = {edge["netName"]: edge for edge in state["edges"]}
    assert by_net["dma_active"]["cdcKind"] == "async_port"
    assert by_net["dma_active"]["cdcClassification"] == "planned"
    raw = by_net["raw_status_err"]
    assert raw["cdcClassification"] == "unplanned"
    assert raw["cdcCrossing"]["sourceDomain"] == "clk_core"
    assert raw["cdcCrossing"]["targetDomain"] == "clk_peri"
    assert raw["rdcCrossing"] == {
        "srcResetDomain": "rst_core_n", "dstResetDomain": "rst_peri_n",
        "classification": "unplanned", "waived": False,
    }
    assert {finding["severity"] for finding in state["drcFindings"]
            if finding["ruleId"] == "CDC_PLANNED"} == {"INFO"}
    assert {finding["ruleId"] for finding in state["drcFindings"]
            if finding["severity"] == "WARNING" and not finding["waived"]} == {"CDC_CROSSING", "RDC_CROSSING"}

    fsm, = nodes["u_ctrl_fsm"]["fsms"]
    assert (fsm["state_var"], fsm["reset_state"]) == ("state_q", "ST_IDLE")
    assert fsm["commonGuard"] == ""
    assert all(edge["fullCondition"] == edge["condition"] for edge in fsm["transitions"])
    assert len(fsm["states"]) == 5 and len(fsm["transitions"]) == 6
    assert [(issue["code"], issue["state"]) for issue in fsm["issues"]] == [
        ("FSM_DEADLOCK_STATE", "ST_FAULT_LOCK"),
    ]
    assert state["domainSummary"]["filteredPrimitiveCount"] > 0
    assert "fifo_sync_bits" not in set(_modules(state["designHierarchy"]["instances"]))
    assert "fifo_sync_bits" not in {module for package in state["ipTree"] for module in _modules(package["hierarchy"])}
    pins = {pin["endpoint"]: pin for node in nodes.values() for group in node["busGroups"] for pin in group["pins"]}
    assert pins["u_ctrl_fsm.scan_mode"]["tieOff"] == "1'b0"
    assert pins["u_uart.rx_ovf"]["isFloating"] is True


def test_primitive_filter_round_trip_and_history(tmp_path):
    project = load_spec(MANIFEST).project
    original = project.primitive_filter
    assert original == PrimitiveFilterConfig(patterns=["fifo_sync_bits"])
    with project.transaction("Disable the primitive filter"):
        project.primitive_filter = PrimitiveFilterConfig(enabled=False, presets=["icg"])
    assert project.undo()
    assert project.primitive_filter == original
    assert project.redo()
    for suffix in ("chip", "soc", "stitch"):
        manifest = tmp_path / f"chip_core_top.{suffix}.yaml"
        manifest.write_text(dump_stitch_yaml(project, base_dir=tmp_path), encoding="utf-8")
        assert load_spec(manifest).project.primitive_filter == project.primitive_filter


@pytest.mark.parametrize(("lang", "heading", "tie"), [
    ("en", "FSM Static Audit", "Tie Values"), ("zh", "FSM 静态审计", "Tie 值"),
])
def test_showcase_review_pack_signoff(tmp_path, lang, heading, tie):
    exported, = _rpc(("project.exportReviewPack", {
        "filePath": str(MANIFEST), "outputDir": str(tmp_path), "lang": lang,
    }))
    summary = exported["summary"]
    assert summary["signoff_status"] == "WARNING"
    assert summary["drc_errors"] == 0 and summary["drc_warnings"] == 6
    assert summary["cdc_crossings"] > 1 and summary["cdc_unwaived"] == 3
    assert summary["rdc_crossings"] == summary["rdc_unwaived"] == 3
    for key in ("htmlPath", "markdownPath"):
        content = Path(exported[key]).read_text(encoding="utf-8")
        for label in ("Chip Composer", "CDC_PLANNED", "CDC_CROSSING", "RDC_CROSSING", heading, tie,
                      "async_fifo", "async_port", "state_q", "ST_IDLE", "FSM_DEADLOCK_STATE", "raw_status_err"):
            assert label in content
        assert "绑值" not in content
    html = Path(exported["htmlPath"]).read_text(encoding="utf-8")
    svg = Path(exported["svgPath"]).read_text(encoding="utf-8")
    assert "INFO</span> <span class=\"mono\">(Planned)" in html
    assert "<svg" in html and "data-wire-kind" in svg
    assert "stroke-dasharray" not in svg
    assert 'src="http' not in html and 'href="http' not in html

    project = load_spec(MANIFEST).project
    project.add_waiver("CDC_CROSSING", "u_uart", "ext_err_in", "Review fixture")
    project.add_waiver("RDC_CROSSING", "u_uart", "ext_err_in", "Review fixture")
    for include_drc in (True, False):
        pack = build_review_pack(project, ReviewPackOptions(lang=lang, include_drc=include_drc))
        assert pack.summary["signoff_status"] == "WARNING"
        assert pack.summary["cdc_unwaived"] == pack.summary["rdc_unwaived"] == 2
        assert "INFO (Planned)" in pack.markdown


def test_showcase_generated_wrapper_passes_verilator_5050_wall(tmp_path):
    version = subprocess.run(["verilator", "--version"], capture_output=True, text=True, check=True, timeout=20)
    assert version.stdout.split()[:2] == ["Verilator", "5.050"]
    loaded = load_spec(MANIFEST)
    wrapper = tmp_path / "chip_core_top.sv"
    wrapper.write_text(loaded.wrapper_code, encoding="utf-8")
    result = subprocess.run(
        ["verilator", "--lint-only", "-Wall", "--top-module", "chip_core_top",
         *loaded.project.ordered_rtl_files(), str(wrapper)],
        cwd=tmp_path, text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "%Warning" not in result.stderr
