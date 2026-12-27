import json
import subprocess
from pathlib import Path

import pytest

from rtl_studio.core import hierarchy_ops
from rtl_studio.core.hierarchy_ops import (
    apply_bubble_up_to_top, plan_bubble_up_to_top, trace_signal_across_hierarchy,
)
from rtl_studio.core.models import Net, PortDirection
from rtl_studio.core.project import Project
from rtl_studio.server.yaml_spec import load_spec


DEMO = Path(__file__).resolve().parents[1] / "examples/subsys_demo/peri_subsys_top.stitch.yaml"


@pytest.fixture(scope="module")
def demo():
    return load_spec(DEMO).project


def pins(hops):
    return {(tuple(hop.level_path), hop.instance_name, hop.port_name) for hop in hops}


def test_trace_into_demo_submodules(demo):
    trace = trace_signal_across_hierarchy(demo, endpoint_or_net="TOP:uart_rx")
    assert trace.origin.direction == "input"
    assert trace.origin.level_path == []
    assert trace.origin.module_name == "peri_subsys_top"
    assert trace.fanin_hops == []
    assert [(hop.level_path, hop.instance_name, hop.port_name) for hop in trace.fanout_hops] == [
        ([], "u_uart", "uart_rx"),
        (["u_uart"], None, "uart_rx"),
        (["u_uart"], "u_rx", "rx"),
    ]
    uart_rx = trace.fanout_hops[-1]
    assert uart_rx.module_name == "uart_rx"
    assert uart_rx.source_file.endswith("uart_rx.sv")
    assert uart_rx.line > 0
    assert uart_rx.clock_domain == "clk_sys"
    assert trace.levels_visited == ["peri_subsys_top", "u_uart"]
    assert trace.total_hops == 4
    assert json.loads(json.dumps(trace.to_dict()))["origin"]["relation"] == "origin"

    clock = trace_signal_across_hierarchy(demo, endpoint_or_net="sys_clk", direction="fanout")
    assert clock.origin.instance_name == "u_clk_rst"
    assert {
        (("u_dma",), "u_ctrl", "clk"),
        (("u_dma", "u_fifo"), "u_mem", "clk"),
        (("u_uart",), "u_tx", "clk"),
        (("u_uart",), "u_rx", "clk"),
    } <= pins(clock.fanout_hops)


def test_trace_from_demo_child_across_parent_to_sibling(demo):
    trace = trace_signal_across_hierarchy(demo, level_path=["u_dma"], endpoint_or_net="u_ctrl.mem_req")
    assert trace.origin.level_path == ["u_dma"]
    assert ((), "u_dma", "mem_req") in pins(trace.fanout_hops)
    assert ((), "u_sram", "mem_req") in pins(trace.fanout_hops)
    assert (("u_sram",), "u_ctrl", "req") in pins(trace.fanout_hops)
    assert not trace.truncated

    fanin = trace_signal_across_hierarchy(
        demo, level_path=["u_sram"], endpoint_or_net="u_ctrl.req", direction="fanin",
    )
    assert (("u_dma",), "u_ctrl", "mem_req") in pins(fanin.fanin_hops)
    assert fanin.fanout_hops == []

    top = trace_signal_across_hierarchy(demo, level_path=["u_dma"], endpoint_or_net="u_ctrl.irq")
    assert ((), None, "dma_irq") in pins(top.fanout_hops)

    limited = trace_signal_across_hierarchy(
        demo, level_path=["u_dma"], endpoint_or_net="u_ctrl.irq", max_depth=1,
    )
    assert limited.truncated
    assert max(hop.depth for hop in limited.fanout_hops) == 1


def test_trace_cycle_is_visited_once():
    project = Project()
    for port in ("a", "b", "c"):
        project.add_top_port(port, PortDirection.INPUT)
    for source, target in zip("abc", "bca", strict=True):
        project.nets[source] = Net(source, f"wire_{source}", driver=f"TOP:{source}", sinks=[f"TOP:{target}"])
    traced = trace_signal_across_hierarchy(project, endpoint_or_net="wire_a", max_depth=2)
    assert [hop.port_name for hop in traced.fanout_hops] == ["b", "c"]
    assert [hop.port_name for hop in traced.fanin_hops] == ["c", "b"]
    assert not traced.truncated


@pytest.fixture
def nested(tmp_path):
    (tmp_path / "leaf_ip.sv").write_text(
        "module leaf_ip(output logic [1:0] mbist_done);\n"
        "    assign mbist_done = 2'b10;\nendmodule\n",
        encoding="utf-8",
    )
    (tmp_path / "subsys.sv").write_text(
        "module subsys;\n    leaf_ip u_leaf (.mbist_done());\nendmodule\n", encoding="utf-8",
    )
    (tmp_path / "subsys.chip.yaml").write_text(
        "# Subsystem configuration\n"
        "top: subsys\nlanguage: sv\noutput: subsys.sv\n"
        "ips:\n  u_leaf: {from: leaf_ip.sv, top: leaf_ip}\n",
        encoding="utf-8",
    )
    (tmp_path / "chip_top.sv").write_text(
        "module chip_top;\n    subsys u_subsys ();\nendmodule\n", encoding="utf-8",
    )
    spec = tmp_path / "chip_top.chip.yaml"
    spec.write_text(
        "# Top-level configuration\n"
        "top: chip_top\nlanguage: sv\noutput: chip_top.sv\n"
        "ips:\n  u_subsys: {from: [leaf_ip.sv, subsys.sv], top: subsys}\n",
        encoding="utf-8",
    )
    return spec, load_spec(spec).project


