"""Regression tests for read-only Smart Open and digest-based RTL analysis."""

import os
from collections import OrderedDict
from pathlib import Path

from pyslang import ast

from rtl_studio.parser import analysis_cache, slang_parser
from rtl_studio.parser.domain_attrs import parse_file_domain_attrs, parse_module_domain_attrs
from rtl_studio.parser.filelist import parse_filelist
from rtl_studio.parser.hierarchy import analyze_hierarchy
from rtl_studio.parser.reverse_import import reverse_import_top
from rtl_studio.server.rpc_server import _dispatch


ASIC_FILELIST = Path(
    "/Users/mxt/Documents/ChatGPT/ic-agent-antigravity/apb_wdt_asild/de/filelist/apb_wdt_asild_sim.f"
)


def write(root, relative, text):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def rpc(method, **params):
    response = _dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert "result" in response, response
    return response["result"]


def inspect_filelist(filelist):
    return rpc("workspace.inspectTargets", scanId="v350-filelist", limits={}, targets=[{
        "path": str(filelist), "kind": "file", "explicit": True,
    }])


def open_wrapper(scan, draft):
    return rpc("project.openSmart", scanId=scan["scanId"], fingerprint=scan["fingerprint"],
               intent=scan["intent"], candidateIds=scan["selectedIds"], draftPath=str(draft), bundleBuses=True)


def fixture_filelist(tmp_path):
    write(tmp_path, "common_cell/rtl/cell.sv", "module relay_cell(input logic d); endmodule\n")
    write(tmp_path, "common_cell/filelist/common_cell.f", "../rtl/cell.sv\n")
    warning_source = "(input logic signed d, output logic q); assign q = d; endmodule\n"
    write(tmp_path, "common_ip/rtl/async_fifo.v", "module async_fifo" + warning_source)
    write(tmp_path, "common_ip/rtl/sync_fifo.v", "module sync_fifo" + warning_source)
    write(tmp_path, "common_ip/filelist/common_ip.f", "../rtl/async_fifo.v\n../rtl/sync_fifo.v\n")
    wrapper = "module apb_wdt_asild(input logic d);\n"
    wrapper += "".join(f"relay_cell u_{index}(.d(d));\n" for index in range(12)) + "endmodule\n"
    write(tmp_path, "apb_wdt_asild/de/rtl/apb_wdt_asild.sv", wrapper)
    write(tmp_path, "apb_wdt_asild/de/filelist/apb_wdt_asild.f", "../rtl/apb_wdt_asild.sv\n")
    return write(tmp_path, "apb_wdt_asild/de/filelist/apb_wdt_asild_sim.f", (
        "-F ../../../common_cell/filelist/common_cell.f\n"
        "-F ../../../common_ip/filelist/common_ip.f\n"
        "-F apb_wdt_asild.f\n"
    ))


def test_asic_filelist_open_and_reload(tmp_path, monkeypatch):
    # Exercise the private integration fixture where available and an equivalent
    # complete filelist in checkouts without access to that fixture.
    filelist = ASIC_FILELIST if ASIC_FILELIST.is_file() else fixture_filelist(tmp_path)
    manifest = parse_filelist(filelist)
    sources = [filelist, *map(Path, manifest.nested_filelists), *map(Path, manifest.rtl_files)]
    before = {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in sources}
    monkeypatch.setattr(analysis_cache, "_RESULTS", OrderedDict())
    original = ast.Compilation
    compilations = 0

    def count(*args, **kwargs):
        nonlocal compilations
        compilations += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(ast, "Compilation", count)
    scan = inspect_filelist(filelist)
    assert scan["intent"] == "wrapper"
    candidate, = (candidate for candidate in scan["candidates"] if candidate["id"] in scan["selectedIds"])
    assert (candidate["top"], candidate["children"], candidate["unresolved"]) == ("apb_wdt_asild", 12, 0)

    # Measured with this same Compilation hook at 0a64bd6 on the private fixture.
    baseline_open, baseline_reload = 49, 37
    draft = tmp_path / "draft.chip.yaml"
    start = compilations
    opened = open_wrapper(scan, draft)
    open_count = compilations - start
    start = compilations
    reloaded = rpc("project.load", filePath=str(draft), text=opened["yamlText"], bundleBuses=True)
    reload_count = compilations - start
    start = compilations
    reopened = open_wrapper(scan, draft)
    reopen_count = compilations - start
    if filelist == ASIC_FILELIST:
        assert 0 < open_count <= baseline_open // 2, open_count
        assert reload_count <= baseline_reload // 2, reload_count
        assert reopen_count <= baseline_open // 2, reopen_count

    for response in (scan, opened, reopened):
        for item in response["issues"]:
            assert item["code"] != "external_dependency"
            assert item["category"] in {"import_note", "unmapped_rtl", "slang_diagnostic"}
            if item["code"] == "SignConversion":
                assert Path(item["path"]).name not in {"async_fifo.v", "sync_fifo.v"}, item
            if item.get("expression"):
                assert item["path"] and item["line"] > 0, item
    for response in (opened, reloaded, reopened):
        assert len(response["state"]["designHierarchy"]["instances"]) == 12
        assert not any(item["ruleId"] == "UNCONNECTED_INPUT" for item in response["state"]["drcFindings"])
    assert not draft.exists()
    assert all((path.stat().st_mtime_ns, path.read_bytes()) == fingerprint for path, fingerprint in before.items())


