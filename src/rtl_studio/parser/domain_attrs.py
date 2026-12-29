"""Read Chip Composer domain annotations from IEEE Verilog attribute instances."""

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pyslang import SourceManager, parsing, syntax

from .slang_parser import _preprocess_options


ResetPolarity = Literal["active_low", "active_high"]
SPECIAL_DOMAINS = {
    "async": "async", "static": "static", "combinational": "combinational", "comb": "combinational",
}
_ROLES = {"clk": "clock", "clock": "clock", "rst": "reset", "reset": "reset"}
_CDC_KINDS = {"async_fifo", "2ff_sync", "handshake", "pulse", "reset_sync", "custom"}
_ALIASES = {
    f"{prefix}_{key}": key
    for prefix in ("chip", "soc", "airtl")
    for key in ("clk", "rstn", "rst", "domain", "role", "cdc", "pwr")
}
_ALIASES.update({"airtl_clock": "clk", "airtl_reset": "rst", "chip_power_domain": "pwr"})


@dataclass(frozen=True)
class PortDomainAttr:
    clock: str | None = None
    reset: str | None = None
    reset_polarity: ResetPolarity | None = None
    domain: str | None = None
    role: Literal["clock", "reset"] | None = None
    power_domain: str | None = None


@dataclass(frozen=True)
class AttrDiagnostic:
    code: str
    message: str
    module_name: str
    port_name: str | None = None
    attribute: str = ""
    line: int = 0


@dataclass
class ModuleDomainAttrs:
    module_name: str
    ports: dict[str, PortDomainAttr] = field(default_factory=dict)
    cdc_kind: str | None = None
    diagnostics: list[AttrDiagnostic] = field(default_factory=list)


def _port_attributes(module):
    ports = module.header.ports
    if isinstance(ports, syntax.AnsiPortListSyntax):
        for port in ports.ports:
            if isinstance(port, syntax.ImplicitAnsiPortSyntax):
                yield port.declarator.name.valueText, port.attributes
            elif isinstance(port, syntax.ExplicitAnsiPortSyntax):
                yield port.name.valueText, port.attributes
    elif isinstance(ports, syntax.NonAnsiPortListSyntax):
        # Legacy Verilog puts attributes on declarations in the module body.
        for member in module.members:
            if isinstance(member, syntax.PortDeclarationSyntax):
                for declarator in member.declarators:
                    if isinstance(declarator, syntax.DeclaratorSyntax):
                        yield declarator.name.valueText, member.attributes


def _normalize(key, value, ports):
    if key == "clk":
        if special := SPECIAL_DOMAINS.get(value.lower()):
            return special
        if value not in ports:
            raise ValueError(f"Clock reference {value!r} is not a declared port")
        return value
    if key in {"rst", "rstn"}:
        if value.lower() == "none":
            return "none", None
        low = key == "rstn" or value.startswith(("!", "~"))
        name = value[1:].strip() if key == "rst" and low else value
        if name not in ports:
            raise ValueError(f"Reset reference {name!r} is not a declared port")
        return name, "active_low" if low else "active_high"
    if key == "domain" and value.lower() in SPECIAL_DOMAINS:
        return SPECIAL_DOMAINS[value.lower()]
    if key == "role" and value.lower() in _ROLES:
        return _ROLES[value.lower()]
    if key == "cdc" and value.lower() in _CDC_KINDS:
        return value.lower()
    if key == "pwr":
        return value
    raise ValueError(f"Unsupported {key} value {value!r}")


def _read_attributes(attributes, result, port_name, ports, manager):
    entries = defaultdict(list)
    for instance in attributes:
        for spec in instance.specs:
            if not isinstance(spec, syntax.AttributeSpecSyntax):
                continue
            name = spec.name.valueText
            key = _ALIASES.get(name)
            if key is not None and (key == "cdc") == (port_name is None):
                entries["reset" if key in {"rst", "rstn"} else key].append((key, spec))

    def diagnose(code, message, spec):
        line = manager.getLineNumber(spec.name.location)
        result.diagnostics.append(AttrDiagnostic(
            code, message, result.module_name, port_name, spec.name.valueText, line,
        ))

    values = {}
    for group, items in entries.items():
        normalized = set()
        for key, spec in items:
            expr = spec.value.expr if spec.value is not None else None
            literal = expr.literal if isinstance(expr, syntax.LiteralExpressionSyntax) else None
            if literal is None or literal.kind != parsing.TokenKind.StringLiteral:
                diagnose("INVALID_VALUE", "Expected a non-empty string attribute value", spec)
                continue
            value = literal.valueText.strip()
            if not value:
                diagnose("EMPTY_VALUE", "Attribute value is empty", spec)
                continue
            try:
                normalized.add(_normalize(key, value, ports))
            except ValueError as error:
                code = "INVALID_PORT_REFERENCE" if key in {"clk", "rst", "rstn"} else "INVALID_VALUE"
                diagnose(code, str(error), spec)
        if len(normalized) > 1 or len({key for key, _ in items}) > 1:
            names = ", ".join(dict.fromkeys(spec.name.valueText for _, spec in items))
            diagnose("CONFLICTING_ATTRIBUTES", f"Conflicting attributes: {names}", items[-1][1])
        elif normalized:
            values[group] = normalized.pop()
    return values


def parse_module_domain_attrs(
    source_text: str, module_name: str | None = None, *, include_paths=None, defines=None,
) -> dict[str, ModuleDomainAttrs]:
    """Parse module and port attributes without elaborating the RTL or its types."""
    options = _preprocess_options((), include_paths or (), defines or ())
    return _extract_domain_attrs(syntax.SyntaxTree.fromText(source_text, SourceManager(), options=options), module_name)


def _extract_domain_attrs(tree, module_name=None):
    results = {}

    def parse_module(module):
        name = module.header.name.valueText
        if not name or (module_name is not None and module_name != name):
            return
        result = ModuleDomainAttrs(name)
        ports = defaultdict(list)
        for port, attributes in _port_attributes(module):
            if port:
                ports[port].extend(attributes)
        result.cdc_kind = _read_attributes(module.attributes, result, None, ports, tree.sourceManager).get("cdc")
        for port, attributes in ports.items():
            values = _read_attributes(attributes, result, port, ports, tree.sourceManager)
            if not values:
                continue
            reset, polarity = values.get("reset", (None, None))
            clock = values.get("clk")
            domain = values.get("domain")
            if clock in SPECIAL_DOMAINS.values():
                domain = domain or clock
                clock = None
            result.ports[port] = PortDomainAttr(clock, reset, polarity, domain, values.get("role"), values.get("pwr"))
        results[name] = result

    tree.root.visit(lookup_table={syntax.SyntaxKind.ModuleDeclaration: parse_module})
    return results


def parse_file_domain_attrs(path: str | Path, *, include_paths=None, defines=None) -> dict[str, ModuleDomainAttrs]:
    """Read domain annotations in a Verilog or SystemVerilog source file."""
    path = str(Path(path).resolve())
    options = _preprocess_options((path,), include_paths or (), defines or ())
    return _extract_domain_attrs(syntax.SyntaxTree.fromFile(path, SourceManager(), options))
