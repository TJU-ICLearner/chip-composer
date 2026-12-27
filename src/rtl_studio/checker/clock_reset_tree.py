"""Extract clock and reset topology and lint timing-net wiring."""

import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from pyslang import syntax

from rtl_studio.checker.cdc import _DomainAnalysis, _project_attrs, _root_names
from rtl_studio.core.models import NetType, make_inst_ref, make_top_ref, parse_endpoint_ref
from rtl_studio.core.naming import classify_timing, endpoint_drives, endpoint_receives, signal_name
from rtl_studio.core.project import Project
from rtl_studio.parser.domain_attrs import SPECIAL_DOMAINS, ResetPolarity, _port_attributes


NodeKind = Literal["top_port", "source_ip", "gate_or_div", "sync_ip", "consumer_ip"]
Polarity = ResetPolarity | Literal["unknown"]
IssueCode = Literal["RESET_POLARITY_MISMATCH", "CLOCK_MULTI_SOURCE", "UNSYNC_ASYNC_RESET"]


@dataclass
class TreeNode:
    id: str
    label: str
    kind: NodeKind
    domain: str
    polarity: Polarity | None = None
    instance_name: str | None = None
    port_name: str | None = None
    children: list["TreeNode"] = field(default_factory=list)

    def to_dict(self) -> dict:
        root = self.__dict__ | {"children": []}
        pending = [(self, root)]
        while pending:
            node, data = pending.pop()
            for child in node.children:
                child_data = child.__dict__ | {"children": []}
                data["children"].append(child_data)
                pending.append((child, child_data))
        return root


@dataclass
class TreeIssue:
    code: IssueCode
    severity: Literal["ERROR", "WARNING"]
    message: str
    net_name: str | None = None
    endpoints: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ClockResetTreeReport:
    clock_trees: list[TreeNode]
    reset_trees: list[TreeNode]
    issues: list[TreeIssue]
    summary: dict[str, int]

    def to_dict(self) -> dict:
        return {
            "clock_trees": [tree.to_dict() for tree in self.clock_trees],
            "reset_trees": [tree.to_dict() for tree in self.reset_trees],
            "issues": [issue.to_dict() for issue in self.issues],
            "summary": dict(self.summary),
        }


_CLOCK_SOURCE = re.compile(r"(?:^|_)(?:pll|(?:clk|clock)_?gen)\d*(?:_|$)", re.I)
_CLOCK_STAGE = re.compile(
    r"(?:^|_)(?:clk_rst|icg|div(?:ider)?|(?:clk|clock)_?(?:gate|div(?:ider)?|buf(?:fer)?|mux))\d*(?:_|$)",
    re.I,
)
_RESET_STAGE = re.compile(
    r"(?:^|_)(?:clk_rst|(?:rst|reset)_?(?:ctrl|controller|sync(?:hronizer)?))\d*(?:_|$)",
    re.I,
)
_RESET_PREFIXES = ("rst", "reset", "arst", "prst", "preset", "areset")
_RESET_NAME = re.compile(r"(?:^|_)(?:[ahps]?rst|[ahp]?reset)n?(?:_|\d|$)")
_ACTIVE_LOW_TOKEN = re.compile(r"(?:^|_)(?:[ahps]?rstn|[ahp]?resetn)(?:_|\d|[io]?$)|_n(?:_|\d|[io]?$)")
_NON_RESET_SUFFIXES = frozenset(
    "en enable req ack done status cnt count sel mask mode cfg ctrl flag err irq".split()
)
_BARE_MARKERS = {
    f"{prefix}_{key}": ("clock" if key == "clk" else "reset")
    for prefix in ("chip", "soc", "airtl")
    for key in ("clk", "rst", "rstn")
}


