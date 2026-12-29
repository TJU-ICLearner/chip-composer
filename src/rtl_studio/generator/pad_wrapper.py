"""Export a structural SystemVerilog pad wrapper, pad models and package pinout."""

from __future__ import annotations

import csv
from collections import defaultdict
from html import escape
from io import StringIO
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING

from rtl_studio.core.io_pad_ring import (
    DEFAULT_PAD_CELLS,
    PAD_DIRECTIONS,
    SUPPLY_PAD_TYPES,
    IoPadEntry,
    IoPadRingConfig,
    IoPadRingReport,
    PortBit,
    mandatory_timing_ports,
    port_bit_suffix,
    port_bits,
    resolve_pad_port,
    validate_pad_ring,
)
from rtl_studio.core.models import PortDirection
from rtl_studio.core.naming import is_valid_identifier, sanitize_identifier

from .wrapper_gen import _top_name

if TYPE_CHECKING:
    from rtl_studio.core.project import Project

_PINOUT_FIELDS = (
    "pin_number", "side", "pad_name", "port_name", "io_type", "pad_cell", "drive_ma", "pull", "power_domain", "alt_funcs",
)


def generate_pad_cell_models() -> str:
    """Emit the generic logic-level pad library as a single SystemVerilog file."""
    return """\
// Generic ASIC I/O pad models. Drive, pull and pinmux settings are pinout metadata.
// This library intentionally defines several independent cell modules in one file.
/* verilator lint_off DECLFILENAME */
/* verilator lint_off MULTITOP */

module ASIC_PAD_IN (input wire PAD, output wire CORE);
  assign CORE = PAD;
endmodule

module ASIC_PAD_OUT (output wire PAD, input wire CORE);
  assign PAD = CORE;
endmodule

// The generic bidirectional cells attach to the same resolved net as the core
// pin. They leave that net available for the core or the external driver.
module ASIC_PAD_INOUT (inout wire PAD);
  assign PAD = 1'bz;
endmodule

module ASIC_PAD_ANA (inout wire PAD);
  assign PAD = 1'bz;
endmodule

// Supply cells expose package pins for the physical design. They have no
// digital load in this model.
module ASIC_PAD_VDD (input wire PAD);
  wire unused_pad = PAD;
endmodule

module ASIC_PAD_VSS (input wire PAD);
  wire unused_pad = PAD;
endmodule

/* verilator lint_on MULTITOP */
/* verilator lint_on DECLFILENAME */
"""


def _pinout_rows(pinout: IoPadRingConfig | IoPadRingReport):
    for entry in sorted(pinout.entries, key=lambda entry: entry.pin_number):
        yield (
            entry.pin_number, entry.side, entry.pad_name, entry.port_name or "", entry.io_type, entry.pad_cell,
            entry.drive_ma, entry.pull, entry.power_domain, ";".join(entry.alt_funcs),
        )


def generate_pinout_csv(pinout: IoPadRingConfig | IoPadRingReport) -> str:
    """Export the package pin assignments in pin-number order."""
    output = StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(_PINOUT_FIELDS)
    writer.writerows(_pinout_rows(pinout))
    return output.getvalue()


def _markdown_text(value: object) -> str:
    return escape(" ".join(str(value).splitlines()), quote=False).replace("\\", "&#92;").replace("|", "&#124;")


def generate_pinout_markdown(pinout: IoPadRingConfig | IoPadRingReport) -> str:
    """Export a Markdown pinout table, including optional alternate functions."""
    columns = ("Pin", "Side", "Pad name", "Port name", "I/O type", "Pad cell", "Drive (mA)", "Pull", "Power domain",
               "Alternate functions")
    lines = [f"# {_markdown_text(pinout.package_name)} Pinout", "", "| " + " | ".join(columns) + " |",
             "| " + " | ".join("---" for _ in columns) + " |"]
    lines.extend("| " + " | ".join(map(_markdown_text, row)) + " |" for row in _pinout_rows(pinout))
    return "\n".join([*lines, ""])


def _reserve_name(base_name: str, names: set[str]) -> str:
    name = base_name
    for suffix in count(2):
        if name not in names:
            names.add(name)
            return name
        name = f"{base_name}_{suffix}"


def _shares_core_net(entry: IoPadEntry) -> bool:
    return entry.io_type in ("INOUT", "ANALOG") and entry.pad_cell == DEFAULT_PAD_CELLS[entry.io_type]


def _bus_expr(bits: list[str]) -> str:
    return bits[0] if len(bits) == 1 else "{" + ", ".join(bits) + "}"


def _instance(module: str, name: str, bindings: list[tuple[str, str]]) -> str:
    ports = ",\n".join(f"    .{pin}({wire})" for pin, wire in bindings)
    return f"  {module} {name} (\n{ports}\n  );" if ports else f"  {module} {name} ();"


