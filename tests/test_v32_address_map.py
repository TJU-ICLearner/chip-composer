"""Tests for v3.2.0 Chip Address Map, Bus Interconnect Matrix & IP-XACT <memoryMaps>."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from rtl_studio.core.address_map import (
    AddressMapIssue,
    AddressMapReport,
    AddressRegion,
    BusMatrixEntry,
    build_address_map_and_matrix,
    parse_address_quantity,
)
from rtl_studio.core.models import (
    InterfaceBinding,
    ModuleDefinition,
    PortDirection,
    PortInfo,
)
from rtl_studio.core.project import Project
from rtl_studio.generator.ipxact_export import export_module_ipxact, export_project_ipxact
from rtl_studio.parser.ipxact import (
    IPXACT_2009_NS,
    IPXACT_2014_NS,
    IpxactAddressBlock,
    parse_ipxact_xml,
)
from rtl_studio.server.yaml_spec import load_stitch_yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SUBSYS_YAML = REPO_ROOT / "examples" / "subsys_demo" / "peri_subsys_top.stitch.yaml"
CHIP_CORE_YAML = REPO_ROOT / "examples" / "v30_chip_composer_demo" / "chip_core_top.chip.yaml"


def _make_port(name: str, direction: PortDirection, width: int = 1) -> PortInfo:
    return PortInfo(
        port_name=name,
        direction=direction,
        width=width,
        range=f"[{width - 1}:0]" if width > 1 else "",
    )


def test_clean_multi_slave_address_map_and_json_roundtrip():
    project = Project(project_name="clean_soc")
    regions = [
        AddressRegion("u_uart", bus_name="apb", base_addr=0x4000_0000, size_bytes=4096, description="UART0"),
        AddressRegion("u_spi", bus_name="apb", base_addr=0x4000_1000, size_bytes=4096, description="SPI0"),
        AddressRegion("u_sram", bus_name="axi", base_addr=0x2000_0000, size_bytes=65536, access="rw"),
    ]
    report = build_address_map_and_matrix(project, regions=regions)

    assert report.summary["errors"] == 0
    assert report.summary["warnings"] == 0
    assert report.summary["infos"] == 0
    assert report.summary["regions"] == 3
    assert report.issues == []

    uart, spi, sram = report.regions
    assert uart.end_addr == 0x4000_0FFF
    assert uart.base_hex == "0x40000000"
    assert uart.end_hex == "0x40000FFF"
    assert uart.size_hex == "0x1000"
    assert sram.end_addr == 0x2000_FFFF
    assert sram.base_hex == "0x20000000"
    assert sram.end_hex == "0x2000FFFF"
    assert sram.size_hex == "0x10000"

    serialized = json.dumps(report.to_dict())
    restored = AddressMapReport.from_dict(json.loads(serialized))
    assert restored == report


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0x4000_0000, 0x4000_0000),
        ("0x4000_0000", 0x4000_0000),
        ("4KB", 4096),
        ("64KB", 65536),
        ("1MB", 1048576),
        ("2GB", 2 * 1024**3),
        ("4K", 4096),
        ("1M", 1048576),
        ("4KiB", 4096),
        ("4096", 4096),
        ("4096B", 4096),
        ("0x4B", 0x4B),
        ("'h4000_0000", 0x4000_0000),
        ("32'h0001_0000", 65536),
        ("'h4K", 4096),
        ("'d2048", 2048),
    ],
)
def test_parse_address_quantity_and_from_dict(raw, expected):
    assert parse_address_quantity(raw) == expected

    region = AddressRegion.from_dict({
        "instance_name": "u_uart",
        "base_addr": "0x4000_0000",
        "size_bytes": "64KB",
        "access": "ro",
        "description": "Read-only boot ROM",
    })
    assert region.base_addr == 0x4000_0000
    assert region.size_bytes == 65536
    assert region.access == "ro"

    entry = BusMatrixEntry.from_dict({
        "master_inst": "u_cpu",
        "master_bus": "m_axi",
        "slave_inst": "u_sram",
        "slave_bus": "s_axi",
        "protocol": "axi4",
        "base_addr": "0x2000_0000",
        "size_bytes": "64KB",
    })
    assert entry.base_addr == 0x2000_0000
    assert entry.size_bytes == 65536

    with pytest.raises(ValueError):
        parse_address_quantity(True)
    with pytest.raises(ValueError):
        parse_address_quantity("not_an_addr")


def test_address_validation_overlap_alignment_zero_size():
    project = Project(project_name="bad_map")
    regions = [
        # Overlaps with u_spi (0x4000_0000..0x4000_1FFF vs 0x4000_1000..0x4000_1FFF)
        AddressRegion("u_uart", base_addr=0x4000_0000, size_bytes=0x2000),
        AddressRegion("u_spi", base_addr=0x4000_1000, size_bytes=0x1000),
        # Misaligned power-of-2 (64KB must align to 0x10000)
        AddressRegion("u_sram", base_addr=0x2000_1000, size_bytes=0x10000),
        # Non-power-of-2 (12KB): aligned to 0x1000 (ok) vs misaligned to 0x400 (warning)
        AddressRegion("u_ok_12k", base_addr=0x5000_0000, size_bytes=0x3000),
        AddressRegion("u_bad_12k", base_addr=0x5001_0400, size_bytes=0x3000),
        # Non-positive sizes
        AddressRegion("u_zero", base_addr=0x6000_0000, size_bytes=0),
        AddressRegion("u_neg", base_addr=0x6001_0000, size_bytes=-16),
        # Same address as u_uart but in a separate address space -> no overlap!
        AddressRegion("u_dma_local", base_addr=0x4000_0000, size_bytes=0x1000, addr_space="dma_bus"),
    ]
    report = build_address_map_and_matrix(project, regions=regions)

    overlaps = [issue for issue in report.issues if issue.code == "ADDR_OVERLAP"]
    alignments = [issue for issue in report.issues if issue.code == "ADDR_ALIGNMENT"]
    zero_sizes = [issue for issue in report.issues if issue.code == "ADDR_ZERO_SIZE"]

    assert len(overlaps) == 1
    assert overlaps[0].severity == "ERROR"
    assert overlaps[0].instances == ["u_uart", "u_spi"]
    assert overlaps[0].addr_space == "sys_bus"

    assert len(alignments) == 2
    assert all(issue.severity == "WARNING" for issue in alignments)
    assert {issue.instances[0] for issue in alignments} == {"u_sram", "u_bad_12k"}

    assert len(zero_sizes) == 2
    assert all(issue.severity == "ERROR" for issue in zero_sizes)
    assert {issue.instances[0] for issue in zero_sizes} == {"u_zero", "u_neg"}

    assert report.summary["errors"] == 3
    assert report.summary["warnings"] == 2
    assert report.summary["infos"] == 0


def test_bus_matrix_autodiscovery_peri_subsys_demo():
    project = load_stitch_yaml(SUBSYS_YAML).project

    # Without regions: discovers xbar -> slaves, indirect TOP -> slaves via xbar, and flags unmapped slaves.
    unmapped_report = build_address_map_and_matrix(project)
    direct_xbar = {
        (e.master_inst, e.slave_inst, e.protocol, e.via_bridge)
        for e in unmapped_report.matrix
        if e.master_inst == "u_apb_xbar"
    }
    assert ("u_apb_xbar", "u_dma", "apb", None) in direct_xbar
    assert ("u_apb_xbar", "u_uart", "apb", None) in direct_xbar
    assert ("u_apb_xbar", "u_spi", "apb", None) in direct_xbar

    routed_top = {
        (e.master_inst, e.slave_inst, e.protocol, e.via_bridge)
        for e in unmapped_report.matrix
        if e.master_inst == "TOP" and e.via_bridge is not None
    }
    assert ("TOP", "u_dma", "apb", "u_apb_xbar") in routed_top
    assert ("TOP", "u_uart", "apb", "u_apb_xbar") in routed_top
    assert ("TOP", "u_spi", "apb", "u_apb_xbar") in routed_top

    unmapped_slaves = {
        issue.instances[0]
        for issue in unmapped_report.issues
        if issue.code == "ADDR_UNMAPPED_SLAVE" and issue.severity == "INFO"
    }
    assert {"u_dma", "u_uart", "u_spi", "u_sram"}.issubset(unmapped_slaves)

    # Auto-read regions attached to project.address_map and annotate matrix entries.
    project.address_map = [
        AddressRegion("u_dma", bus_name="apb", base_addr=0x4000_0000, size_bytes=0x1000),
        AddressRegion("u_uart", bus_name="apb", base_addr=0x4000_1000, size_bytes=0x1000),
        AddressRegion("u_spi", bus_name="apb", base_addr=0x4000_2000, size_bytes=0x1000),
        AddressRegion("u_sram", bus_name="mem", base_addr=0x2000_0000, size_bytes=0x10000),
    ]
    mapped_report = build_address_map_and_matrix(project)
    assert mapped_report.summary["errors"] == 0
    assert mapped_report.summary["warnings"] == 0

    by_pair = {(e.master_inst, e.slave_inst): e for e in mapped_report.matrix}
    assert by_pair[("u_apb_xbar", "u_uart")].base_addr == 0x4000_1000
    assert by_pair[("u_apb_xbar", "u_uart")].size_bytes == 0x1000
    assert by_pair[("TOP", "u_spi")].base_addr == 0x4000_2000
    assert by_pair[("u_dma", "u_sram")].base_addr == 0x2000_0000

    remaining_unmapped = {
        issue.instances[0]
        for issue in mapped_report.issues
        if issue.code == "ADDR_UNMAPPED_SLAVE"
    }
    assert "u_uart" not in remaining_unmapped
    assert "u_spi" not in remaining_unmapped
    assert "u_dma" not in remaining_unmapped
    assert "u_sram" not in remaining_unmapped


def test_bus_matrix_autodiscovery_chip_core_sv_interfaces():
    project = load_stitch_yaml(CHIP_CORE_YAML).project
    report = build_address_map_and_matrix(project)

    pairs = {(e.master_inst, e.master_bus, e.slave_inst, e.slave_bus, e.protocol) for e in report.matrix}
    assert ("u_ctrl_fsm", "m_apb", "u_dma", "s_apb", "apb") in pairs
    assert ("u_dma", "m_axis", "u_uart", "s_axis", "axi-stream") in pairs
    assert "u_ctrl_fsm" in report.masters
    assert "u_dma" in report.slaves
    assert "u_uart" in report.slaves


def test_bus_matrix_multi_protocol_and_bridge_routing():
    project = Project(project_name="multi_bus_soc")
    engine = project.connection_engine

    # AXI4 master -> u_axi2apb bridge -> APB slave; plus AHB, Wishbone, AXI-Stream, and SV axi_if.
    cpu_mod = ModuleDefinition(
        module_name="cpu_core",
        ports=[
            _make_port("m_axi_awid", PortDirection.OUTPUT, 4),
            _make_port("m_axi_awaddr", PortDirection.OUTPUT, 32),
            _make_port("m_axi_awlen", PortDirection.OUTPUT, 8),
            _make_port("m_axi_awvalid", PortDirection.OUTPUT, 1),
            _make_port("m_axi_awready", PortDirection.INPUT, 1),
            _make_port("m_axi_wdata", PortDirection.OUTPUT, 32),
            _make_port("m_axi_wlast", PortDirection.OUTPUT, 1),
            _make_port("m_axi_wvalid", PortDirection.OUTPUT, 1),
            _make_port("m_axi_wready", PortDirection.INPUT, 1),
            _make_port("m_ahb_haddr", PortDirection.OUTPUT, 32),
            _make_port("m_ahb_htrans", PortDirection.OUTPUT, 2),
            _make_port("m_ahb_hwrite", PortDirection.OUTPUT, 1),
            _make_port("m_ahb_hwdata", PortDirection.OUTPUT, 32),
            _make_port("m_ahb_hrdata", PortDirection.INPUT, 32),
            _make_port("m_ahb_hready", PortDirection.INPUT, 1),
            _make_port("m_wb_cyc", PortDirection.OUTPUT, 1),
            _make_port("m_wb_stb", PortDirection.OUTPUT, 1),
            _make_port("m_wb_we", PortDirection.OUTPUT, 1),
            _make_port("m_wb_adr", PortDirection.OUTPUT, 16),
            _make_port("m_wb_ack", PortDirection.INPUT, 1),
            _make_port("m_axis_tvalid", PortDirection.OUTPUT, 1),
            _make_port("m_axis_tready", PortDirection.INPUT, 1),
            _make_port("m_axis_tdata", PortDirection.OUTPUT, 32),
        ],
    )
    bridge_mod = ModuleDefinition(
        module_name="axi2apb_bridge",
        ports=[
            _make_port("s_axi_awid", PortDirection.INPUT, 4),
            _make_port("s_axi_awaddr", PortDirection.INPUT, 32),
            _make_port("s_axi_awlen", PortDirection.INPUT, 8),
            _make_port("s_axi_awvalid", PortDirection.INPUT, 1),
            _make_port("s_axi_awready", PortDirection.OUTPUT, 1),
            _make_port("s_axi_wdata", PortDirection.INPUT, 32),
            _make_port("s_axi_wlast", PortDirection.INPUT, 1),
            _make_port("s_axi_wvalid", PortDirection.INPUT, 1),
            _make_port("s_axi_wready", PortDirection.OUTPUT, 1),
            _make_port("m_paddr", PortDirection.OUTPUT, 16),
            _make_port("m_psel", PortDirection.OUTPUT, 1),
            _make_port("m_penable", PortDirection.OUTPUT, 1),
            _make_port("m_pwrite", PortDirection.OUTPUT, 1),
            _make_port("m_pwdata", PortDirection.OUTPUT, 32),
            _make_port("m_prdata", PortDirection.INPUT, 32),
            _make_port("m_pready", PortDirection.INPUT, 1),
        ],
    )
    apb_slave = ModuleDefinition(
        module_name="timer_apb",
        ports=[
            _make_port("paddr", PortDirection.INPUT, 16),
            _make_port("psel", PortDirection.INPUT, 1),
            _make_port("penable", PortDirection.INPUT, 1),
            _make_port("pwrite", PortDirection.INPUT, 1),
            _make_port("pwdata", PortDirection.INPUT, 32),
            _make_port("prdata", PortDirection.OUTPUT, 32),
            _make_port("pready", PortDirection.OUTPUT, 1),
        ],
    )
    ahb_slave = ModuleDefinition(
        module_name="sram_ahb",
        ports=[
            _make_port("haddr", PortDirection.INPUT, 32),
            _make_port("htrans", PortDirection.INPUT, 2),
            _make_port("hwrite", PortDirection.INPUT, 1),
            _make_port("hwdata", PortDirection.INPUT, 32),
            _make_port("hrdata", PortDirection.OUTPUT, 32),
            _make_port("hready", PortDirection.OUTPUT, 1),
        ],
    )
    wb_slave = ModuleDefinition(
        module_name="gpio_wb",
        ports=[
            _make_port("wb_cyc", PortDirection.INPUT, 1),
            _make_port("wb_stb", PortDirection.INPUT, 1),
            _make_port("wb_we", PortDirection.INPUT, 1),
            _make_port("wb_adr", PortDirection.INPUT, 16),
            _make_port("wb_ack", PortDirection.OUTPUT, 1),
        ],
    )
    axis_slave = ModuleDefinition(
        module_name="stream_sink",
        ports=[
            _make_port("s_axis_tvalid", PortDirection.INPUT, 1),
            _make_port("s_axis_tready", PortDirection.OUTPUT, 1),
            _make_port("s_axis_tdata", PortDirection.INPUT, 32),
        ],
    )
    for mod in (cpu_mod, bridge_mod, apb_slave, ahb_slave, wb_slave, axis_slave):
        project.modules[mod.module_name] = mod

    project.add_instance("cpu_core", "u_cpu")
    project.add_instance("axi2apb_bridge", "u_axi2apb")
    project.add_instance("timer_apb", "u_timer")
    project.add_instance("sram_ahb", "u_ahb_ram")
    project.add_instance("gpio_wb", "u_gpio")
    project.add_instance("stream_sink", "u_sink")

    engine.connect("u_cpu.m_axi_awaddr", "u_axi2apb.s_axi_awaddr")
    engine.connect("u_axi2apb.m_paddr", "u_timer.paddr")
    engine.connect("u_cpu.m_ahb_haddr", "u_ahb_ram.haddr")
    engine.connect("u_cpu.m_wb_cyc", "u_gpio.wb_cyc")
    engine.connect("u_cpu.m_axis_tvalid", "u_sink.s_axis_tvalid")

    project.interface_bindings["b1"] = InterfaceBinding(
        binding_id="b1",
        interface_type="axi_if",
        instance_name="u_axi_if",
        source="u_cpu.m_ddr",
        destination="u_ddr.s_ddr",
        source_modport="master",
        destination_modport="slave",
    )

    report = build_address_map_and_matrix(project)
    discovered = {(e.master_inst, e.slave_inst, e.protocol, e.via_bridge) for e in report.matrix}

    assert ("u_cpu", "u_axi2apb", "axi4", None) in discovered
    assert ("u_axi2apb", "u_timer", "apb", None) in discovered
    assert ("u_cpu", "u_timer", "apb", "u_axi2apb") in discovered
    assert ("u_cpu", "u_ahb_ram", "ahb", None) in discovered
    assert ("u_cpu", "u_gpio", "wishbone", None) in discovered
    assert ("u_cpu", "u_sink", "axi-stream", None) in discovered
    assert ("u_cpu", "u_ddr", "axi4", None) in discovered


@pytest.mark.parametrize("schema_version,expected_ns", [
    ("1685-2014", IPXACT_2014_NS),
    ("1685-2009", IPXACT_2009_NS),
])
def test_ipxact_memory_maps_roundtrip(schema_version, expected_ns):
    project = load_stitch_yaml(SUBSYS_YAML).project
    regions = [
        AddressRegion("u_uart", bus_name="apb", base_addr=0x4000_0000, size_bytes=4096, access="rw", description="UART"),
        AddressRegion("u_spi", bus_name="apb", base_addr=0x4000_1000, size_bytes=4096, access="ro"),
        AddressRegion("u_sram", bus_name="mem", base_addr=0x2000_0000, size_bytes=65536, access="wo", addr_space="dma_bus"),
    ]

    xml_text = export_project_ipxact(project, schema_version=schema_version, address_regions=regions)
    root = ET.fromstring(xml_text)
    assert root.find(f"{{{expected_ns}}}memoryMaps") is not None

    comp = parse_ipxact_xml(xml_text)
    assert comp.schema_version == schema_version
    assert comp.warnings == []
    assert comp.memory_maps == [
        IpxactAddressBlock("u_uart", 0x4000_0000, 4096, 32, "register", "read-write"),
        IpxactAddressBlock("u_spi", 0x4000_1000, 4096, 32, "register", "read-only"),
        IpxactAddressBlock("u_sram", 0x2000_0000, 65536, 32, "register", "write-only"),
    ]

    # Auto-read project.address_map when address_regions is omitted.
    project.address_map = regions
    auto_xml = export_project_ipxact(project, schema_version=schema_version)
    auto_comp = parse_ipxact_xml(auto_xml)
    assert auto_comp.memory_maps == comp.memory_maps

    # Backwards-compatible: omitting address_map / address_regions emits no <memoryMaps>.
    delattr(project, "address_map")
    plain_xml = export_project_ipxact(project, schema_version=schema_version)
    assert ET.fromstring(plain_xml).find(f"{{{expected_ns}}}memoryMaps") is None
    assert parse_ipxact_xml(plain_xml).memory_maps == []


def test_ipxact_parse_memory_maps_verilog_hex_and_suffixes():
    xml_2014 = """<?xml version="1.0" encoding="UTF-8"?>
