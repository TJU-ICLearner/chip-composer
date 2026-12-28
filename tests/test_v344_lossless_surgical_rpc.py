"""Verify source-backed previews, rebasing, and generation through JSON-RPC."""

import hashlib
import os
import re
import sys
from pathlib import Path

import pytest

from rtl_studio.generator.surgical_patch import plan_surgical_patch
from rtl_studio.server import rpc_server, yaml_spec


PRODUCTION = Path("/Users/mxt/Documents/ChatGPT/ic-agent-antigravity")
WATCHDOG = PRODUCTION / "apb_wdt_asild/de"
FILELIST = WATCHDOG / "filelist/apb_wdt_asild_sim.f"
WATCHDOG_RTL = WATCHDOG / "rtl/apb_wdt_asild.v"
BINDING = re.compile(r"^\s+\.\w+\s*\(", re.MULTILINE)


def rpc(method, *, error=None, **params):
    response = rpc_server._dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if error is not None:
        assert response.get("error", {}).get("code") == error, response
        return response["error"]
    assert "result" in response, response
    return response["result"]


def open_smart(source, draft):
    scan = rpc("workspace.inspectTargets", scanId=f"lossless-{draft.parent.name}",
               targets=[{"path": str(source), "kind": "file", "explicit": True}], limits={})
    assert scan["intent"] == "wrapper", scan
    return rpc("project.openSmart", scanId=scan["scanId"], fingerprint=scan["fingerprint"], intent="wrapper",
               candidateIds=scan["selectedIds"], draftPath=str(draft), bundleBuses=True)


@pytest.fixture
def production_read_only():
    active = True
    attempts = []
    mutating_events = {
        "os.chmod", "os.chown", "os.link", "os.mkdir", "os.remove", "os.rename",
        "os.rmdir", "os.symlink", "os.truncate", "os.utime", "shutil.copyfile", "shutil.copystat",
    }
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

    def audit(event, args):
        if not active:
            return
        if event == "open" and args[2] & write_flags:
            paths = args[:1]
        elif event in mutating_events:
            paths = args[:2] if event in {"os.rename", "os.link", "os.symlink", "shutil.copyfile",
                                         "shutil.copystat"} else args[:1]
        else:
            return
        for value in paths:
            if isinstance(value, (str, bytes, os.PathLike)):
                path = Path(os.fsdecode(value)).resolve()
                if path.is_relative_to(PRODUCTION):
                    attempts.append((event, path))
                    raise AssertionError(f"Attempted production write: {event} {path}")

    def signature(path):
        status = path.stat()
        return status.st_mtime_ns, status.st_size, hashlib.sha256(path.read_bytes()).hexdigest()

    sys.addaudithook(audit)
    before = {path: signature(path) for path in (FILELIST, WATCHDOG_RTL)}
    try:
        yield
    finally:
        active = False
        assert not attempts
        assert {path: signature(path) for path in before} == before


