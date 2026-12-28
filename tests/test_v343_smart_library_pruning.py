"""Exercise Smart Open on complete ASIC filelists and their shared libraries."""

import json

import pytest

from rtl_studio.server.rpc_server import _dispatch
from rtl_studio.server.yaml_spec import load_stitch_yaml


def write(root, relative, text):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def rpc(method, **params):
    reply = _dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert "result" in reply, reply
    return reply["result"]


def inspect(path):
    return rpc("workspace.inspectTargets", scanId="smart-libraries", limits={}, targets=[{
        "path": str(path), "kind": "folder" if path.is_dir() else "file", "explicit": True,
    }])


def open_smart(scan, draft):
    return rpc(
        "project.openSmart", scanId=scan["scanId"], fingerprint=scan["fingerprint"], intent=scan["intent"],
        candidateIds=scan["selectedIds"], draftPath=str(draft), bundleBuses=True,
    )


def instances(nodes):
    for node in nodes:
        yield node
        yield from instances(node["children"])


@pytest.fixture
def asic_repo(tmp_path):
    sync = write(tmp_path, "common_cell/rtl/std_sync_dff.v", """\
`timescale 1ns/1ps
module std_sync_dff(input clk, input d, output reg q);
  always @(posedge clk) q <= d;
endmodule
""")
    write(tmp_path, "common_cell/rtl/std_buf_keep.v", "module std_buf_keep; endmodule\n")
    write(tmp_path, "common_cell/filelist/common_cell.f", "../rtl/std_sync_dff.v\n../rtl/std_buf_keep.v\n")
    crc = write(tmp_path, "common_ip/rtl/common_crc.v", """\
module common_crc(input d, output q);
  assign q = d;
endmodule
""")
    write(tmp_path, "common_ip/rtl/arbiter.v", "module arbiter; endmodule\n")
    write(tmp_path, "common_ip/rtl/async_fifo.v", "module async_fifo; endmodule\n")
    library = write(tmp_path, "common_ip/filelist/common_ip.f", (
        "../rtl/common_crc.v\n../rtl/arbiter.v\n../rtl/async_fifo.v\n"
    ))
    bridge = write(tmp_path, "my_ip/de/rtl/my_ip_sync.v", """\
module my_ip_sync #(parameter STAGES = 2)(input clk, input d, output q);
  std_sync_dff u_dff(.clk(clk), .d(d), .q(q));
endmodule
""")
    top = write(tmp_path, "my_ip/de/rtl/my_ip.v", """\
module my_ip(input clk, input d, output q);
  wire data;
  common_crc u_crc(.d(data), .q(q));
  my_ip_sync #(.STAGES(3)) u_sync(.clk(clk), .d(d), .q(data));
endmodule
""")
    local = write(tmp_path, "my_ip/de/filelist/my_ip.f", "../rtl/my_ip_sync.v\n../rtl/my_ip.v\n")
    complete = write(tmp_path, "my_ip/de/filelist/my_ip_sim.f", (
        "-F ../../../common_cell/filelist/common_cell.f\n"
        "-F ../../../common_ip/filelist/common_ip.f\n"
        "-F my_ip.f\n"
    ))
    return complete, local, library, top, bridge, sync, crc


def assert_primary(scan, top):
    assert scan["intent"] == "wrapper", scan
    candidate, = scan["candidates"]
    assert candidate["top"] == top
    assert candidate["unresolved"] == 0
    assert scan["selectedIds"] == [candidate["id"]]
    return candidate


def assert_no_timescale_errors(payload):
    timescale = [issue for issue in payload["issues"] if issue["code"] == "MissingTimeScale"]
    assert timescale and {issue["severity"] for issue in timescale} == {"info"}


def test_complete_filelist_opens_with_only_reachable_external_modules(tmp_path, asic_repo):
    complete, _, _, top, bridge, sync, crc = asic_repo
    scan = inspect(complete)
    assert assert_primary(scan, "my_ip")["path"] == str(top)
    assert_no_timescale_errors(scan)

    draft = tmp_path / "draft.chip.yaml"
    opened = open_smart(scan, draft)
    assert opened["mode"] == "inspect" and opened["lossless"], opened["issues"]
    assert opened["originalRtl"] == str(top)
    assert_no_timescale_errors(opened)
    state = opened["state"]
    hierarchy = list(instances(state["designHierarchy"]["instances"]))
    assert {node["module"]: node["sourceFile"] for node in hierarchy} == {
        "my_ip_sync": str(bridge), "std_sync_dff": str(sync), "common_crc": str(crc),
    }
    assert not any(node.get("isBlackbox") for node in hierarchy)
    for unused in ("std_buf_keep", "arbiter", "async_fifo"):
        assert unused not in json.dumps(state["ipTree"])
        assert unused not in opened["yamlText"]
    project = load_stitch_yaml(draft, text_override=opened["yamlText"]).project
    assert set(project.modules) == {"my_ip_sync", "std_sync_dff", "common_crc"}
    assert set(project.ordered_rtl_files()) == {str(bridge), str(sync), str(crc)}
    assert not draft.exists()


