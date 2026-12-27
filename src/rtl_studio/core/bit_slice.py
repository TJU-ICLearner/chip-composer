"""Pin-level slice bindings and interval coverage for directional connections."""

import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from typing import Literal
from uuid import uuid4

from .connection_engine import type_compatibility
from .models import Connection, Net, NetType, PortDirection, WidthMapping
from .naming import endpoint_receives, suggest_net_name
from .sv_interface import parse_interface_port


@dataclass(frozen=True)
class BitSliceRange:
    msb: int
    lsb: int

    @property
    def width(self) -> int:
        return self.msb - self.lsb + 1

    def as_sv(self) -> str:
        return f"[{self.msb}]" if self.msb == self.lsb else f"[{self.msb}:{self.lsb}]"

    def overlaps(self, other: "BitSliceRange") -> bool:
        return max(self.lsb, other.lsb) <= min(self.msb, other.msb)

    def bits(self) -> set[int]:
        return set(range(self.lsb, self.msb + 1))

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "BitSliceRange":
        return cls(**data)


_SLICE_EXPR = re.compile(r"\s*(-?[0-9]+)(?:\s*:\s*(-?[0-9]+))?\s*")
# Connection.mapping_custom is already persisted. This prefix distinguishes
# two-sided slice metadata from an EXTEND_CUSTOM padding pattern.
_SLICE_PREFIX = "bit-slice="
_SELECTIONS = {WidthMapping.PART_SELECT, WidthMapping.BIT_SELECT}
SLICE_TRANSFORMS = {WidthMapping.EXTEND_ZERO, WidthMapping.EXTEND_SIGN, WidthMapping.EXTEND_CUSTOM, WidthMapping.TRUNCATE}


def _read_range(expr: str) -> BitSliceRange:
    token = expr.strip()
    if token.startswith("[") and token.endswith("]"):
        token = token[1:-1]
    match = _SLICE_EXPR.fullmatch(token)
    if match is None:
        raise ValueError(f"Invalid bit slice {expr!r}")
    high, low = match.groups()
    return BitSliceRange(int(high), int(low if low is not None else high))


def parse_bit_slice(expr: str) -> BitSliceRange:
    """Parse a part or bit select in zero-based positions from the LSB."""
    if not isinstance(expr, str):
        raise ValueError(f"Invalid bit slice {expr!r}")
    selection = _read_range(expr)
    if not 0 <= selection.lsb <= selection.msb:
        raise ValueError(f"Bit slice bounds must satisfy msb >= lsb >= 0: {expr!r}")
    return selection


@dataclass(frozen=True)
class BitSliceIssue:
    code: Literal["SLICE_OVERLAP", "SLICE_OUT_OF_RANGE", "SLICE_WIDTH_MISMATCH", "SLICE_PARTIAL_GAP"]
    severity: Literal["ERROR", "WARNING"]
    message: str
    endpoint: str
    net_name: str | None = None
    bit_range: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "BitSliceIssue":
        return cls(**data)


@dataclass
class BitSliceCoverage:
    endpoint: str
    port_width: int
    covered_ranges: list[BitSliceRange] = field(default_factory=list)
    overlap_ranges: list[BitSliceRange] = field(default_factory=list)
    gap_ranges: list[BitSliceRange] = field(default_factory=list)
    issues: list[BitSliceIssue] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "BitSliceCoverage":
        return cls(
            data["endpoint"], data["port_width"],
            [BitSliceRange.from_dict(item) for item in data.get("covered_ranges", [])],
            [BitSliceRange.from_dict(item) for item in data.get("overlap_ranges", [])],
            [BitSliceRange.from_dict(item) for item in data.get("gap_ranges", [])],
            [BitSliceIssue.from_dict(item) for item in data.get("issues", [])],
        )


def _get(obj, field, default=None):
    return obj.get(field, default) if isinstance(obj, dict) else getattr(obj, field, default)


def _selection(value) -> BitSliceRange | None:
    if isinstance(value, str) and value:
        return _read_range(value)
    if isinstance(value, int):
        return BitSliceRange(value, value)
    high, low = _get(value, "msb"), _get(value, "lsb")
    if isinstance(high, int) or isinstance(low, int):
        return BitSliceRange(high if high is not None else low, low if low is not None else high)
    return None


