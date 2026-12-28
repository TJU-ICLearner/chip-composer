"""Build the protocol v2 editor state from the shared project graph."""

import re
from collections import defaultdict
from functools import cached_property

from rtl_studio.checker.cdc import analyze_domains
from rtl_studio.checker.clock_reset_tree import build_clock_reset_trees
from rtl_studio.checker.drc import DrcReport, DrcSeverity
from rtl_studio.checker.fsm import FsmInfo, extract_project_fsms
from rtl_studio.checker.power_domain import analyze_power_domains
from rtl_studio.core.address_map import build_address_map_and_matrix
from rtl_studio.core.arch_diff import list_git_refs_for_spec
from rtl_studio.core.bit_slice import connection_slices, has_pin_slice_binding, slice_mapping_pad
from rtl_studio.core.bus_templates import resolve_bus_templates, resolve_naming_convention
from rtl_studio.core.dft_wiring import discover_dft_pins
from rtl_studio.core.io_pad_ring import IoPadRingReport, validate_pad_ring
from rtl_studio.core.models import (
    ConnectionStatus, InstanceStatus, NetStatus, NetType, PortDirection, WidthMapping, parse_endpoint_ref,
)
from rtl_studio.core.smart_wiring import allowed_width_mappings, detect_bus_groups
from rtl_studio.core.sv_interface import parse_interface_port
from rtl_studio.generator.wrapper_gen import has_intentional_float_waiver
from rtl_studio.parser.hierarchy import analyze_hierarchy, analyze_project_hierarchy
from rtl_studio.parser.primitive_filter import filter_hierarchy_dict
from rtl_studio.schematic.builder import _blocks, _mapping_label

from .yaml_spec import LoadedSpec, RtlRender, _clock_kind, find_sub_spec, is_partial_import, wrapper_path


_IRQ = re.compile(r"(^|_)(irq|intr|interrupt|err|pslverr|fault|evt|event)(_|$)", re.IGNORECASE)
_BUS_PROTOCOLS = {
    "bus_ctrl": frozenset("apb ahb wishbone wb cfg reg csr m0 m1 m2".split()),
    "bus_data": frozenset("axi sram mem fifo dma stream axis ram ddr".split()),
}
_BUNDLE_PROTOCOLS = _BUS_PROTOCOLS["bus_ctrl"] | _BUS_PROTOCOLS["bus_data"]
_SIGNAL_PRIORITY = ("sv_interface", "inout", "clock", "reset", "irq", "bus_ctrl", "bus_data", "signal")
_INTERFACE_OUT_ROLES = frozenset({"master", "initiator", "producer", "tx"})


def classify_signal_kind(project, source, target="", *, net=None, protocols=(), bundled=False):
    """Classify an endpoint or connection using HDL names and detected bus protocols."""
    refs = [ref for ref in (source, target) if ref]
    if any(
        (port := project.get_endpoint(ref)) is not None and parse_interface_port(port) is not None
        for ref in refs
    ):
        return "sv_interface"
    if (net is not None and net.net_type == NetType.INOUT) or any(
        getattr(project.get_endpoint(ref), "direction", None) == PortDirection.INOUT for ref in refs
    ):
        return "inout"
    names = [parse_endpoint_ref(ref)[2] for ref in refs]
    if net is not None:
        names.append(net.net_name)
    timing_kinds = {_clock_kind(name) for name in names}
    if "clk" in timing_kinds:
        return "clock"
    if "rst" in timing_kinds:
        return "reset"
    if not bundled and any(_IRQ.search(name) for name in names):
        return "irq"
    custom_templates = {tpl.name.lower(): tpl for tpl in resolve_bus_templates(project)}
    for protocol in protocols:
        if tpl := custom_templates.get(protocol.lower()):
            return tpl.signal_class if tpl.signal_class in _SIGNAL_PRIORITY else "bus_data"
    hints = {protocol.lower() for protocol in protocols}
    hints.update(token for name in names for token in name.lower().split("_"))
    for kind, bus_protocols in _BUS_PROTOCOLS.items():
        if not hints.isdisjoint(bus_protocols):
            return kind
    return "signal"


def instance_package(project, instance):
    name = getattr(project, "instance_packages", {}).get(instance.instance_name)
    packages = project.ip_packages
    return packages.get(name) or next((package for package in packages.values()
                                      if package.top_module == instance.module_name), None)


def _hierarchy(node):
    return {
        "instance": node.instance_name,
        "module": node.module_name,
        "ports": node.port_count,
        "params": node.parameters,
        "sourceFile": node.source_file,
        "sourceLine": node.source_line,
        "isBlackbox": node.is_blackbox,
        "pathSegments": getattr(node, "path_segments", None) or node.hierarchical_path.split("."),
        "children": [_hierarchy(child) for child in node.children],
    }


def _canvas_fsm(fsm: FsmInfo) -> dict:
    data = fsm.to_dict()
    data["commonGuard"] = data.pop("common_guard")
    return data


class _HierarchyLookup:
    def __init__(self, project):
        self.project = project
        self.reports = {}
        self.elaborated = {}

    @cached_property
    def project_report(self):
        return analyze_project_hierarchy(self.project)

    def report(self, package, module):
        key = (package.ip_name if package is not None else None, module)
        if key not in self.reports:
            if package is not None:
                report = analyze_hierarchy(
                    package.rtl_files, include_paths=package.include_paths, defines=package.defines,
                    top_modules=[module] if module else [],
                )
            else:
                report = analyze_project_hierarchy(self.project, top_modules=[module])
            self.reports[key] = report
        return self.reports[key]

    def children(self, package, module):
        if package is not None:
            report = self.report(package, module)
            if report.roots and not report.unresolved_modules:
                return report.roots[0].children
        report = self.project_report
        root = next((root for root in report.roots if root.module_name == module), None)
        if root is None:
            root = next(iter(self.report(None, module).roots), None)
        return root.children if root is not None else []

    def actual(self, package, instance):
        overrides = instance.parameter_overrides
        if not overrides or instance.status == InstanceStatus.ERROR:
            return None
        key = (package.ip_name if package else None, instance.module_name, tuple(sorted(overrides.items())))
        if key not in self.elaborated:
            from .smart_session import analyze_configured_instance

            self.elaborated[key] = analyze_configured_instance(self.project, package, instance)
        return self.elaborated[key]