def test_pruning_keeps_diagnostics_in_active_rtl_and_package(tmp_path):
    manifest = fixture_filelist(tmp_path)
    leaf = write(tmp_path, "common_cell/rtl/cell.sv", (
        "module relay_cell(input logic d); logic signed q; assign q = d; endmodule\n"
    ))
    package = write(tmp_path, "common_ip/rtl/support.sv", (
        "package support; function logic convert(logic signed d); return d; endfunction endpackage\n"
    ))
    library = tmp_path / "common_ip/filelist/common_ip.f"
    with library.open("a", encoding="utf-8") as stream:
        stream.write("../rtl/support.sv\n")
    scan = inspect_filelist(manifest)
    opened = open_wrapper(scan, tmp_path / "warnings.chip.yaml")
    for response in (scan, opened):
        warnings = [item for item in response["issues"] if item["code"] == "SignConversion"]
        assert {item["path"] for item in warnings} == {str(leaf), str(package)}
        assert all(item["line"] == 1 and item["category"] == "slang_diagnostic" for item in warnings)
    package.write_text("package support; localparam Width = unknown_identifier; endpackage\n", encoding="utf-8")
    broken_scan = inspect_filelist(manifest)
    assert broken_scan["intent"] == "choose"
    assert any(item["severity"] == "error" and item["path"] == str(package) for item in broken_scan["issues"])


def test_filelist_macros_inline_comments_and_recursive_globs(tmp_path):
    leaf = write(tmp_path, "rtl/a.sv", "module a; endmodule\n")
    middle = write(tmp_path, "rtl/tree/b.sv", "module b; endmodule\n")
    deep = write(tmp_path, "rtl/tree/sub/c.sv", "module c; endmodule\n")
    spaced = write(tmp_path, "rtl/name with spaces.sv", "module d; endmodule\n")
    filelist = write(tmp_path, "input.f", (
        "$(RTL)/a.sv//no space before the comment\n"
        "${RTL}/tree/**/*.sv /* recursive glob */\n"
        '"rtl//name with spaces.sv"//comment\n'
        "+define+URL=https://example.invalid/path+NAME=VALUE\n"
        "-D EXPR=foo/*literal*/bar\n"
        "$RTL/missing.sv\n"
    ))
    parsed = parse_filelist(filelist, env={"RTL": "rtl"})
    assert parsed.rtl_files == list(map(str, (leaf, middle, deep, spaced)))
    assert parsed.defines == ["URL=https://example.invalid/path", "NAME=VALUE", "EXPR=foo/*literal*/bar"]
    issue, = parsed.issues
    assert issue["code"] == "missing_file" and "missing.sv" in issue["message"] and issue["line"] == 6


def test_domain_attributes_honor_defines_and_include_search(tmp_path):
    source = """\
`ifdef DOMAINS
`include "attrs.svh"
(* chip_cdc = "2ff_sync" *)
module crossing(input logic clk, input logic rst_n, `PIN_DOMAIN input logic data);
endmodule
`else
module crossing(input logic data); endmodule
`endif
"""
    write(tmp_path, "headers/attrs.svh", '`define PIN_DOMAIN (* chip_clk="clk", chip_rstn="rst_n", chip_pwr="PD_AON" *)\n')
    rtl = write(tmp_path, "rtl/crossing.sv", source)
    includes = [tmp_path / "headers"]
    assert not parse_module_domain_attrs(source)["crossing"].ports
    for result in (
        parse_module_domain_attrs(source, "crossing", defines=["-DDOMAINS"], include_paths=includes),
        parse_file_domain_attrs(rtl, defines=["DOMAINS"], include_paths=includes),
    ):
        attrs = result["crossing"]
        assert attrs.cdc_kind == "2ff_sync" and not attrs.diagnostics
        port = attrs.ports["data"]
        assert (port.clock, port.reset, port.reset_polarity, port.power_domain) == ("clk", "rst_n", "active_low", "PD_AON")