def _slice_payload(binding) -> list[str]:
    custom = _get(binding, "mapping_custom", "") or ""
    return custom[len(_SLICE_PREFIX):].split(";", 2) if custom.startswith(_SLICE_PREFIX) else []


def slice_mapping_pad(binding) -> str:
    payload = _slice_payload(binding)
    if payload:
        return payload[2] if len(payload) == 3 else ""
    return _get(binding, "mapping_custom", "")


def encode_slice_mapping(src, dst, pad="") -> str:
    fields = [selection.as_sv() if selection else "" for selection in (src, dst)]
    if pad:
        fields.append(pad)
    return _SLICE_PREFIX + ";".join(fields)


def has_pin_slice_binding(binding) -> bool:
    """Whether the connection stores explicit pin slices in its mapping."""
    return len(_slice_payload(binding)) >= 2


def _endpoint_refs(binding):
    if _get(binding, "source") is not None:
        return [_get(binding, "source"), _get(binding, "destination")]
    return [_get(binding, "driver"), *_get(binding, "sinks", [])]


def _endpoint_ref(endpoint):
    return _get(endpoint, "ref", endpoint)


def extract_endpoint_slice(net, endpoint_or_index, *, project=None) -> BitSliceRange | None:
    """Read a binding's driver (index 0) or sink selection.

    A Net can have several connections to the same pin. Pass a Connection to
    select a specific edge, or pass the project to look up an unambiguous Net
    endpoint selection.
    """
    refs = _endpoint_refs(net)
    if isinstance(endpoint_or_index, int):
        index = endpoint_or_index
        if not 0 <= index < len(refs):
            return None
    else:
        matches = [_endpoint_ref(ref) for ref in refs]
        endpoint = _endpoint_ref(endpoint_or_index)
        if endpoint not in matches:
            return None
        index = matches.index(endpoint)
    ref = refs[index]
    if isinstance(net, Net) and project is not None:
        selections = {
            extract_endpoint_slice(conn, 0 if index == 0 else 1)
            for conn in project.connections.values()
            if conn.net_id == net.net_id and ref == (conn.source if index == 0 else conn.destination)
        }
        if len(selections) > 1:
            raise ValueError(f"{ref} has multiple selections on {net.net_name}; pass a specific connection")
        if selections:
            return selections.pop()

    payload = _slice_payload(net)
    if len(payload) >= 2:
        return _selection(payload[0 if index == 0 else 1])
    structured = _get(net, "src_slice" if index == 0 else "dst_slice")
    if isinstance(structured, list):
        structured = structured[index - 1] if 0 < index <= len(structured) else None
    if isinstance(structured, dict) and isinstance(_endpoint_ref(ref), str):
        structured = structured.get(_endpoint_ref(ref), structured)
    if selected := _selection(structured):
        return selected
    if selected := _selection(_get(ref, "slice_expr")):
        return selected
    if not isinstance(ref, str) and (selected := _selection(ref)):
        return selected
    if index != 0:
        return None
    mapping = _get(net, "width_mapping")
    mode = _get(mapping, "mode", mapping)
    if selected := _selection(_get(net, "slice_expr")):
        return selected
    if mode in (*_SELECTIONS, "slice", "SLICE"):
        high, low = _get(net, "mapping_msb"), _get(net, "mapping_lsb")
        if mode == WidthMapping.BIT_SELECT:
            bit = low if low is not None else high
            return _selection(bit)
        mapped_range = _selection(mapping) if not isinstance(mapping, str) else None
        if selected := mapped_range or _selection(net):
            return selected
        if isinstance(high, int) and isinstance(low, int):
            return BitSliceRange(high, low)
    return _selection(net)


def connection_slices(conn, net=None) -> tuple[BitSliceRange | None, BitSliceRange | None]:
    """Return the source and destination selections of one connection."""
    src = extract_endpoint_slice(conn, 0)
    dst = extract_endpoint_slice(conn, 1)
    if net is not None:
        src = src or extract_endpoint_slice(net, conn.source)
        dst = dst or extract_endpoint_slice(net, conn.destination)
    return src, dst


def slice_in_bounds(selection: BitSliceRange, width: int) -> bool:
    return 0 <= selection.lsb <= selection.msb < width


def split_slice_ref(ref: str) -> tuple[str, BitSliceRange | None]:
    """Separate an optional terminal select from a port reference."""
    base, bracket, selection = ref.rpartition("[")
    if bracket and selection.endswith("]"):
        try:
            return base, _read_range(bracket + selection)
        except ValueError:
            pass
    return ref, None


