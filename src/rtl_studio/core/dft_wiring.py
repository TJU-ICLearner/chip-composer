"""Discover conventional DFT pins and broadcast a wrapper input to them."""

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Literal

from .connection_engine import ConnectionIndex
from .models import PortDirection, TopPort, make_inst_ref, make_top_ref
from .naming import suggest_net_name
from .project import Project


_SIGNAL_ALIASES = {
    "scan_mode": ("scan_mode", "dft_scan_mode", "i_scan_mode"),
    "scan_en": ("scan_en", "se", "dft_scan_en", "i_scan_en"),
    "test_mode": ("test_mode", "test_en", "tm", "dft_test_mode", "i_test_mode"),
    "mbist_en": ("mbist_en", "bist_en", "dft_mbist_en"),
    "cg_bypass": ("cg_bypass", "cg_en", "icg_en", "dft_cg_en", "clk_gate_bypass"),
}
_KIND_BY_ALIAS = {alias: kind for kind, aliases in _SIGNAL_ALIASES.items() for alias in aliases}


@dataclass
class DftPinMatch:
    instance_name: str
    module_name: str
    port_name: str
    signal_kind: str
    direction: str
    width: int
    current_status: Literal["unconnected", "tied", "connected"]
    current_detail: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DftBroadcastResult:
    applied: bool
    signal_kind: str
    top_port_name: str
    net_name: str
    connected_pins: list[str]
    cleared_tie_offs: list[str]
    skipped_pins: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


def _connection_details(project: Project) -> dict[str, str]:
    details = {}
    for net in project.nets.values():
        for ref in (net.driver, *net.sinks, *net.inout_members):
            if ref:
                details.setdefault(ref, net.net_name)
    for conn in project.connections.values():
        details.setdefault(conn.source, conn.destination)
        details.setdefault(conn.destination, conn.source)
    for binding in project.concats.values():
        for ref in (binding.target, *binding.sources):
            details.setdefault(ref, "concatenation")
    for binding in project.interface_bindings.values():
        for ref in (binding.source, binding.destination):
            details.setdefault(ref, binding.instance_name)
    return details


def discover_dft_pins(
    project: Project, signal_kinds: Iterable[str] | str | None = None,
) -> list[DftPinMatch]:
    """Match elaborated port names case-insensitively, including occupied pins."""
    if isinstance(signal_kinds, str):
        signal_kinds = (signal_kinds,)
    kinds = _SIGNAL_ALIASES.keys() if signal_kinds is None else {kind.lower() for kind in signal_kinds}
    details = _connection_details(project)
    matches = []
    for instance in project.instances.values():
        for port in instance.resolved_ports:
            kind = _KIND_BY_ALIAS.get(port.port_name.lower())
            if kind not in kinds:
                continue
            ref = make_inst_ref(instance.instance_name, port.port_name)
            if ref in details:
                status, detail = "connected", details[ref]
            elif ref in project.tie_offs:
                status, detail = "tied", project.tie_offs[ref]
            else:
                status, detail = "unconnected", ""
            matches.append(DftPinMatch(
                instance.instance_name, instance.module_name, port.port_name, kind,
                str(port.direction), port.width or 0, status, detail,
            ))
    return matches


def broadcast_dft_signal(
    project: Project, *, signal_kind: str = "scan_mode", top_port_name: str | None = None,
    targets: list[str] | None = None, replace_tie_offs: bool = True, dry_run: bool = False,
) -> DftBroadcastResult:
    """Plan or apply a single undoable fanout to eligible one-bit DFT inputs.

    A preview lists the pins that would change. Occupied pins, including those
    already on the broadcast net, are skipped. An empty plan adds no top port.
    """
    kind = signal_kind.lower()
    if kind not in _SIGNAL_ALIASES:
        raise ValueError(f"Unknown DFT signal kind: {signal_kind!r}")
    name = top_port_name or kind
    src = make_top_ref(name)
    selected = set(targets) if targets is not None else None
    inputs = {}
    for pin in discover_dft_pins(project, kind):
        ref = make_inst_ref(pin.instance_name, pin.port_name)
        if pin.direction == PortDirection.INPUT and (selected is None or ref in selected):
            inputs[ref] = pin
    skipped = [ref for ref in dict.fromkeys(targets or []) if ref not in inputs]

    index = ConnectionIndex(project)
    net = index.driver_nets.get(src)
    result = DftBroadcastResult(False, kind, name, net.net_name if net else "", [], [], skipped)
    candidates = []
    for ref, pin in inputs.items():
        if pin.width != 1 or pin.current_status == "connected" or (pin.current_status == "tied" and not replace_tie_offs):
            skipped.append(ref)
        else:
            candidates.append(ref)
    if not candidates:
        return result

    existing_port = project.top_ports.get(name)
    if existing_port is not None and (existing_port.direction != PortDirection.INPUT or existing_port.width != 1):
        raise ValueError(f"DFT broadcast requires {name!r} to be a one-bit top-level input")
    index.ports[src] = existing_port or TopPort(name, PortDirection.INPUT)
    engine = project.connection_engine
    for ref in candidates:
        verdict = engine.validate(src, ref, index=index, ignore_tie_off=replace_tie_offs)
        if verdict.ok:
            result.connected_pins.append(ref)
            if ref in project.tie_offs:
                result.cleared_tie_offs.append(ref)
        else:
            skipped.append(ref)
    if not result.connected_pins:
        return result

    if existing_port is None:
        project._require_name(name)
    if net is None:
        result.net_name = project._available_generated_name(suggest_net_name(project, src, result.connected_pins[0]))
    if dry_run:
        return result

    with project.transaction(f"Broadcast DFT signal {kind}"):
        if existing_port is None:
            index.ports[src] = project.add_top_port(name, PortDirection.INPUT)
        for ref in result.connected_pins:
            if ref in project.tie_offs:
                engine.clear_tie_off(ref)
            engine.connect(src, ref, index=index)
        result.net_name = index.driver_nets[src].net_name
    result.applied = True
    return result
