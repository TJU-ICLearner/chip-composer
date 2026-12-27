"""Check isolation and level shifting on directional nets between IPs."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from math import isfinite
from pathlib import Path
from typing import Literal, Self

from pyslang import parsing, syntax

from rtl_studio.core.models import NetType
from rtl_studio.core.project import Project
from rtl_studio.parser.domain_attrs import _port_attributes


@dataclass
class PowerDomainSpec:
    name: str
    voltage: float = 0.8
    always_on: bool = False
    instances: list[str] = field(default_factory=list)
    description: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping) -> Self:
        values = dict(data)
        if "voltage" in values:
            values["voltage"] = float(values["voltage"])
            if not isfinite(values["voltage"]):
                raise ValueError("Power domain voltage must be finite")
        if "always_on" in values:
            token = str(values["always_on"]).lower()
            if token not in {"true", "false"}:
                raise ValueError("Power domain always_on must be true or false")
            values["always_on"] = token == "true"
        if "instances" in values:
            instances = values["instances"]
            if not isinstance(instances, list) or any(not isinstance(name, str) for name in instances):
                raise ValueError("Power domain instances must be a list of names")
            values["instances"] = instances.copy()
        return cls(**values)


@dataclass
class PowerCrossing:
    net_name: str
    src_endpoint: str
    dst_endpoint: str
    src_domain: str
    dst_domain: str
    src_voltage: float
    dst_voltage: float
    needs_iso: bool
    needs_ls: bool
    protected_kind: str | None = None
    classification: Literal["protected", "unprotected"] = "unprotected"
    reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping) -> Self:
        return cls(**data)


@dataclass
class PowerDomainReport:
    domains: list[PowerDomainSpec]
    instance_domains: dict[str, str]
    crossings: list[PowerCrossing]
    issues: list[dict]
    summary: dict[str, int]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping) -> Self:
        return cls(
            [PowerDomainSpec.from_dict(item) for item in data["domains"]],
            dict(data["instance_domains"]),
            [PowerCrossing.from_dict(item) for item in data["crossings"]],
            [dict(issue) for issue in data["issues"]],
            dict(data["summary"]),
        )


_DOMAIN_ATTRIBUTES = ("chip_pwr", "chip_power_domain", "soc_pwr")
_PROTECTION_ATTRIBUTES = {"chip_iso", "chip_level_shift"}
_POWER_ATTRIBUTES = set(_DOMAIN_ATTRIBUTES) | _PROTECTION_ATTRIBUTES
_DEFAULT_DOMAIN = "PD_DEFAULT"
_VOLTAGE_TOLERANCE = Decimal("0.001")


def _read_attributes(attributes) -> dict[str, str]:
    values = {}
    for instance in attributes:
        for spec in instance.specs:
            if not isinstance(spec, syntax.AttributeSpecSyntax) or spec.name.valueText not in _POWER_ATTRIBUTES:
                continue
            expr = spec.value.expr if spec.value is not None else None
            if isinstance(expr, syntax.LiteralExpressionSyntax) and expr.literal.kind == parsing.TokenKind.StringLiteral:
                if value := expr.literal.valueText.strip():
                    values[spec.name.valueText] = value
            elif spec.value is None and spec.name.valueText in _PROTECTION_ATTRIBUTES:
                values[spec.name.valueText] = "true"
    return values


@dataclass
class _ModulePowerAttrs:
    domain: str | None
    protection: set[str]
    port_protection: dict[str, set[str]]


def _read_source(path: Path) -> dict[str, _ModulePowerAttrs]:
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {}
    if not any(name in source for name in _POWER_ATTRIBUTES):
        return {}
    modules = {}

    def parse_module(module):
        attrs = _read_attributes(module.attributes)
        port_protection = {}
        for name, attributes in _port_attributes(module):
            if protection := _PROTECTION_ATTRIBUTES.intersection(_read_attributes(attributes)):
                port_protection.setdefault(name, set()).update(protection)
        modules[module.header.name.valueText] = _ModulePowerAttrs(
            next((attrs[key] for key in _DOMAIN_ATTRIBUTES if key in attrs), None),
            _PROTECTION_ATTRIBUTES.intersection(attrs),
            port_protection,
        )

    tree = syntax.SyntaxTree.fromText(source)
    tree.root.visit(lookup_table={syntax.SyntaxKind.ModuleDeclaration: parse_module})
    return modules


def _instance_attrs(project: Project) -> dict[str, _ModulePowerAttrs]:
    sources = {}
    result = {}
    for name, instance in project.instances.items():
        module = project.modules.get(instance.module_name)
        if not module or not module.source_file:
            continue
        path = Path(module.source_file)
        if not path.is_absolute() and project.path is not None:
            path = Path(project.path).parent / path
        if path not in sources:
            sources[path] = _read_source(path)
        if attrs := sources[path].get(instance.module_name):
            result[name] = attrs
    return result


def _manifest_specs(project: Project) -> list[PowerDomainSpec]:
    raw = getattr(project, "power_domains", None)
    if raw is None and project.path is not None and str(project.path).endswith((".chip.yaml", ".stitch.yaml")):
        # The manifest loader can populate power_domains directly when it
        # carries this section as part of the editable project model.
        from rtl_studio.server.yaml_spec import _Document

        try:
            source = Path(project.path).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return []
        raw = _Document(source).get("power_domains")
    if raw is None or raw == "":
        return []
    if isinstance(raw, Mapping):
        return [PowerDomainSpec.from_dict({**(fields or {}), "name": name}) for name, fields in raw.items()]
    if isinstance(raw, list):
        return [
            spec if isinstance(spec, PowerDomainSpec) else PowerDomainSpec.from_dict(spec)
            for spec in raw
        ]
    raise ValueError("power_domains must be a sequence of specs or a mapping by name")


def _resolve_domains(project, attrs, domain_specs):
    specs = [*_manifest_specs(project), *(domain_specs or [])]
    domains = {spec.name: replace(spec, instances=[]) for spec in specs}
    assigned = {instance: spec.name for spec in specs for instance in spec.instances}
    for attr in attrs.values():
        if attr.domain is not None:
            domains.setdefault(attr.domain, PowerDomainSpec(attr.domain))

    instance_domains = {}
    if domains:
        for instance in project.instances:
            attr = attrs.get(instance)
            domain = assigned.get(instance) or (attr.domain if attr else None) or _DEFAULT_DOMAIN
            if domain not in domains:
                domains[domain] = PowerDomainSpec(domain)
            domains[domain].instances.append(instance)
            instance_domains[instance] = domain
    return domains, instance_domains


def _endpoint_protection(attrs, owner, port) -> set[str]:
    annotation = attrs.get(owner)
    if annotation is None:
        return set()
    return annotation.protection.union(annotation.port_protection.get(port, ()))


def _check_crossing(net_name, source, target, src, dst, protection):
    needs_iso = not src.always_on
    # Compare nominal decimal voltages so a difference of exactly 1 mV
    # does not depend on floating-point rounding.
    needs_ls = abs(Decimal(str(src.voltage)) - Decimal(str(dst.voltage))) > _VOLTAGE_TOLERANCE
    requirements = (
        (needs_iso, "chip_iso", "isolation", "PWR_MISSING_ISOLATION", "Isolation required from a switchable domain"),
        (needs_ls, "chip_level_shift", "level_shifter", "PWR_LEVEL_SHIFTER_NEEDED",
         f"Level shifting required from {src.voltage:g} V to {dst.voltage:g} V"),
    )
    covered = []
    missing = []
    for needed, marker, kind, code, message in requirements:
        if needed:
            if marker in protection:
                covered.append(kind)
            else:
                missing.append((code, message))
    reason = ", ".join(message for _, message in missing)
    classification = "unprotected"
    if covered and not missing:
        classification = "protected"
        reason = f"Endpoint attributes cover {', '.join(covered).replace('_', ' ')}"
    elif not missing:
        reason = "No isolation or level shifting required"

    crossing = PowerCrossing(
        net_name, source, target, src.name, dst.name, src.voltage, dst.voltage,
        needs_iso, needs_ls, "+".join(covered) or None, classification, reason,
    )
    location = {"net_name": net_name, "src_endpoint": source, "dst_endpoint": target}
    issues = [{"code": code, "severity": "WARNING", "message": message, **location} for code, message in missing]
    if classification == "protected":
        issues.append({"code": "PWR_CROSSING_PROTECTED", "severity": "INFO", "message": reason, **location})
    return crossing, issues


def analyze_power_domains(
    project: Project, domain_specs: list[PowerDomainSpec] | None = None,
) -> PowerDomainReport:
    """Resolve IP assignments and check each sink of each directional net.

    Explicit specs override manifest metadata and assignments. Instance
    assignments in either source take precedence over the module annotation.
    """
    attrs = _instance_attrs(project)
    domains, instance_domains = _resolve_domains(project, attrs, domain_specs)
    crossings = []
    issues = []
    if instance_domains:
        for net in project.nets.values():
            if net.net_type != NetType.NORMAL or not net.driver:
                continue
            src_owner, _, src_port = net.driver.partition(".")
            src_domain = instance_domains.get(src_owner)
            if src_domain is None:
                continue
            source_protection = _endpoint_protection(attrs, src_owner, src_port)
            for sink in dict.fromkeys(net.sinks):
                dst_owner, _, dst_port = sink.partition(".")
                dst_domain = instance_domains.get(dst_owner)
                if dst_domain is None or src_domain == dst_domain:
                    continue
                protection = source_protection | _endpoint_protection(attrs, dst_owner, dst_port)
                crossing, findings = _check_crossing(
                    net.net_name, net.driver, sink, domains[src_domain], domains[dst_domain], protection,
                )
                crossings.append(crossing)
                issues.extend(findings)

    classes = Counter(crossing.classification for crossing in crossings)
    severity = Counter(issue["severity"] for issue in issues)
    summary = {
        "domains": len(domains), "instances": len(instance_domains), "crossings": len(crossings),
        "protected": classes["protected"], "unprotected": classes["unprotected"],
        "warnings": severity["WARNING"], "infos": severity["INFO"],
    }
    return PowerDomainReport(list(domains.values()), instance_domains, crossings, issues, summary)