def _ip_tree(project, hierarchy):
    def item(name, source, top, names, roots):
        children = [_hierarchy(child) for root in roots for child in root.children]
        filtered, _ = filter_hierarchy_dict({"children": children}, project.primitive_filter)
        return {
            "id": f"ip:{name}", "label": _basename(source) or name, "kind": "ip_package",
            "sourcePath": source, "topModule": top, "inCanvas": bool(names), "instanceNames": names,
            "hierarchy": filtered["children"],
        }

    def instances_for(module, package=None):
        associations = getattr(project, "instance_packages", {})
        return [
            inst.instance_name for inst in project.instances.values() if inst.module_name == module
            and (package is None or associations.get(inst.instance_name, package) == package)
        ]

    entries = []
    known = set()
    for package in project.ip_packages.values():
        known.update(package.module_names)
        top = package.top_module
        source = getattr(project, "package_sources", {}).get(package.ip_name)
        if not isinstance(source, str):
            source = package.filelist_path or next(iter(package.rtl_files), "")
        report = hierarchy.report(package, top)
        entries.append(item(package.ip_name, source, top, instances_for(top, package.ip_name), report.roots))
    if project.modules.keys() - known:
        placed = [inst.module_name for inst in project.instances.values() if inst.module_name not in known]
        report = hierarchy.project_report
        candidates = dict.fromkeys((*report.top_candidates, *placed))
        by_module = {root.module_name: root for root in report.roots}
        for top in candidates:
            if top in project.modules and top not in known:
                module = project.modules[top]
                root = by_module.get(top)
                entries.append(item(top, module.source_file, top, instances_for(top), [root] if root else []))
    return entries


def _design_hierarchy(canvas, hierarchy):
    project = canvas.project
    original = getattr(canvas.loaded, "rtl_root", None)
    original_children = {child.instance_name: child for child in original.children} if original else {}
    top_ports = []
    for port in project.top_ports.values():
        endpoint = f"TOP:{port.port_name}"
        yaml, verilog = canvas._pin_positions(endpoint)
        top_ports.append({
            "endpoint": endpoint, "name": port.port_name, "direction": port.direction.name,
            "width": port.width, "range": port.effective_range, "verilogLine": verilog or 1,
            "yamlLine": yaml or 1,
        })

    instances = []
    for inst in project.instances.values():
        key = f"ip:{inst.instance_name}"
        module = project.modules.get(inst.module_name)
        package = instance_package(project, inst)
        actual = original_children.get(inst.instance_name) or hierarchy.actual(package, inst)
        instances.append({
            "instance": inst.instance_name, "module": inst.module_name,
            "ipPackage": package.ip_name if package else "", "ports": len(inst.resolved_ports),
            "params": dict(inst.parameter_overrides), "wrapperLine": canvas._line("verilog", key) or 1,
            "yamlLine": canvas._line("yaml", key) or 1, "sourceFile": module.source_file if module else "",
            "sourceLine": module.source_line if module else 1,
            "children": [_hierarchy(child) for child in (
                actual.children if actual is not None else hierarchy.children(package, inst.module_name)
            )],
        })
    if original:
        mapped = {instance["instance"]: instance for instance in instances}
        instances = [
            mapped[child.instance_name] if child.instance_name in mapped else _hierarchy(child)
            for child in original.children
        ] + [instance for instance in instances if instance["instance"] not in original_children]
    return {
        "topModule": project.settings.top_module_name, "wrapperFile": str(canvas.rtl_path),
        "wrapperLine": canvas._line("verilog", "top") or 1, "topPorts": top_ports, "instances": instances,
    }


def _basename(path):
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def _reset_name(domain):
    return domain if domain in (None, "none") else domain.name


def _flags(severities):
    return {"hasError": DrcSeverity.ERROR in severities, "hasWarning": DrcSeverity.WARNING in severities}


def _fixes(finding, port):
    if finding.severity not in (DrcSeverity.ERROR, DrcSeverity.WARNING):
        return []
    ref = finding.endpoint
    fixes = []

    def fix(action, title, **fields):
        fixes.append({"id": action, "title": title, "action": action, "endpoint": ref, **fields})

    if port and port.type_ok and ref and not ref.startswith("TOP:"):
        if finding.rule_id == "FLOATING_OUTPUT" and port.direction == PortDirection.OUTPUT:
            fix("export_to_top", "Export to Wrapper Top Port")
        if finding.rule_id == "UNCONNECTED_INPUT" and port.direction == PortDirection.INPUT:
            fix("import_from_top", "Connect from Wrapper Top Port")
            fix("tie_off_0", "Tie Input to Zero")
    fix("waive", f"Add DRC Waiver ({finding.rule_id})", ruleId=finding.rule_id)
    return fixes


def _groups(project, blocks):
    detected = {}
    custom_templates = resolve_bus_templates(project)
    custom_by_name = {tpl.name: tpl for tpl in custom_templates}
    for group in detect_bus_groups(project, custom_templates=custom_templates):
        name = group["protocol"]
        prefix = group["prefix"].rstrip("_")
        if prefix:
            name += f":{prefix}"
        tpl = custom_by_name.get(group["protocol"])
        display = (prefix or (tpl.display_name if tpl and tpl.display_name else group["protocol"])).upper()
        for ref in group["ports"]:
            detected.setdefault(ref, (name, group["protocol"], display))
    for block in blocks:
        pins_by_group = defaultdict(list)
        timing_by_side = defaultdict(set)
        for pin in block.pins:
            port = project.get_endpoint(pin.endpoint)
            iface = parse_interface_port(port) if port is not None else None
            side = pin.side
            if iface is not None:
                if not pin.endpoint.startswith("TOP:") and iface[1].casefold() in _INTERFACE_OUT_ROLES:
                    side = "right"
                name, protocol, label = pin.endpoint, "", pin.port_name
            else:
                timing = _clock_kind(pin.endpoint)
                if timing == "clk":
                    name, protocol, label = "clock", "clock", "CLK"
                    timing_by_side[side].add(protocol)
                elif timing == "rst":
                    name, protocol, label = "reset", "reset", "RST"
                    timing_by_side[side].add(protocol)
                elif pin.endpoint in detected:
                    name, protocol, label = detected[pin.endpoint]
                else:
                    name, protocol, label = pin.endpoint, "", pin.port_name
            pins_by_group[name, protocol, label, side].append(pin)
        counts = defaultdict(int)
        for name, protocol, _, _ in pins_by_group:
            if protocol:
                counts[name] += 1
        for (name, protocol, label, side), pins in pins_by_group.items():
            # Keep the existing handle ID for clocks in a formerly mixed group.
            handle_name = "clk_rst" if protocol == "clock" and len(timing_by_side[side]) == 2 else name
            handle = f"{block.block_id}::bus:{handle_name}" if protocol else name
            if counts[name] > 1 and side == "right":
                handle += ":out"
            yield block.block_id, handle, protocol, label, side, pins


