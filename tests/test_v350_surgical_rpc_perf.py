import hashlib
import os
import re
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest

from rtl_studio.checker.drc import DrcChecker
from rtl_studio.core.bit_slice import apply_bit_slice_connection
from rtl_studio.core.models import Net
from rtl_studio.generator import smoke_tb
from rtl_studio.generator.surgical_patch import PatchEdit, apply_project_surgical_patch, plan_surgical_patch
from rtl_studio.server import rpc_server, yaml_spec


def rpc(method, *, error=None, **params):
    response = rpc_server._dispatch({"jsonrpc": "2.0", "id": 1, "method": f"project.{method}", "params": params})
    if error is not None:
        assert response.get("error", {}).get("code") == error, response
        return response["error"]
    assert "result" in response, response
    return response["result"]


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def source_project(tmp_path):
    (tmp_path / "ip.sv").write_text(
        "module leaf(input logic [31:0] load_val_i, input logic enable);\nendmodule\n",
        encoding="utf-8",
    )
    (tmp_path / "width.svh").write_text("`define WIDTH 32\n", encoding="utf-8")
    source = tmp_path / "top.sv"
    source.write_bytes(b"""// Review this handwritten wrapper
`include "width.svh"
module top (
    input logic clk,
    input logic en,
    input logic [`WIDTH-1:0] cfg_load_val,
    output logic [7:0] gray
);
    localparam logic MASK = 1'b1;
    logic [7:0] count = 0;
    always_ff @(posedge clk) count <= count + 1'b1;
    assign gray = count ^ (count >> 1);
    leaf u (
`ifdef EXTRA_PORT
        .enable(en),
`endif
        .load_val_i(cfg_load_val)
    );
endmodule
""")
    spec = tmp_path / "top.chip.yaml"
    spec.write_text("""top: top
language: sv
original_rtl: top.sv
partial_import: true
defines: [REVIEWED_BUILD]
sources: [top.sv, ./top.sv]
ips:
  u: {from: ip.sv}
top_ports:
  - {name: clk, dir: input}
  - {name: en, dir: input}
  - {name: cfg_load_val, dir: input, width: 32}
  - {name: gray, dir: output, width: 8}
connect:
  - pin: TOP:cfg_load_val -> u.load_val_i
""", encoding="utf-8")
    return source, spec


@pytest.mark.parametrize(("expr", "diagnostic"), [
    ("no_such_net", "implicit net 'no_such_net'"),
    ("cfg_load_val[7:0]", "expands from 8 to 32"),
])
def test_semantic_port_errors_are_atomic_and_source_linked(source_project, expr, diagnostic):
    source, spec = source_project
    project = yaml_spec.load_spec(spec).project
    changed = deepcopy(project)
    # The project tie value is deliberately malformed to exercise the engine
    # independently from the editors' up-front literal validation.
    changed.tie_offs["u.load_val_i"] = expr
    original = source.read_bytes()
    result = apply_project_surgical_patch(original.decode(), project, changed)
    assert not result.ok and result.patched_text.encode() == source.read_bytes() == original
    assert not result.hunks and not result.unified_diff
    assert any(f"{source.name}:" in reason and diagnostic in reason for reason in result.unpatchable_reasons)