@pytest.mark.parametrize("nested_local", [True, False])
def test_folder_uses_the_complete_view_of_a_shared_top(tmp_path, asic_repo, nested_local):
    complete, local, _, _, _, _, _ = asic_repo
    if not nested_local:
        # Two entry filelists declare the same top using the same RTL. Only
        # the simulation filelist supplies its external dependencies.
        complete.write_text(complete.read_text().replace("-F my_ip.f\n", local.read_text()))
    folder = complete.parent.parent
    file_candidate = assert_primary(inspect(complete), "my_ip")
    folder_scan = inspect(folder)
    assert assert_primary(folder_scan, "my_ip")["unitId"] == file_candidate["unitId"]
    opened = open_smart(folder_scan, tmp_path / "folder.chip.yaml")
    assert "my_ip_sim.f" in opened["yamlText"]


def test_direct_library_filelist_keeps_local_candidates_and_add_ip_catalog(tmp_path, asic_repo):
    _, _, library, _, _, _, _ = asic_repo
    library_modules = {"common_crc", "arbiter", "async_fifo"}
    scan = inspect(library)
    assert scan["intent"] == "choose"
    assert not scan["selectedIds"]
    assert {item["top"] for item in scan["candidates"]} == library_modules

    draft = tmp_path / "normal.chip.yaml"
    added = rpc("project.addIp", filePath=str(draft), sourcePath=str(library), text="top: chip\n")
    project = load_stitch_yaml(draft, text_override=added["yamlText"]).project
    assert set(project.modules) == library_modules
    package, = project.ip_packages.values()
    assert set(package.module_names) == library_modules
    assert "source_module_scope" not in added["yamlText"]


def test_scoped_stem_wins_over_another_local_root(tmp_path, asic_repo):
    complete, local, _, _, _, _, _ = asic_repo
    write(tmp_path, "my_ip/de/rtl/diagnostic.v", "module diagnostic; endmodule\n")
    local.write_text(local.read_text() + "../rtl/diagnostic.v\n")
    renamed = complete.rename(complete.with_name("MY_IP_RTL_SIM.f"))
    scan = inspect(renamed)
    assert scan["intent"] == "wrapper"
    assert {candidate["top"] for candidate in scan["candidates"]} == {"my_ip", "diagnostic"}
    assert [candidate["top"] for candidate in scan["candidates"] if candidate["id"] in scan["selectedIds"]] == ["my_ip"]


def test_shared_source_stays_intact_without_exporting_its_unused_module(tmp_path, asic_repo):
    complete, _, library, _, _, _, crc = asic_repo
    crc.write_text(crc.read_text() + "module unused_same_file; endmodule\n")
    draft = tmp_path / "shared-source.chip.yaml"
    opened = open_smart(inspect(complete), draft)
    assert "unused_same_file" not in json.dumps(opened["state"]["ipTree"])
    assert "unused_same_file" not in opened["yamlText"]
    project = load_stitch_yaml(draft, text_override=opened["yamlText"]).project
    assert project.modules["common_crc"].source_file == str(crc)
    assert "unused_same_file" not in project.modules
    assert all("unused_same_file" not in package.module_names for package in project.ip_packages.values())
    assert "unused_same_file" in {item["top"] for item in inspect(library)["candidates"]}


def test_filelist_leaf_opens_without_the_external_catalog(tmp_path, asic_repo):
    complete, local, _, top, _, _, _ = asic_repo
    top.write_text("module my_ip(input d, output q); assign q = d; endmodule\n")
    local.write_text("../rtl/my_ip.v\n")
    scan = inspect(complete)
    assert scan["intent"] == "leaf"
    candidate, = scan["candidates"]
    assert candidate["top"] == "my_ip" and scan["selectedIds"] == [candidate["id"]]

    draft = tmp_path / "leaf.chip.yaml"
    opened = open_smart(scan, draft)
    project = load_stitch_yaml(draft, text_override=opened["yamlText"]).project
    assert set(project.modules) == {"my_ip"}
    assert project.ordered_rtl_files() == [str(top)]