def resolve_bus_groups(project, *handles):
    """Resolve canvas handles to all pins in their logical bus bundles."""
    groups = defaultdict(list)
    keys = {}
    for node, handle, protocol, _, _, pins in _groups(project, _blocks(project)):
        if not protocol:
            continue
        owner = "TOP" if node in ("TOP_INPUTS", "TOP_OUTPUTS", "TOP_INOUTS") else node
        key = (owner, handle.split("::bus:", 1)[1].removesuffix(":out"))
        keys[handle] = key
        groups[key].extend(pin.endpoint for pin in pins)

    def resolve(handle):
        if not isinstance(handle, str) or handle.removesuffix("::opposite") not in keys:
            raise ValueError(f"Unknown bus group: {handle!r}")
        return groups[keys[handle.removesuffix("::opposite")]]

    return tuple(resolve(handle) for handle in handles)


def spec_issues(loaded):
    issues = list(loaded.issues)
    for message in loaded.parse_warnings:
        warning = {"code": "RTL_PARSE", "message": message, "severity": "warning"}
        if match := re.match(r"^(.+?):(\d+)(?::\d+)?:", message):
            warning.update(path=match[1], line=int(match[2]))
        issues.append(warning)
    if not loaded.lossless and not any(item["code"] == "PARTIAL_IMPORT" for item in issues):
        issues.append({"code": "PARTIAL_IMPORT", "message": "The model represents only part of the original RTL.",
                       "severity": "warning"})
    return issues


def _parameters(module, instance, effective):
    if module is None:
        return []
    return [{
        "name": param.name, "defaultExpr": param.default_value,
        "effective": effective.get(param.name, instance.parameter_overrides.get(
            param.name, str(param.value_int) if param.value_int is not None else param.default_value,
        )),
        "overridable": getattr(param, "overridable", True),
        **({"sourceLine": param.source_line} if param.source_line else {}),
    } for param in module.parameters]


def _serialize_tree_node(node):
    payload = {
        "label": node.label,
        "endpoint": node.id,
    }
    if node.instance_name:
        payload["nodeId"] = node.instance_name
    if node.polarity in ("active_low", "active_high"):
        payload["polarity"] = node.polarity
    if node.children:
        payload["children"] = [_serialize_tree_node(child) for child in node.children]
    return payload


def serialize_clock_reset_trees(report) -> dict:
    return {
        "clockTrees": [_serialize_tree_node(tree) for tree in report.clock_trees],
        "resetTrees": [_serialize_tree_node(tree) for tree in report.reset_trees],
        "issues": [
            {
                "code": issue.code,
                "severity": issue.severity,
                "message": issue.message,
                **({"netName": issue.net_name} if issue.net_name else {}),
                "endpoints": list(issue.endpoints),
            }
            for issue in report.issues
        ],
        "summary": dict(report.summary),
    }


def serialize_address_map(report) -> dict:
    protocol_by_slave_bus = {}
    protocol_by_slave = {}
    for entry in report.matrix:
        proto = entry.protocol.upper() if entry.protocol else ""
        if proto:
            protocol_by_slave_bus.setdefault((entry.slave_inst, entry.slave_bus), proto)
            protocol_by_slave.setdefault(entry.slave_inst, proto)

    seen_ids = set()
    ids_by_space_inst = defaultdict(list)
    regions = []
    for idx, region in enumerate(report.regions):
        base_id = f"{region.addr_space}:{region.instance_name}:{region.bus_name}"
        region_id = base_id if base_id not in seen_ids else f"{base_id}:{idx}"
        seen_ids.add(region_id)
        ids_by_space_inst[(region.addr_space, region.instance_name)].append(region_id)
        proto = (
            protocol_by_slave_bus.get((region.instance_name, region.bus_name))
            or protocol_by_slave.get(region.instance_name)
            or (region.bus_name.upper() if region.bus_name else "")
        )
        regions.append({
            "id": region_id,
            "slave": region.instance_name,
            "start": region.base_hex,
            "end": region.end_hex,
            "protocol": proto,
            "busName": region.bus_name,
            "addrSpace": region.addr_space,
            "sizeBytes": region.size_bytes,
            "access": region.access,
            **({"description": region.description} if region.description else {}),
        })

    issues = []
    for issue in report.issues:
        region_ids = []
        for inst in issue.instances:
            region_ids.extend(ids_by_space_inst.get((issue.addr_space, inst), ()))
        entry = {
            "code": issue.code,
            "severity": issue.severity,
            "message": issue.message,
            "instances": list(issue.instances),
            "addrSpace": issue.addr_space,
        }
        if region_ids:
            entry["regionIds"] = region_ids
        issues.append(entry)

    return {
        "regions": regions,
        "issues": issues,
        "matrix": {
            "masters": list(report.masters),
            "slaves": list(report.slaves),
            "links": [
                {
                    "master": entry.master_inst,
                    "slave": entry.slave_inst,
                    "protocol": entry.protocol.upper() if entry.protocol else "",
                    "masterBus": entry.master_bus,
                    "slaveBus": entry.slave_bus,
                    **({"viaBridge": entry.via_bridge} if entry.via_bridge else {}),
                }
                for entry in report.matrix
            ],
        },
        "summary": dict(report.summary),
    }


def serialize_power_crossing(crossing) -> dict:
    return {
        "srcDomain": crossing.src_domain,
        "dstDomain": crossing.dst_domain,
        "needsIso": crossing.needs_iso,
        "needsLs": crossing.needs_ls,
        "classification": crossing.classification,
        **({"protectedKind": crossing.protected_kind} if crossing.protected_kind else {}),
    }


def serialize_pad_ring(report: IoPadRingReport) -> dict:
    def entry_payload(entry):
        return {
            "pinNumber": entry.pin_number, "side": entry.side, "padName": entry.pad_name,
            "portName": entry.port_name, "padCell": entry.pad_cell, "ioType": entry.io_type,
            "driveMa": entry.drive_ma, "pull": entry.pull, "powerDomain": entry.power_domain,
            "altFuncs": list(entry.alt_funcs),
        }

    return {
        "packageName": report.package_name,
        "entries": [entry_payload(entry) for entry in report.entries],
        "sides": {side: [entry_payload(entry) for entry in entries] for side, entries in report.sides.items()},
        "issues": [
            {"code": issue.code, "severity": issue.severity, "message": issue.message,
             "padName": issue.pad_name, "pinNumber": issue.pin_number}
            for issue in report.issues
        ],
        "summary": {
            "totalPads": report.summary["total_pads"], "signalPads": report.summary["signal_pads"],
            "powerPads": report.summary["power_pads"], "groundPads": report.summary["ground_pads"],
            **{key: report.summary[key] for key in ("errors", "warnings", "infos")},
        },
    }


