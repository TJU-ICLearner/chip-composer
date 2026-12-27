"""End-to-end server, YAML, CanvasState, DFT broadcast, and Review Pack tests for v3.2.0 P1."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

from rtl_studio.checker.power_domain import PowerDomainSpec
from rtl_studio.core.address_map import AddressRegion
from rtl_studio.core.project import Project
from rtl_studio.generator.review_pack import ReviewPackOptions, build_review_pack
from rtl_studio.server.rpc_server import _message
from rtl_studio.server.yaml_spec import dump_stitch_yaml, load_spec

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
V32_METHODS = {"project.broadcastDft", "project.getSignoffViews"}


def rpc(method: str, **params):
    response = _message({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert response.get("error") is None, response
    return response["result"]


def _verilator_lint_wall(wrapper: Path, rtl_files: list[str], top: str):
    proc = subprocess.run(
        ["verilator", "--lint-only", "-Wall", "--top-module", top, *rtl_files, str(wrapper)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "%Warning" not in (proc.stdout + proc.stderr), proc.stdout + proc.stderr


@pytest.mark.parametrize("method", ["ping", "backend.capabilities"])
def test_rpc_advertises_v32_p1_methods(method):
    assert V32_METHODS <= set(rpc(method)["methods"])


def test_project_undo_redo_and_dict_roundtrip_preserve_address_map_and_power_domains():
    project = Project("chip_p1")
    region = AddressRegion("u_uart", bus_name="apb", base_addr=0x4000_0000, size_bytes=0x1000, description="UART")
    domain = PowerDomainSpec("PD_CORE", voltage=0.75, always_on=False, instances=["u_uart"])

    with project.transaction("Add address map and power domains"):
        project.address_map.append(region)
        project.power_domains.append(domain)

    assert project.address_map == [region]
    assert project.power_domains == [domain]

    restored = Project.from_dict(project.to_dict())
    assert restored.address_map == [region]
    assert restored.power_domains == [domain]

    project.undo()
    assert project.address_map == []
    assert project.power_domains == []

    project.redo()
    assert project.address_map == [region]
    assert project.power_domains == [domain]

    # Backwards compatibility: empty sections are omitted from to_dict()
    empty = Project("empty_chip")
    serialized = empty.to_dict()
    assert "address_map" not in serialized
    assert "power_domains" not in serialized


def _create_p1_chip_fixture(tmp_path: Path, suffix: str = "chip.yaml") -> Path:
    (tmp_path / "clk_gen_ip.sv").write_text(dedent("""\
        (* chip_pwr = "PD_AON" *)
        module clk_gen_ip (
            input  logic clk_in,
            input  logic arst_n,
            output logic clk_core,
            output logic rst_core_n
        );
            assign clk_core = clk_in;
            assign rst_core_n = arst_n;
        endmodule
    """), encoding="utf-8")

    (tmp_path / "cpu_master_ip.sv").write_text(dedent("""\
        (* chip_pwr = "PD_CORE" *)
        module cpu_master_ip (
            input  logic        pclk,
            input  logic        presetn,
            input  logic        scan_mode,
            output logic [31:0] m_apb_paddr,
            output logic        m_apb_psel,
            output logic        m_apb_penable,
            output logic        m_apb_pwrite,
            output logic [31:0] m_apb_pwdata,
            input  logic [31:0] m_apb_prdata,
            input  logic        m_apb_pready,
            output logic        alert_out
        );
            assign m_apb_paddr = 32'h0;
            assign m_apb_psel = scan_mode;
            assign m_apb_penable = pclk & presetn;
            assign m_apb_pwrite = 1'b0;
            assign m_apb_pwdata = m_apb_prdata ^ {31'b0, m_apb_pready};
            assign alert_out = scan_mode;
        endmodule
    """), encoding="utf-8")

    (tmp_path / "uart_slave_ip.sv").write_text(dedent("""\
        (* chip_pwr = "PD_IO" *)
        module uart_slave_ip (
            input  logic        pclk,
            input  logic        presetn,
            input  logic        scan_mode,
            input  logic [31:0] s_apb_paddr,
            input  logic        s_apb_psel,
            input  logic        s_apb_penable,
            input  logic        s_apb_pwrite,
            input  logic [31:0] s_apb_pwdata,
            output logic [31:0] s_apb_prdata,
            output logic        s_apb_pready,
            input  logic        alert_in,
            output logic        tx_out
        );
            assign s_apb_prdata = s_apb_paddr ^ s_apb_pwdata;
            assign s_apb_pready = s_apb_psel & s_apb_penable & s_apb_pwrite;
            assign tx_out = pclk ^ presetn ^ scan_mode ^ alert_in;
        endmodule
    """), encoding="utf-8")

    spec = tmp_path / f"signoff_top.{suffix}"
    spec.write_text(dedent("""\
        # Chip Composer v3.2 P1 sign-off fixture
        top: signoff_top
        language: sv
        output: signoff_top.sv

        ips:
          u_clk: {from: clk_gen_ip.sv, top: clk_gen_ip}
          u_cpu: {from: cpu_master_ip.sv, top: cpu_master_ip}
          u_uart: {from: uart_slave_ip.sv, top: uart_slave_ip}

        top_ports:
          - {name: clk_in, dir: INPUT, width: 1}
          - {name: arst_n, dir: INPUT, width: 1}
          - {name: tx_out, dir: OUTPUT, width: 1}

        connect:
          - clk: TOP:clk_in -> u_clk.clk_in
          - rst: TOP:arst_n -> u_clk.arst_n
          - clk: u_clk.clk_core -> [u_cpu.pclk, u_uart.pclk]
          - rst: u_clk.rst_core_n -> [u_cpu.presetn, u_uart.presetn]
          - pin: u_cpu.m_apb_paddr -> u_uart.s_apb_paddr
          - pin: u_cpu.m_apb_psel -> u_uart.s_apb_psel
          - pin: u_cpu.m_apb_penable -> u_uart.s_apb_penable
          - pin: u_cpu.m_apb_pwrite -> u_uart.s_apb_pwrite
          - pin: u_cpu.m_apb_pwdata -> u_uart.s_apb_pwdata
          - pin: u_uart.s_apb_prdata -> u_cpu.m_apb_prdata
          - pin: u_uart.s_apb_pready -> u_cpu.m_apb_pready
          - pin: u_cpu.alert_out -> u_uart.alert_in
          - pin: u_uart.tx_out -> TOP:tx_out
          - tie: u_cpu.scan_mode = 1'b0
          - tie: u_uart.scan_mode = 1'b0

        address_map:
          - instance_name: u_uart
            bus_name: s_apb
            base_addr: 0x40000000
            size_bytes: 4KB
            addr_space: sys_bus
            access: rw
            description: Primary UART0

        power_domains:
          - name: PD_AON
            voltage: 0.85
            always_on: true
            instances: [u_clk]
          - name: PD_CORE
            voltage: 0.75
            always_on: false
            instances: [u_cpu]
          - name: PD_IO
            voltage: 1.8
            always_on: false
            instances: [u_uart]
    """), encoding="utf-8")
    return spec


@pytest.mark.parametrize("suffix", ["chip.yaml", "soc.yaml"])
def test_yaml_roundtrip_and_canvas_state_schema_parity(tmp_path, suffix):
    spec = _create_p1_chip_fixture(tmp_path, suffix)
    loaded = load_spec(spec)
    assert len(loaded.project.address_map) == 1
    assert loaded.project.address_map[0].base_addr == 0x4000_0000
    assert loaded.project.address_map[0].size_bytes == 4096
    assert [d.name for d in loaded.project.power_domains] == ["PD_AON", "PD_CORE", "PD_IO"]

    dumped = dump_stitch_yaml(loaded.project)
    assert "address_map:" in dumped and "power_domains:" in dumped
    reloaded = load_spec(spec, text_override=dumped)
    assert reloaded.project.address_map == loaded.project.address_map
    assert reloaded.project.power_domains == loaded.project.power_domains

    # CanvasState schema parity with packages/canvas-ui/src/types.ts
    state = rpc("project.load", filePath=str(spec), bundleBuses=False)["state"]
    nodes_by_id = {n["id"]: n for n in state["nodes"]}
    assert nodes_by_id["u_clk"]["powerDomain"] == "PD_AON"
    assert nodes_by_id["u_cpu"]["powerDomain"] == "PD_CORE"
    assert nodes_by_id["u_uart"]["powerDomain"] == "PD_IO"

    alert_edge = next(e for e in state["edges"] if e["sourceEndpoint"] == "u_cpu.alert_out")
    assert alert_edge["powerDomain"] == "PD_CORE"
    assert alert_edge["powerCrossing"] == {
        "srcDomain": "PD_CORE",
        "dstDomain": "PD_IO",
        "needsIso": True,
        "needsLs": True,
        "classification": "unprotected",
    }

    # CanvasState.clockResetTrees
    trees = state["clockResetTrees"]
    assert set(trees.keys()) >= {"clockTrees", "resetTrees", "issues"}
    assert len(trees["clockTrees"]) >= 1
    assert len(trees["resetTrees"]) >= 1
    assert trees["resetTrees"][0]["polarity"] == "active_low"

    # CanvasState.addressMap
    addr = state["addressMap"]
    assert set(addr.keys()) >= {"regions", "issues", "matrix"}
    assert len(addr["regions"]) == 1
    assert addr["regions"][0]["slave"] == "u_uart"
    assert addr["regions"][0]["start"] == "0x40000000"
    assert addr["regions"][0]["end"] == "0x40000FFF"
    assert addr["matrix"]["masters"] == ["u_cpu"]
    assert addr["matrix"]["slaves"] == ["u_uart"]
    assert any(link["master"] == "u_cpu" and link["slave"] == "u_uart" for link in addr["matrix"]["links"])

    # CanvasState.powerSummary
    pwr = state["powerSummary"]
    assert set(pwr.keys()) == {"domains", "unprotectedCount"}
    assert {d["name"]: (d["voltage"], d["alwaysOn"]) for d in pwr["domains"]} == {
        "PD_AON": (0.85, True),
        "PD_CORE": (0.75, False),
        "PD_IO": (1.8, False),
    }
    assert pwr["unprotectedCount"] >= 1

    # CanvasState.dftPins
    dft_pins = state["dftPins"]
    assert len(dft_pins) == 2
    for pin in dft_pins:
        assert set(pin.keys()) >= {"signalKind", "endpoint", "connected", "tieOff"}
        assert pin["signalKind"] == "scan_mode"
        assert pin["connected"] is False
        assert pin["tieOff"] == "1'b0"

    # project.getSignoffViews returns all 4 structured views
    views = rpc("project.getSignoffViews", filePath=str(spec))
    assert set(views.keys()) == {"clockResetTrees", "addressMap", "powerReport", "dftPins"}
    assert views["powerReport"]["unprotectedCount"] == pwr["unprotectedCount"]
    assert len(views["powerReport"]["crossings"]) >= 1
    assert views["addressMap"]["regions"] == addr["regions"]


def test_backwards_compatibility_when_optional_sections_omitted(tmp_path):
    project_dir = tmp_path / "demo"
    shutil.copytree(EXAMPLES / "subsys_demo", project_dir)
    spec = project_dir / "peri_subsys_top.stitch.yaml"
    loaded = load_spec(spec)
    assert loaded.project.address_map == []
    assert loaded.project.power_domains == []
    dumped = dump_stitch_yaml(loaded.project)
    assert "address_map:" not in dumped
    assert "power_domains:" not in dumped


def test_rpc_broadcast_dft_dry_run_disk_persist_and_verilator_wall(tmp_path):
    spec = _create_p1_chip_fixture(tmp_path, "chip.yaml")
    original_yaml = spec.read_text(encoding="utf-8")

    preview = rpc(
        "project.broadcastDft",
        filePath=str(spec),
        signalKind="scan_mode",
        topPortName="chip_scan_mode",
        dryRun=True,
    )
    assert preview["result"]["applied"] is False
    assert preview["result"]["connected_pins"] == ["u_cpu.scan_mode", "u_uart.scan_mode"]
    assert preview["result"]["cleared_tie_offs"] == ["u_cpu.scan_mode", "u_uart.scan_mode"]
    assert spec.read_text(encoding="utf-8") == original_yaml

    applied = rpc(
        "project.broadcastDft",
        filePath=str(spec),
        signalKind="scan_mode",
        topPortName="chip_scan_mode",
        replaceTieOffs=True,
    )
    res = applied["result"]
    assert res["applied"] is True
    assert res["top_port_name"] == "chip_scan_mode"
    assert res["connected_pins"] == ["u_cpu.scan_mode", "u_uart.scan_mode"]
    assert res["cleared_tie_offs"] == ["u_cpu.scan_mode", "u_uart.scan_mode"]
    assert spec.read_text(encoding="utf-8") == applied["yamlText"]
    assert "# Chip Composer v3.2 P1 sign-off fixture" in applied["yamlText"]
    assert "address_map:" in applied["yamlText"] and "power_domains:" in applied["yamlText"]

    wrapper = Path(applied["canvasState"]["wrapperPath"])
    assert wrapper.is_file()
    assert wrapper.read_text(encoding="utf-8") == applied["canvasState"]["wrapperCode"]
    assert all(p["connected"] is True and p["tieOff"] is None for p in applied["canvasState"]["dftPins"])

    loaded = load_spec(spec)
    _verilator_lint_wall(wrapper, loaded.project.ordered_rtl_files(), "signoff_top")


def test_review_pack_includes_address_map_and_power_domain_sections_en_and_zh(tmp_path):
    spec = _create_p1_chip_fixture(tmp_path, "chip.yaml")
    loaded = load_spec(spec)

    pack_en = build_review_pack(loaded.project, ReviewPackOptions(lang="en"))
    assert "Address Space Map & Bus Interconnect Matrix" in pack_en.markdown
    assert "0x40000000" in pack_en.markdown and "u_uart" in pack_en.markdown
    assert "Master × Slave Bus Interconnect Matrix" in pack_en.markdown
    assert "Power Domain & Isolation/Level-Shifter Audit" in pack_en.markdown
    assert "PD_CORE" in pack_en.markdown and "PD_IO" in pack_en.markdown
    assert "Address Space Map &amp; Bus Interconnect Matrix" in pack_en.html
    assert "Power Domain &amp; Isolation/Level-Shifter Audit" in pack_en.html
    assert "stroke-dasharray" not in pack_en.svg
    assert pack_en.summary["address_region_count"] == 1
    assert pack_en.summary["power_domain_count"] == 3
    assert pack_en.summary["power_crossing_count"] >= 1

    pack_zh = build_review_pack(loaded.project, ReviewPackOptions(lang="zh"))
    assert "地址空间映射与总线互连矩阵" in pack_zh.markdown
    assert "电源域与隔离/电平转换 (ISO/LS) 审计" in pack_zh.markdown
    assert "Tie 值" in pack_zh.markdown and "绑值" not in pack_zh.markdown
    assert "Tie 值" in pack_zh.html and "绑值" not in pack_zh.html
    assert "地址空间映射与总线互连矩阵" in pack_zh.html
    assert "电源域与隔离/电平转换 (ISO/LS) 审计" in pack_zh.html
    assert "stroke-dasharray" not in pack_zh.svg