def bubble_args(spec):
    return dict(
        instance_path=["u_subsys", "u_leaf"], port_name="mbist_done",
        top_port_name="top_mbist_done", root_spec_path=spec,
    )


def files_in(directory):
    return {file.name: (file.read_bytes(), file.stat().st_mtime_ns) for file in directory.iterdir()}


def lint(directory, *names):
    run = subprocess.run(
        ["verilator", "--lint-only", "-Wall", "--top-module", "chip_top", *names],
        cwd=directory, capture_output=True, text=True, timeout=30,
    )
    output = run.stdout + run.stderr
    assert run.returncode == 0, output
    assert "%Warning" not in output


def test_nested_spec_bubble_up_preview_and_apply(nested):
    spec, root = nested
    before = files_in(spec.parent)
    state = root.to_dict(), root.dirty, root.undo_label
    plan = plan_bubble_up_to_top(root, **bubble_args(spec))
    assert not plan.applied and not plan.conflicts
    assert (plan.direction, plan.width, plan.top_port_name) == ("output", 2, "top_mbist_done")
    assert [(step.level_path, step.child_port, step.exposed_port) for step in plan.steps] == [
        (["u_subsys"], "mbist_done", "mbist_done"),
        ([], "mbist_done", "top_mbist_done"),
    ]
    assert {step.action for step in plan.steps} == {"add_top_port_and_wire"}
    assert {Path(file).name for file in plan.modified_files} == {
        "chip_top.chip.yaml", "chip_top.sv", "subsys.chip.yaml", "subsys.sv",
    }
    assert files_in(spec.parent) == before
    assert (root.to_dict(), root.dirty, root.undo_label) == state
    assert json.loads(json.dumps(plan.to_dict()))["width"] == 2

    applied = apply_bubble_up_to_top(root, **bubble_args(spec))
    assert applied.applied and not applied.conflicts
    assert root.top_ports["top_mbist_done"].width == 2
    assert root.get_endpoint("u_subsys.mbist_done").width == 2
    assert any(port.port_name == "mbist_done" for port in root.modules["subsys"].ports)
    assert spec.read_text().startswith("# Top-level configuration\n")
    assert (spec.parent / "subsys.chip.yaml").read_text().startswith("# Subsystem configuration\n")
    assert ".mbist_done (mbist_done)" in (spec.parent / "subsys.sv").read_text()
    assert ".mbist_done (top_mbist_done)" in (spec.parent / "chip_top.sv").read_text()
    lint(spec.parent, "leaf_ip.sv", "subsys.sv", "chip_top.sv")
    assert files_in(spec.parent)["leaf_ip.sv"] == before["leaf_ip.sv"]

    reloaded = load_spec(spec).project
    trace = trace_signal_across_hierarchy(reloaded, endpoint_or_net="TOP:top_mbist_done")
    assert (("u_subsys",), "u_leaf", "mbist_done") in pins(trace.fanin_hops)
    stable = files_in(spec.parent)
    repeated = apply_bubble_up_to_top(reloaded, **bubble_args(spec))
    assert repeated.applied and not repeated.modified_files
    assert {step.action for step in repeated.steps} == {"reuse_existing_port"}
    assert files_in(spec.parent) == stable


def test_bubble_conflict_does_not_publish_any_level(nested):
    spec, root = nested
    root.add_top_port("top_mbist_done", "INPUT", width=2)
    before = files_in(spec.parent)
    state = root.to_dict()
    for operation in (plan_bubble_up_to_top, apply_bubble_up_to_top):
        result = operation(root, **bubble_args(spec))
        assert not result.applied and not result.modified_files
        assert any("top_mbist_done" in conflict and "incompatible" in conflict for conflict in result.conflicts)
        assert files_in(spec.parent) == before
        assert root.to_dict() == state


def test_bubble_rolls_back_files_if_a_replacement_fails(nested, monkeypatch):
    spec, root = nested
    before = files_in(spec.parent)
    state = root.to_dict()
    replace = hierarchy_ops.os.replace

    def fail_at_root(source, target):
        if target == spec:
            raise OSError("injected root replacement failure")
        replace(source, target)

    monkeypatch.setattr(hierarchy_ops.os, "replace", fail_at_root)
    applied = apply_bubble_up_to_top(root, **bubble_args(spec))
    assert not applied.applied
    assert applied.conflicts == ["injected root replacement failure"]
    assert not applied.modified_files
    assert files_in(spec.parent) == before
    assert root.to_dict() == state


