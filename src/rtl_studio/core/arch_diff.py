"""Visual architecture diff engine for comparing Chip Composer projects and Git refs."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from rtl_studio.checker.cdc import CdcCrossing, RdcCrossing, ResetDomain, analyze_domains
from rtl_studio.checker.power_domain import _instance_attrs
from rtl_studio.core.bit_slice import connection_slices, slice_mapping_pad
from rtl_studio.core.models import NetType, PortDirection, parse_endpoint_ref
from rtl_studio.core.project import Project

DiffStatus = Literal["added", "removed", "modified"]
NodeEdgeStatus = Literal["added", "removed", "modified", "unchanged"]


@dataclass
class InstanceDiff:
    instance_name: str
    status: DiffStatus
    module_name: str
    old_module_name: str | None = None
    param_changes: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    region_change: tuple[str | None, str | None] | None = None
    power_domain_change: tuple[str | None, str | None] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance_name": self.instance_name,
            "status": self.status,
            "module_name": self.module_name,
            "old_module_name": self.old_module_name,
            "param_changes": {k: [v[0], v[1]] for k, v in self.param_changes.items()},
            "region_change": list(self.region_change) if self.region_change is not None else None,
            "power_domain_change": list(self.power_domain_change) if self.power_domain_change is not None else None,
        }


@dataclass
class NetDiff:
    net_name: str
    status: DiffStatus
    added_endpoints: list[str] = field(default_factory=list)
    removed_endpoints: list[str] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "net_name": self.net_name,
            "status": self.status,
            "added_endpoints": list(self.added_endpoints),
            "removed_endpoints": list(self.removed_endpoints),
            "detail": self.detail,
        }


@dataclass
class PortDiff:
    port_name: str
    status: DiffStatus
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "port_name": self.port_name,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass
class CrossingDiff:
    kind: Literal["cdc", "rdc"]
    status: Literal["introduced", "resolved"]
    net_name: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "status": self.status,
            "net_name": self.net_name,
            "detail": self.detail,
        }


@dataclass
class ArchitectureDiffReport:
    base_label: str
    head_label: str
    instance_diffs: list[InstanceDiff]
    net_diffs: list[NetDiff]
    top_port_diffs: list[PortDiff]
    interface_diffs: list[dict[str, Any]]
    tie_off_diffs: list[dict[str, Any]]
    floating_diffs: list[dict[str, Any]]
    crossing_diffs: list[CrossingDiff]
    node_statuses: dict[str, NodeEdgeStatus]
    edge_statuses: dict[str, NodeEdgeStatus]
    summary: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_label": self.base_label,
            "head_label": self.head_label,
            "instance_diffs": [item.to_dict() for item in self.instance_diffs],
            "net_diffs": [item.to_dict() for item in self.net_diffs],
            "top_port_diffs": [item.to_dict() for item in self.top_port_diffs],
            "interface_diffs": [dict(item) for item in self.interface_diffs],
            "tie_off_diffs": [dict(item) for item in self.tie_off_diffs],
            "floating_diffs": [dict(item) for item in self.floating_diffs],
            "crossing_diffs": [item.to_dict() for item in self.crossing_diffs],
            "node_statuses": dict(self.node_statuses),
            "edge_statuses": dict(self.edge_statuses),
            "summary": dict(self.summary),
        }


def _instance_region_map(project: Project) -> dict[str, str]:
    regions = getattr(project, "regions", None)
    if not regions:
        gui_state = getattr(getattr(project, "settings", None), "gui_state", None)
        if isinstance(gui_state, dict):
            regions = gui_state.get("regions")
    mapping: dict[str, str] = {}
    if not isinstance(regions, list):
        return mapping
    for entry in regions:
        if not isinstance(entry, dict):
            continue
        region_id = entry.get("id") or entry.get("label")
        nodes = entry.get("nodes") if "nodes" in entry else entry.get("nodeIds", [])
        if not isinstance(region_id, str) or not region_id or not isinstance(nodes, list):
            continue
        for node in nodes:
            if isinstance(node, str) and node:
                mapping[node] = region_id
    return mapping


def _instance_power_domain_map(project: Project) -> dict[str, str]:
    mapping: dict[str, str] = {}
    raw_domains = getattr(project, "power_domains", None) or []
    if isinstance(raw_domains, dict):
        for name, spec in raw_domains.items():
            instances = (spec or {}).get("instances", []) if isinstance(spec, dict) else []
            for inst in instances:
                mapping[str(inst)] = str(name)
    else:
        for spec in raw_domains:
            if isinstance(spec, dict):
                name = spec.get("name", "")
                instances = spec.get("instances", [])
            else:
                name = getattr(spec, "name", "")
                instances = getattr(spec, "instances", [])
            if not name:
                continue
            for inst in instances:
                mapping[str(inst)] = str(name)
    for inst, attr in _instance_attrs(project).items():
        if attr.domain and inst not in mapping:
            mapping[inst] = attr.domain
    return mapping


@dataclass(frozen=True)
class _ConnSig:
    source: str
    destination: str
    width_mapping: str
    mapping_msb: int | None
    mapping_lsb: int | None
    src_slice: str | None
    dst_slice: str | None
    pad: str
    invert: bool


@dataclass
class _NetSnapshot:
    net_name: str
    net_type: NetType
    width: int
    driver: str | None
    endpoints: set[str]
    connections: dict[tuple[str, str, str], _ConnSig]


def _format_slice_pair(src_slice: str | None, dst_slice: str | None) -> str:
    return f"src={src_slice or 'full'}, dst={dst_slice or 'full'}"


def _format_mapping(sig: _ConnSig) -> str:
    parts = [sig.width_mapping]
    if sig.mapping_msb is not None or sig.mapping_lsb is not None:
        parts.append(f"[{sig.mapping_msb}:{sig.mapping_lsb}]")
    if sig.pad:
        parts.append(f"pad={sig.pad}")
    return " ".join(parts)


def _snapshot_nets(project: Project) -> dict[str, _NetSnapshot]:
    by_net_id: dict[str, list[Any]] = {}
    for conn in project.connections.values():
        by_net_id.setdefault(conn.net_id, []).append(conn)

    snapshots: dict[str, _NetSnapshot] = {}
    for net in project.nets.values():
        conns = by_net_id.get(net.net_id, [])
        endpoints: set[str] = set()
        if net.net_type == NetType.INOUT:
            endpoints.update(net.inout_members)
        else:
            if net.driver:
                endpoints.add(net.driver)
            endpoints.update(net.sinks)

        conn_map: dict[tuple[str, str, str], _ConnSig] = {}
        for conn in conns:
            endpoints.add(conn.source)
            endpoints.add(conn.destination)
            src_sel, dst_sel = connection_slices(conn, net)
            src_sv = src_sel.as_sv() if src_sel is not None else None
            dst_sv = dst_sel.as_sv() if dst_sel is not None else None
            pad = slice_mapping_pad(conn) or ""
            key = (conn.source, conn.destination, dst_sv or "")
            conn_map[key] = _ConnSig(
                source=conn.source,
                destination=conn.destination,
                width_mapping=str(conn.width_mapping),
                mapping_msb=conn.mapping_msb,
                mapping_lsb=conn.mapping_lsb,
                src_slice=src_sv,
                dst_slice=dst_sv,
                pad=pad,
                invert=bool(conn.invert),
            )

        snapshots[net.net_name] = _NetSnapshot(
            net_name=net.net_name,
            net_type=net.net_type,
            width=net.width,
            driver=net.driver,
            endpoints=endpoints,
            connections=conn_map,
        )
    return snapshots


def _diff_instances(
    base_project: Project, head_project: Project,
) -> tuple[list[InstanceDiff], dict[str, NodeEdgeStatus]]:
    base_regions = _instance_region_map(base_project)
    head_regions = _instance_region_map(head_project)
    base_pds = _instance_power_domain_map(base_project)
    head_pds = _instance_power_domain_map(head_project)

    diffs: list[InstanceDiff] = []
    node_statuses: dict[str, NodeEdgeStatus] = {}
    all_names = sorted(set(base_project.instances) | set(head_project.instances))

    for name in all_names:
        b_inst = base_project.instances.get(name)
        h_inst = head_project.instances.get(name)
        if b_inst is None and h_inst is not None:
            diffs.append(InstanceDiff(
                instance_name=name,
                status="added",
                module_name=h_inst.module_name,
            ))
            node_statuses[name] = "added"
            continue
        if b_inst is not None and h_inst is None:
            diffs.append(InstanceDiff(
                instance_name=name,
                status="removed",
                module_name=b_inst.module_name,
            ))
            node_statuses[name] = "removed"
            continue
        assert b_inst is not None and h_inst is not None

        old_module = b_inst.module_name if b_inst.module_name != h_inst.module_name else None
        b_params = {str(k): str(v) for k, v in b_inst.parameter_overrides.items()}
        h_params = {str(k): str(v) for k, v in h_inst.parameter_overrides.items()}
        param_changes = {
            key: (b_params.get(key), h_params.get(key))
            for key in sorted(set(b_params) | set(h_params))
            if b_params.get(key) != h_params.get(key)
        }
        b_reg, h_reg = base_regions.get(name), head_regions.get(name)
        region_change = (b_reg, h_reg) if b_reg != h_reg else None
        b_pd, h_pd = base_pds.get(name), head_pds.get(name)
        pd_change = (b_pd, h_pd) if b_pd != h_pd else None

        if old_module is not None or param_changes or region_change is not None or pd_change is not None:
            diffs.append(InstanceDiff(
                instance_name=name,
                status="modified",
                module_name=h_inst.module_name,
                old_module_name=old_module,
                param_changes=param_changes,
                region_change=region_change,
                power_domain_change=pd_change,
            ))
            node_statuses[name] = "modified"
        else:
            node_statuses[name] = "unchanged"

    return diffs, node_statuses


def _diff_top_ports(
    base_project: Project, head_project: Project,
) -> tuple[list[PortDiff], dict[str, NodeEdgeStatus]]:
    diffs: list[PortDiff] = []
    changed_names: set[str] = set()
    for name in sorted(set(base_project.top_ports) | set(head_project.top_ports)):
        b_port = base_project.top_ports.get(name)
        h_port = head_project.top_ports.get(name)
        if b_port is None and h_port is not None:
            diffs.append(PortDiff(name, "added", f"{h_port.direction.value} width={h_port.width}"))
            changed_names.add(name)
        elif b_port is not None and h_port is None:
            diffs.append(PortDiff(name, "removed", f"{b_port.direction.value} width={b_port.width}"))
            changed_names.add(name)
        elif b_port is not None and h_port is not None:
            parts: list[str] = []
            if b_port.direction != h_port.direction:
                parts.append(f"direction: {b_port.direction.value} -> {h_port.direction.value}")
            if b_port.width != h_port.width:
                parts.append(f"width: {b_port.width} -> {h_port.width}")
            elif b_port.effective_range != h_port.effective_range:
                parts.append(f"range: {b_port.effective_range} -> {h_port.effective_range}")
            if b_port.signed != h_port.signed:
                parts.append(f"signed: {b_port.signed} -> {h_port.signed}")
            if b_port.data_type != h_port.data_type:
                parts.append(f"data_type: {b_port.data_type} -> {h_port.data_type}")
            if parts:
                diffs.append(PortDiff(name, "modified", "; ".join(parts)))
                changed_names.add(name)

    top_statuses: dict[str, NodeEdgeStatus] = {}
    for node_id, directions in (
        ("TOP_IN", (PortDirection.INPUT, PortDirection.INOUT)),
        ("TOP_OUT", (PortDirection.OUTPUT, PortDirection.INOUT)),
    ):
        base_side = {n for n, p in base_project.top_ports.items() if p.direction in directions}
        head_side = {n for n, p in head_project.top_ports.items() if p.direction in directions}
        if not base_side and not head_side:
            continue
        if not base_side and head_side:
            top_statuses[node_id] = "added"
        elif base_side and not head_side:
            top_statuses[node_id] = "removed"
        elif (base_side | head_side) & changed_names:
            top_statuses[node_id] = "modified"
        else:
            top_statuses[node_id] = "unchanged"
    return diffs, top_statuses


def _diff_nets(
    base_project: Project, head_project: Project,
) -> tuple[list[NetDiff], dict[str, NodeEdgeStatus]]:
    base_nets = _snapshot_nets(base_project)
    head_nets = _snapshot_nets(head_project)
    diffs: list[NetDiff] = []
    edge_statuses: dict[str, NodeEdgeStatus] = {}

    for name in sorted(set(base_nets) | set(head_nets)):
        b_net = base_nets.get(name)
        h_net = head_nets.get(name)
        if b_net is None and h_net is not None:
            endpoints = sorted(h_net.endpoints)
            detail = f"Added net ({h_net.width}b, {len(endpoints)} endpoints)"
            diffs.append(NetDiff(name, "added", added_endpoints=endpoints, detail=detail))
            edge_statuses[name] = "added"
            continue
        if b_net is not None and h_net is None:
            endpoints = sorted(b_net.endpoints)
            detail = f"Removed net ({b_net.width}b, {len(endpoints)} endpoints)"
            diffs.append(NetDiff(name, "removed", removed_endpoints=endpoints, detail=detail))
            edge_statuses[name] = "removed"
            continue
        assert b_net is not None and h_net is not None

        added_ep = sorted(h_net.endpoints - b_net.endpoints)
        removed_ep = sorted(b_net.endpoints - h_net.endpoints)
        details: list[str] = []
        if b_net.net_type != h_net.net_type:
            details.append(f"type: {b_net.net_type.value} -> {h_net.net_type.value}")
        if b_net.driver != h_net.driver:
            details.append(f"driver: {b_net.driver or 'none'} -> {h_net.driver or 'none'}")
        if b_net.width != h_net.width:
            details.append(f"width: {b_net.width} -> {h_net.width}")

        for key in sorted(set(b_net.connections) | set(h_net.connections)):
            b_sig = b_net.connections.get(key)
            h_sig = h_net.connections.get(key)
            label = f"{key[0]}->{key[1]}{key[2]}"
            if b_sig is None and h_sig is not None:
                if key[0] in b_net.endpoints and key[1] in b_net.endpoints:
                    details.append(
                        f"added binding {label} ({_format_slice_pair(h_sig.src_slice, h_sig.dst_slice)})"
                    )
            elif b_sig is not None and h_sig is None:
                if key[0] in h_net.endpoints and key[1] in h_net.endpoints:
                    details.append(
                        f"removed binding {label} ({_format_slice_pair(b_sig.src_slice, b_sig.dst_slice)})"
                    )
            elif b_sig is not None and h_sig is not None and b_sig != h_sig:
                if b_sig.invert != h_sig.invert:
                    details.append(f"{label}: invert {b_sig.invert} -> {h_sig.invert}")
                if (b_sig.src_slice, b_sig.dst_slice) != (h_sig.src_slice, h_sig.dst_slice):
                    details.append(
                        f"{label}: slice {_format_slice_pair(b_sig.src_slice, b_sig.dst_slice)} -> "
                        f"{_format_slice_pair(h_sig.src_slice, h_sig.dst_slice)}"
                    )
                if (b_sig.width_mapping, b_sig.mapping_msb, b_sig.mapping_lsb, b_sig.pad) != (
                    h_sig.width_mapping, h_sig.mapping_msb, h_sig.mapping_lsb, h_sig.pad,
                ):
                    details.append(f"{label}: mapping {_format_mapping(b_sig)} -> {_format_mapping(h_sig)}")

        if added_ep or removed_ep or details:
            if not details:
                ep_parts = []
                if added_ep:
                    ep_parts.append(f"+{len(added_ep)} endpoint(s)")
                if removed_ep:
                    ep_parts.append(f"-{len(removed_ep)} endpoint(s)")
                details.append(", ".join(ep_parts))
            diffs.append(NetDiff(
                name, "modified",
                added_endpoints=added_ep,
                removed_endpoints=removed_ep,
                detail="; ".join(details),
            ))
            edge_statuses[name] = "modified"
        else:
            edge_statuses[name] = "unchanged"

    return diffs, edge_statuses


def _diff_interfaces(
    base_project: Project, head_project: Project,
) -> tuple[list[dict[str, Any]], dict[str, NodeEdgeStatus]]:
    base_ifaces = {b.instance_name: b for b in base_project.interface_bindings.values()}
    head_ifaces = {b.instance_name: b for b in head_project.interface_bindings.values()}
    diffs: list[dict[str, Any]] = []
    statuses: dict[str, NodeEdgeStatus] = {}

    for name in sorted(set(base_ifaces) | set(head_ifaces)):
        b_if = base_ifaces.get(name)
        h_if = head_ifaces.get(name)
        if b_if is None and h_if is not None:
            diffs.append({
                "name": name,
                "status": "added",
                "interface_type": h_if.interface_type,
                "source": h_if.source,
                "destination": h_if.destination,
                "source_modport": h_if.source_modport,
                "destination_modport": h_if.destination_modport,
                "params": dict(h_if.params),
                "detail": f"{h_if.interface_type}: {h_if.source} -> {h_if.destination}",
            })
            statuses[name] = "added"
        elif b_if is not None and h_if is None:
            diffs.append({
                "name": name,
                "status": "removed",
                "interface_type": b_if.interface_type,
                "source": b_if.source,
                "destination": b_if.destination,
                "source_modport": b_if.source_modport,
                "destination_modport": b_if.destination_modport,
                "params": dict(b_if.params),
                "detail": f"{b_if.interface_type}: {b_if.source} -> {b_if.destination}",
            })
            statuses[name] = "removed"
        elif b_if is not None and h_if is not None:
            parts: list[str] = []
            if b_if.interface_type != h_if.interface_type:
                parts.append(f"type: {b_if.interface_type} -> {h_if.interface_type}")
            if (b_if.source, b_if.destination) != (h_if.source, h_if.destination):
                parts.append(f"endpoints: {b_if.source}->{b_if.destination} -> {h_if.source}->{h_if.destination}")
            if (b_if.source_modport, b_if.destination_modport) != (h_if.source_modport, h_if.destination_modport):
                parts.append(
                    f"modports: {b_if.source_modport}/{b_if.destination_modport} -> "
                    f"{h_if.source_modport}/{h_if.destination_modport}"
                )
            if dict(b_if.params) != dict(h_if.params):
                parts.append(f"params: {dict(b_if.params)} -> {dict(h_if.params)}")
            if parts:
                diffs.append({
                    "name": name,
                    "status": "modified",
                    "interface_type": h_if.interface_type,
                    "source": h_if.source,
                    "destination": h_if.destination,
                    "source_modport": h_if.source_modport,
                    "destination_modport": h_if.destination_modport,
                    "params": dict(h_if.params),
                    "detail": "; ".join(parts),
                })
                statuses[name] = "modified"
            else:
                statuses[name] = "unchanged"

    return diffs, statuses


def _diff_tie_offs(base_project: Project, head_project: Project) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    for ref in sorted(set(base_project.tie_offs) | set(head_project.tie_offs)):
        b_val = base_project.tie_offs.get(ref)
        h_val = head_project.tie_offs.get(ref)
        if b_val is None and h_val is not None:
            diffs.append({
                "endpoint": ref,
                "status": "added",
                "old_value": None,
                "new_value": h_val,
                "detail": f"Tied to {h_val}",
            })
        elif b_val is not None and h_val is None:
            diffs.append({
                "endpoint": ref,
                "status": "removed",
                "old_value": b_val,
                "new_value": None,
                "detail": f"Removed tie-off ({b_val})",
            })
        elif b_val != h_val:
            diffs.append({
                "endpoint": ref,
                "status": "modified",
                "old_value": b_val,
                "new_value": h_val,
                "detail": f"{b_val} -> {h_val}",
            })
    return diffs


def _diff_floating_outputs(base_project: Project, head_project: Project) -> list[dict[str, Any]]:
    base_floats = base_project.intentional_float_endpoints()
    head_floats = head_project.intentional_float_endpoints()
    diffs: list[dict[str, Any]] = []
    for ref in sorted(head_floats - base_floats):
        diffs.append({
            "endpoint": ref,
            "status": "added",
            "detail": f"Marked {ref} as intentional NC",
        })
    for ref in sorted(base_floats - head_floats):
        diffs.append({
            "endpoint": ref,
            "status": "removed",
            "detail": f"Unmarked {ref} from intentional NC",
        })
    return diffs


def _format_reset_domain(domain: ResetDomain) -> str:
    if domain == "none":
        return "none"
    return f"{domain.name} [{domain.polarity}]"


def _is_unplanned_cdc(project: Project, crossing: CdcCrossing) -> bool:
    if crossing.classification != "unplanned":
        return False
    try:
        is_top, owner, port = parse_endpoint_ref(crossing.target_endpoint)
    except ValueError:
        return True
    return is_top or project.find_waiver("CDC_CROSSING", owner, port) is None


def _is_unplanned_rdc(crossing: RdcCrossing) -> bool:
    return crossing.classification == "unplanned" and not crossing.waived


def _diff_crossings(base_project: Project, head_project: Project, head_domains=None) -> list[CrossingDiff]:
    base_domains = analyze_domains(base_project)
    if head_domains is None:
        head_domains = analyze_domains(head_project)

    base_cdc = {
        (c.source_endpoint, c.target_endpoint, c.source_domain, c.target_domain): c
        for c in base_domains.cdc_crossings if _is_unplanned_cdc(base_project, c)
    }
    head_cdc = {
        (c.source_endpoint, c.target_endpoint, c.source_domain, c.target_domain): c
        for c in head_domains.cdc_crossings if _is_unplanned_cdc(head_project, c)
    }

    base_rdc = {
        (c.src_endpoint, c.dst_endpoint, _format_reset_domain(c.src_reset_domain),
         _format_reset_domain(c.dst_reset_domain)): c
        for c in base_domains.rdc_crossings if _is_unplanned_rdc(c)
    }
    head_rdc = {
        (c.src_endpoint, c.dst_endpoint, _format_reset_domain(c.src_reset_domain),
         _format_reset_domain(c.dst_reset_domain)): c
        for c in head_domains.rdc_crossings if _is_unplanned_rdc(c)
    }

    diffs: list[CrossingDiff] = []
    for key in sorted(set(head_cdc) - set(base_cdc)):
        c = head_cdc[key]
        diffs.append(CrossingDiff(
            kind="cdc",
            status="introduced",
            net_name=c.net_name,
            detail=f"{c.source_endpoint} -> {c.target_endpoint} ({c.source_domain} -> {c.target_domain})",
        ))
    for key in sorted(set(base_cdc) - set(head_cdc)):
        c = base_cdc[key]
        diffs.append(CrossingDiff(
            kind="cdc",
            status="resolved",
            net_name=c.net_name,
            detail=f"{c.source_endpoint} -> {c.target_endpoint} ({c.source_domain} -> {c.target_domain})",
        ))
    for key in sorted(set(head_rdc) - set(base_rdc)):
        c = head_rdc[key]
        diffs.append(CrossingDiff(
            kind="rdc",
            status="introduced",
            net_name=c.net_name,
            detail=f"{c.src_endpoint} -> {c.dst_endpoint} ({key[2]} -> {key[3]} on {c.clock_domain})",
        ))
    for key in sorted(set(base_rdc) - set(head_rdc)):
        c = base_rdc[key]
        diffs.append(CrossingDiff(
            kind="rdc",
            status="resolved",
            net_name=c.net_name,
            detail=f"{c.src_endpoint} -> {c.dst_endpoint} ({key[2]} -> {key[3]} on {c.clock_domain})",
        ))

    diffs.sort(key=lambda item: (item.kind, item.status, item.net_name, item.detail))
    return diffs


def compute_architecture_diff(
    base_project: Project,
    head_project: Project,
    *,
    base_label: str = "base",
    head_label: str = "current",
    head_domains=None,
) -> ArchitectureDiffReport:
    """Compare two in-memory Project graphs without mutating disk state."""
    instance_diffs, inst_statuses = _diff_instances(base_project, head_project)
    top_port_diffs, top_statuses = _diff_top_ports(base_project, head_project)
    net_diffs, net_statuses = _diff_nets(base_project, head_project)
    interface_diffs, iface_statuses = _diff_interfaces(base_project, head_project)
    tie_off_diffs = _diff_tie_offs(base_project, head_project)
    floating_diffs = _diff_floating_outputs(base_project, head_project)
    crossing_diffs = _diff_crossings(base_project, head_project, head_domains)

    node_statuses: dict[str, NodeEdgeStatus] = {**inst_statuses, **top_statuses}
    edge_statuses: dict[str, NodeEdgeStatus] = {**net_statuses, **iface_statuses}

    summary = {
        "addedInstances": sum(1 for item in instance_diffs if item.status == "added"),
        "removedInstances": sum(1 for item in instance_diffs if item.status == "removed"),
        "modifiedInstances": sum(1 for item in instance_diffs if item.status == "modified"),
        "addedNets": sum(1 for item in net_diffs if item.status == "added"),
        "removedNets": sum(1 for item in net_diffs if item.status == "removed"),
        "modifiedNets": sum(1 for item in net_diffs if item.status == "modified"),
        "introducedCrossings": sum(1 for item in crossing_diffs if item.status == "introduced"),
        "resolvedCrossings": sum(1 for item in crossing_diffs if item.status == "resolved"),
        "totalChanges": (
            len(instance_diffs)
            + len(net_diffs)
            + len(top_port_diffs)
            + len(interface_diffs)
            + len(tie_off_diffs)
            + len(floating_diffs)
            + len(crossing_diffs)
        ),
    }

    return ArchitectureDiffReport(
        base_label=base_label,
        head_label=head_label,
        instance_diffs=instance_diffs,
        net_diffs=net_diffs,
        top_port_diffs=top_port_diffs,
        interface_diffs=interface_diffs,
        tie_off_diffs=tie_off_diffs,
        floating_diffs=floating_diffs,
        crossing_diffs=crossing_diffs,
        node_statuses=node_statuses,
        edge_statuses=edge_statuses,
        summary=summary,
    )


_INVALID_REF_RE = re.compile(r"[\s\x00-\x1f\x7f]")


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return None


def _validate_git_ref(git_ref: str) -> str:
    if not isinstance(git_ref, str):
        raise ValueError(f"Invalid git ref: {git_ref!r}")
    ref = git_ref.strip()
    if not ref or ref.startswith("-") or _INVALID_REF_RE.search(ref):
        raise ValueError(f"Invalid git ref: {git_ref!r}")
    return ref


def _git_repo_and_relpath(spec_path: str | Path) -> tuple[Path, Path, str] | None:
    spec = Path(spec_path).resolve()
    cwd = spec.parent if spec.parent.exists() else None
    if cwd is None:
        return None
    top = _run_git(cwd, "rev-parse", "--show-toplevel")
    if top is None or top.returncode != 0:
        return None
    repo_root = Path(top.stdout.strip()).resolve()
    try:
        rel_path = spec.relative_to(repo_root).as_posix()
    except ValueError:
        return None
    return spec, repo_root, rel_path


def list_git_refs_for_spec(spec_path: str | Path, limit: int = 12) -> list[dict[str, str]]:
    """Return recent Git refs (HEAD, branches, commits) containing spec_path, or [] outside Git."""
    if limit <= 0:
        return []
    resolved = _git_repo_and_relpath(spec_path)
    if resolved is None:
        return []
    _, repo_root, rel_path = resolved

    results: list[dict[str, str]] = []
    seen_refs: set[str] = set()

    head_exists = _run_git(repo_root, "cat-file", "-e", f"HEAD:{rel_path}")
    if head_exists is not None and head_exists.returncode == 0:
        head_info = _run_git(repo_root, "show", "-s", "--format=%H%x1f%h%x1f%s%x1f%cs%x1f%an", "HEAD")
        if head_info is not None and head_info.returncode == 0:
            parts = head_info.stdout.strip().split("\x1f")
            if len(parts) == 5:
                full_hash, short_hash, subject, date, author = parts
                results.append({
                    "ref": "HEAD",
                    "kind": "head",
                    "hash": full_hash,
                    "short_hash": short_hash,
                    "label": f"HEAD ({short_hash}) — {subject}",
                    "subject": subject,
                    "date": date,
                    "author": author,
                })
                seen_refs.add("HEAD")

    branch_proc = _run_git(
        repo_root, "for-each-ref", "--sort=-committerdate", f"--count={limit}",
        "--format=%(refname:short)%1f%(objectname)%1f%(objectname:short)%1f%(subject)%1f%(committerdate:short)%1f%(authorname)",
        "refs/heads",
    )
    if branch_proc is not None and branch_proc.returncode == 0:
        for line in branch_proc.stdout.splitlines():
            parts = line.split("\x1f")
            if len(parts) != 6:
                continue
            branch, full_hash, short_hash, subject, date, author = parts
            if not branch or branch in seen_refs:
                continue
            has_spec = _run_git(repo_root, "cat-file", "-e", f"{branch}:{rel_path}")
            if has_spec is None or has_spec.returncode != 0:
                continue
            results.append({
                "ref": branch,
                "kind": "branch",
                "hash": full_hash,
                "short_hash": short_hash,
                "label": f"{branch} ({short_hash}) — {subject}",
                "subject": subject,
                "date": date,
                "author": author,
            })
            seen_refs.add(branch)

    log_proc = _run_git(
        repo_root, "log", f"-n{limit}", "--diff-filter=AMCR",
        "--pretty=format:%H%x1f%h%x1f%s%x1f%cs%x1f%an", "--", rel_path,
    )
    if log_proc is not None and log_proc.returncode == 0:
        for line in log_proc.stdout.splitlines():
            parts = line.split("\x1f")
            if len(parts) != 5:
                continue
            full_hash, short_hash, subject, date, author = parts
            if not short_hash or short_hash in seen_refs:
                continue
            results.append({
                "ref": short_hash,
                "kind": "commit",
                "hash": full_hash,
                "short_hash": short_hash,
                "label": f"{short_hash} — {subject}",
                "subject": subject,
                "date": date,
                "author": author,
            })
            seen_refs.add(short_hash)

    return results


def diff_spec_against_git_ref(
    spec_path: str | Path,
    git_ref: str = "HEAD",
    *,
    text_override: str | None = None,
    head_project: Project | None = None,
    head_domains=None,
) -> ArchitectureDiffReport:
    """Compare a working-tree spec file against its revision at git_ref without leaving temp files."""
    ref = _validate_git_ref(git_ref)
    spec = Path(spec_path).resolve()
    if not spec.is_file():
        raise ValueError(f"Spec file does not exist: {spec_path}")

    resolved = _git_repo_and_relpath(spec)
    if resolved is None:
        raise ValueError(f"Spec file is not inside a Git repository: {spec}")
    _, repo_root, rel_path = resolved

    verify = _run_git(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if verify is None or verify.returncode != 0:
        raise ValueError(f"Invalid or unknown git ref: {ref!r}")

    show = _run_git(repo_root, "show", f"{ref}:{rel_path}")
    if show is None or show.returncode != 0:
        raise ValueError(f"Spec file {rel_path!r} does not exist at git ref {ref!r}")

    from rtl_studio.server.yaml_spec import parse_spec

    try:
        base_project = parse_spec(spec, show.stdout).project
    except (ValueError, FileNotFoundError, OSError) as exc:
        raise ValueError(f"Failed to load spec {rel_path!r} at git ref {ref!r}: {exc}") from None

    if head_project is None:
        try:
            head_project = parse_spec(spec, text_override).project
        except (ValueError, FileNotFoundError, OSError) as exc:
            raise ValueError(f"Failed to load current spec {spec.name!r}: {exc}") from None

    return compute_architecture_diff(
        base_project,
        head_project,
        base_label=ref,
        head_label="working",
        head_domains=head_domains,
    )
