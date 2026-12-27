import shutil
from pathlib import Path

import pytest

from rtl_studio.server.rpc_server import _message


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
METHODS = {"project.insertSynchronizer", "project.updateBitSlice", "project.traceCrossHierarchy", "project.bubbleUpToTop"}


def rpc(method, **params):
    response = _message({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert response.get("error") is None, response
    return response["result"]


def lint(path):
    result = rpc("project.runVerilator", filePath=str(path))
    assert result["available"] and result["version"].startswith("Verilator 5.050")
    assert result["passed"], result["stderr"]


@pytest.mark.parametrize("method", ["ping", "backend.capabilities"])
def test_rpc_advertises_p0_actions(method):
    assert METHODS <= set(rpc(method)["methods"])


@pytest.mark.parametrize("kind", ["2ff_sync", "handshake", "async_fifo"])
def test_rpc_inserts_and_lints_synchronizer(tmp_path, kind):
    project = tmp_path / "demo"
    shutil.copytree(EXAMPLES / "v30_chip_composer_demo", project)
    spec = project / "chip_core_top.chip.yaml"
    before = rpc("project.load", filePath=str(spec))["state"]
    assert any(edge.get("cdcClassification") == "unplanned" and edge["netName"] == "raw_status_err"
               for edge in before["edges"])

    result = rpc("project.insertSynchronizer", filePath=str(spec), netName="raw_status_err",
                 dstEndpoint="u_uart.ext_err_in", syncKind=kind)
    split = result["result"]
    assert split["remaining_unplanned_cdc"] == split["remaining_unplanned_rdc"] == 0
    assert Path(split["rtl_path"]).parent == spec.parent and Path(split["rtl_path"]).is_file()
    assert spec.read_text() == result["yamlText"]
    assert "# Deliberately exposes" in result["yamlText"]
    assert Path(result["canvasState"]["wrapperPath"]).read_text() == result["canvasState"]["wrapperCode"]
    reopened = rpc("project.load", filePath=str(spec))["state"]
    assert not any(edge.get("cdcClassification") == "unplanned" for edge in reopened["edges"])
    if kind == "handshake":
        assert {edge["netName"] for edge in reopened["edges"] if edge.get("cdcKind") == "handshake"
                and edge.get("cdcClassification") == "planned"} == {"raw_status_err", "raw_status_err_sync"}
    lint(spec)


def test_unsaved_synchronizer_uses_external_source_cache(tmp_path, monkeypatch):
    project = tmp_path / "demo"
    shutil.copytree(EXAMPLES / "v30_chip_composer_demo", project)
    original = (project / "chip_core_top.chip.yaml").read_text()
    draft = project / "draft.chip.yaml"
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    before = {path: path.read_bytes() for path in project.rglob("*") if path.is_file()}
    result = rpc("project.insertSynchronizer", filePath=str(draft), text=original, netName="raw_status_err")
    assert Path(result["result"]["rtl_path"]).is_relative_to(cache)
    assert {path: path.read_bytes() for path in project.rglob("*") if path.is_file()} == before
    reopened = rpc("project.load", filePath=str(draft), text=result["yamlText"])["state"]
    assert any(node["id"] == "u_sync_raw_status_err" for node in reopened["nodes"])


@pytest.mark.parametrize("suffix", ["chip.yaml", "soc.yaml"])
def test_bit_slice_round_trip_overlap_and_replacement(tmp_path, suffix):
    (tmp_path / "receiver.sv").write_text(
        "module receiver(input logic [15:0] word, output logic [15:0] echo); assign echo = word; endmodule\n"
    )
    spec = tmp_path / f"chip.{suffix}"
    spec.write_text("""# Bit-slice fixture
top: chip
language: sv
output: chip.sv
ips:
  u_sink: {from: receiver.sv, top: receiver}
top_ports:
  - {name: word, dir: INPUT, width: 16}
  - {name: echo, dir: OUTPUT, width: 16}
connect:
  - pin: u_sink.echo -> TOP:echo
""")

    def update(net, src, dst, **kwargs):
        return rpc("project.updateBitSlice", filePath=str(spec), netName=net, srcSlice=src, dstSlice=dst,
                   srcEndpoint="TOP:word", dstEndpoint="u_sink.word", **kwargs)

    def slices(state):
        return {edge["netName"]: edge for edge in state["edges"] if edge["targetEndpoint"] == "u_sink.word"}

    update("word_low", "[7:0]", "[7:0]", replaceExisting=False)
    clean = update("word_high", "[15:8]", "[15:8]", replaceExisting=False)
    reopened = rpc("project.load", filePath=str(spec))
    edges = slices(reopened["state"])
    assert edges == slices(clean["canvasState"])
    assert len({edge["netId"] for edge in edges.values()}) == 2
    assert len({edge["yamlLine"] for edge in edges.values()}) == 2
    assert {name: (edge["srcSlice"], edge["dstSlice"]) for name, edge in edges.items()} == {
        "word_low": ("[7:0]", "[7:0]"), "word_high": ("[15:8]", "[15:8]"),
    }
    assert 'src_slice: "[7:0]"' in reopened["yamlText"] and 'dst_slice: "[15:8]"' in reopened["yamlText"]
    lint(spec)
    valid_wrapper = (tmp_path / "chip.sv").read_bytes()

    overlapping = update("word_high", "[15:8]", "[11:4]")
    assert any(finding["ruleId"] == "SLICE_OVERLAP" for finding in overlapping["canvasState"]["drcFindings"])
    current = slices(overlapping["canvasState"])
    assert current["word_high"]["dstSlice"] == "[11:4]"
    assert (tmp_path / "chip.sv").read_bytes() == valid_wrapper

    fixed = update("word_upper", "[15:8]", "[15:8]", originalConnId=current["word_high"]["connIds"][0])
    assert fixed["netName"] == "word_upper"
    assert set(slices(fixed["canvasState"])) == {"word_low", "word_upper"}
    assert fixed["canvasState"]["stats"]["drcErrors"] == 0
    lint(spec)


def test_rpc_traces_from_child_into_sibling():
    spec = EXAMPLES / "subsys_demo" / "peri_subsys_top.stitch.yaml"
    kwargs = {"filePath": str(spec), "endpointOrNet": "u_ctrl.mem_req", "levelPath": ["u_dma"], "direction": "fanout"}
    trace = rpc("project.traceCrossHierarchy", **kwargs)["trace"]
    assert trace["origin"]["endpoint"] == "u_ctrl.mem_req"
    assert trace["origin"]["source"]["line"] > 0
    assert trace["levelPath"] == ["u_dma"] and trace["fanin"] == []
    assert ("u_ctrl.req", ("u_sram",)) in {(hop["endpoint"], tuple(hop["levelPath"])) for hop in trace["fanout"]}
    assert trace["totalHops"] == len(trace["fanout"]) + 1
    assert rpc("project.traceCrossHierarchy", **kwargs, maxDepth=1)["trace"]["truncated"]


def test_rpc_bubble_up_previews_and_commits_all_levels(tmp_path):
    (tmp_path / "leaf.sv").write_text("module leaf(output logic done); assign done = 1'b1; endmodule\n")
    (tmp_path / "subsys.sv").write_text("module subsys; leaf u_leaf(.done()); endmodule\n")
    child = tmp_path / "subsys.chip.yaml"
    child.write_text("top: subsys\nlanguage: sv\noutput: subsys.sv\nips:\n  u_leaf: {from: leaf.sv, top: leaf}\n")
    root = tmp_path / "chip.chip.yaml"
    root.write_text("top: chip\nlanguage: sv\noutput: chip.sv\nips:\n  u_subsys: {from: [leaf.sv, subsys.sv], top: subsys}\n")
    params = {"filePath": str(root), "instancePath": ["u_subsys", "u_leaf"], "portName": "done", "topPortName": "test_done"}
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    plan = rpc("project.bubbleUpToTop", **params, dryRun=True)["result"]
    assert not plan["applied"] and not plan["conflicts"]
    assert [step["levelPath"] for step in plan["steps"]] == [["u_subsys"], []]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    draft = rpc("project.bubbleUpToTop", **params, text=root.read_text())
    assert not draft["result"]["applied"] and draft["result"]["conflicts"]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before

    applied = rpc("project.bubbleUpToTop", **params)
    assert applied["result"]["applied"] and applied["result"]["topPortName"] == "test_done"
    assert set(applied["result"]["modifiedFiles"]) == {str(root), str(child), str(tmp_path / "subsys.sv"), str(tmp_path / "chip.sv")}
    assert any(edge["targetEndpoint"] == "TOP:test_done" for edge in applied["canvasState"]["edges"])
    assert root.read_text() == applied["yamlText"] and "u_leaf.done -> TOP:done" in child.read_text()
    lint(root)


def test_rpc_bubbles_from_a_direct_instance_in_draft(tmp_path):
    (tmp_path / "leaf.sv").write_text("module leaf(output logic done); assign done = 1'b1; endmodule\n")
    draft = tmp_path / "draft.chip.yaml"
    original = "top: chip\noutput: chip.sv\nips:\n  u_leaf: {from: leaf.sv, top: leaf}\n"
    result = rpc("project.bubbleUpToTop", filePath=str(draft), text=original, instancePath=["u_leaf"], portName="done")
    assert result["result"]["applied"] and not result["result"]["modifiedFiles"]
    assert "u_leaf.done -> TOP:done" in result["yamlText"]
    assert not (draft.exists() or (tmp_path / "chip.sv").exists())