<ipxact:component xmlns:ipxact="http://www.accellera.org/XMLSchema/IPXACT/1685-2014">
  <ipxact:vendor>acme</ipxact:vendor>
  <ipxact:library>soc</ipxact:library>
  <ipxact:name>peri_hub</ipxact:name>
  <ipxact:version>1.0</ipxact:version>
  <ipxact:memoryMaps>
    <ipxact:memoryMap>
      <ipxact:name>sys_bus</ipxact:name>
      <ipxact:addressBlock>
        <ipxact:name>uart0</ipxact:name>
        <ipxact:baseAddress>'h4000_0000</ipxact:baseAddress>
        <ipxact:range>4K</ipxact:range>
        <ipxact:width>32</ipxact:width>
        <ipxact:usage>register</ipxact:usage>
        <ipxact:access>read-write</ipxact:access>
      </ipxact:addressBlock>
      <ipxact:addressBlock>
        <ipxact:name>sram0</ipxact:name>
        <ipxact:baseAddress>0x2000_0000</ipxact:baseAddress>
        <ipxact:range>1M</ipxact:range>
        <ipxact:width>64</ipxact:width>
        <ipxact:usage>memory</ipxact:usage>
        <ipxact:access>read-write</ipxact:access>
      </ipxact:addressBlock>
    </ipxact:memoryMap>
  </ipxact:memoryMaps>
  <ipxact:model><ipxact:ports/></ipxact:model>
