"""Resolve clock and reset domains and check crossings in the integration graph."""

import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Literal

from rtl_studio.core.connection_engine import ConnectionIndex
from rtl_studio.core.models import Net, NetType, PortDirection, make_inst_ref, parse_endpoint_ref
from rtl_studio.core.naming import classify_timing, endpoint_drives
from rtl_studio.core.project import Project
from rtl_studio.parser.domain_attrs import SPECIAL_DOMAINS, AttrDiagnostic, ResetPolarity, parse_file_domain_attrs


Classification = Literal["planned", "unplanned"]


@dataclass(frozen=True)
class CdcCrossing:
    source_endpoint: str
    target_endpoint: str
    source_domain: str
    target_domain: str
    net_id: str
    net_name: str
    conn_id: str
    rule_id: str = "CDC_CROSSING"
    suggestion: str = "Insert 2-FF synchronizer or Async FIFO"
    classification: Classification = "unplanned"
    cdc_kind: str | None = None
    reason: str = ""


@dataclass
class CdcReport:
    instance_domains: dict[str, list[str]] = field(default_factory=dict)
    crossings: list[CdcCrossing] = field(default_factory=list)
    port_clock_domains: dict[str, str] = field(default_factory=dict, compare=False)

    @property
    def instance_clock_domains(self) -> dict[str, list[str]]:
        return self.instance_domains

    @property
    def multi_clock_instances(self) -> dict[str, list[str]]:
        return {name: domains for name, domains in self.instance_domains.items() if len(domains) > 1}


@dataclass(frozen=True)
class ResetDomainInfo:
    name: str
    polarity: ResetPolarity


ResetDomain = ResetDomainInfo | Literal["none"]


@dataclass(frozen=True)
class RdcCrossing:
    net_name: str
    src_endpoint: str
    dst_endpoint: str
    src_reset_domain: ResetDomain
    dst_reset_domain: ResetDomain
    clock_domain: str
    classification: Classification = "unplanned"
    reason: str = ""
    waived: bool = False
    waiver_reason: str = ""
    net_id: str = ""


@dataclass
class DomainReport(CdcReport):
    instance_cdc_kinds: dict[str, str] = field(default_factory=dict)
    instance_reset_domains: dict[str, list[ResetDomain]] = field(default_factory=dict)
    port_reset_domains: dict[str, ResetDomain] = field(default_factory=dict)
    rdc_crossings: list[RdcCrossing] = field(default_factory=list)
    attr_diagnostics: list[AttrDiagnostic] = field(default_factory=list)

    @property
    def cdc_crossings(self) -> list[CdcCrossing]:
        return self.crossings


_BRIDGE = re.compile(r"sync|cdc|async_fifo|bridge", re.IGNORECASE)
_UNTIMED_DOMAINS = frozenset(SPECIAL_DOMAINS.values())


@lru_cache(maxsize=256)
def _cached_attrs(path: Path, mtime_ns: int):
    return parse_file_domain_attrs(path)


def _project_attrs(project):
    files = {}
    modules = {}
    for module in project.modules.values():
        if not module.source_file:
            continue
        path = Path(module.source_file).absolute()
        if path not in files:
            try:
                files[path] = _cached_attrs(path, path.stat().st_mtime_ns)
            except (OSError, UnicodeError):
                files[path] = {}
        if attrs := files[path].get(module.module_name):
            modules[module.module_name] = attrs
    return modules


def _clock_source_name(port_name):
    timing = classify_timing(port_name)
    if timing is None or timing.kind != "clock":
        return f"clk_{port_name.lower()}"
    if timing.domain == "default":
        return port_name.lower().replace("clock", "clk", 1)
    return f"clk_{timing.domain}"


@dataclass(frozen=True)
class _Link:
    source: str | None
    target: str
    conn_id: str
    net: Net | None
    invert: bool = False
    whole_signal: bool = True


def _links(project, index):
    represented = set()
    for connection in project.connections.values():
        net = project.nets.get(connection.net_id)
        if net is None or net.net_type == NetType.NORMAL:
            represented.add((connection.source, connection.destination))
            yield _Link(connection.source, connection.destination, connection.conn_id, net, connection.invert)
    for net in project.nets.values():
        if net.net_type == NetType.NORMAL and net.driver:
            for target in dict.fromkeys(net.sinks):
                if (net.driver, target) not in represented:
                    yield _Link(net.driver, target, "", net)
    for binding in project.concats.values():
        for source in dict.fromkeys(binding.sources):
            yield _Link(
                source, binding.target, f"concat:{binding.target}", index.driver_nets.get(source),
                whole_signal=len(binding.sources) == 1,
            )