def test_watchdog_round_trip_preserves_handwritten_rtl_and_changes_one_binding(tmp_path, production_read_only):
    source = WATCHDOG_RTL.read_bytes()
    assert len(source) == 9_886 and len(source.splitlines()) == 284
    original = source.decode("utf-8")
    assert plan_surgical_patch(original, [], language="verilog").preserved_comment_count == 28
    assert len(BINDING.findall(original)) == 123
    assert "always @(posedge wdt_clk" in original
    assert "pri_cnt_gray_r <= pri_cnt_wdt ^" in original and "cnt_g2b_s1 = cnt_gray_pclk ^" in original

    draft_path = tmp_path / "draft.chip.yaml"
    opened = open_smart(FILELIST, draft_path)
    assert not draft_path.exists()
    assert opened["state"]["wrapperCode"].encode() == source
    assert opened["state"]["rtlRenderMode"] == "original_exact"
    assert opened["state"]["originalRtlPath"] == str(WATCHDOG_RTL)
    assert opened["state"]["wrapperPath"] != opened["state"]["originalRtlPath"]

    save_dir = tmp_path / "saved"
    save_dir.mkdir()
    saved_path = save_dir / "apb_wdt_asild.chip.yaml"
    saved = rpc("project.prepareSaveAs", filePath=str(draft_path), text=opened["yamlText"], bundleBuses=True,
                destination=str(saved_path))
    assert not saved_path.exists()
    saved_path.write_text(saved["yamlText"], encoding="utf-8")
    loaded = rpc("project.load", filePath=str(saved_path))["state"]
    old_pin = "        .scan_en           (scan_en),"
    new_pin = "        .scan_en           (psel),"
    source_line = original[:original.index(old_pin)].count("\n") + 1
    assert loaded["originalRtlPath"] == str(WATCHDOG_RTL)
    assert loaded["sourceLineMap"]["pin:u_core.scan_en"] == source_line
    assert loaded["sourceLineMap"] == opened["state"]["sourceLineMap"]
    assert loaded["wrapperPath"] == saved["outputPath"]
    assert loaded["hierarchyContext"]["rtlFile"] == str(WATCHDOG_RTL)
    assert loaded["partialImport"] and loaded["rtlRenderMode"] == "original_exact"
    assert loaded["wrapperCode"].encode() == source
    assert loaded["sourceHasChanges"] is False and loaded["patchHunkCount"] == 0
    assert loaded["patchUnifiedDiff"] == "" and loaded["patchFallbackReason"] is None

    doc = {"filePath": str(saved_path), "text": saved["yamlText"]}
    preview = rpc("project.previewRtlChanges", **doc, bundleBuses=False)
    assert preview["canApplyPatch"] and preview["reason"] is None and preview["partialImport"]
    assert preview["renderMode"] == "original_exact" and preview["originalRtlPath"] == str(WATCHDOG_RTL)
    assert preview["hasChanges"] is False and preview["hunkCount"] == 0 and preview["unifiedDiff"] == ""
    assert preview["proposedText"] == preview["originalText"] == original

    layout = rpc("project.saveLayout", **doc, positions={"u_core": {"x": 12, "y": 34}})
    assert layout["state"]["rtlRenderMode"] == "original_exact"
    assert rpc("project.load", filePath=str(saved_path), text=layout["yamlText"])["state"]["wrapperCode"] == original

    edited = rpc("project.connect", **doc, source="TOP:psel", target="u_core.scan_en", replaceExisting=True)
    assert edited["state"]["rtlRenderMode"] == "surgical_patch"
    assert edited["state"]["patchHunkCount"] == 1 and edited["state"]["sourceHasChanges"]
    assert edited["state"]["sourceLineMap"] == loaded["sourceLineMap"]
    patched = rpc("project.previewRtlChanges", filePath=str(saved_path), text=edited["yamlText"], mode="surgical_patch")
    assert patched["renderMode"] == "surgical_patch" and patched["canApplyPatch"] and patched["hasChanges"]
    assert patched["hunkCount"] == 1 and patched["reason"] is None
    assert patched["originalText"].encode() == source
    assert patched["proposedText"].encode() == source.replace(old_pin.encode(), new_pin.encode(), 1)
    assert [line for line in patched["unifiedDiff"].splitlines()[2:] if line.startswith(("-", "+"))] == [
        f"-{old_pin}", f"+{new_pin}",
    ]

    clean = rpc("project.previewRtlChanges", **doc, mode="clean_wrapper")
    assert clean["renderMode"] == "clean_wrapper" and clean["partialImport"] and clean["lossSummary"]
    assert clean["originalText"] == original and clean["proposedText"] != original
    assert any("Procedural glue logic" in loss for loss in clean["lossSummary"])
    assert "always @(posedge wdt_clk" not in clean["proposedText"]
    assert not Path(saved["outputPath"]).exists()


@pytest.fixture
def source_project(tmp_path):
    (tmp_path / "leaf.v").write_text("module leaf(input wire a); endmodule\n", encoding="utf-8")
    source = tmp_path / "top.v"
    manifest = tmp_path / "top.chip.yaml"
    text = """\
top: top
original_rtl: top.v
partial_import: true
ips:
  u: {from: leaf.v}
top_ports:
  - {name: a, dir: input}
  - {name: b, dir: input}
connect:
  - pin: TOP:a -> u.a
"""
    return source, {"filePath": str(manifest), "text": text}


