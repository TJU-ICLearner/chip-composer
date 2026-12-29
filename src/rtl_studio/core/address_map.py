"""Validate chip address spaces and discover paths through wired bus interfaces."""

from __future__ import annotations

import re
from collections import Counter, defaultdict, deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from itertools import chain, combinations
from typing import Literal, Self

from .bus_templates import BusMemberTemplate, BusProtocolTemplate, resolve_bus_templates
from .models import _Serializable, parse_endpoint_ref
from .project import Project
from .smart_wiring import detect_bus_groups

_BINARY_SUFFIX = re.compile(r"(.+?)\s*([kmg])(?:i?b)?", re.IGNORECASE)
_BYTE_SUFFIX = re.compile(r"([+-]?[0-9]+)\s*b", re.IGNORECASE)
_DECIMAL = re.compile(r"[+-]?[0-9]+")
_VERILOG_INT = re.compile(r"(?:[0-9]+)?'s?([bdho])([0-9a-f]+)", re.IGNORECASE)
_VERILOG_BASES = {"b": 2, "o": 8, "d": 10, "h": 16}
_SUFFIX_MULTIPLIERS = {"k": 1024, "m": 1024**2, "g": 1024**3}


def parse_address_quantity(value: int | str) -> int:
    """Read an integer, Verilog/hex literal, or human-readable size (K/M/G)."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if not isinstance(value, str):
        raise ValueError(f"Expected an integer address quantity, got {value!r}")

    number = value.strip().replace("_", "")
    multiplier = 1
    if match := _BINARY_SUFFIX.fullmatch(number):
        number, suffix = match.groups()
        multiplier = _SUFFIX_MULTIPLIERS[suffix.lower()]
    elif match := _BYTE_SUFFIX.fullmatch(number):
        number = match.group(1)

    if match := _VERILOG_INT.fullmatch(number):
        base_char, digits = match.groups()
        return int(digits, _VERILOG_BASES[base_char.lower()]) * multiplier
    base = 10 if _DECIMAL.fullmatch(number) else 0
    return int(number, base) * multiplier


@dataclass
class AddressRegion(_Serializable):
    instance_name: str
    bus_name: str = "apb"
    base_addr: int = 0
    size_bytes: int = 4096
    addr_space: str = "sys_bus"
    access: Literal["rw", "ro", "wo"] = "rw"
    description: str = ""

    @property
    def end_addr(self) -> int:
        return self.base_addr + self.size_bytes - 1

    @property
    def base_hex(self) -> str:
        return f"0x{self.base_addr:08X}"

    @property
    def end_hex(self) -> str:
        return f"0x{self.end_addr:08X}"

    @property
    def size_hex(self) -> str:
        return f"0x{self.size_bytes:X}"

    @classmethod
    def from_dict(cls, data: Mapping) -> Self:
        values = dict(data)
        for name in ("base_addr", "size_bytes"):
            if name in values:
                values[name] = parse_address_quantity(values[name])
        return super().from_dict(values)


@dataclass
class BusMatrixEntry(_Serializable):
    master_inst: str
    master_bus: str
    slave_inst: str
    slave_bus: str
    protocol: str
    via_bridge: str | None = None
    base_addr: int | None = None
    size_bytes: int | None = None

    @classmethod
    def from_dict(cls, data: Mapping) -> Self:
        values = dict(data)
        for name in ("base_addr", "size_bytes"):
            if values.get(name) is not None:
                values[name] = parse_address_quantity(values[name])
        return super().from_dict(values)


@dataclass
class AddressMapIssue(_Serializable):
    code: Literal["ADDR_OVERLAP", "ADDR_ALIGNMENT", "ADDR_ZERO_SIZE", "ADDR_UNMAPPED_SLAVE"]
    severity: Literal["ERROR", "WARNING", "INFO"]
    message: str
    instances: list[str]
    addr_space: str = "sys_bus"


@dataclass
class AddressMapReport(_Serializable):
    regions: list[AddressRegion]
    matrix: list[BusMatrixEntry]
    masters: list[str]
    slaves: list[str]
    issues: list[AddressMapIssue]
    summary: dict[str, int]

    @classmethod
    def from_dict(cls, data: Mapping) -> Self:
        return super().from_dict({
            **data,
            "regions": [
                region if isinstance(region, AddressRegion) else AddressRegion.from_dict(region)
                for region in data.get("regions", [])
            ],
            "matrix": [
                entry if isinstance(entry, BusMatrixEntry) else BusMatrixEntry.from_dict(entry)
                for entry in data.get("matrix", [])
            ],
            "issues": [
                issue if isinstance(issue, AddressMapIssue) else AddressMapIssue.from_dict(issue)
                for issue in data.get("issues", [])
            ],
        })


_AXIS = BusProtocolTemplate(
    name="axi-stream",
    members=[
        BusMemberTemplate("tvalid", required=True),
        BusMemberTemplate("tready", direction_from_master="in"),
        *(BusMemberTemplate(stem) for stem in ("tdata", "tstrb", "tkeep", "tlast", "tid", "tdest", "tuser")),
    ],
)
_SV_PROTOCOLS = {
    "apb_if": "apb",
    "apb3_if": "apb",
    "apb4_if": "apb",
    "axi_if": "axi4",
    "axi4_if": "axi4",
    "axi_lite_if": "axi-lite",
    "axi4_lite_if": "axi-lite",
    "axi4lite_if": "axi-lite",
    "axil_if": "axi-lite",
    "ahb_if": "ahb",
    "ahb_lite_if": "ahb",
    "ahblite_if": "ahb",
    "wishbone_if": "wishbone",
    "wb_if": "wishbone",
    "axis_if": "axi-stream",
    "axi_stream_if": "axi-stream",
    "axi4_stream_if": "axi-stream",
}
_SV_MASTER_ROLES = {"master", "initiator", "producer", "tx", "manager"}
_SV_SLAVE_ROLES = {"slave", "target", "consumer", "rx", "subordinate"}
_BUS_ALIASES = {**_SV_PROTOCOLS, "apb3": "apb", "apb4": "apb", "wb": "wishbone",
                "axil": "axi-lite", "axi_lite": "axi-lite", "axis": "axi-stream"}
_BRIDGE_NAME = re.compile(
    r"(?:xbar|crossbar|bridge|interconnect|fabric|bus_?matrix|(?:axi|ahb|apb|wb)(?:2|_to_)(?:axi|ahb|apb|wb))\d*(?:_|$)",
    re.IGNORECASE,
)


def _shared_protocol(first: str, second: str) -> str | None:
    if first == second:
        return first
    # Partial AXI bundles can lack the signals that distinguish AXI4 from AXI4-Lite.
    if first == "axi" and second in {"axi4", "axi-lite"}:
        return second
    if second == "axi" and first in {"axi4", "axi-lite"}:
        return first
    return None


def bus_alias(name: str) -> str:
    """Normalize known bus aliases without inferring a protocol from the owning IP."""
    return _BUS_ALIASES.get(name.lower(), name.lower())


def _net_links(project: Project) -> Iterator[BusMatrixEntry]:
    templates = [*resolve_bus_templates(project), _AXIS]
    members = {
        member["endpoint"]: member
        for group in detect_bus_groups(project, custom_templates=templates)
        for member in group["members"]
    }
    for net in project.nets.values():
        pairs = chain(
            ((net.driver, sink) for sink in net.sinks),
            combinations(net.inout_members, 2),
        )
        for left_ref, right_ref in pairs:
            left, right = members.get(left_ref), members.get(right_ref)
            if left is None or right is None or left["stem"] != right["stem"]:
                continue
            if left["owner"] == right["owner"] or {left["role"], right["role"]} != {"master", "slave"}:
                continue
            protocol = _shared_protocol(left["protocol"], right["protocol"])
            if protocol is not None:
                master, slave = (left, right) if left["role"] == "master" else (right, left)
                yield BusMatrixEntry(
                    master["owner"], master["prefix"].rstrip("_") or master["protocol"],
                    slave["owner"], slave["prefix"].rstrip("_") or slave["protocol"],
                    protocol,
                )


def _interface_links(project: Project) -> Iterator[BusMatrixEntry]:
    for binding in project.interface_bindings.values():
        protocol = _SV_PROTOCOLS.get(binding.interface_type.lower(), binding.interface_type)
        endpoints = []
        for ref, modport in (
            (binding.source, binding.source_modport),
            (binding.destination, binding.destination_modport),
        ):
            _, owner, name = parse_endpoint_ref(ref)
            role = modport.lower()
            side = "master" if role in _SV_MASTER_ROLES else "slave" if role in _SV_SLAVE_ROLES else ""
            endpoints.append((owner, name, side))
        source, destination = endpoints
        if source[0] == destination[0] or (source[2] and source[2] == destination[2]):
            continue
        # A recognized modport determines direction even if the other end is unqualified.
        master, slave = (destination, source) if source[2] == "slave" or destination[2] == "master" else (
            source, destination
        )
        yield BusMatrixEntry(master[0], master[1], slave[0], slave[1], protocol)


def _link_key(entry: BusMatrixEntry) -> tuple[str, str, str, str, str]:
    return entry.master_inst, entry.master_bus, entry.slave_inst, entry.slave_bus, entry.protocol


def _discover_matrix(project: Project) -> list[BusMatrixEntry]:
    links = {_link_key(entry): entry for entry in chain(_net_links(project), _interface_links(project))}
    outgoing: dict[tuple[str, str], list[BusMatrixEntry]] = defaultdict(list)
    for entry in sorted(links.values(), key=_link_key):
        outgoing[entry.master_inst, entry.master_bus].append(entry)
    bridge_names = {
        name for name, instance in project.instances.items()
        if _BRIDGE_NAME.search(name) or _BRIDGE_NAME.search(instance.module_name)
    }
    bridge_ports: dict[str, list[BusMatrixEntry]] = defaultdict(list)
    for (owner, _), entries in outgoing.items():
        if owner in bridge_names:
            bridge_ports[owner].extend(entries)

    # Breadth-first traversal records the shortest wired path and visits each bridge once per master bus.
    for (master_inst, master_bus), entries in outgoing.items():
        queue = deque((entry, ()) for entry in entries)
        visited = {master_inst}
        while queue:
            entry, bridges = queue.popleft()
            if bridges and entry.slave_inst != master_inst:
                routed = BusMatrixEntry(
                    master_inst, master_bus, entry.slave_inst, entry.slave_bus,
                    entry.protocol, " -> ".join(bridges),
                )
                links.setdefault(_link_key(routed), routed)
            if entry.slave_inst in bridge_ports and entry.slave_inst not in visited:
                visited.add(entry.slave_inst)
                path = (*bridges, entry.slave_inst)
                queue.extend((downstream, path) for downstream in bridge_ports[entry.slave_inst])
    return sorted(links.values(), key=_link_key)


def _validate_regions(regions: list[AddressRegion]) -> list[AddressMapIssue]:
    issues = []
    spaces: dict[str, list[AddressRegion]] = defaultdict(list)
    for region in regions:
        instance = region.instance_name
        size = region.size_bytes
        if size <= 0:
            issues.append(AddressMapIssue(
                "ADDR_ZERO_SIZE", "ERROR", f"{instance} has a non-positive size ({size} bytes).",
                [instance], region.addr_space,
            ))
            continue
        spaces[region.addr_space].append(region)
        alignment = size if (size & (size - 1)) == 0 else 0x1000
        if region.base_addr % alignment:
            issues.append(AddressMapIssue(
                "ADDR_ALIGNMENT", "WARNING",
                f"{instance} base {region.base_hex} must be aligned to {alignment:#x} bytes.",
                [instance], region.addr_space,
            ))

    for space, space_regions in spaces.items():
        active: list[AddressRegion] = []
        for region in sorted(space_regions, key=lambda item: item.base_addr):
            active = [prior for prior in active if prior.end_addr >= region.base_addr]
            for prior in active:
                issues.append(AddressMapIssue(
                    "ADDR_OVERLAP", "ERROR",
                    f"{prior.instance_name} ({prior.base_hex}–{prior.end_hex}) overlaps "
                    f"{region.instance_name} ({region.base_hex}–{region.end_hex}).",
                    [prior.instance_name, region.instance_name], space,
                ))
            active.append(region)
    return issues


def build_address_map_and_matrix(
    project: Project, regions: list[AddressRegion] | None = None,
) -> AddressMapReport:
    """Report address assignments and wired paths. Indirect rows use the slave-side protocol."""
    if regions is None:
        regions = getattr(project, "address_map", None)
    address_regions = [
        AddressRegion.from_dict(region) if isinstance(region, Mapping) else region
        for region in regions or []
    ]
    issues = _validate_regions(address_regions)
    by_instance: dict[str, list[AddressRegion]] = defaultdict(list)
    for region in address_regions:
        by_instance[region.instance_name].append(region)

    matrix = []
    for entry in _discover_matrix(project):
        candidates = by_instance.get(entry.slave_inst, [])
        selected = [region for region in candidates if region.bus_name == entry.slave_bus] or [
            region for region in candidates if bus_alias(region.bus_name) == bus_alias(entry.slave_bus)
        ]
        # Multiple address windows are available in the map while a matrix row has only one address pair.
        if len(selected) == 1:
            region = selected[0]
            entry = replace(entry, base_addr=region.base_addr, size_bytes=region.size_bytes)
        matrix.append(entry)

    masters = sorted({entry.master_inst for entry in matrix})
    slaves = sorted({entry.slave_inst for entry in matrix})
    for slave in slaves:
        if slave not in by_instance:
            issues.append(AddressMapIssue(
                "ADDR_UNMAPPED_SLAVE", "INFO", f"{slave} has no address region.", [slave],
            ))
    counts = Counter(issue.severity for issue in issues)
    summary = {
        "regions": len(address_regions), "matrix_entries": len(matrix),
        "masters": len(masters), "slaves": len(slaves),
        "errors": counts["ERROR"], "warnings": counts["WARNING"], "infos": counts["INFO"],
    }
    return AddressMapReport(address_regions, matrix, masters, slaves, issues, summary)