def generate_pad_wrapper(
    project: Project, config: IoPadRingConfig | None = None, *, top_wrapper_name: str | None = None,
    preview: bool = False, force: bool = False,
) -> tuple[str, str, IoPadRingReport]:
    """Return wrapper RTL, pinout CSV and the pad-ring report.

    A foundry replacement takes a package-side PAD and a core-side CORE, with
    the directions defined by the pad type. Supply cells only take PAD. Generic
    bidirectional cells share the external net with the core pin. The RTL preview
    exposes missing clock and reset ports as open connections and retains the
    original assignments in its report and pinout.
    """
    top = _top_name(project)
    wrapper = _top_name(project, top_wrapper_name or f"{top}_pad_top")
    if top == wrapper:
        raise ValueError("The pad wrapper and core module must have distinct names")
    report = validate_pad_ring(project, config)
    if report.summary["errors"] and not (preview or force):
        errors = ", ".join(f"{issue.code}: {issue.message}" for issue in report.issues if issue.severity == "ERROR")
        raise ValueError(f"Invalid pad ring: {errors}")
    timing_inputs = mandatory_timing_ports(project)
    names = {"u_core"}
    external_ports = []
    side_pads: dict[str, list[tuple[IoPadEntry, str, PortBit | None]]] = defaultdict(list)
    bit_pads: dict[PortBit, list[tuple[IoPadEntry, str]]] = defaultdict(list)

    for entry in report.entries:
        bit = resolve_pad_port(project, entry.port_name)
        if entry.io_type in SUPPLY_PAD_TYPES and entry.port_name is None:
            direction = PortDirection.INPUT
            suffix = sanitize_identifier(entry.pad_name.lower().removeprefix("pad_"))
        elif bit is not None and project.top_ports[bit[0]].direction == PAD_DIRECTIONS.get(entry.io_type):
            direction = project.top_ports[bit[0]].direction
            if bit in bit_pads and direction != PortDirection.OUTPUT:
                continue
            suffix = port_bit_suffix(bit)
        else:
            continue
        pin = _reserve_name(f"pad_{suffix}", names)
        external_ports.append(f"  {direction.lower()} wire {pin}")
        side_pads[entry.side].append((entry, pin, bit))
        if bit is not None:
            bit_pads[bit].append((entry, pin))

    core_wires: dict[PortBit, str] = {}
    wire_lines = []
    core_bindings = []
    for port in sorted(project.top_ports.values(), key=lambda port: port.order):
        connections = []
        for index in port_bits(port):
            bit = (port.port_name, index)
            pads = bit_pads[bit]
            shared_pin = next((pin for entry, pin in pads if _shares_core_net(entry)), None)
            if shared_pin is not None:
                signal = shared_pin
            elif not pads and port.direction == PortDirection.INPUT:
                signal = "" if port.port_name in timing_inputs else "1'b0"
            else:
                prefix = "core_" if pads else "unused_core_"
                signal = _reserve_name(prefix + port_bit_suffix(bit), names)
                wire_lines.append(f"  wire {signal};")
            connections.append(signal)
            core_wires[bit] = signal
        core_bindings.append((port.port_name, _bus_expr(connections)))

    parameters = [parameter for parameter in project.top_parameters if parameter.overridable]
    declaration = f"module {wrapper}"
    if parameters:
        declarations = []
        for parameter in parameters:
            default = f" = {parameter.default_value}" if parameter.has_default else ""
            declarations.append(f"  parameter {parameter.declaration or parameter.name}{default}")
        declaration += " #(\n" + ",\n".join(declarations) + "\n)"

    package = " ".join(report.package_name.splitlines())
    lines = [f"// {package} package pad ring for {top}"]
    if report.summary["errors"]:
        lines.append("// Preview with validation errors. See the pad-ring report.")
    if external_ports:
        lines.extend([f"{declaration} (", ",\n".join(external_ports), ");"])
    else:
        lines.append(f"{declaration} ();")
    if wire_lines:
        lines.extend(["", *wire_lines])
    for side in report.sides:
        lines.extend(["", f"  // {side} pins"])
        for entry, pin, bit in side_pads[side]:
            instance_name = entry.pad_name if is_valid_identifier(entry.pad_name) else sanitize_identifier(entry.pad_name)
            instance = _reserve_name(instance_name, names)
            bindings = f".PAD({pin})"
            if bit is not None and not _shares_core_net(entry):
                bindings += f", .CORE({core_wires[bit]})"
            lines.append(f"  {entry.pad_cell} {instance} ({bindings});  // Pin {entry.pin_number}")

    core = top
    if parameters:
        overrides = ",\n".join(f"    .{parameter.name}({parameter.name})" for parameter in parameters)
        core += " #(\n" + overrides + "\n  )"
    lines.extend(["", _instance(core, "u_core", core_bindings), "", "endmodule", ""])
    return "\n".join(lines), generate_pinout_csv(report), report


def write_pad_ring_pack(
    project: Project, output_dir: str | Path, config: IoPadRingConfig | None = None, *,
    preview: bool = False, force: bool = False,
) -> dict[str, Path]:
    """Write all four pad-ring artifacts and return their paths."""
    top = _top_name(project)
    wrapper, pinout_csv, report = generate_pad_wrapper(project, config, preview=preview, force=force)
    directory = Path(output_dir)
    paths = {
        "wrapper": directory / f"{top}_pad_top.sv",
        "pad_cells": directory / "asic_io_pads.sv",
        "pinout_csv": directory / f"{top}_pinout.csv",
        "pinout_md": directory / f"{top}_pinout.md",
    }
    contents = (wrapper, generate_pad_cell_models(), pinout_csv, generate_pinout_markdown(report))
    directory.mkdir(parents=True, exist_ok=True)
    for path, content in zip(paths.values(), contents, strict=True):
        path.write_text(content, encoding="utf-8", newline="\n")
    return paths