def serialize_power_summary(report) -> dict:
    return {
        "domains": [
            {"name": domain.name, "voltage": domain.voltage, "alwaysOn": domain.always_on}
            for domain in report.domains
        ],
        "unprotectedCount": report.summary.get("unprotected", 0),
    }


def serialize_power_report(report) -> dict:
    return {
        "domains": [
            {
                "name": domain.name,
                "voltage": domain.voltage,
                "alwaysOn": domain.always_on,
                "instances": list(domain.instances),
                **({"description": domain.description} if domain.description else {}),
            }
            for domain in report.domains
        ],
        "instanceDomains": dict(report.instance_domains),
        "crossings": [
            {
                "netName": crossing.net_name,
                "srcEndpoint": crossing.src_endpoint,
                "dstEndpoint": crossing.dst_endpoint,
                "srcVoltage": crossing.src_voltage,
                "dstVoltage": crossing.dst_voltage,
                "reason": crossing.reason,
                **serialize_power_crossing(crossing),
            }
            for crossing in report.crossings
        ],
        "issues": [dict(issue) for issue in report.issues],
        "summary": dict(report.summary),
        "unprotectedCount": report.summary.get("unprotected", 0),
    }


def serialize_dft_pins(pins) -> list[dict]:
    return [
        {
            "signalKind": pin.signal_kind,
            "endpoint": f"{pin.instance_name}.{pin.port_name}",
            "connected": pin.current_status == "connected",
            "tieOff": pin.current_detail if pin.current_status == "tied" else None,
            "instanceName": pin.instance_name,
            "moduleName": pin.module_name,
            "portName": pin.port_name,
            "direction": pin.direction,
            "width": pin.width,
            "status": pin.current_status,
        }
        for pin in pins
    ]


def serialize_git_refs(raw_refs) -> list[dict]:
    return [
        {
            "ref": item["ref"],
            "label": item.get("label") or item["ref"],
            **({"kind": item["kind"]} if item.get("kind") else {}),
            **({"hash": item["hash"]} if item.get("hash") else {}),
            **({"shortHash": item["short_hash"]} if item.get("short_hash") else {}),
            **({"subject": item["subject"]} if item.get("subject") else {}),
            **({"date": item["date"]} if item.get("date") else {}),
            **({"author": item["author"]} if item.get("author") else {}),
        }
        for item in (raw_refs or ())
    ]


def serialize_arch_diff(report, *, edges=None) -> dict:
    edge_id_by_net = {}
    for edge in edges or ():
        net_name = edge.get("netName")
        edge_id = edge.get("id")
        if net_name and edge_id:
            edge_id_by_net.setdefault(net_name, edge_id)
        for member in edge.get("members") or ():
            m_net = member.get("netName")
            if m_net and edge_id:
                edge_id_by_net.setdefault(m_net, edge_id)

    instance_diffs = []
    for item in report.instance_diffs:
        details = []
        if item.old_module_name:
            details.append(f"{item.old_module_name} -> {item.module_name}")
        if item.param_changes:
            details.append(", ".join(f"{k}: {v[0]} -> {v[1]}" for k, v in item.param_changes.items()))
        if item.region_change is not None:
            details.append(f"region: {item.region_change[0] or 'none'} -> {item.region_change[1] or 'none'}")
        if item.power_domain_change is not None:
            details.append(f"power: {item.power_domain_change[0] or 'none'} -> {item.power_domain_change[1] or 'none'}")
        entry = {
            "name": item.instance_name,
            "status": item.status,
            "module": item.module_name,
        }
        if item.old_module_name:
            entry["oldModule"] = item.old_module_name
            entry["newModule"] = item.module_name
        if item.param_changes:
            entry["paramChanges"] = {k: {"old": v[0], "new": v[1]} for k, v in item.param_changes.items()}
        if item.region_change is not None:
            entry["regionChange"] = list(item.region_change)
        if item.power_domain_change is not None:
            entry["powerDomainChange"] = list(item.power_domain_change)
        if details:
            entry["detail"] = "; ".join(details)
        instance_diffs.append(entry)

    net_diffs = []
    for item in report.net_diffs:
        edge_id = edge_id_by_net.get(item.net_name)
        entry = {
            "netName": item.net_name,
            "status": item.status,
            "addedEndpoints": list(item.added_endpoints),
            "removedEndpoints": list(item.removed_endpoints),
            "detail": item.detail,
        }
        if edge_id:
            entry["edgeId"] = edge_id
        net_diffs.append(entry)

    top_port_diffs = [
        {
            "name": item.port_name,
            "status": item.status,
            "detail": item.detail,
        }
        for item in report.top_port_diffs
    ]

    tie_off_diffs = [
        {
            "endpoint": item["endpoint"],
            "status": item["status"],
            "oldValue": item.get("old_value"),
            "newValue": item.get("new_value"),
            "detail": item.get("detail", ""),
        }
        for item in report.tie_off_diffs
    ]

    crossing_diffs = []
    for item in report.crossing_diffs:
        ui_status = "new" if item.status == "introduced" else item.status
        edge_id = edge_id_by_net.get(item.net_name)
        entry = {
            "kind": item.kind,
            "netName": item.net_name,
            "status": ui_status,
            "detail": item.detail,
        }
        if edge_id:
            entry["edgeId"] = edge_id
        crossing_diffs.append(entry)

    interface_diffs = [
        {
            "name": item["name"],
            "status": item["status"],
            "interfaceType": item.get("interface_type", ""),
            "source": item.get("source", ""),
            "destination": item.get("destination", ""),
            "detail": item.get("detail", ""),
        }
        for item in report.interface_diffs
    ]

    floating_diffs = [
        {
            "endpoint": item["endpoint"],
            "status": item["status"],
            "detail": item.get("detail", ""),
        }
        for item in report.floating_diffs
    ]

    node_statuses = dict(report.node_statuses)
    if "TOP_IN" in node_statuses:
        node_statuses.setdefault("TOP_INPUTS", node_statuses["TOP_IN"])
    if "TOP_OUT" in node_statuses:
        node_statuses.setdefault("TOP_OUTPUTS", node_statuses["TOP_OUT"])

    edge_statuses = dict(report.edge_statuses)
    for net_name, edge_id in edge_id_by_net.items():
        if net_name in edge_statuses:
            edge_statuses[edge_id] = edge_statuses[net_name]

    summary = {
        "addedInstances": report.summary.get("addedInstances", 0),
        "removedInstances": report.summary.get("removedInstances", 0),
        "modifiedInstances": report.summary.get("modifiedInstances", 0),
        "addedNets": report.summary.get("addedNets", 0),
        "removedNets": report.summary.get("removedNets", 0),
        "modifiedNets": report.summary.get("modifiedNets", 0),
        "addedTopPorts": sum(1 for item in report.top_port_diffs if item.status == "added"),
        "removedTopPorts": sum(1 for item in report.top_port_diffs if item.status == "removed"),
        "modifiedTopPorts": sum(1 for item in report.top_port_diffs if item.status == "modified"),
        "tieOffChanges": len(report.tie_off_diffs),
        "resolvedCrossings": report.summary.get("resolvedCrossings", 0),
        "newCrossings": report.summary.get("introducedCrossings", 0),
        "introducedCrossings": report.summary.get("introducedCrossings", 0),
        "totalChanges": report.summary.get("totalChanges", 0),
    }

    return {
        "baseLabel": report.base_label,
        "headLabel": report.head_label,
        "instanceDiffs": instance_diffs,
        "netDiffs": net_diffs,
        "topPortDiffs": top_port_diffs,
        "tieOffDiffs": tie_off_diffs,
        "crossingDiffs": crossing_diffs,
        "interfaceDiffs": interface_diffs,
        "floatingDiffs": floating_diffs,
        "nodeStatuses": node_statuses,
        "edgeStatuses": edge_statuses,
        "summary": summary,
    }


