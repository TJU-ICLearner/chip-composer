"""Resolve clock and reset domains and check crossings in the integration graph."""

import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pyslang import SourceManager, syntax

from rtl_studio.core.connection_engine import ConnectionIndex
from rtl_studio.core.models import Net, NetType, PortDirection, make_inst_ref, make_top_ref, parse_endpoint_ref
from rtl_studio.core.naming import TimingSignal, classify_timing, endpoint_drives, project_preprocessor
from rtl_studio.core.project import Project
from rtl_studio.core.sv_interface import valid_interface_bindings
from rtl_studio.parser.domain_attrs import (
    SPECIAL_DOMAINS, AttrDiagnostic, ModuleDomainAttrs, PortDomainAttr, ResetPolarity,
    _port_attributes, _read_attributes,
)
from rtl_studio.parser.slang_parser import _preprocess_options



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


_SYNC_NAMES = {
    "async_fifo": r"async_fifo",
    "handshake": r"handshake_sync|cdc_handshake|sync_handshake",
    "pulse": r"pulse_sync(?:hronizer)?|sync_pulse",
    "2ff_sync": r"sync_?2ff|2ff_sync|sync_2flop|bit_sync|cdc_sync",
    "reset_sync": r"(?:rst|reset)_?sync(?:hronizer)?",
}
_BARE_ROLES = {
    f"{prefix}_{suffix}": role
    for prefix in ("chip", "soc", "airtl")
    for suffix, role in (("clk", "clock"), ("rst", "reset"), ("rstn", "reset"))
}
_UNTIMED_DOMAINS = frozenset(SPECIAL_DOMAINS.values())


@dataclass
class _ModuleTiming(ModuleDomainAttrs):
    rtl: dict[str, TimingSignal] = field(default_factory=dict)
    reset_clocks: dict[str, set[str]] = field(default_factory=dict)
    data_clocks: dict[str, set[str]] = field(default_factory=dict)


def _timing_evidence(module, result):
    clues = defaultdict(set)

    def inspect(block):
        statement = block.statement
        if not isinstance(statement, syntax.TimingControlStatementSyntax):
            return
        events = {}

        def edge(event):
            if event.edge.valueText in {"posedge", "negedge"} and isinstance(event.expr, syntax.IdentifierNameSyntax):
                events[event.expr.identifier.valueText] = event.edge.valueText

        statement.timingControl.visit(lookup_table={syntax.SyntaxKind.SignalEventExpression: edge})
        if not events:
            return
        body = statement.statement
        while isinstance(body, syntax.BlockStatementSyntax) and body.items:
            body = body.items[0]
        resets = {}
        if isinstance(body, syntax.ConditionalStatementSyntax):
            predicate = re.fullmatch(r"([!~]?)\s*([A-Za-z_$][\w$]*)", str(body.predicate).strip())
            if predicate:
                low, pin = predicate.groups()
                named = classify_timing(pin)
                if (pin in events and len(events) > 1) or (named and named.kind == "reset"):
                    resets[pin] = ("active_low" if low else "active_high",
                                   "asynchronous" if pin in events else "synchronous")
        for pin, edge_kind in events.items():
            named = classify_timing(pin)
            if len(events) > 1 and named and named.kind == "reset":
                resets.setdefault(pin, ("active_low" if edge_kind == "negedge" else "active_high", "asynchronous"))
        clocks = set(events) - resets.keys()
        if len(clocks) == 1:
            clock = next(iter(clocks))
            clues[clock].add(("clock", "", ""))

            def record_data(reference):
                result.data_clocks.setdefault(reference.identifier.valueText, set()).add(clock)

            statement.statement.visit(lookup_table={syntax.SyntaxKind.IdentifierName: record_data})
            for pin, (polarity, synchronization) in resets.items():
                clues[pin].add(("reset", polarity, synchronization))
                result.reset_clocks.setdefault(pin, set()).add(clock)

    module.visit(lookup_table={
        kind: inspect for kind in (syntax.SyntaxKind.AlwaysBlock, syntax.SyntaxKind.AlwaysFFBlock)
    })
    for pin, values in clues.items():
        if len(values) == 1:
            kind, polarity, synchronization = next(iter(values))
            named = classify_timing(pin)
            result.rtl[pin] = TimingSignal(
                kind, named.domain if named and named.kind == kind else "default", polarity, synchronization,
            )