def _root_names(roots, ports, kind):
    names = {
        ref: _clock_source_name(ports[ref].port_name) if kind == "clock" else ports[ref].port_name
        for ref in roots
    }
    counts = Counter(names.values())
    return {ref: ref if counts[name] > 1 else name for ref, name in names.items()}


def _single(values):
    return next(iter(values)) if len(values) == 1 else None


class _DomainAnalysis:
    def __init__(self, project, overrides):
        self.project = project
        self.overrides = overrides
        index = ConnectionIndex(project)
        self.ports = index.ports
        self.owners = {ref: parse_endpoint_ref(ref)[1] for ref in self.ports}
        attrs = _project_attrs(project)
        self.attrs = {}
        self.markers = {}
        self.bridges = set()
        for owner, instance in project.instances.items():
            module = attrs.get(instance.module_name)
            if module is not None:
                self.attrs.update((make_inst_ref(owner, port), attr) for port, attr in module.ports.items())
                if module.cdc_kind is not None:
                    self.markers[owner] = module.cdc_kind
            if _BRIDGE.search(instance.module_name):
                self.bridges.add(owner)
        self.report = DomainReport(instance_cdc_kinds=self.markers, attr_diagnostics=[
            diagnostic for module in attrs.values() for diagnostic in module.diagnostics
        ])
        self.links = list(_links(project, index))
        self.timing = {
            ref: signal for ref, port in self.ports.items()
            if (signal := classify_timing(port.port_name)) is not None
        }
        self.roles, self.explicit_roles, self.reset_polarities = self._port_roles()
        self.timing_sources = set()

    def _port_roles(self):
        references = defaultdict(set)
        polarities = defaultdict(set)
        for ref, attr in self.attrs.items():
            owner = self.owners.get(ref)
            if owner is None:
                continue
            if attr.clock is not None and attr.domain is None:
                references[make_inst_ref(owner, attr.clock)].add("clock")
            if attr.reset not in (None, "none"):
                reset_ref = make_inst_ref(owner, attr.reset)
                references[reset_ref].add("reset")
                polarities[reset_ref].add(attr.reset_polarity)

        explicit = {}
        for ref in self.ports:
            attr = self.attrs.get(ref)
            role = attr.role if attr and attr.role else _single(references.get(ref, ()))
            if role is not None:
                explicit[ref] = role

        roles = dict(explicit)
        for ref in self.ports:
            attr, timing = self.attrs.get(ref), self.timing.get(ref)
            if timing is not None and (attr is None or attr.domain is None):
                roles.setdefault(ref, timing.kind)
        return roles, explicit, polarities

    def _timing_domains(self, kind):
        inputs = defaultdict(list)
        for ref, port in self.ports.items():
            if (self.roles.get(ref) == kind and port.width == 1
                    and self.owners[ref] != "TOP" and port.direction == PortDirection.INPUT):
                inputs[self.owners[ref]].append(ref)
        input_refs = {ref for refs in inputs.values() for ref in refs}

        incoming = defaultdict(set)
        for link in self.links:
            if not link.whole_signal or link.target not in input_refs or link.source not in self.ports:
                continue
            port = self.ports[link.source]
            source_roles = self.explicit_roles if link.target in self.explicit_roles else self.roles
            if port.width == 1 and endpoint_drives(link.source, port) and source_roles.get(link.source, kind) == kind:
                incoming[link.target].add((link.source, link.invert if kind == "reset" else False))
        roots = {source for drivers in incoming.values() for source, _ in drivers}
        for ref, attr in self.attrs.items():
            if kind == "reset":
                port = attr.reset if attr.reset != "none" else None
            else:
                port = attr.clock if attr.domain is None else None
            if ref not in self.owners or port is None:
                continue
            root = make_inst_ref(self.owners[ref], port)
            root_port = self.ports.get(root)
            if root_port and root_port.width == 1 and self.roles.get(root) == kind and endpoint_drives(root, root_port):
                roots.add(root)
        self.timing_sources.update(roots)
        return inputs, incoming, _root_names(roots, self.ports, kind)

    def resolve_clocks(self):
        inputs, incoming, names = self._timing_domains("clock")
        domains = dict(names)
        for ref, drivers in incoming.items():
            if root := _single(drivers):
                domains[ref] = names[root[0]]

        self.inferred_clocks = {}
        for owner in self.project.instances:
            self.inferred_clocks[owner] = {domains[ref] for ref in inputs[owner] if ref in domains}
        timing_domains = dict(domains)
        for ref, attr in self.attrs.items():
            if ref not in self.owners:
                continue
            owner = self.owners[ref]
            if attr.domain is not None and ref not in self.roles:
                domains[ref] = attr.domain
            elif attr.clock is not None and attr.domain is None:
                local_clock = make_inst_ref(owner, attr.clock)
                if local_clock in timing_domains:
                    domains[ref] = timing_domains[local_clock]
                    self.inferred_clocks[owner].add(domains[ref])

        self.report.instance_domains = {
            owner: [self.overrides[owner]] if owner in self.overrides else sorted(clocks)
            for owner, clocks in self.inferred_clocks.items()
        }
        for ref, owner in self.owners.items():
            attr = self.attrs.get(ref)
            if owner != "TOP" and ref not in self.roles and (attr is None or attr.clock is None):
                domain = _single(self.report.instance_domains[owner])
                if domain is not None:
                    domains.setdefault(ref, domain)
        self.report.port_clock_domains = domains

    def _reset_polarity(self, local_ref, root):
        if explicit := _single(self.reset_polarities[local_ref]):
            return explicit
        for ref in (local_ref, root):
            timing = self.timing.get(ref)
            if timing is not None and timing.kind == "reset":
                return timing.polarity
        return "active_high"

    def resolve_resets(self):
        inputs, incoming, names = self._timing_domains("reset")

        def resolve(local_ref, polarity=None):
            driver = _single(incoming[local_ref]) if local_ref not in names else (local_ref, False)
            if driver is None:
                return None
            root, invert = driver
            active_low = (polarity or self._reset_polarity(local_ref, root)) == "active_low"
            return ResetDomainInfo(names[root], "active_low" if active_low != invert else "active_high")

        domains = {ref: domain for ref in names.keys() | incoming.keys() if (domain := resolve(ref)) is not None}
        inferred = {}
        fallback = {}
        for owner in self.project.instances:
            refs = inputs.get(owner, ())
            resolved = {domains[ref] for ref in refs if ref in domains}
            if not refs:
                fallback[owner] = "none"
            elif all(ref in domains for ref in refs):
                fallback[owner] = _single(resolved)
            inferred[owner] = resolved

        for ref, owner in self.owners.items():
            if owner == "TOP":
                continue
            attr = self.attrs.get(ref)
            clock = self.report.port_clock_domains.get(ref)
            if attr is not None and attr.reset is not None:
                domain = "none" if attr.reset == "none" else resolve(make_inst_ref(owner, attr.reset), attr.reset_polarity)
                if domain is not None:
                    domains[ref] = domain
                    inferred[owner].add(domain)
            elif ref not in self.roles and clock is not None and clock not in _UNTIMED_DOMAINS and fallback.get(owner) is not None:
                domains[ref] = fallback[owner]
                inferred[owner].add(domains[ref])

        self.report.port_reset_domains = domains
        self.report.instance_reset_domains = {
            owner: sorted(resets, key=lambda domain: (domain.name, domain.polarity) if domain != "none" else ("none", ""))
            for owner, resets in inferred.items()
        }

    def _inspect_cdc(self, link, source_owner, target_owner):
        source = self.report.port_clock_domains.get(link.source)
        target = self.report.port_clock_domains.get(link.target)
        attr = self.attrs.get(link.target)
        special = attr.domain if attr and attr.domain in {"async", "static"} else None
        if special is not None and target == special:
            clocks = self.report.instance_domains[target_owner]
            target = _single(clocks)
            if target is None and special == "async" and clocks and source not in clocks:
                target = "async"
            if special == "async" and source_owner == "TOP" and source is None:
                source = "async"
        source_marker, target_marker = self.markers.get(source_owner), self.markers.get(target_owner)
        if source is not None and source == target:
            # A dual-clock synchronizer's local side matches its neighbor.
            # Use the annotated clock/reset pair to identify its boundary.
            far_source = _single(set(self.report.instance_domains.get(source_owner, ())) - {source})
            far_target = _single(set(self.report.instance_domains.get(target_owner, ())) - {target})
            if source_marker in ("async_fifo", "handshake") and far_source is not None and self._sync_side(link.source):
                source = far_source
            elif target_marker in ("async_fifo", "handshake") and far_target is not None and self._sync_side(link.target):
                target = far_target
        if (source is None or target is None or source == target
                or source in {"static", "combinational"} or target == "combinational"):
            return
        if source_owner == "TOP" and special != "async":
            return

        kind = target_marker or source_marker
        reason = ""
        if special:
            kind = "async_port" if special == "async" else "static_port"
            reason = f"Sink port is explicitly annotated {special}"
        elif kind:
            reason = f"Crossing uses a module annotated as {kind}"
        else:
            explicit_clock = any(
                ref in self.attrs and self.attrs[ref].clock is not None for ref in (link.source, link.target)
            )
            if not explicit_clock and (
                source_owner in self.bridges or target_owner in self.bridges
                or {source, target} <= self.inferred_clocks[source_owner]
                or {source, target} <= self.inferred_clocks[target_owner]
            ):
                return
            if explicit_clock:
                reason = "Source and sink use different clock domains"

        self.report.crossings.append(CdcCrossing(
            link.source, link.target, source, target, link.net.net_id if link.net else "",
            link.net.net_name if link.net else "", link.conn_id,
            rule_id="CDC_PLANNED" if kind else "CDC_CROSSING",
            classification="planned" if kind else "unplanned", cdc_kind=kind, reason=reason,
        ))

    def _sync_side(self, endpoint):
        attr = self.attrs.get(endpoint)
        return bool(attr and attr.clock and attr.reset and
                    isinstance(self.report.port_reset_domains.get(endpoint), ResetDomainInfo))

    def _inspect_rdc(self, link, source_owner, target_owner):
        clock = self.report.port_clock_domains.get(link.source)
        target_clock = self.report.port_clock_domains.get(link.target)
        if clock is None or target_clock is None or {clock, target_clock} & _UNTIMED_DOMAINS:
            return
        source = self.report.port_reset_domains.get(link.source)
        target = self.report.port_reset_domains.get(link.target)
        if source is None or target is None or source == target:
            return

        port = self.ports[link.target].port_name
        waiver = self.project.find_waiver("RDC_CROSSING", target_owner, port)
        reset_sync = "reset_sync" in (self.markers.get(source_owner), self.markers.get(target_owner))
        if reset_sync:
            reason = "Crossing uses a module annotated as reset_sync"
        elif waiver:
            reason = "Crossing has an RDC waiver"
        else:
            reason = "Source and sink use different reset domains"
        self.report.rdc_crossings.append(RdcCrossing(
            link.net.net_name if link.net else "", link.source, link.target, source, target,
            clock if clock == target_clock else f"{clock} -> {target_clock}",
            "planned" if reset_sync or waiver else "unplanned", reason, bool(waiver),
            waiver.reason if waiver else "", link.net.net_id if link.net else "",
        ))

    def inspect_crossings(self):
        for link in self.links:
            if link.source not in self.ports or link.target not in self.ports:
                continue
            if ({link.source, link.target} & self.roles.keys()) or link.source in self.timing_sources:
                continue
            driver, sink = self.ports[link.source], self.ports[link.target]
            source_owner, target_owner = self.owners[link.source], self.owners[link.target]
            if target_owner == "TOP" or not endpoint_drives(link.source, driver) or sink.direction != PortDirection.INPUT:
                continue
            self._inspect_cdc(link, source_owner, target_owner)
            if source_owner != "TOP":
                self._inspect_rdc(link, source_owner, target_owner)


def analyze_clock_domains(project: Project, *, explicit_domains: Mapping[str, str] | None = None) -> CdcReport:
    """Report clock domains and crossings, retaining instance overrides for legacy callers."""
    report = analyze_domains(project, explicit_domains=explicit_domains)
    return CdcReport(report.instance_domains, report.crossings, report.port_clock_domains)


def analyze_domains(project: Project, *, explicit_domains: Mapping[str, str] | None = None) -> DomainReport:
    """Report resolved port and instance clocks and resets, crossings, and RTL diagnostics."""
    analysis = _DomainAnalysis(project, explicit_domains or {})
    analysis.resolve_clocks()
    analysis.resolve_resets()
    analysis.inspect_crossings()
    return analysis.report


def analyze_rdc(project: Project, *, explicit_domains: Mapping[str, str] | None = None) -> list[RdcCrossing]:
    """Report crossings between different reset domains."""
    return analyze_domains(project, explicit_domains=explicit_domains).rdc_crossings