def test_bubble_through_handwritten_wrappers(nested):
    spec, _ = nested
    (spec.parent / "subsys.chip.yaml").unlink()
    (spec.parent / "subsys.sv").write_text(
        "module subsys;\n    // Keep this handwritten comment.\n    leaf_ip u_leaf ();\nendmodule\n",
        encoding="utf-8",
    )
    root = load_spec(spec).project
    before = files_in(spec.parent)
    plan = plan_bubble_up_to_top(root, **bubble_args(spec))
    assert not plan.conflicts
    assert plan.steps[0].action == "patch_rtl_port"
    assert files_in(spec.parent) == before
    result = apply_bubble_up_to_top(root, **bubble_args(spec))
    assert result.applied, result.conflicts
    assert "// Keep this handwritten comment." in (spec.parent / "subsys.sv").read_text()
    assert set(files_in(spec.parent)) == set(before)
    lint(spec.parent, "leaf_ip.sv", "subsys.sv", "chip_top.sv")


def test_direct_bubble_reuses_compatible_unwired_top(nested):
    spec, _ = nested
    child = load_spec(spec.parent / "subsys.chip.yaml").project
    child.add_top_port("test_done", "OUTPUT", width=2)
    result = apply_bubble_up_to_top(
        child, instance_path=["u_leaf"], port_name="mbist_done", top_port_name="test_done",
    )
    assert result.applied and not result.conflicts
    assert [step.action for step in result.steps] == ["reuse_existing_port"]
    reloaded = load_spec(child.path).project
    assert reloaded.find_net_by_driver("u_leaf.mbist_done").sinks == ["TOP:test_done"]


def test_four_level_bubble_preserves_bound_handwritten_signal(nested):
    spec, _ = nested
    directory = spec.parent
    (directory / "subsys.chip.yaml").unlink()
    (directory / "subsys.sv").write_text(
        "module subsys (output logic ready);\n"
        "    logic [1:0] observed;\n"
        "    assign ready = &observed;\n"
        "    leaf_ip u_leaf (observed);\nendmodule\n",
        encoding="utf-8",
    )
    (directory / "fabric.sv").write_text(
        "module fabric (output logic ready);\n"
        "    subsys u_subsys (.ready(ready));\nendmodule\n",
        encoding="utf-8",
    )
    (directory / "fabric.soc.yaml").write_text(
        "top: fabric\nlanguage: sv\n"
        "ips:\n  u_subsys: {from: [leaf_ip.sv, subsys.sv], top: subsys}\n"
        "top_ports:\n  - {name: ready, dir: OUTPUT, width: 1}\n"
        "connect:\n  - pin: u_subsys.ready -> TOP:ready\n",
        encoding="utf-8",
    )
    spec.write_text(
        "top: chip_top\nlanguage: sv\n"
        "ips:\n  u_fabric: {from: [leaf_ip.sv, subsys.sv, fabric.sv], top: fabric}\n"
        "top_ports:\n  - {name: ready, dir: OUTPUT, width: 1}\n"
        "connect:\n  - pin: u_fabric.ready -> TOP:ready\n",
        encoding="utf-8",
    )
    root = load_spec(spec).project
    arguments = bubble_args(spec) | {"instance_path": ["u_fabric", "u_subsys", "u_leaf"]}
    result = apply_bubble_up_to_top(root, **arguments)
    assert result.applied, result.conflicts
    assert [(step.module_name, step.action) for step in result.steps] == [
        ("subsys", "patch_rtl_port"), ("fabric", "add_top_port_and_wire"),
        ("chip_top", "add_top_port_and_wire"),
    ]
    raw = (directory / "subsys.sv").read_text()
    assert "leaf_ip u_leaf (observed);" in raw
    assert "assign ready = &observed;" in raw
    assert "assign mbist_done = observed;" in raw
    lint(directory, "leaf_ip.sv", "subsys.sv", "fabric.sv", "chip_top.sv")


@pytest.mark.parametrize("direction", ["input", "inout"])
def test_bubble_in_memory_connects_boundary_in_the_correct_direction(direction):
    from rtl_studio.core.models import ModuleDefinition, PortInfo

    root = Project()
    root.modules["leaf"] = ModuleDefinition("leaf", ports=[PortInfo("pin", direction, width=1)])
    root.add_instance("leaf", "u_leaf")
    arguments = dict(instance_path=["u_leaf"], port_name="pin", top_port_name="external_pin")
    result = apply_bubble_up_to_top(root, **arguments)
    assert result.applied and not result.conflicts and not result.modified_files
    assert root.top_ports["external_pin"].direction.lower() == direction
    conn, = root.connections.values()
    assert (conn.source, conn.destination) == ("TOP:external_pin", "u_leaf.pin")
    trace = trace_signal_across_hierarchy(root, endpoint_or_net="TOP:external_pin")
    assert pins(trace.fanout_hops) == {((), "u_leaf", "pin")}
    assert pins(trace.fanin_hops) == ({((), "u_leaf", "pin")} if direction == "inout" else set())