def replace_preserving_stamp(path, text):
    info = path.stat()
    assert len(text.encode()) == info.st_size
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert path.stat().st_mtime_ns == info.st_mtime_ns


def test_cache_isolation_and_same_size_same_mtime_edits(tmp_path, monkeypatch):
    rtl = write(tmp_path, "rtl/leaf.sv", "module leaf #(parameter W=2) (input [W-1:0] d); endmodule\n")
    compilations = 0
    original = ast.Compilation

    def count(*args, **kwargs):
        nonlocal compilations
        compilations += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(ast, "Compilation", count)
    first = slang_parser.parse_files([rtl])
    first.modules["leaf"].ports[0].width = 99
    count_before_hit = compilations
    assert slang_parser.parse_files([rtl]).modules["leaf"].ports[0].width == 2
    assert compilations == count_before_hit
    original_structure = analyze_hierarchy([rtl], top_modules=["leaf"])
    assert original_structure.roots[0].parameters["W"] == "2"
    replace_preserving_stamp(rtl, rtl.read_text().replace("W=2", "W=5"))
    assert slang_parser.parse_files([rtl]).modules["leaf"].ports[0].width == 5
    assert analyze_hierarchy([rtl], top_modules=["leaf"]).roots[0].parameters["W"] == "5"
    assert compilations > count_before_hit


def test_cache_tracks_include_content_and_search_order(tmp_path):
    rtl = write(tmp_path, "rtl/leaf.sv", (
        "`include \"sub/width.svh\"\n"
        "module leaf #(parameter W=`WIDTH) (input [W-1:0] d); endmodule\n"
    ))
    header = write(tmp_path, "include/sub/width.svh", "`define WIDTH 3\n")
    includes = [tmp_path / "preferred", tmp_path / "include"]
    assert slang_parser.parse_files([rtl], includes).modules["leaf"].ports[0].width == 3
    replace_preserving_stamp(header, "`define WIDTH 4\n")
    assert slang_parser.parse_files([rtl], includes).modules["leaf"].ports[0].width == 4
    write(tmp_path, "preferred/sub/width.svh", "`define WIDTH 6\n")
    assert slang_parser.parse_files([rtl], includes).modules["leaf"].ports[0].width == 6
    for width in (7, 8):
        status, message, ports = slang_parser.elaborate_instance(
            "leaf", {"W": "`OVERRIDE_W"}, [rtl], includes, [f"OVERRIDE_W={width}"],
        )
        assert status == "OK" and not message and ports[0].width == width


def test_reverse_import_generated_interfaces_and_top_parameters(tmp_path):
    demo = Path(__file__).parents[1] / "examples/v34_asic_tapeout_demo"
    top = demo / "tapeout_chip_top.sv"
    project, report = reverse_import_top([*sorted((demo / "rtl").glob("*.sv")), top], "tapeout_chip_top")
    assert report.lossless and not report.unmapped_expressions
    assert len(project.instances) == 5
    assert {(binding.interface_type, binding.instance_name, binding.source, binding.destination,
             binding.source_modport, binding.destination_modport) for binding in project.interface_bindings.values()} == {
        ("apb_if", "u_apb", "u_cpu.m_apb", "u_dma.s_apb", "master", "slave"),
        ("axis_if", "u_axis", "u_dma.m_axis", "u_uart.s_axis", "master", "slave"),
    }
    wrapper = write(tmp_path, "parameterized.sv", (
        "module parameterized #(parameter int W=8, K=W+1, parameter type T=logic, localparam L=2) (); endmodule\n"
    ))
    parameters, report = reverse_import_top([wrapper], "parameterized")
    assert [(param.declaration, param.default_value, param.value_int) for param in parameters.top_parameters] == [
        ("int W", "8", 8), ("int K", "W+1", 9), ("type T", "logic", None),
    ]
