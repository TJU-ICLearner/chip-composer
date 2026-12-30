"""v3.5.1 regression tests for mixed-timescale hierarchy drill-down and promotion."""

from pathlib import Path
import tempfile

from rtl_studio.server.rpc_server import (
    _inspect_hierarchy,
    _inspect_targets,
    _load,
    _open_smart,
    _prepare_save_as,
    _promote_sub_project,
)


def _write_mixed_timescale_design(root: Path) -> Path:
    """Create a synthetic 3-level design mixing timescale and non-timescale RTL."""
    (root / "std_buf.v").write_text(
        "module std_buf (input wire a, output wire y);\n"
        "  assign y = a;\n"
        "endmodule\n",
        encoding="utf-8",
    )
    (root / "sub_block.v").write_text(
        "`timescale 1ns/1ps\n"
        "module sub_block (input wire clk, input wire d, output wire q);\n"
        "  wire mid;\n"
        "  std_buf u_buf0 (.a(d), .y(mid));\n"
        "  std_buf u_buf1 (.a(mid), .y(q));\n"
        "endmodule\n",
        encoding="utf-8",
    )
    (root / "chip_top.v").write_text(
        "`timescale 1ns/1ps\n"
        "module chip_top #(parameter [0:0] MODE = 1'b0) (\n"
        "  input wire clk, input wire din, output wire dout\n"
        ");\n"
        "  sub_block u_sub (.clk(clk), .d(din), .q(dout));\n"
        "endmodule\n",
        encoding="utf-8",
    )
    filelist = root / "design.f"
    filelist.write_text("std_buf.v\nsub_block.v\nchip_top.v\n", encoding="utf-8")
    return filelist


def test_mixed_timescale_inspect_hierarchy_and_promote(tmp_path: Path):
    filelist = _write_mixed_timescale_design(tmp_path)
    scan = _inspect_targets(
        "scan-mixed-ts",
        [{"path": str(filelist), "kind": "file", "explicit": True}],
        {"files": 1000, "bytes": 10 * 1024 * 1024, "depth": 16},
    )
    assert scan["intent"] == "wrapper"
    draft_path = str(tmp_path / ".chip-composer-virtual.chip.yaml")
    opened = _open_smart(
        "scan-mixed-ts",
        scan["fingerprint"],
        scan["intent"],
        scan["selectedIds"],
        draft_path,
        True,
    )
    assert opened["mode"] == "inspect"
    assert opened["yamlText"]

    # Drill down in inspect mode must succeed despite mixed timescales.
    drilled = _inspect_hierarchy(draft_path, ["u_sub"], text=opened["yamlText"], bundleBuses=True)
    assert drilled["mode"] == "readonly_rtl"
    sub_ips = sorted(node["id"] for node in drilled["state"]["nodes"] if node["kind"] == "ip")
    assert sub_ips == ["u_buf0", "u_buf1"]

    # Save As to a fresh .chip.yaml and verify drill-down + promoteSubProject succeed.
    saved_path = tmp_path / "chip_top.chip.yaml"
    prepared = _prepare_save_as(
        draft_path,
        opened["yamlText"],
        True,
        str(saved_path),
        opened.get("originalRtl"),
    )
    assert prepared["state"]["editMode"] == "surgical"
    saved_path.write_text(prepared["yamlText"], encoding="utf-8")

    drilled_saved = _inspect_hierarchy(str(saved_path), ["u_sub"], bundleBuses=True)
    assert drilled_saved["mode"] == "readonly_rtl"
    assert sorted(node["id"] for node in drilled_saved["state"]["nodes"] if node["kind"] == "ip") == [
        "u_buf0",
        "u_buf1",
    ]

    promoted = _promote_sub_project(str(saved_path), ["u_sub"], bundleBuses=True)
    assert promoted["mode"] == "editable"
    sub_spec = Path(promoted["subSpecPath"])
    assert sub_spec.is_file()
    reloaded = _load(str(sub_spec), bundleBuses=True)
    assert sorted(node["id"] for node in reloaded["state"]["nodes"] if node["kind"] == "ip") == [
        "u_buf0",
        "u_buf1",
    ]


def test_real_apb_wdt_asild_sim_drilldown_readonly():
    """Read-only smoke against production apb_wdt_asild_sim.f when present locally."""
    filelist = Path("/Users/mxt/Documents/ChatGPT/ic-agent-antigravity/apb_wdt_asild/de/filelist/apb_wdt_asild_sim.f")
    if not filelist.is_file():
        return

    scan = _inspect_targets(
        "scan-apb-wdt-v351",
        [{"path": str(filelist), "kind": "file", "explicit": True}],
        {"files": 10000, "bytes": 256 * 1024 * 1024, "depth": 64},
    )
    assert scan["intent"] == "wrapper"
    draft_path = str(filelist.parent / ".chip-composer-test-readonly-virtual.chip.yaml")
    opened = _open_smart(
        "scan-apb-wdt-v351",
        scan["fingerprint"],
        scan["intent"],
        scan["selectedIds"],
        draft_path,
        True,
    )
    assert opened["mode"] == "inspect"
    by_id = {node["id"]: node for node in opened["state"]["nodes"] if node["kind"] == "ip"}
    assert len(by_id["u_cdc_bridge"]["fsms"]) == 1
    assert len(by_id["u_cdc_bridge"]["fsms"][0]["states"]) == 4

    expected_counts = {"u_reg_file": 7, "u_cdc_bridge": 19, "u_core": 5}
    for inst, count in expected_counts.items():
        drilled = _inspect_hierarchy(draft_path, [inst], text=opened["yamlText"], bundleBuses=True)
        assert drilled["mode"] == "readonly_rtl"
        ip_nodes = [node for node in drilled["state"]["nodes"] if node["kind"] == "ip"]
        assert len(ip_nodes) == count

    # Also verify prepareSaveAs + drill-down into virtual temp path (zero writes to production dir).
    with tempfile.TemporaryDirectory(prefix="chip-composer-v351-wdt-") as tmp:
        dest = str(Path(tmp) / "apb_wdt_asild.chip.yaml")
        saved = _prepare_save_as(draft_path, opened["yamlText"], True, dest, opened.get("originalRtl"))
        assert saved["state"]["editMode"] == "surgical"
        for inst, count in expected_counts.items():
            drilled = _inspect_hierarchy(dest, [inst], text=saved["yamlText"], bundleBuses=True)
            assert drilled["mode"] == "readonly_rtl"
            ip_nodes = [node for node in drilled["state"]["nodes"] if node["kind"] == "ip"]
            assert len(ip_nodes) == count
