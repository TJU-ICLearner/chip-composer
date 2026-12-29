"""Physical package pin assignments for the scalar and packed core ports."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from itertools import count
from math import isqrt
from typing import TYPE_CHECKING, Literal, Self

from .models import PortDirection, TopPort, _Serializable

if TYPE_CHECKING:
    from .project import Project

PadSide = Literal["NORTH", "SOUTH", "EAST", "WEST"]
PadType = Literal["IN", "OUT", "INOUT", "PWR", "GND", "ANALOG"]
PadIssueCode = Literal[
    "PAD_DUPLICATE_PIN", "PAD_DUPLICATE_NAME", "PAD_MISSING_POWER", "PAD_UNMAPPED_PORT",
    "PAD_DIRECTION_MISMATCH", "PAD_UNKNOWN_PORT", "PAD_MISSING_TIMING_PAD", "PAD_PIN_OUT_OF_RANGE",
]
PadSeverity = Literal["ERROR", "WARNING", "INFO"]
PortBit = tuple[str, int | None]

# Package pins are numbered counterclockwise, starting on the north side.
PAD_SIDES: tuple[PadSide, ...] = ("NORTH", "WEST", "SOUTH", "EAST")
DEFAULT_PAD_CELLS: dict[PadType, str] = {
    "IN": "ASIC_PAD_IN",
    "OUT": "ASIC_PAD_OUT",
    "INOUT": "ASIC_PAD_INOUT",
    "PWR": "ASIC_PAD_VDD",
    "GND": "ASIC_PAD_VSS",
    "ANALOG": "ASIC_PAD_ANA",
}
PAD_DIRECTIONS = {
    "IN": PortDirection.INPUT,
    "OUT": PortDirection.OUTPUT,
    "INOUT": PortDirection.INOUT,
    "ANALOG": PortDirection.INOUT,
}
SUPPLY_PAD_TYPES = {"PWR", "GND"}
_DIRECTION_TYPES: dict[PortDirection, PadType] = {
    PortDirection.INPUT: "IN",
    PortDirection.OUTPUT: "OUT",
    PortDirection.INOUT: "INOUT",
}
_DIRECTION_SIDES: dict[PortDirection, PadSide] = {
    PortDirection.INPUT: "WEST",
    PortDirection.OUTPUT: "EAST",
    PortDirection.INOUT: "SOUTH",
}
_PACKAGE_SIZES = (
    (48, "QFN48"), (64, "QFN64"), (100, "QFP100"), (144, "BGA144"), (196, "BGA196"), (256, "BGA256"),
)
_PACKED_RANGE = re.compile(r"\[\s*([+-]?\d+)\s*:\s*([+-]?\d+)\s*\]")
_BIT_SELECT = re.compile(r"([^\[\]]+)\[\s*([+-]?\d+)\s*\]")


@dataclass
class IoPadEntry(_Serializable):
    pad_name: str
    port_name: str | None
    side: PadSide
    pin_number: int
    io_type: PadType
    pad_cell: str = ""
    drive_ma: int = 4
    pull: Literal["none", "up", "down"] = "none"
    power_domain: str = "PD_IO"
    alt_funcs: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.pad_cell:
            self.pad_cell = DEFAULT_PAD_CELLS[self.io_type]


@dataclass
class PadRingIssue(_Serializable):
    code: PadIssueCode
    severity: PadSeverity
    message: str
    pad_name: str | None = None
    pin_number: int | None = None


@dataclass
class IoPadRingConfig(_Serializable):
    package_name: str = "QFN48"
    entries: list[IoPadEntry] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return super().from_dict({
            **data,
            "entries": [IoPadEntry.from_dict(entry) for entry in data.get("entries", [])],
        })


@dataclass
class IoPadRingReport(_Serializable):
    package_name: str
    entries: list[IoPadEntry]
    sides: dict[str, list[IoPadEntry]]
    issues: list[PadRingIssue]
    summary: dict[str, int]

    @classmethod
    def from_dict(cls, data: dict) -> Self:
        return super().from_dict({
            **data,
            "entries": [IoPadEntry.from_dict(entry) for entry in data["entries"]],
            "sides": {
                side: [IoPadEntry.from_dict(entry) for entry in entries]
                for side, entries in data["sides"].items()
            },
            "issues": [PadRingIssue.from_dict(issue) for issue in data["issues"]],
        })


def port_bits(port: TopPort) -> range | tuple[None]:
    """Return physical HDL indices in declaration order, with None for a scalar."""
    if match := _PACKED_RANGE.fullmatch(port.effective_range):
        left, right = map(int, match.groups())
        if abs(left - right) + 1 == port.width and (left, right) != (0, 0):
            step = 1 if left <= right else -1
            return range(left, right + step, step)
    if port.width and port.width > 1:
        return range(port.width - 1, -1, -1)
    return (None,)


def port_bit_ref(bit: PortBit) -> str:
    name, index = bit
    return name if index is None else f"{name}[{index}]"


def port_bit_suffix(bit: PortBit) -> str:
    name, index = bit
    if index is None:
        return name
    return f"{name}_{index}" if index >= 0 else f"{name}_neg{-index}"


def resolve_pad_port(project: Project, reference: str | None) -> PortBit | None:
    """Resolve a scalar name or a single packed bit to its physical core pin."""
    if reference is None:
        return None
    if match := _BIT_SELECT.fullmatch(reference):
        name, index = match[1], int(match[2])
    else:
        name, index = reference, None
    if (port := project.top_ports.get(name)) is None:
        return None
    bits = port_bits(port)
    if bits == (None,):
        return (name, None) if index in (None, 0) else None
    return (name, index) if index is not None and index in bits else None


def auto_generate_pad_ring(
    project: Project, *, package_name: str | None = None, include_power_pads: bool = True,
) -> IoPadRingConfig:
    """Assign sequential package pins and one VDD/VSS pair per side by default."""
    side_entries: dict[PadSide, list[IoPadEntry]] = {side: [] for side in PAD_SIDES}
    used_names = set()
    timing_inputs = mandatory_timing_ports(project)
    if include_power_pads:
        for index, side in enumerate(PAD_SIDES):
            for io_type, supply in (("PWR", "VDD"), ("GND", "VSS")):
                name = f"PAD_{supply}_{index}"
                side_entries[side].append(IoPadEntry(name, None, side, 0, io_type))
                used_names.add(name)

    for port in sorted(project.top_ports.values(), key=lambda port: port.order):
        side = _DIRECTION_SIDES[port.direction]
        if port.port_name in timing_inputs:
            side = "NORTH"
        for index in port_bits(port):
            bit = (port.port_name, index)
            base_name = f"PAD_{port_bit_suffix(bit).upper()}"
            name = base_name
            for suffix in count(2):
                if name not in used_names:
                    break
                name = f"{base_name}_{suffix}"
            used_names.add(name)
            side_entries[side].append(IoPadEntry(
                name, port_bit_ref(bit), side, 0, _DIRECTION_TYPES[port.direction],
            ))

    entries = [entry for side in PAD_SIDES for entry in side_entries[side]]
    for number, entry in enumerate(entries, start=1):
        entry.pin_number = number
    size = len(entries)
    if package_name is None:
        package_name = next((name for capacity, name in _PACKAGE_SIZES if size <= capacity), None)
        if package_name is None:
            package_name = f"BGA{(isqrt(size - 1) + 1) ** 2}"
    return IoPadRingConfig(package_name, entries)


def mandatory_timing_ports(project: Project) -> set[str]:
    """Find the core timing inputs that need external package pads."""
    from rtl_studio.checker.clock_reset_tree import build_clock_reset_trees

    trees = build_clock_reset_trees(project)
    return {
        root.port_name for root in trees.clock_trees + trees.reset_trees
        if root.kind == "top_port"
    }


def validate_pad_ring(project: Project, config: IoPadRingConfig | None = None) -> IoPadRingReport:
    """Check physical uniqueness, port binding, per-bit coverage and supply presence."""
    if config is None:
        config = project.io_pad_ring or auto_generate_pad_ring(project)
    entries = sorted(config.entries, key=lambda entry: entry.pin_number)
    package = re.fullmatch(r"(?:[A-Z]*QFN|[A-Z]*QFP|[A-Z]*BGA)(\d+)", config.package_name, re.IGNORECASE)
    capacity = int(package[1]) if package else None
    sides: dict[str, list[IoPadEntry]] = {side: [] for side in PAD_SIDES}
    issues: list[PadRingIssue] = []
    names: set[str] = set()
    pins: set[int] = set()
    mapped: set[PortBit] = set()
    types: Counter[PadType] = Counter()

    for entry in entries:
        sides[entry.side].append(entry)
        types[entry.io_type] += 1
        details = (entry.pad_name, entry.pin_number)
        if entry.pin_number < 1 or (capacity is not None and entry.pin_number > capacity):
            issues.append(PadRingIssue(
                "PAD_PIN_OUT_OF_RANGE", "ERROR",
                f"Pin {entry.pin_number} is outside the pin range of {config.package_name}.", *details,
            ))
        if entry.pin_number in pins:
            issues.append(PadRingIssue(
                "PAD_DUPLICATE_PIN", "ERROR", f"Package pin {entry.pin_number} is assigned more than once.", *details,
            ))
        pins.add(entry.pin_number)
        if entry.pad_name in names:
            issues.append(PadRingIssue(
                "PAD_DUPLICATE_NAME", "ERROR", f"Pad name {entry.pad_name!r} is assigned more than once.", *details,
            ))
        names.add(entry.pad_name)

        if entry.io_type in SUPPLY_PAD_TYPES and entry.port_name is None:
            continue
        bit = resolve_pad_port(project, entry.port_name)
        if bit is None:
            message = (f"Pad {entry.pad_name!r} requires a core signal reference." if entry.port_name is None else
                       f"Pad {entry.pad_name!r} references unknown core pin {entry.port_name!r}.")
            issues.append(PadRingIssue(
                "PAD_UNKNOWN_PORT", "ERROR", message, *details,
            ))
            continue
        port = project.top_ports[bit[0]]
        if port.direction != PAD_DIRECTIONS.get(entry.io_type):
            issues.append(PadRingIssue(
                "PAD_DIRECTION_MISMATCH", "ERROR",
                f"{entry.io_type} pad {entry.pad_name!r} cannot connect to {port.direction.lower()} {port_bit_ref(bit)!r}.",
                *details,
            ))
            continue
        if bit in mapped and port.direction != PortDirection.OUTPUT:
            issues.append(PadRingIssue(
                "PAD_DUPLICATE_PIN", "ERROR",
                f"Core {port.direction.lower()} pin {port_bit_ref(bit)!r} has more than one package assignment.",
                *details,
            ))
        mapped.add(bit)

    for io_type, supply in (("PWR", "VDD"), ("GND", "VSS")):
        if not types[io_type]:
            issues.append(PadRingIssue("PAD_MISSING_POWER", "WARNING", f"The package has no {supply} ({io_type}) pad."))
    timing_inputs = mandatory_timing_ports(project)
    for port in project.top_ports.values():
        missing = [port_bit_ref((port.port_name, index)) for index in port_bits(port)
                   if (port.port_name, index) not in mapped]
        if missing:
            mandatory = port.port_name in timing_inputs
            code, severity = ("PAD_MISSING_TIMING_PAD", "ERROR") if mandatory else ("PAD_UNMAPPED_PORT", "WARNING")
            issues.append(PadRingIssue(code, severity, f"No pad assigned to {', '.join(missing)}."))

    severities = Counter(issue.severity for issue in issues)
    summary = {
        "total_pads": len(entries),
        "signal_pads": len(entries) - types["PWR"] - types["GND"],
        "power_pads": types["PWR"],
        "ground_pads": types["GND"],
        "errors": severities["ERROR"],
        "warnings": severities["WARNING"],
        "infos": severities["INFO"],
    }
    return IoPadRingReport(config.package_name, entries, sides, issues, summary)
