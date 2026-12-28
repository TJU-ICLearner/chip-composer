"""RPC, persistence, and real EDA checks for the ASIC tape-out demo."""

import shutil
import subprocess
from pathlib import Path

import pytest

from rtl_studio.core.io_pad_ring import IoPadRingConfig
from rtl_studio.core.project import Project
from rtl_studio.generator.sdc_upf import build_sdc_upf
from rtl_studio.server.rpc_server import _dispatch
from rtl_studio.server.yaml_spec import dump_stitch_yaml, load_stitch_yaml


DEMO = Path(__file__).resolve().parents[1] / "examples" / "v34_asic_tapeout_demo"
METHODS = {"project.exportSdcUpf", "project.exportPadWrapper", "project.runSmokeSim"}


@pytest.fixture
def spec(tmp_path):
    return shutil.copytree(DEMO, tmp_path / DEMO.name) / "tapeout_chip_top.chip.yaml"


def rpc(method, **params):
    response = _dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert "error" not in response, response
    return response["result"]


def lint(directory, top, paths):
    result = subprocess.run(
        ["verilator", "--lint-only", "-Wall", "--top-module", top, *paths],
        cwd=directory, text=True, capture_output=True, timeout=30,
    )
    diagnostics = result.stdout + result.stderr
    assert result.returncode == 0 and "%Warning" not in diagnostics, diagnostics


@pytest.mark.parametrize("suffix", [".chip.yaml", ".soc.yaml"])
def test_pad_ring_persistence_and_canvas_state(spec, suffix):
    project = load_stitch_yaml(spec).project
    original = project.io_pad_ring
    assert original.package_name == "QFN48"
    assert Project.from_dict(project.to_dict()).io_pad_ring == original

    with project.transaction("Change pad ring"):
        project.io_pad_ring = IoPadRingConfig("LQFP48")
    project.undo()
    assert project.io_pad_ring == original
    project.redo()
    assert project.io_pad_ring.package_name == "LQFP48"
    project.undo()

    output = spec.with_name(f"roundtrip{suffix}")
    output.write_text(dump_stitch_yaml(project), encoding="utf-8")
    assert load_stitch_yaml(output).project.io_pad_ring == original
    state = rpc("project.load", filePath=str(output))["state"]
    report = state["ioPadRing"]
    assert set(report) == {"packageName", "entries", "sides", "issues", "summary"}
    assert report["packageName"] == "QFN48" and report["issues"] == []
    assert set(report["sides"]) == {"NORTH", "SOUTH", "EAST", "WEST"}
    assert all(report["sides"].values())
    assert set(report["entries"][0]) == {
        "pinNumber", "side", "padName", "portName", "padCell", "ioType", "driveMa", "pull", "powerDomain", "altFuncs",
    }
    assert report["entries"][0]["portName"] is None
    assert report["summary"]["totalPads"] == len(original.entries)
    assert next(pad for pad in report["entries"] if pad["pinNumber"] == 15)["altFuncs"] == ["GPIO0", "WAKE0"]
    assert state["addressMap"]["regions"] and state["dftPins"]
    assert any(edge.get("srcSlice") == "[15:8]" for edge in state["edges"])
    assert any(edge.get("cdcKind") == "async_fifo" for edge in state["edges"])

    project.io_pad_ring = None
    legacy = dump_stitch_yaml(project)
    assert "io_pad_ring:" not in legacy
    auto = rpc("project.load", filePath=str(output), text=legacy)["state"]["ioPadRing"]
    assert auto["summary"]["signalPads"] == 11 and {e["side"] for e in auto["entries"]} == set(report["sides"])


def test_tapeout_exports_and_review_pack(spec, tmp_path):
    for method in ("ping", "backend.capabilities"):
        assert METHODS <= set(rpc(method)["methods"])

    options = {"filePath": str(spec), "outputDir": "handoff"}
    timing = rpc("project.exportSdcUpf", **options, clockPeriodsNs={"clk_sys": 8}, defaultPeriodNs=16)
    assert timing["clockCount"] == timing["powerDomainCount"] == 2
    assert timing["asyncGroupCount"] == timing["isoRuleCount"] == 1 and timing["lsRuleCount"] == 2
    assert {issue["target"] for issue in timing["issues"]} == {"sdc", "upf"}
    intent = build_sdc_upf(load_stitch_yaml(spec).project, clock_periods_ns={"clk_sys": 8}, default_period_ns=16)
    for key, content in (("sdcPath", intent.sdc_text), ("upfPath", intent.upf_text)):
        path = Path(timing[key])
        assert path.parent == spec.parent / "handoff" and path.read_text() == content
        for left, right in (("[", "]"), ("{", "}")):
            assert content.count(left) == content.count(right)
    assert "-period 8" in intent.sdc_text and "-period 16" in intent.sdc_text

    pads = rpc("project.exportPadWrapper", **options, packageName="QFN48-REVIEW")
    assert pads["report"]["packageName"] == "QFN48-REVIEW"
    assert pads["report"]["summary"]["errors"] == 0
    for name in ("padWrapperPath", "padCellsPath", "pinoutCsvPath", "pinoutMdPath"):
        assert Path(pads[name]).is_file()
    assert "GPIO0" in Path(pads["pinoutCsvPath"]).read_text()
    assert "QFN48-REVIEW" in Path(pads["pinoutMdPath"]).read_text()
    assert load_stitch_yaml(spec).project.io_pad_ring.package_name == "QFN48"

    rtl = load_stitch_yaml(spec).project.ordered_rtl_files()
    wrapper = spec.parent / "tapeout_chip_top.sv"
    lint(tmp_path, "tapeout_chip_top", [*rtl, wrapper])
    lint(tmp_path, "tapeout_chip_top_pad_top", [*rtl, wrapper, pads["padWrapperPath"], pads["padCellsPath"]])

    review = rpc("project.exportReviewPack", filePath=str(spec))
    for key in ("markdownPath", "htmlPath"):
        document = Path(review[key]).read_text()
        for label in ("SDC / UPF Intent Summary", "IO Pad Ring Pinout Summary", "QFN48", "NORTH 6",
                      "SDC_UNPLANNED_CDC_TODO", "Power domains / Isolation / Level shifters"):
            assert label in document
        assert "stroke-dasharray" not in document


def test_tapeout_smoke_sim_uses_an_isolated_build(spec):
    before = {path.relative_to(spec.parent): path.read_bytes() for path in spec.parent.rglob("*") if path.is_file()}
    result = rpc("project.runSmokeSim", filePath=str(spec), cycles=40, resetCycles=5, checkUnknowns=True)
    assert result["passed"] and result["exitCode"] == 0, result
    assert result["topModule"] == "tapeout_chip_top"
    assert result["cyclesRun"] == 40 and result["outputsChecked"] == 3 and result["durationMs"] > 0
    assert result["clocksDriven"] == ["clk_sys", "clk_peri"]
    assert result["resetsDriven"] == ["rst_sys_n", "rst_peri_n"]
    assert "SMOKE_PASS cycles=40 outputs=3" in result["stdout"]
    assert "vcdPath" not in result
    assert {path.relative_to(spec.parent): path.read_bytes() for path in spec.parent.rglob("*") if path.is_file()} == before