@pytest.mark.parametrize("newline,bom,trailing_newline", [
    ("\n", False, True), ("\n", False, False), ("\n", True, True),
    ("\r\n", False, True), ("\r\n", True, False), ("\r\n", True, True),
])
def test_original_and_patched_bytes_survive_preview_and_atomic_generation(
    source_project, newline, bom, trailing_newline,
):
    source, doc = source_project
    original = newline.join(["// π", "module top(input a, b);", "    leaf u(.a(a));", "endmodule"])
    original = ("\ufeff" if bom else "") + original + (newline if trailing_newline else "")
    source.write_bytes(original.encode())
    unchanged = rpc("project.previewRtlChanges", **doc)
    assert unchanged["renderMode"] == "original_exact" and unchanged["hunkCount"] == 0
    assert unchanged["proposedText"].encode() == source.read_bytes()

    generated = rpc("project.generateWrapper", **doc)
    assert Path(generated["outputPath"]).read_bytes() == original.encode()
    assert generated["renderMode"] == "original_exact"
    assert Path(generated["outputPath"]).name == "top.generated.v"

    edited = doc | {"text": doc["text"].replace("TOP:a -> u.a", "TOP:b -> u.a")}
    expected = original.replace(".a(a)", ".a(b)")
    patched = rpc("project.previewRtlChanges", **edited)
    assert patched["hunkCount"] == 1 and patched["proposedText"].encode() == expected.encode()
    result = rpc("project.generateWrapper", **edited, mode="surgical_patch")
    assert Path(result["outputPath"]).read_bytes() == expected.encode()
    assert result["renderMode"] == "surgical_patch"
    assert source.read_bytes() == original.encode()


def test_baseline_cache_uses_source_hash_and_reuses_unchanged_import(source_project, monkeypatch):
    source, doc = source_project
    original = b"module top(input a, b); leaf u(.a(a)); endmodule\n"
    source.write_bytes(original)
    imports = []
    reverse_import = yaml_spec.reverse_import_top

    def record(*args, **kwargs):
        imports.append(args)
        return reverse_import(*args, **kwargs)

    monkeypatch.setattr(yaml_spec, "reverse_import_top", record)
    assert rpc("project.load", **doc)["state"]["sourceHasChanges"] is False
    assert rpc("project.load", **doc)["state"]["sourceHasChanges"] is False
    assert len(imports) == 1
    status = source.stat()
    revised = original.replace(b".a(a)", b".a(b)")
    source.write_bytes(revised)
    os.utime(source, ns=(status.st_atime_ns, status.st_mtime_ns))
    preview = rpc("project.previewRtlChanges", **doc)
    assert len(imports) == 2
    assert preview["originalText"].encode() == revised
    assert preview["renderMode"] == "surgical_patch" and preview["proposedText"].encode() == original


def test_unsupported_structural_edit_refuses_entire_patch_even_with_force(source_project):
    source, doc = source_project
    original = "module top(input a, b); leaf u(.a(a)); endmodule\n"
    source.write_text(original, encoding="utf-8")
    revised = doc["text"].replace("TOP:a -> u.a", "TOP:b -> u.a")
    revised = revised.replace("  u: {from: leaf.v}", "  u: {from: leaf.v}\n  extra: {from: leaf.v}")
    edited = doc | {"text": revised}
    state = rpc("project.load", **edited)["state"]
    assert state["rtlRenderMode"] == "original_exact" and state["wrapperCode"] == original
    assert not state["sourceHasChanges"] and state["patchUnifiedDiff"] == "" and state["patchHunkCount"] == 0
    preview = rpc("project.previewRtlChanges", **edited, mode="surgical_patch")
    assert not preview["canApplyPatch"] and preview["reason"] == state["patchFallbackReason"]
    assert preview["reason"] == "Adding, removing, or replacing instance declarations requires a structural edit"
    for mode in ("auto", "surgical_patch"):
        rpc("project.generateWrapper", **edited, mode=mode, force=True, outputPath="blocked.v", error=-32011)
        assert not (source.parent / "blocked.v").exists()


def test_generation_requires_clean_opt_in_and_protects_input_and_symlink_targets(source_project):
    source, doc = source_project
    original = b"// handwritten\nmodule top(input a, b); leaf u(.a(a)); endmodule\n"
    source.write_bytes(original)
    clean = {"mode": "clean_wrapper", "force": True}
    rpc("project.generateWrapper", **doc, **clean, outputPath="clean.v", error=-32011)
    assert not (source.parent / "clean.v").exists()
    rpc("project.generateWrapper", **doc, **clean, allowPartialReconstruction="true",
        outputPath="clean.v", error=-32011)
    rpc("project.generateWrapper", **doc, **clean, allowPartialReconstruction=True,
        outputPath=source.name, error=-32602)
    rpc("project.generateWrapper", **doc, outputPath=source.name, error=-32602)
    for name, target in (("alias.v", source), ("dangling.v", source.parent / "missing.v")):
        link = source.parent / name
        link.symlink_to(target)
        failure = rpc("project.generateWrapper", **doc, outputPath=name, error=-32602)
        assert "symbolic link" in failure["message"]
        assert link.is_symlink() and link.readlink() == target
    assert not (source.parent / "missing.v").exists()

    result = rpc("project.generateWrapper", **doc, **clean, allowPartialReconstruction=True, outputPath="clean.v")
    assert result["renderMode"] == "clean_wrapper"
    assert Path(result["outputPath"]).read_bytes() != original
    assert source.read_bytes() == original