def range_coverage(port_width: int, ranges) -> tuple[list[BitSliceRange], list[BitSliceRange], list[BitSliceRange]]:
    """Return merged covered, overlapping, and uncovered intervals, LSB first."""
    changes = Counter({0: 0, port_width: 0})
    for selection in ranges:
        low, end = max(0, selection.lsb), min(port_width, selection.msb + 1)
        if low < end:
            changes[low] += 1
            changes[end] -= 1
    covered, overlap, gaps = [], [], []

    def append(group, high, low):
        if group and group[-1].msb + 1 == low:
            low = group.pop().lsb
        group.append(BitSliceRange(high, low))

    active = previous = 0
    for offset, change in sorted(changes.items()):
        if offset > previous:
            append(covered if active else gaps, offset - 1, previous)
            if active > 1:
                append(overlap, offset - 1, previous)
        active += change
        previous = offset
    return covered, overlap, gaps


def audit_project_bit_slices(project) -> dict[str, BitSliceCoverage]:
    """Check sliced endpoints and account for whole-port bindings at those pins."""
    coverage = {}
    occupancy = defaultdict(list)
    connected = set()
    ports = {}

    def record(ref, selection, net_name=None):
        if ref not in ports:
            ports[ref] = project.get_endpoint(ref)
        port = ports[ref]
        if port is None or not port.type_ok:
            return
        occupancy[ref].append(selection or BitSliceRange(port.width - 1, 0))
        if selection is None:
            return
        result = coverage.setdefault(ref, BitSliceCoverage(ref, port.width))
        if not slice_in_bounds(selection, port.width):
            notation = selection.as_sv()
            result.issues.append(BitSliceIssue(
                "SLICE_OUT_OF_RANGE", "ERROR", f"Slice {notation} is outside {ref}'s {port.width}-bit range",
                ref, net_name, notation,
            ))

    for conn in project.connections.values():
        net = project.nets.get(conn.net_id)
        if (net is not None and net.net_type == NetType.INOUT) or str(conn.connection_type).endswith("INOUT"):
            continue
        src, dst = conn.source, conn.destination
        src_range, dst_range = connection_slices(conn, net)
        net_name = net.net_name if net is not None else None
        connected.add((conn.net_id, dst))
        record(src, src_range, net_name)
        record(dst, dst_range, net_name)
        source, target = ports[src], ports[dst]
        if not (src_range or dst_range) or conn.width_mapping in SLICE_TRANSFORMS:
            continue
        if source is None or target is None or not (source.type_ok and target.type_ok):
            continue
        if (src_range and not slice_in_bounds(src_range, source.width)
                or dst_range and not slice_in_bounds(dst_range, target.width)):
            continue
        sw = src_range.width if src_range else source.width
        dw = dst_range.width if dst_range else target.width
        if sw != dw:
            result = coverage[dst if dst_range else src]
            src_label = src + (src_range.as_sv() if src_range else "")
            dst_label = dst + (dst_range.as_sv() if dst_range else "")
            selection = dst_range or src_range
            result.issues.append(BitSliceIssue(
                "SLICE_WIDTH_MISMATCH", "ERROR",
                f"{src_label} provides {sw} bits but {dst_label} requires {dw} bits",
                dst, net_name, selection.as_sv(),
            ))

    for net in project.nets.values():
        if net.net_type != NetType.NORMAL:
            continue
        if net.driver and not net.sinks:
            record(net.driver, extract_endpoint_slice(net, 0), net.net_name)
        for sink in dict.fromkeys(net.sinks):
            if (net.net_id, sink) not in connected:
                if net.driver:
                    record(net.driver, extract_endpoint_slice(net, 0), net.net_name)
                record(sink, extract_endpoint_slice(net, sink), net.net_name)
    for ref in project.tie_offs:
        base, selection = split_slice_ref(ref)
        record(base, selection)
    for ref in project.concats:
        record(ref, None)
    for binding in project.concats.values():
        for ref in binding.sources:
            record(ref, None)

    for ref, result in coverage.items():
        covered, overlap, gaps = range_coverage(result.port_width, occupancy[ref])
        result.covered_ranges = covered
        result.gap_ranges = gaps
        if not endpoint_receives(ref, ports[ref]):
            continue
        result.overlap_ranges = overlap
        for selection in overlap:
            notation = selection.as_sv()
            result.issues.append(BitSliceIssue(
                "SLICE_OVERLAP", "ERROR", f"Multiple drivers write {ref}{notation}", ref, bit_range=notation,
            ))
        if covered and result.port_width > 1 and gaps:
            selections = ", ".join(selection.as_sv() for selection in reversed(gaps))
            result.issues.append(BitSliceIssue(
                "SLICE_PARTIAL_GAP", "WARNING", f"No driver or tie-off covers {ref} bits {selections}",
                ref, bit_range=selections,
            ))
    return coverage