def _bare_markers(attributes):
    return {
        spec.name.valueText for attribute in attributes for spec in attribute.specs
        if isinstance(spec, syntax.AttributeSpecSyntax) and spec.value is None
    }


def _parse_attrs(path, source, includes, defines):
    manager = SourceManager()
    options = _preprocess_options([path], includes, defines)
    tree = syntax.SyntaxTree.fromText(source.decode("utf-8"), manager, path=str(path), options=options)
    results = {}

    def parse(module):
        name = module.header.name.valueText
        result = _ModuleTiming(name)
        ports = defaultdict(list)
        for pin, attributes in _port_attributes(module):
            ports[pin].extend(attributes)
        result.cdc_kind = _read_attributes(module.attributes, result, None, ports, manager).get("cdc")
        if "chip_cdc" in _bare_markers(module.attributes):
            result.cdc_kind = result.cdc_kind or "custom"
            result.diagnostics = [d for d in result.diagnostics if d.attribute != "chip_cdc"]
        for pin, attributes in ports.items():
            values = _read_attributes(attributes, result, pin, ports, manager)
            reset, polarity = values.get("reset", (None, None))
            clock, domain, role = (values.get(key) for key in ("clk", "domain", "role"))
            if clock in SPECIAL_DOMAINS.values():
                domain, clock = domain or clock, None
            bare = _bare_markers(attributes) & _BARE_ROLES.keys()
            for marker in sorted(bare):
                role = role or _BARE_ROLES[marker]
                if role == _BARE_ROLES[marker] == "reset" and reset is None:
                    reset, polarity = pin, "active_low" if marker.endswith("rstn") else "active_high"
            result.diagnostics = [d for d in result.diagnostics if d.port_name != pin or d.attribute not in bare]
            if any((clock, reset, domain, role)):
                result.ports[pin] = PortDomainAttr(clock, reset, polarity, domain, role)
        _timing_evidence(module, result)
        results[name] = result

    tree.root.visit(lookup_table={syntax.SyntaxKind.ModuleDeclaration: parse})
    return results


@lru_cache(maxsize=256)
def _cached_attrs(path, content_hash, source, includes, defines):
    return _parse_attrs(path, source, includes, defines)