def _bare_port_markers(project, diagnostics):
    """Accept valueless timing pin markers alongside the parsed reference attributes."""
    candidates = defaultdict(set)
    for diagnostic in diagnostics:
        if (diagnostic.code == "INVALID_VALUE" and diagnostic.port_name
                and diagnostic.attribute in _BARE_MARKERS):
            module = project.modules[diagnostic.module_name]
            candidates[module.source_file].add((module.module_name, diagnostic.port_name, diagnostic.attribute))
    for source_file, pins in candidates.items():
        try:
            tree = syntax.SyntaxTree.fromText(Path(source_file).read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            continue
        found = defaultdict(set)

        def inspect(module):
            module_name = module.header.name.valueText
            for port_name, attributes in _port_attributes(module):
                for attribute in attributes:
                    for spec in attribute.specs:
                        if isinstance(spec, syntax.AttributeSpecSyntax) and spec.value is None:
                            marker = spec.name.valueText
                            if (module_name, port_name, marker) in pins:
                                found[module_name, port_name].add(marker)

        tree.root.visit(lookup_table={syntax.SyntaxKind.ModuleDeclaration: inspect})
        yield from found.items()


def _local_ref(owner, port):
    return make_top_ref(port) if owner == "TOP" else make_inst_ref(owner, port)


class _TreeAnalysis:
    def __init__(self, project):
        self.analysis = _DomainAnalysis(project, {})
        self.ports = self.analysis.ports
        self.owners = self.analysis.owners
        self.stages = {"clock": {}, "reset": {}}
        for owner, instance in project.instances.items():
            module = instance.module_name
            if _CLOCK_STAGE.search(module):
                self.stages["clock"][owner] = "gate_or_div"
            elif _CLOCK_SOURCE.search(module):
                self.stages["clock"][owner] = "source_ip"
            if _RESET_STAGE.search(module) or self.analysis.markers.get(owner) == "reset_sync":
                self.stages["reset"][owner] = "sync_ip"

        self._apply_timing_roles(project)
        self.analysis.resolve_clocks()
        self.clock_domains = self.analysis.report.port_clock_domains
        self.links = {"clock": [], "reset": []}
        self.net_drivers = defaultdict(set)
        self.clock_nets = set()
        for net in project.nets.values():
            if net.net_type == NetType.NORMAL and self._drives(net.driver):
                self.net_drivers[net.net_name].add(net.driver)
                if self.analysis.roles.get(net.driver) == "clock":
                    self.clock_nets.add(net.net_name)
        for link in self.analysis.links:
            target_port = self.ports.get(link.target)
            if (not link.whole_signal or not self._drives(link.source) or target_port is None
                    or target_port.width != 1 or not endpoint_receives(link.target, target_port)):
                continue
            kind = self.analysis.roles.get(link.target)
            source_kind = self.analysis.roles.get(link.source, kind)
            if link.net is not None:
                name = link.net.net_name
                self.net_drivers[name].add(link.source)
                if "clock" in (kind, source_kind):
                    self.clock_nets.add(name)
            if kind is not None and source_kind == kind:
                self.links[kind].append(link)

    def _apply_timing_roles(self, project):
        analysis = self.analysis
        owners_by_module = defaultdict(list)
        for owner, instance in project.instances.items():
            owners_by_module[instance.module_name].append(owner)
        top = project.settings.top_module_name
        owners_by_module[top].append("TOP")
        top_attrs = _project_attrs(project).get(top) if top in project.modules else None
        all_attrs = list(analysis.attrs.items())
        if top_attrs is not None:
            all_attrs.extend((make_top_ref(port), attr) for port, attr in top_attrs.ports.items())

        references = defaultdict(set)
        self.reset_clocks = defaultdict(set)
        for ref, attr in all_attrs:
            owner = self.owners.get(ref)
            if owner is None:
                is_top, owner, _ = parse_endpoint_ref(ref)
                if not is_top:
                    continue
            local_clock = _local_ref(owner, attr.clock) if attr.clock and attr.domain is None else None
            if local_clock and local_clock in self.owners:
                references[local_clock].add("clock")
            if attr.reset not in (None, "none"):
                reset_ref = _local_ref(owner, attr.reset)
                if reset_ref in self.owners:
                    references[reset_ref].add("reset")
                    analysis.reset_polarities[reset_ref].add(attr.reset_polarity)
                    if local_clock and local_clock in self.owners:
                        self.reset_clocks[reset_ref].add(local_clock)
            if attr.role and ref in self.owners:
                analysis.explicit_roles[ref] = attr.role

        for (module, port), markers in _bare_port_markers(project, analysis.report.attr_diagnostics):
            for owner in owners_by_module[module]:
                ref = _local_ref(owner, port)
                if ref not in self.owners:
                    continue
                references[ref].update(_BARE_MARKERS[marker] for marker in markers)
                if any(marker.endswith("_rst") for marker in markers):
                    analysis.reset_polarities[ref].add("active_high")
                if any(marker.endswith("_rstn") for marker in markers):
                    analysis.reset_polarities[ref].add("active_low")

        for ref, port in self.ports.items():
            roles = references.get(ref, ())
            if len(roles) == 1:
                analysis.explicit_roles.setdefault(ref, next(iter(roles)))
            if ref in analysis.explicit_roles:
                analysis.roles[ref] = analysis.explicit_roles[ref]
            elif ref not in analysis.roles:
                attr = analysis.attrs.get(ref)
                if attr and attr.domain is not None:
                    continue
                name = signal_name(port.port_name)
                last_token = name.rsplit("_", 1)[-1]
                if name.startswith(_RESET_PREFIXES) and last_token not in _NON_RESET_SUFFIXES:
                    analysis.roles[ref] = "reset"
                elif name in {"gclk", "refclk"} or (
                    name.startswith("clk") and not name.startswith("clk_")
                    and classify_timing(f"clk_{name[3:]}") is not None
                ):
                    analysis.roles[ref] = "clock"

    def _drives(self, ref):
        port = self.ports.get(ref)
        return port is not None and port.width == 1 and endpoint_drives(ref, port)

    def _polarity(self, ref) -> Polarity:
        explicit = self.analysis.reset_polarities.get(ref, ())
        if explicit:
            return next(iter(explicit)) if len(explicit) == 1 else "unknown"
        port = self.ports[ref]
        timing = self.analysis.timing.get(ref) or classify_timing(port.port_name)
        if timing and timing.kind == "reset":
            return timing.polarity
        name = signal_name(port.port_name)
        if _ACTIVE_LOW_TOKEN.search(name):
            return "active_low"
        if _RESET_NAME.search(name) or name.startswith(_RESET_PREFIXES):
            return "active_high"
        return "unknown"

    def forest(self, kind) -> list[TreeNode]:
        stages = self.stages[kind]
        links = [link for link in self.links[kind] if self.owners[link.target] != "TOP"]
        sources = {link.source for link in links}
        sources.update(
            ref for ref, role in self.analysis.roles.items()
            if role == kind and (self.owners[ref] in stages or self.owners[ref] == "TOP") and self._drives(ref)
        )
        domains = _root_names(sources, self.ports, kind)
        outputs = defaultdict(list)
        for ref in sorted(sources):
            if self.owners[ref] in stages:
                outputs[self.owners[ref]].append(ref)

        children = defaultdict(set)
        downstream = set()
        for link in links:
            through = []
            for output in outputs[self.owners[link.target]]:
                attr = self.analysis.attrs.get(output)
                related_port = getattr(attr, kind, None)
                if related_port in (None, self.ports[link.target].port_name, self.ports[output].port_name):
                    through.append(output)
            downstream.update(through)
            children[link.source].update(through or [link.target])
        ordered_children = {ref: sorted(targets) for ref, targets in children.items()}

        def node(ref, inherited_domain):
            owner, port = self.owners[ref], self.ports[ref].port_name
            if owner == "TOP":
                node_kind, label, instance = "top_port", port, None
            elif ref in sources:
                node_kind, label, instance = stages.get(owner, "source_ip"), ref, owner
            else:
                node_kind, label, instance = "consumer_ip", ref, owner
            return TreeNode(
                ref, label, node_kind, domains.get(ref, inherited_domain),
                self._polarity(ref) if kind == "reset" else None, instance, port,
            )

        trees = []
        covered = set()
        # Outputs reachable through a stage live under its input tree. A closed
        # cycle can have no natural root, so start at its first uncovered output.
        for ref in [*sorted(sources - downstream), *sorted(downstream)]:
            if ref in covered:
                continue
            root = node(ref, domains[ref])
            trees.append(root)
            ancestors = {ref}
            covered.add(ref)
            stack = [(root, iter(ordered_children.get(ref, ())))]
            while stack:
                parent, targets = stack[-1]
                target = next(targets, None)
                if target is None:
                    ancestors.remove(parent.id)
                    stack.pop()
                elif target not in ancestors:
                    child = node(target, parent.domain)
                    parent.children.append(child)
                    covered.add(target)
                    ancestors.add(target)
                    stack.append((child, iter(ordered_children.get(target, ()))))
        return trees

    def issues(self) -> list[TreeIssue]:
        issues = []
        direct_resets = defaultdict(dict)
        for link in self.links["reset"]:
            source, target = link.source, link.target
            net_name = link.net.net_name if link.net is not None else None
            connection = self.analysis.project.connections.get(link.conn_id)
            inverted = (
                link.invert
                or getattr(connection, "inverted", False)
                or getattr(link.net, "inverted", False)
                or getattr(link.net, "invert", False)
            )
            source_polarity, target_polarity = self._polarity(source), self._polarity(target)
            if not inverted and "unknown" not in (source_polarity, target_polarity) and source_polarity != target_polarity:
                issues.append(TreeIssue(
                    "RESET_POLARITY_MISMATCH", "ERROR",
                    f"{source} ({source_polarity}) drives {target} ({target_polarity}) without inversion",
                    net_name, [source, target],
                ))
            target_owner = self.owners[target]
            if self.owners[source] == "TOP" and target_owner != "TOP" and target_owner not in self.stages["reset"]:
                direct_resets[source][target] = net_name

        reported_driver_sets = set()
        for net_name in sorted(self.clock_nets):
            drivers = sorted(self.net_drivers[net_name])
            if len(drivers) > 1:
                reported_driver_sets.add(tuple(drivers))
                issues.append(TreeIssue(
                    "CLOCK_MULTI_SOURCE", "WARNING", f"Clock net {net_name} has {len(drivers)} drivers",
                    net_name, drivers,
                ))
        target_drivers = defaultdict(set)
        target_nets = defaultdict(set)
        for link in self.links["clock"]:
            target_drivers[link.target].add(link.source)
            if link.net is not None:
                target_nets[link.target].add(link.net.net_name)
        for target in sorted(target_drivers):
            drivers = sorted(target_drivers[target])
            if len(drivers) > 1 and tuple(drivers) not in reported_driver_sets:
                reported_driver_sets.add(tuple(drivers))
                names = target_nets[target]
                net_name = next(iter(names)) if len(names) == 1 else None
                issues.append(TreeIssue(
                    "CLOCK_MULTI_SOURCE", "WARNING",
                    f"Clock sink {target} has {len(drivers)} drivers",
                    net_name, drivers,
                ))
        for source, sinks in direct_resets.items():
            domains = set()
            timed_sinks = []
            for target in sorted(sinks):
                if clocks := self.reset_clocks.get(target):
                    target_domains = {self.clock_domains[ref] for ref in clocks if ref in self.clock_domains}
                elif target in self.clock_domains:
                    target_domains = {self.clock_domains[target]}
                else:
                    target_domains = set(self.analysis.report.instance_clock_domains[self.owners[target]])
                target_domains.difference_update(SPECIAL_DOMAINS.values())
                if target_domains:
                    timed_sinks.append(target)
                    domains.update(target_domains)
            if len(domains) >= 2:
                names = {sinks[sink] for sink in timed_sinks}
                issues.append(TreeIssue(
                    "UNSYNC_ASYNC_RESET", "WARNING",
                    f"Top reset {source} directly feeds multiple clock domains ({', '.join(sorted(domains))})",
                    next(iter(names)) if len(names) == 1 else None, [source, *timed_sinks],
                ))
        return sorted(issues, key=lambda issue: (issue.code, issue.net_name or "", issue.endpoints))


def build_clock_reset_trees(project: Project) -> ClockResetTreeReport:
    """Build timing forests from the current project connections and lint the wiring."""
    analysis = _TreeAnalysis(project)
    clocks, resets = analysis.forest("clock"), analysis.forest("reset")
    issues = analysis.issues()
    return ClockResetTreeReport(clocks, resets, issues, {
        "clock_roots": len(clocks),
        "reset_roots": len(resets),
        "errors": sum(issue.severity == "ERROR" for issue in issues),
        "warnings": sum(issue.severity == "WARNING" for issue in issues),
    })