def apply_bit_slice_connection(
    project, *, src_endpoint, dst_endpoint, src_slice: str | None = None,
    dst_slice: str | None = None, net_name: str | None = None,
) -> Net:
    """Add a directional binding or update the same source and destination slice.

    Width and overlap diagnostics are deferred to DRC so incomplete wiring can
    be edited. Explicit net names can split one source into multiple named nets.
    """
    src = parse_bit_slice(src_slice) if src_slice is not None else None
    dst = parse_bit_slice(dst_slice) if dst_slice is not None else None
    engine = project.connection_engine
    source = project.get_endpoint(src_endpoint)
    target = project.get_endpoint(dst_endpoint)
    connection_type = engine.connection_type(src_endpoint, dst_endpoint)
    if connection_type is None or source.direction == PortDirection.INOUT:
        raise ValueError(f"Invalid directional binding from {src_endpoint} to {dst_endpoint}")
    for ref, port in ((src_endpoint, source), (dst_endpoint, target)):
        if not port.type_ok or parse_interface_port(port) or project.is_intentionally_floating(ref):
            raise ValueError(f"{ref} is unavailable for a directional binding")
    if error := type_compatibility(source, target, WidthMapping.FULL)[0]:
        raise ValueError(error)
    if src is None and dst is None:
        with project.transaction("Connect endpoints"):
            conn = engine.connect(src_endpoint, dst_endpoint)
            net = project.nets[conn.net_id]
            if net_name is None or net.net_name == net_name:
                return net
            selected = next((item for item in project.nets.values() if item.net_name == net_name), None)
            if selected is not None and (selected.driver != src_endpoint or selected.net_type != NetType.NORMAL):
                raise ValueError(f"Net {net_name!r} already has a different driver")
            if selected is None:
                top_alias = net_name if f"TOP:{net_name}" in (src_endpoint, dst_endpoint) else None
                project._require_name(net_name, allow_top_port=top_alias)
                selected = engine._create_net(net_name, src_endpoint)
            engine.disconnect(conn.conn_id)
            conn.net_id = selected.net_id
            selected.sinks.append(dst_endpoint)
            project.connections[conn.conn_id] = conn
            return selected

    custom = encode_slice_mapping(src, dst)
    with project.transaction("Connect bit slices"):
        existing = next((
            conn for conn in project.connections.values()
            if conn.source == src_endpoint and conn.destination == dst_endpoint
            and extract_endpoint_slice(conn, 1) == dst
        ), None)
        if net_name is not None:
            net = next((net for net in project.nets.values() if net.net_name == net_name), None)
            if net is not None and (net.driver != src_endpoint or net.net_type != NetType.NORMAL):
                raise ValueError(f"Net {net_name!r} already has a different driver")
            if net is None:
                top_alias = net_name if f"TOP:{net_name}" in (src_endpoint, dst_endpoint) else None
                project._require_name(net_name, allow_top_port=top_alias)
        else:
            net = project.nets.get(existing.net_id) if existing is not None else project.find_net_by_driver(src_endpoint)
        if net is None:
            name = net_name if net_name is not None else suggest_net_name(project, src_endpoint, dst_endpoint)
            net = engine._create_net(name, src_endpoint)
        if existing is not None and existing.net_id != net.net_id:
            engine.disconnect(existing.conn_id)
        if dst_endpoint not in net.sinks:
            net.sinks.append(dst_endpoint)
        conn_id = existing.conn_id if existing is not None else uuid4().hex
        project.connections[conn_id] = Connection(
            conn_id, src_endpoint, dst_endpoint, net.net_id, mapping_custom=custom,
            connection_type=connection_type, invert=existing.invert if existing is not None else False,
        )
    return net