def test_force_bypasses_drc_without_reconstructing(source_project):
    source, doc = source_project
    source.write_text("module top(input a, b); leaf u(.a(a)); endmodule\n", encoding="utf-8")
    disconnected = doc | {"text": doc["text"].replace("connect:\n  - pin: TOP:a -> u.a", "connect: []")}
    failure = rpc("project.generateWrapper", **disconnected, error=-32602)
    assert "DRC blocked" in failure["message"]
    result = rpc("project.generateWrapper", **disconnected, force=True)
    assert result["renderMode"] == "surgical_patch"
    assert Path(result["outputPath"]).read_bytes() == source.read_bytes().replace(b".a(a)", b".a()")


@pytest.mark.parametrize("banner", ["// RTL Integration Studio", "// Chip Composer"])
def test_greenfield_preview_and_generated_banner_compatibility(tmp_path, banner):
    doc = {"filePath": str(tmp_path / "top.chip.yaml"), "text": "top: top\n"}
    state = rpc("project.load", **doc)["state"]
    preview = rpc("project.previewRtlChanges", **doc)
    assert preview["renderMode"] == state["rtlRenderMode"] == "clean_wrapper"
    assert preview["proposedText"] == state["wrapperCode"]
    assert preview["originalRtlPath"] is None and preview["originalText"] == "" and not preview["canApplyPatch"]
    assert state["sourceLineMap"] == {} and not state["partialImport"]
    output = Path(state["wrapperPath"])
    output.write_text(f"{banner}\n// Top module  : top\nmodule top; endmodule\n", encoding="utf-8")
    project = yaml_spec.load_spec(doc["filePath"], text_override=doc["text"]).project
    assert yaml_spec._generated_output_in(project, tmp_path) == str(output)
    capabilities = rpc("backend.capabilities")
    assert capabilities["previewRtlChanges"] is True and capabilities["losslessSurgicalDefault"] is True


def test_yaml_round_trips_optional_source_glue_and_concat_inversion(tmp_path):
    source = tmp_path / "leaf.v"
    source.write_text("module leaf(input wire [1:0] data, output wire q); endmodule\n", encoding="utf-8")
    path = tmp_path / "top.chip.yaml"
    text = """\
top: top
original_rtl: handwritten.v
partial_import: true
ips:
  u: {from: leaf.v}
top_ports:
  - {name: a, dir: input}
  - {name: b, dir: input}
source_glue_inputs: {u.data: "handwritten cone"}
source_glue_outputs: {u.q: "consumed by original RTL"}
concats:
  - target: u.data
    sources: ["TOP:a", "TOP:b"]
    inverted_terms: [0]
"""
    project = yaml_spec.load_spec(path, text_override=text).project
    saved = yaml_spec.dump_stitch_yaml(project)
    reloaded = yaml_spec.load_spec(path, text_override=saved).project
    assert Path(reloaded.original_rtl) == tmp_path / "handwritten.v"
    assert yaml_spec.is_partial_import(reloaded)
    assert reloaded.source_glue_inputs == {"u.data": "handwritten cone"}
    assert reloaded.source_glue_outputs == {"u.q": "consumed by original RTL"}
    assert reloaded.concats["u.data"].sources == ["TOP:a", "TOP:b"]
    assert reloaded.concats["u.data"].inverted_terms == [0]

    # Verify compatibility when Project defines partial_import as a plain attribute
    # or ConcatBinding exposes inverted terms via derived ConcatTerm.invert objects.
    reloaded.partial_import = False
    reloaded.lossless = False
    assert yaml_spec.is_partial_import(reloaded)
    yaml_spec._set_lossless(reloaded, True)
    assert not yaml_spec.is_partial_import(reloaded)
    assert reloaded.partial_import is False and reloaded.lossless is True

    from types import SimpleNamespace

    assert [term.invert for term in reloaded.concats["u.data"].terms] == [True, False]

    class _Term:
        def __init__(self, invert):
            self.invert = invert

    reloaded.concats["u.data"] = SimpleNamespace(
        target="u.data", sources=["TOP:a", "TOP:b"], comment="", terms=[_Term(False), _Term(True)],
    )
    saved_terms = yaml_spec.dump_stitch_yaml(reloaded)
    reloaded_terms = yaml_spec.load_spec(path, text_override=saved_terms).project
    assert reloaded_terms.concats["u.data"].inverted_terms == [1]