</ipxact:component>
"""
    comp_2014 = parse_ipxact_xml(xml_2014)
    assert comp_2014.schema_version == "1685-2014"
    assert comp_2014.memory_maps == [
        IpxactAddressBlock("uart0", 0x4000_0000, 4096, 32, "register", "read-write"),
        IpxactAddressBlock("sram0", 0x2000_0000, 1024 * 1024, 64, "memory", "read-write"),
    ]

    xml_2009 = """<?xml version="1.0" encoding="UTF-8"?>
<spirit:component xmlns:spirit="http://www.spiritconsortium.org/XMLSchema/SPIRIT/1685-2009">
  <spirit:vendor>acme</spirit:vendor>
  <spirit:library>soc</spirit:library>
  <spirit:name>legacy_hub</spirit:name>
  <spirit:version>1.0</spirit:version>
  <spirit:memoryMaps>
    <spirit:memoryMap>
      <spirit:name>word_bus</spirit:name>
      <spirit:addressBlock>
        <spirit:name>regs</spirit:name>
        <spirit:baseAddress>32'h0000_0400</spirit:baseAddress>
        <spirit:range>1024</spirit:range>
        <spirit:width>32</spirit:width>
        <spirit:usage>register</spirit:usage>
        <spirit:access>read-only</spirit:access>
      </spirit:addressBlock>
      <spirit:addressUnitBits>32</spirit:addressUnitBits>
    </spirit:memoryMap>
  </spirit:memoryMaps>
  <spirit:model><spirit:ports/></spirit:model>
</spirit:component>
"""
    comp_2009 = parse_ipxact_xml(xml_2009)
    assert comp_2009.schema_version == "1685-2009"
    # 32-bit addressUnitBits scales base and range by 4 bytes per addressable unit.
    assert comp_2009.memory_maps == [
        IpxactAddressBlock("regs", 0x400 * 4, 1024 * 4, 32, "register", "read-only"),
    ]

    # Module export with optional address_regions also round-trips cleanly.
    mod = ModuleDefinition(module_name="csr_ip", ports=[_make_port("clk", PortDirection.INPUT, 1)])
    mod_xml = export_module_ipxact(
        mod,
        address_regions=[IpxactAddressBlock("csr_regs", 0x0, 256, 32, "register", "read-write")],
    )
    assert parse_ipxact_xml(mod_xml).memory_maps == [
        IpxactAddressBlock("csr_regs", 0x0, 256, 32, "register", "read-write"),
    ]