def _project_attrs(project):
    files = {}
    modules = {}
    includes, defines = project_preprocessor(project)
    project_path = getattr(project, "path", None)
    base = Path(project_path).parent if project_path else Path.cwd()
    for module in project.modules.values():
        if not module.source_file:
            continue
        path = (base / module.source_file).absolute()
        if path not in files:
            try:
                source = path.read_bytes()
                # An included file can change independently of the module source.
                if b"`include" in source or any("`include" in define for define in defines):
                    files[path] = _parse_attrs(path, source, includes, defines)
                else:
                    files[path] = _cached_attrs(path, sha256(source).digest(), source, includes, defines)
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
    bidirectional: bool = False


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
        binding_id = f"concat:{binding.target}"
        for term in dict.fromkeys(binding.terms):
            net = index.driver_nets.get(term.source)
            yield _Link(
                term.source, binding.target, binding_id, net,
                invert=term.invert, whole_signal=len(binding.sources) == 1,
            )
    for net in project.nets.values():
        if net.net_type == NetType.INOUT:
            members = list(dict.fromkeys(net.inout_members))
            for source in members:
                for target in members:
                    if source != target:
                        yield _Link(source, target, "", net, whole_signal=False, bidirectional=True)
    for binding in valid_interface_bindings(project):
        net = Net(binding.binding_id, binding.instance_name)
        for source, target in ((binding.source, binding.destination), (binding.destination, binding.source)):
            yield _Link(source, target, binding.binding_id, net, whole_signal=False, bidirectional=True)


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
        self.named_syncs = set()
        self.reset_clocks = defaultdict(set)
        self.rtl_timing = {}
        self.rtl_data_clocks = {}
        for owner, instance in project.instances.items():
            if module := attrs.get(instance.module_name):
                self._load_module(owner, module)
            if owner not in self.markers:
                for kind, pattern in _SYNC_NAMES.items():
                    if re.search(rf"(?:^|_)(?:{pattern})(?:_\d+|_|$)", instance.module_name, re.I):
                        self.markers[owner] = kind
                        self.named_syncs.add(owner)
                        break
        if top := attrs.get(project.settings.top_module_name):
            self._load_module("TOP", top)
        self.report = DomainReport(instance_cdc_kinds=self.markers, attr_diagnostics=[
            diagnostic for module in attrs.values() for diagnostic in module.diagnostics
        ])
        self.links = list(_links(project, index))
        self.roles, self.reset_polarities = self._port_roles()
        self.sync_clocks = {}
        self._resolve_sync_sides()
        self.timing_sources = set()

    def _local_ref(self, owner, port):
        return make_top_ref(port) if owner == "TOP" else make_inst_ref(owner, port)

    def _load_module(self, owner, module):
        self.attrs.update((self._local_ref(owner, pin), attr) for pin, attr in module.ports.items())
        self.rtl_timing.update((self._local_ref(owner, pin), timing) for pin, timing in module.rtl.items())
        for port, clocks in module.data_clocks.items():
            if len(clocks) == 1:
                self.rtl_data_clocks[self._local_ref(owner, port)] = self._local_ref(owner, next(iter(clocks)))
        for reset, clocks in module.reset_clocks.items():
            self.reset_clocks[self._local_ref(owner, reset)].update(self._local_ref(owner, clock) for clock in clocks)
        if owner != "TOP" and module.cdc_kind:
            self.markers[owner] = module.cdc_kind

    def _resolve_sync_sides(self):
        for owner, kind in self.markers.items():
            if kind == "reset_sync":
                continue
            for source, target in (("src", "dst"), ("wr", "rd"), ("w", "r")):
                clocks = [make_inst_ref(owner, f"{side}_clk") for side in (source, target)]
                if not all(self.roles.get(clock) == "clock" for clock in clocks):
                    continue
                for port in self.project.instances[owner].resolved_ports:
                    ref = make_inst_ref(owner, port.port_name)
                    stem = port.port_name.split("_", 1)[0]
                    if stem in (source, target):
                        clock = clocks[stem == target]
                    elif kind in {"pulse", "2ff_sync", "handshake", "async_fifo"}:
                        clock = clocks[port.direction == PortDirection.OUTPUT]
                    else:
                        continue
                    self.sync_clocks[ref] = clock
                    if self.roles.get(ref) == "reset" and stem in (source, target):
                        self.reset_clocks[ref].add(clock)
                break

    def _port_roles(self):
        references = defaultdict(set)
        polarities = defaultdict(set)
        for ref, attr in self.attrs.items():
            _, owner, _ = parse_endpoint_ref(ref)
            if attr.clock is not None and attr.domain is None:
                references[self._local_ref(owner, attr.clock)].add("clock")
            if attr.reset not in (None, "none"):
                reset_ref = self._local_ref(owner, attr.reset)
                references[reset_ref].add("reset")
                if attr.reset_polarity:
                    polarities[reset_ref].add(attr.reset_polarity)
                if attr.clock and attr.domain is None:
                    self.reset_clocks[reset_ref].add(self._local_ref(owner, attr.clock))

        explicit = {}
        for ref in self.ports:
            attr = self.attrs.get(ref)
            role = attr.role if attr and attr.role else _single(references.get(ref, ()))
            if role is not None:
                explicit[ref] = role

        self.timing = {}
        for ref, port in self.ports.items():
            attr = self.attrs.get(ref)
            named = classify_timing(port.port_name)
            rtl = self.rtl_timing.get(ref)
            marker = None
            if role := explicit.get(ref):
                polarity = _single(polarities[ref]) or next(
                    (item.polarity for item in (rtl, named) if item and item.kind == role), ""
                )
                marker = TimingSignal(role, named.domain if named and named.kind == role else "default", polarity)
            if (marker or attr is None or attr.domain is None) and port.width == 1:
                if timing := classify_timing(port.port_name, explicit=marker, rtl=rtl):
                    self.timing[ref] = timing
        return {ref: timing.kind for ref, timing in self.timing.items()}, polarities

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
            if port.width == 1 and endpoint_drives(link.source, port) and self.roles.get(link.source, kind) == kind:
                incoming[link.target].add((link.source, link.invert if kind == "reset" else False))
        roots = {source for drivers in incoming.values() for source, _ in drivers}
        for ref, attr in self.attrs.items():
            if kind == "reset":
                port = attr.reset if attr.reset != "none" else None
            else:
                port = attr.clock if attr.domain is None else None
            if ref not in self.owners or port is None:
                continue
            root = self._local_ref(self.owners[ref], port)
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
                local_clock = self._local_ref(owner, attr.clock)
                if local_clock in timing_domains:
                    domains[ref] = timing_domains[local_clock]
                    if owner != "TOP":
                        self.inferred_clocks[owner].add(domains[ref])

        self.report.instance_domains = {
            owner: [self.overrides[owner]] if owner in self.overrides else sorted(clocks)
            for owner, clocks in self.inferred_clocks.items()
        }
        for ref, owner in self.owners.items():
            attr = self.attrs.get(ref)
            if owner != "TOP" and ref not in self.roles and (attr is None or attr.clock is None):
                domain = _single(self.report.instance_domains[owner])
                if owner not in self.overrides and domain is None:
                    clock_pin = self.sync_clocks.get(ref) or self.rtl_data_clocks.get(ref)
                    domain = domains.get(clock_pin)
                if domain is not None:
                    domains.setdefault(ref, domain)
        self.report.port_clock_domains = domains

    def _reset_polarity(self, local_ref, root):
        if explicit := _single(self.reset_polarities[local_ref]):
            return explicit
        for ref in (local_ref, root):
            timing = self.timing.get(ref)
            if timing is not None and timing.kind == "reset":
                return timing.polarity or "active_high"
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
            elif ref not in self.roles and clock is not None and clock not in _UNTIMED_DOMAINS:
                side_clock = self.sync_clocks.get(ref) or self.rtl_data_clocks.get(ref)
                matching = [reset for reset in inputs[owner] if side_clock and side_clock in self.reset_clocks[reset]]
                domain = domains.get(_single(matching), fallback.get(owner))
                if domain is not None:
                    domains[ref] = domain
                    inferred[owner].add(domain)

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
        dual_kinds = {"async_fifo", "handshake", "pulse", "2ff_sync", "custom"}
        if source is not None and source == target:
            # A dual-clock synchronizer's local side matches its neighbor.
            # Use the annotated clock/reset pair to identify its boundary.
            far_source = _single(set(self.report.instance_domains.get(source_owner, ())) - {source})
            far_target = _single(set(self.report.instance_domains.get(target_owner, ())) - {target})
            if source_marker in dual_kinds and far_source is not None and self._sync_side(link.source):
                source = far_source
            elif target_marker in dual_kinds and far_target is not None and self._sync_side(link.target):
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
            reason = (f"Crossing uses recognized synchronizer {kind}"
                      if source_owner in self.named_syncs or target_owner in self.named_syncs
                      else f"Crossing uses a module annotated as {kind}")
        elif any(ref in self.attrs and self.attrs[ref].clock is not None for ref in (link.source, link.target)):
            reason = "Source and sink use different clock domains"

        suggestion = "Insert 2-FF synchronizer or Async FIFO"
        if link.bidirectional:
            suggestion = "Review each signal direction and add a protocol-appropriate CDC bridge"
        elif (self.ports[link.source].width or 0) > 1:
            suggestion = "Use a handshake or async FIFO for a coherent bus"

        self.report.crossings.append(CdcCrossing(
            link.source, link.target, source, target, link.net.net_id if link.net else "",
            link.net.net_name if link.net else "", link.conn_id,
            rule_id="CDC_PLANNED" if kind else "CDC_CROSSING",
            classification="planned" if kind else "unplanned", cdc_kind=kind, reason=reason, suggestion=suggestion,
        ))

    def _sync_side(self, endpoint):
        attr = self.attrs.get(endpoint)
        return endpoint in self.sync_clocks or bool(
            attr and attr.clock and attr.reset
            and isinstance(self.report.port_reset_domains.get(endpoint), ResetDomainInfo)
        )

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
            if target_owner == "TOP":
                continue
            if not link.bidirectional and (not endpoint_drives(link.source, driver) or sink.direction != PortDirection.INPUT):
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