class _Canvas:
    def __init__(self, loaded, report):
        self.loaded = loaded
        self.project = loaded.project
        self.rtl_path = (wrapper_path(self.project) if loaded.yaml_path and getattr(self.project, "original_rtl", "")
                         else loaded.rtl_path or wrapper_path(self.project))
        self.report = report
        self.positions = {"yaml": loaded.line_map, "verilog": loaded.verilog_line_map}
        self.index = {"yaml": defaultdict(dict), "verilog": defaultdict(dict)}
        self.endpoint_flags = defaultdict(set)
        self.node_flags = defaultdict(set)
        self.net_flags = defaultdict(set)
        for finding in report.findings:
            if finding.endpoint:
                self.endpoint_flags[finding.endpoint].add(finding.severity)
            if finding.instance:
                self.node_flags[finding.instance].add(finding.severity)
            if finding.net_id:
                self.net_flags[finding.net_id].add(finding.severity)
        self.edges_by_pin = defaultdict(list)
        for conn in self.project.connections.values():
            self.edges_by_pin[conn.source].append(conn)
            self.edges_by_pin[conn.destination].append(conn)
        self.concat_pins = {ref for binding in self.project.concats.values() for ref in (binding.target, *binding.sources)}
        self.interfaces_by_pin = defaultdict(list)
        for binding in self.project.interface_bindings.values():
            self.interfaces_by_pin[binding.source].append(binding)
            self.interfaces_by_pin[binding.destination].append(binding)
        self.domains = analyze_domains(self.project)
        self.cdc_by_conn = {crossing.conn_id: crossing for crossing in self.domains.cdc_crossings}
        self.rdc_by_endpoints = {
            (crossing.src_endpoint, crossing.dst_endpoint, crossing.net_id): crossing
            for crossing in self.domains.rdc_crossings
        }
        self.fsms = extract_project_fsms(self.project)
        self.clock_reset_trees = build_clock_reset_trees(self.project)
        self.address_map = build_address_map_and_matrix(self.project)
        self.power = analyze_power_domains(self.project)
        self.power_crossings = {
            (crossing.src_endpoint, crossing.dst_endpoint, crossing.net_name): crossing
            for crossing in self.power.crossings
        }
        self.power_crossings_by_pair = {
            (crossing.src_endpoint, crossing.dst_endpoint): crossing
            for crossing in self.power.crossings
        }
        self.dft_pins = discover_dft_pins(self.project)
        self.region_by_node = {}
        for region in getattr(self.project, "regions", ()):
            for node_id in region.get("nodes", ()):
                self.region_by_node.setdefault(node_id, region["id"])

    def _line(self, document, *keys):
        index = self.positions[document]
        return next((index[key] for key in keys if index.get(key)), 0)

    def _index(self, document, line, *ids):
        if line:
            self.index[document][str(line)].update(dict.fromkeys(ids))

    def _pin_positions(self, ref):
        is_top, owner, name = parse_endpoint_ref(ref)
        if is_top:
            key = f"top_port:{name}"
            return self._line("yaml", key), self._line("verilog", f"port:{ref}", key)
        connections = self.edges_by_pin[ref]
        interfaces = self.interfaces_by_pin[ref]
        key = f"ip:{owner}"
        waiver = f"waiver:FLOATING_OUTPUT|{owner}|{name}"
        yaml = self._line(
            "yaml", f"tie:{ref}", *(f"conn:{conn.conn_id}" for conn in connections),
            *(f"interface:{binding.binding_id}" for binding in interfaces),
            *(f"interface:{binding.source}->{binding.destination}" for binding in interfaces),
            waiver, key,
        )
        return yaml, self._line("verilog", f"pin:{ref}", f"port:{ref}", key)

    def nodes(self, design_hierarchy, hierarchy):
        blocks = _blocks(self.project)
        groups = defaultdict(list)
        self.handles = {}
        self.protocols = {}
        self.pin_nodes = {}
        group_records = list(_groups(self.project, blocks))
        custom_protocols = {
            token for tpl in resolve_bus_templates(self.project) for token in (tpl.name, tpl.name.lower())
        }
        bundle_protocols = _BUNDLE_PROTOCOLS | custom_protocols
        for _, _, protocol, _, _, pins in group_records:
            self.protocols.update((pin.endpoint, protocol) for pin in pins)
        for node, handle, protocol, label, side, pins in group_records:
            payloads = []
            for pin in pins:
                ref = pin.endpoint
                self.handles[ref] = handle
                self.pin_nodes[ref] = node
                connections = self.edges_by_pin[ref]
                connected = bool(connections) or ref in self.concat_pins or bool(self.interfaces_by_pin[ref])
                yaml, verilog = self._pin_positions(ref)
                self._index("yaml", yaml, node)
                self._index("verilog", verilog, node)
                tie = self.project.tie_offs.get(ref, "")
                stale = any(self._stale(conn) for conn in connections)
                port = self.project.get_endpoint(ref)
                floating = (not connected and port.direction == PortDirection.OUTPUT
                            and node in self.project.instances
                            and has_intentional_float_waiver(self.project, node, pin.port_name))
                flags = _flags(self.endpoint_flags[ref])
                flags["hasWarning"] = flags["hasWarning"] and not floating
                bundled = protocol in bundle_protocols
                pin_kind = classify_signal_kind(self.project, ref, protocols=(protocol,), bundled=bundled)
                kinds = [pin_kind, *(self._connection_kind(conn, bundled=bundled) for conn in connections)]
                payloads.append({
                    "endpoint": ref, "portName": pin.port_name, "direction": pin.direction,
                    "width": pin.width, "range": port.effective_range, "connected": connected,
                    "tieOff": tie, "isFloating": floating, "stale": stale, "yamlLine": yaml, "verilogLine": verilog,
                    "signalKind": min(kinds, key=_SIGNAL_PRIORITY.index),
                    **self._wire_domains(ref),
                    **flags,
                })
            groups[node].append({
                "id": handle, "label": label, "protocol": protocol, "side": side, "count": len(payloads),
                **({"interfaceId": handle.removesuffix(":out")} if protocol in bundle_protocols else {}),
                "pins": payloads,
            })

        nodes = []
        instances = {item["instance"]: item for item in design_hierarchy["instances"]}
        for block in blocks:
            node = block.block_id
            instance = self.project.instances.get(node)
            module = self.project.modules.get(instance.module_name) if instance else None
            actual = hierarchy.actual(instance_package(self.project, instance), instance) if instance else None
            child_count = len(instances.get(node, {}).get("children", ()))
            sub_spec = find_sub_spec(module.source_file, module.module_name) if module else None
            pins = [pin for group in groups[node] for pin in group["pins"]]
            if instance:
                yaml = self._line("yaml", f"ip:{node}")
                verilog = self._line("verilog", f"ip:{node}")
                severities = self.node_flags[node]
            else:
                yaml = min((pin["yamlLine"] for pin in pins if pin["yamlLine"]), default=self._line("yaml", "top"))
                verilog = min((pin["verilogLine"] for pin in pins if pin["verilogLine"]), default=0)
                severities = set().union(*(self.endpoint_flags[pin["endpoint"]] for pin in pins))
                self._index("yaml", self._line("yaml", "top"), node)
                self._index("verilog", self._line("verilog", "top"), node)
            flags = _flags(severities)
            flags["hasError"] |= block.is_error
            self._index("yaml", yaml, node)
            self._index("verilog", verilog, node)
            region_id = self.region_by_node.get(node)
            nodes.append({
                "id": node, "kind": "ip" if instance else block.kind.lower(),
                "title": node if instance else node.replace("_", " "),
                "subtitle": instance.module_name if instance else self.project.settings.top_module_name,
                "params": instance.parameter_overrides if instance else {}, "yamlLine": yaml, "verilogLine": verilog,
                "parameters": _parameters(module, instance, actual.parameters if actual else {}),
                "sourceFile": module.source_file if module else "", "sourceLine": module.source_line if module else 0,
                "hasChildren": bool(child_count or sub_spec), "childCount": child_count,
                "subSpecPath": str(sub_spec) if sub_spec else "",
                **({
                    "clockDomains": self.domains.instance_clock_domains.get(node, []),
                    "resetDomains": sorted({_reset_name(domain)
                                            for domain in self.domains.instance_reset_domains.get(node, ())}),
                    **({"powerDomain": power_domain}
                       if (power_domain := self.power.instance_domains.get(node)) else {}),
                    "cdcSyncKind": self.domains.instance_cdc_kinds.get(node),
                    "fsms": [_canvas_fsm(fsm) for fsm in self.fsms.get(instance.module_name, ())],
                } if instance else {}),
                **({"regionId": region_id} if region_id else {}),
                **flags, "busGroups": groups[node],
            })
        return nodes

    def _wire_domains(self, source, target=None):
        clocks = self.domains.port_clock_domains
        resets = self.domains.port_reset_domains
        fields = {}
        if clock := clocks.get(source, clocks.get(target)):
            fields["clockDomain"] = clock
        if reset := _reset_name(resets.get(source, resets.get(target))):
            fields["resetDomain"] = reset
        return fields

    def _power_fields(self, source, target, net_name=""):
        crossing = (
            self.power_crossings.get((source, target, net_name))
            or self.power_crossings_by_pair.get((source, target))
        )
        if crossing is not None:
            return {
                "powerDomain": crossing.src_domain,
                "powerCrossing": serialize_power_crossing(crossing),
            }
        _, src_owner, _ = parse_endpoint_ref(source)
        _, dst_owner, _ = parse_endpoint_ref(target)
        domain = self.power.instance_domains.get(src_owner) or self.power.instance_domains.get(dst_owner)
        return {"powerDomain": domain} if domain else {}

    def _edge_domains(self, conn):
        fields = self._wire_domains(conn.source, conn.destination)
        if cdc := self.cdc_by_conn.get(conn.conn_id):
            fields["cdcCrossing"] = {
                "sourceDomain": cdc.source_domain, "targetDomain": cdc.target_domain, "suggestion": cdc.suggestion,
            }
            fields["cdcClassification"] = cdc.classification
            if cdc.cdc_kind is not None:
                fields["cdcKind"] = cdc.cdc_kind
        if rdc := self.rdc_by_endpoints.get((conn.source, conn.destination, conn.net_id)):
            fields["rdcCrossing"] = {
                "srcResetDomain": _reset_name(rdc.src_reset_domain), "dstResetDomain": _reset_name(rdc.dst_reset_domain),
                "classification": rdc.classification, "waived": rdc.waived,
            }
        net = self.project.nets.get(conn.net_id)
        fields.update(self._power_fields(conn.source, conn.destination, net.net_name if net else ""))
        return fields

    def _stale(self, conn):
        net = self.project.nets.get(conn.net_id)
        return conn.status == ConnectionStatus.STALE or bool(net and net.status == NetStatus.STALE)

    def _connection_kind(self, conn, *, bundled=False):
        return classify_signal_kind(
            self.project, conn.source, conn.destination, net=self.project.nets.get(conn.net_id),
            protocols=(self.protocols.get(conn.source, ""), self.protocols.get(conn.destination, "")),
            bundled=bundled,
        )

    def _edge(self, connections, domains):
        first = connections[0]
        net = self.project.nets.get(first.net_id)
        name = net.net_name if net else first.net_id
        source = self.pin_nodes[first.source]
        target = self.pin_nodes[first.destination]
        source_handle = self.handles[first.source]
        target_handle = self.handles[first.destination]
        edge = f"edge_{first.conn_id.removeprefix('conn_')}"
        bundled = len(connections) > 1
        members = []
        severities = set()
        for conn in connections:
            net_record = self.project.nets.get(conn.net_id)
            yaml = self._line("yaml", f"conn:{conn.conn_id}", f"conn:{conn.source}->{conn.destination}")
            _, source_line = self._pin_positions(conn.source)
            _, target_line = self._pin_positions(conn.destination)
            if conn.destination.startswith("TOP:"):
                target_line = self._line("verilog", "assignment:" + conn.destination[4:]) or target_line
            net_line = self._line("verilog", f"net:{net_record.net_name}") if net_record else 0
            label = _mapping_label(conn)
            source_port = self.project.get_endpoint(conn.source)
            target_port = self.project.get_endpoint(conn.destination)
            members.append({
                "connId": conn.conn_id, "netId": conn.net_id,
                "netName": net_record.net_name if net_record else conn.net_id,
                "sourceEndpoint": conn.source, "targetEndpoint": conn.destination,
                "signalKind": self._connection_kind(conn, bundled=bundled),
                "sourceWidth": source_port.width if source_port else None,
                "targetWidth": target_port.width if target_port else None, "invert": bool(conn.invert),
                "yamlLine": yaml, "verilogLine": target_line or net_line or source_line,
                "widthMapping": str(conn.width_mapping), "mappingLabel": f"~ {label}".rstrip() if conn.invert else label,
                **domains,
            })
            member = f"{edge}/{conn.conn_id}" if bundled else edge
            self._index("yaml", yaml, source, edge, member, target, conn.source, conn.destination)
            self._index("verilog", source_line, source, edge, member, conn.source)
            self._index("verilog", target_line, target, edge, member, conn.destination)
            self._index("verilog", net_line, source, edge, member, target, conn.source, conn.destination)
            severities.update(self.endpoint_flags[conn.source], self.endpoint_flags[conn.destination],
                              self.net_flags[conn.net_id])
        mappings = {member["widthMapping"] for member in members}
        labels = {member["mappingLabel"] for member in members}
        mapping_details = {}
        if not bundled:
            source_port = self.project.get_endpoint(first.source)
            target_port = self.project.get_endpoint(first.destination)
            mapping_details = {
                "sourceWidth": source_port.width if source_port else None,
                "targetWidth": target_port.width if target_port else None,
                "mappingMsb": first.mapping_msb, "mappingLsb": first.mapping_lsb,
                "mappingCustom": slice_mapping_pad(first) or "",
                "allowedMappings": allowed_width_mappings(source_port, target_port),
                "invert": bool(first.invert),
            }
            if has_pin_slice_binding(first):
                for key, selection in zip(("srcSlice", "dstSlice"), connection_slices(first)):
                    if selection is not None:
                        mapping_details[key] = selection.as_sv()
        return {
            "id": edge, "netId": first.net_id, "netName": name, "sourceNode": source, "sourceHandle": source_handle,
            "targetNode": target, "targetHandle": target_handle, "sourceEndpoint": first.source,
            "targetEndpoint": first.destination, "isBus": bundled, "busCount": len(connections),
            "label": f"{len(connections)} signals" if bundled else name,
            "signals": [f"{conn.source} -> {conn.destination}" for conn in connections],
            "connIds": [conn.conn_id for conn in connections],
            "members": members,
            "widthMapping": next(iter(mappings)) if len(mappings) == 1 else "MIXED",
            "mappingLabel": next(iter(labels)) if len(labels) == 1 else "Mixed width mappings",
            **mapping_details,
            "isInout": bool(net and net.net_type == NetType.INOUT),
            "signalKind": min((self._connection_kind(conn, bundled=bundled) for conn in connections),
                              key=_SIGNAL_PRIORITY.index),
            **domains,
            "isStale": any(self._stale(conn) for conn in connections), **_flags(severities),
            "yamlLine": members[0]["yamlLine"], "verilogLine": members[0]["verilogLine"],
        }

    def _interface_edge(self, binding):
        source = self.pin_nodes[binding.source]
        target = self.pin_nodes[binding.destination]
        source_handle = self.handles[binding.source]
        target_handle = self.handles[binding.destination]
        edge = f"edge_{binding.binding_id}"
        yaml_line = self._line(
            "yaml", f"interface:{binding.binding_id}", f"interface:{binding.source}->{binding.destination}",
            f"interface:{binding.instance_name}",
        )
        _, source_line = self._pin_positions(binding.source)
        _, target_line = self._pin_positions(binding.destination)
        iface_line = self._line("verilog", f"interface:{binding.instance_name}")
        verilog_line = iface_line or target_line or source_line
        self._index("yaml", yaml_line, source, edge, target, binding.source, binding.destination)
        self._index("verilog", source_line, source, edge, binding.source)
        self._index("verilog", target_line, target, edge, binding.destination)
        self._index("verilog", iface_line, source, edge, target, binding.source, binding.destination)
        severities = set()
        severities.update(self.endpoint_flags[binding.source], self.endpoint_flags[binding.destination])
        return {
            "id": edge,
            "netId": binding.binding_id,
            "netName": binding.instance_name,
            "sourceNode": source,
            "sourceHandle": source_handle,
            "targetNode": target,
            "targetHandle": target_handle,
            "sourceEndpoint": binding.source,
            "targetEndpoint": binding.destination,
            "isBus": False,
            "busCount": 1,
            "label": binding.interface_type,
            "signals": [f"{binding.source} -> {binding.destination}"],
            "connIds": [binding.binding_id],
            "widthMapping": "FULL",
            "mappingLabel": "",
            "isInout": False,
            "signalKind": "sv_interface",
            "interfaceType": binding.interface_type,
            **self._wire_domains(binding.source, binding.destination),
            **self._power_fields(binding.source, binding.destination, binding.instance_name),
            "isStale": False,
            **_flags(severities),
            "yamlLine": yaml_line,
            "verilogLine": verilog_line,
        }

    def edges(self, bundle_buses):
        groups = {}
        domains_by_connection = {}
        for conn in self.project.connections.values():
            if conn.source not in self.handles or conn.destination not in self.handles:
                continue
            source, target = self.handles[conn.source], self.handles[conn.destination]
            kind = self._connection_kind(conn, bundled=True)
            domains = domains_by_connection[conn.conn_id] = self._edge_domains(conn)
            if (bundle_buses and "::bus:" in source and "::bus:" in target and
                    not self._stale(conn) and self.project.nets.get(conn.net_id) and
                    conn.width_mapping == WidthMapping.FULL and not conn.invert and
                    not has_pin_slice_binding(conn) and kind not in ("inout", "clock", "reset")):
                # Keep each bundle's timing metadata valid for every member.
                signature = tuple((name, tuple(value.items()) if isinstance(value, dict) else value)
                                  for name, value in domains.items())
                key = (source, target, signature)
            else:
                key = conn.conn_id
            groups.setdefault(key, []).append(conn)
        result = [self._edge(connections, domains_by_connection[connections[0].conn_id])
                  for connections in groups.values()]
        for binding in self.project.interface_bindings.values():
            if binding.source in self.handles and binding.destination in self.handles:
                result.append(self._interface_edge(binding))
        return result

    def findings(self):
        results = []
        for finding in self.report.findings:
            ref = finding.endpoint
            port = self.project.get_endpoint(ref) if ref else None
            instance = self.project.instances.get(finding.instance)
            module = self.project.modules.get(instance.module_name) if instance else None
            yaml = self._line("yaml", f"net:{finding.net}", f"ip:{finding.instance}")
            verilog = self._line("verilog", f"net:{finding.net}", f"ip:{finding.instance}")
            if ref:
                pin_yaml, pin_verilog = self._pin_positions(ref)
                yaml, verilog = pin_yaml or yaml, pin_verilog or verilog
            waived = finding.severity == DrcSeverity.WAIVED
            severity = finding.original_severity if waived else finding.severity
            fixes = _fixes(finding, port)
            if not ref and fixes:
                for fix in fixes:
                    fix["endpoint"] = f"{finding.instance or '*'}.{finding.port or '*'}"
            results.append({
                "ruleId": finding.rule_id, "severity": severity.name, "instance": finding.instance, "port": finding.port,
                "endpoint": ref, "net": finding.net, "description": finding.description,
                "rtlFile": module.source_file if module else "",
                "rtlLine": (getattr(port, "source_line", 0) or module.source_line) if module else 0,
                "yamlLine": yaml, "verilogLine": verilog, "waived": waived, "quickFixes": fixes,
            })
        return results