def test_structural_batch_inserts_omitted_ports_instance_wires_and_assignment(source_project, tmp_path):
    source, spec = source_project
    old = yaml_spec.load_spec(spec).project
    changed = deepcopy(old)
    changed.connection_engine.connect("TOP:en", "u.enable")
    changed.add_instance("leaf", "extra")
    changed.connection_engine.connect("TOP:en", "extra.enable")
    changed.connection_engine.connect("TOP:cfg_load_val", "extra.load_val_i")
    changed.add_top_port("copy_en", "OUTPUT")
    changed.connection_engine.set_concat("TOP:copy_en", ["TOP:en"])
    changed.nets["spare_wire"] = Net("spare_wire", "spare_wire", width=4)
    original = source.read_bytes()
    result = apply_project_surgical_patch(original.decode(), old, changed)
    assert result.ok, result.unpatchable_reasons
    assert ".load_val_i(cfg_load_val),\n        .enable(en)" in result.patched_text
    assert "leaf extra (.load_val_i(cfg_load_val), .enable(en));" in result.patched_text
    assert "assign copy_en = {en};" in result.patched_text
    assert "logic [3:0] spare_wire;" in result.patched_text
    assert "assign gray = count ^ (count >> 1);" in result.patched_text
    assert "`ifdef EXTRA_PORT\n        .enable(en),\n`endif" in result.patched_text
    wrapper = tmp_path / "patched.sv"
    wrapper.write_bytes(result.patched_text.encode())
    run = subprocess.run(["verilator", "--lint-only", "--top-module", "top", f"-I{tmp_path}",
                          str(wrapper), str(tmp_path / "ip.sv")], cwd=tmp_path,
                         text=True, capture_output=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert source.read_bytes() == original


def test_structural_removals_keep_comments_and_inherited_port_types():
    original = ("module leaf; endmodule\n"
                "module top(input logic [2:0] first, /* keep */ second, output logic last);\n"
                "    leaf u(), /* another */ v();\n"
                "endmodule\n")
    result = plan_surgical_patch(original, [PatchEdit("remove_top_port", port="first"),
                                           PatchEdit("remove_top_port", port="last"),
                                           PatchEdit("remove_instance", instance="u")])
    assert result.ok, result.unpatchable_reasons
    assert re.search(r"/\* keep \*/ input logic \[\s*2\s*:\s*0\s*\] second", result.patched_text)
    assert "/* another */ v();" in result.patched_text
    assert "u()" not in result.patched_text and "last" not in result.patched_text


def test_multislice_input_rebind_uses_every_fragment(source_project):
    source, spec = source_project
    old = yaml_spec.load_spec(spec).project
    changed = deepcopy(old)
    conn, = changed.connections.values()
    changed.connection_engine.disconnect(conn.conn_id)
    for source_bits, destination_bits in (("[15:0]", "[31:16]"), ("[31:16]", "[15:0]")):
        apply_bit_slice_connection(changed, src_endpoint="TOP:cfg_load_val", dst_endpoint="u.load_val_i",
                                   src_slice=source_bits, dst_slice=destination_bits)
    result = apply_project_surgical_patch(source.read_text(), old, changed)
    assert result.ok, result.unpatchable_reasons
    assert ".load_val_i({cfg_load_val[15:0], cfg_load_val[31:16]})" in result.patched_text


def test_saved_surgical_edit_exports_and_explicit_apply(source_project, tmp_path, monkeypatch):
    source, spec = source_project
    path = str(spec)
    before = source.read_bytes()
    loaded = rpc("load", filePath=path)
    assert loaded["state"]["editMode"] == "surgical"
    revised = rpc("setTieOff", filePath=path, endpoint="u.enable", value="1'b1")
    assert revised["state"]["rtlRenderMode"] == "surgical_patch"
    expected = revised["state"]["wrapperCode"].encode()
    diff = revised["state"]["patchUnifiedDiff"]
    assert "+        .enable(1'b1)" in diff
    rpc("generateWrapper", filePath=path, mode="clean_wrapper", outputPath="clean.sv", force=True, error=-32011)
    assert rpc("exportTable", filePath=path, outputPath="connections.csv")["ok"]
    assert Path(rpc("exportSdcUpf", filePath=path)["sdcPath"]).is_file()
    assert Path(rpc("exportPadWrapper", filePath=path)["pinoutCsvPath"]).is_file()
    real_build = rpc_server.build_review_pack
    builds = []

    def build(*args):
        builds.append(1)
        return real_build(*args)

    monkeypatch.setattr(rpc_server, "build_review_pack", build)
    assert Path(rpc("exportReviewPack", filePath=path)["htmlPath"]).is_file()
    assert builds == [1]
    params = {"filePath": path, "text": revised["yamlText"]}
    stale = rpc("applySurgicalPatch", **params, expectedOriginalSha256="0" * 64)
    assert not stale["ok"] and stale["originalSha256"] == digest(before) and "changed" in stale["reason"]
    alias = tmp_path / "alias.sv"
    alias.symlink_to(source)
    redirected = rpc("applySurgicalPatch", **(params | {"text": params["text"].replace("original_rtl: top.sv",
                                                                                    "original_rtl: alias.sv")}))
    assert not redirected["ok"] and "symbolic link" in redirected["reason"]
    assert source.read_bytes() == before
    applied = rpc("applySurgicalPatch", **params, expectedOriginalSha256=digest(before))
    assert applied == {"ok": True, "appliedPath": str(source), "originalSha256": digest(before),
                       "newSha256": digest(expected), "unifiedDiff": diff, "reason": None,
                       "hunkCount": revised["state"]["patchHunkCount"]}
    assert source.read_bytes() == expected
    assert not list(tmp_path.glob(".top.sv.*"))


@pytest.mark.parametrize("patched", [False, True])
def test_smoke_simulates_exact_reviewed_bytes(source_project, monkeypatch, patched):
    source, spec = source_project
    params = {"filePath": str(spec)}
    preview = rpc("load", **params)["state"]
    if patched:
        edited = rpc("setTieOff", **params, endpoint="u.enable", value="1'b1")
        params["text"] = edited["yamlText"]
        preview = edited["state"]
    source_bytes = preview["wrapperCode"].encode()
    assert b"always_ff" in source_bytes and b"count ^ (count >> 1)" in source_bytes
    assert (b".enable(1'b1)" in source_bytes) is patched
    commands = []
    run = smoke_tb._run

    def check(cmd, directory, deadline):
        if "--cc" in cmd:
            staged = [Path(arg) for arg in cmd if Path(arg).name == source.name]
            assert len(staged) == 1 and staged[0].parent == directory
            assert staged[0].read_bytes() == source_bytes
            assert f"-I{source.parent}" in cmd
            assert "+define+REVIEWED_BUILD" in cmd
            commands.append(cmd)
        return run(cmd, directory, deadline)

    monkeypatch.setattr(smoke_tb, "_run", check)
    result = rpc("runSmokeSim", **params, cycles=5, resetCycles=1)
    assert len(commands) == 1
    assert result["passed"], (result["summary"], result["stderr"])
    assert result["simulatedSourceMode"] == ("surgical_patch" if patched else "original_exact")
    assert result["simulatedSourceSha256"] == digest(source_bytes)
    assert result["simulatedSourcePath"] == str(source)
    assert (b".enable(1'b1)" in source.read_bytes()) is False


def test_failed_patch_never_runs_smoke(source_project, monkeypatch):
    _, spec = source_project
    text = spec.read_text().replace("width: 32", "width: 16")
    monkeypatch.setattr(rpc_server, "run_smoke_simulation", lambda *a, **kw: pytest.fail("unverified smoke source"))
    assert "top-level port" in rpc("runSmokeSim", filePath=str(spec), text=text, error=-32011)["message"]


def test_same_mtime_header_change_invalidates_the_source_baseline(source_project):
    source, spec = source_project
    header = source.parent / "width.svh"
    params = {"filePath": str(spec)}
    assert rpc("previewRtlChanges", **params)["canApplyPatch"]
    snapshot = header.stat()
    header.write_bytes(header.read_bytes().replace(b"32", b"16"))
    os.utime(header, ns=(snapshot.st_atime_ns, snapshot.st_mtime_ns))
    assert header.stat().st_size == snapshot.st_size
    changed = rpc("previewRtlChanges", **params)
    assert not changed["canApplyPatch"] and "top-level port" in changed["reason"]


def test_exports_reject_original_ip_header_manifest_symlink_and_hardlink(source_project, tmp_path):
    source, spec = source_project
    inputs = [source, spec, tmp_path / "ip.sv", tmp_path / "width.svh"]
    before = {path: path.read_bytes() for path in inputs}
    alias = tmp_path / "alias.csv"
    os.link(inputs[2], alias)
    for target in [*inputs, alias]:
        assert "overwrite" in rpc("exportTable", filePath=str(spec), outputPath=str(target), format="csv",
                                  error=-32602)["message"]
    edited = spec.read_text().replace("original_rtl: top.sv\n", "").replace("sources: [top.sv, ./top.sv]\n", "")
    assert "overwrite" in rpc("generateWrapper", filePath=str(spec), outputPath=source.name, text=edited,
                              force=True, allowPartialReconstruction=True, mode="clean_wrapper", error=-32602)["message"]
    assert "escapes" in rpc("exportTable", filePath=str(spec), outputPath="../out.csv", error=-32602)["message"]
    out = tmp_path / "handoff"
    out.mkdir()
    (out / "top_review_pack.md").symlink_to(source)
    assert "symbolic link" in rpc("exportReviewPack", filePath=str(spec), outputDir=str(out), error=-32602)["message"]
    assert not (out / "top_review_pack.html").exists()
    assert {path: path.read_bytes() for path in inputs} == before


def test_load_and_tie_mutation_do_one_analysis_and_zero_git_calls(source_project, monkeypatch):
    _, spec = source_project
    for args in (("init",), ("add", "."), ("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                         "commit", "-m", "Baseline")):
        subprocess.run(["git", *args], cwd=spec.parent, check=True, capture_output=True, timeout=15)
    counts = {"drc": 0, "domains": 0, "parse": 0}
    drc, domains, parse = DrcChecker.run, yaml_spec.analyze_domains, yaml_spec._load_yaml

    def counted(key, call):
        def run(*args, **kwargs):
            counts[key] += 1
            return call(*args, **kwargs)
        return run

    monkeypatch.setattr(DrcChecker, "run", staticmethod(counted("drc", drc)))
    monkeypatch.setattr(yaml_spec, "analyze_domains", counted("domains", domains))
    monkeypatch.setattr(yaml_spec, "_load_yaml", counted("parse", parse))
    real_run = subprocess.run

    def assert_no_git(cmd, *args, **kwargs):
        assert Path(cmd[0]).name != "git", cmd
        return real_run(cmd, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", assert_no_git)
        result = rpc("load", filePath=str(spec))
        assert not result["state"].get("gitRefs")
        assert counts == {"drc": 1, "domains": 1, "parse": 1}
        rpc("setTieOff", filePath=str(spec), endpoint="u.enable", value="1'b1")
        assert counts == {"drc": 2, "domains": 2, "parse": 2}
    assert rpc("listGitRefs", filePath=str(spec))["gitRefs"][0]["ref"] == "HEAD"


def test_promotion_and_bubble_preserve_original_rtl(source_project):
    source, spec = source_project
    info = rpc("inspectHierarchy", filePath=str(spec), instancePath=["u"])
    assert info["state"]["editMode"] == "readonly"
    promoted = rpc("promoteSubProject", filePath=str(spec), instancePath=["u"])
    assert promoted["state"]["originalRtlPath"] == str(spec.parent / "ip.sv")
    assert "original_rtl: ip.sv" in promoted["yamlText"]
    beyond = rpc("bubbleUpToTop", filePath=str(spec), instancePath=["u"], portName="enable", topPortName="sw_enable")
    assert beyond["result"]["applied"], beyond["result"]["conflicts"]
    assert ".enable(sw_enable)" in source.read_text()
    assert "always_ff" in source.read_text()
    assert "sw_enable" in spec.read_text()
    assert not (spec.parent / "top.generated.sv").exists()
    origin = rpc("traceCrossHierarchy", filePath=str(spec), endpointOrNet="TOP:sw_enable")["trace"]["origin"]
    assert origin["source"]["file"] == "rtl" and origin["source"]["path"] == str(source)


def test_tapeout_uart_apb_window_does_not_inherit_fifo_protocol():
    spec = Path(__file__).resolve().parents[1] / "examples/v34_asic_tapeout_demo/tapeout_chip_top.chip.yaml"
    address_map = rpc("getSignoffViews", filePath=str(spec))["addressMap"]
    uart, = [region for region in address_map["regions"] if region["start"] == "0x40000000"]
    assert uart["busName"] == "apb" and uart["protocol"] == "APB"