def build_canvas_state(loaded: LoadedSpec, drc_report: DrcReport, *, bundle_buses: bool = True) -> dict:
    canvas = _Canvas(loaded, drc_report)
    project = loaded.project
    hierarchy = _HierarchyLookup(project)
    design_hierarchy = _design_hierarchy(canvas, hierarchy)
    filtered, filtered_count = filter_hierarchy_dict({"children": design_hierarchy["instances"]}, project.primitive_filter)
    design_hierarchy["instances"] = filtered["children"]
    nodes = canvas.nodes(design_hierarchy, hierarchy)
    edges = canvas.edges(bundle_buses)
    findings = canvas.findings()
    language = project.settings.wrapper_language
    top = project.settings.top_module_name
    spec_path = str(loaded.yaml_path) if loaded.yaml_path else ""
    rtl_path = str(canvas.rtl_path)
    render = loaded.rtl_render or RtlRender(loaded.wrapper_code)
    source_path = str(render.original_path) if render.original_path else None
    hierarchy_path = source_path or rtl_path
    return {
        "protocolVersion": 2, "topModule": top,
        "domainSummary": {
            "clockDomains": sorted({name for domains in canvas.domains.instance_clock_domains.values()
                                    for name in domains}),
            "resetDomains": sorted({_reset_name(domain) for domains in canvas.domains.instance_reset_domains.values()
                                    for domain in domains}),
            "filteredPrimitiveCount": filtered_count,
        },
        "clockResetTrees": serialize_clock_reset_trees(canvas.clock_reset_trees),
        "addressMap": serialize_address_map(canvas.address_map),
        "powerSummary": serialize_power_summary(canvas.power),
        "ioPadRing": serialize_pad_ring(validate_pad_ring(project, project.io_pad_ring)),
        "dftPins": serialize_dft_pins(canvas.dft_pins),
        "language": "sv" if language == "systemverilog" else language, "yamlPath": spec_path,
        "wrapperPath": rtl_path, "wrapperCode": loaded.wrapper_code,
        "originalRtlPath": source_path, "sourceLineMap": render.source_line_map,
        "rtlRenderMode": render.mode, "sourceHasChanges": render.has_changes,
        "patchHunkCount": render.hunk_count, "patchUnifiedDiff": render.unified_diff,
        "patchFallbackReason": render.reason, "partialImport": is_partial_import(project),
        "hierarchyContext": {
            "mode": "editable", "canPromoteEditable": False, "rtlFile": hierarchy_path, "specPath": spec_path,
            "breadcrumb": [{"instance": top, "module": top, "sourceFile": hierarchy_path, "specPath": spec_path}],
        },
        "stats": {
            "ips": len(project.instances), "modules": len(project.modules),
            "connections": len(project.connections) + len(project.interface_bindings),
            "topPorts": len(project.top_ports), "drcErrors": drc_report.error_count, "drcWarnings": drc_report.warning_count,
        },
        "ipTree": _ip_tree(project, hierarchy), "designHierarchy": design_hierarchy,
        "nodes": nodes, "edges": edges, "drcFindings": findings,
        "issues": spec_issues(loaded),
        "concats": [
            {"target": target, "sources": binding.sources, **(
                {"verilogLine": line} if (line := loaded.verilog_line_map.get(f"concat:{target}")) else {}
            )}
            for target, binding in project.concats.items()
        ],
        "savedPositions": getattr(project, "saved_positions", None) or {},
        "portOrder": {
            node_id: list(order)
            for node_id, order in (getattr(project, "port_order", None) or {}).items()
            if order
        },
        "edgeWaypoints": {
            edge_id: [dict(pt) for pt in points]
            for edge_id, points in (getattr(project, "edge_waypoints", None) or {}).items()
            if points
        },
        **(
            {"gitRefs": git_refs}
            if loaded.yaml_path is not None
            and loaded.rtl_path is None
            and not getattr(loaded, "is_virtual_draft", False)
            and loaded.yaml_path.is_file()
            and (git_refs := serialize_git_refs(list_git_refs_for_spec(loaded.yaml_path)))
            else {}
        ),
        "regions": [
            {"id": region["id"], "label": region["label"], "nodeIds": list(region["nodes"])}
            for region in getattr(project, "regions", ())
        ],
        "teamConventions": {
            "busTemplates": [tpl.to_dict() for tpl in resolve_bus_templates(project)],
            "naming": (
                naming.to_dict()
                if (naming := resolve_naming_convention(project)) is not None
                else None
            ),
        },
        "lineIndex": {document: {line: list(ids) for line, ids in index.items()}
                      for document, index in canvas.index.items()},
    }
