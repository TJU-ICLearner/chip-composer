"""Trace stitched signals across instance boundaries and expose deep ports."""

import os
import stat
import tempfile
from collections import defaultdict, deque
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from itertools import accumulate, chain, count
from pathlib import Path
from threading import RLock
from typing import Literal

from pyslang import syntax

from rtl_studio.checker.cdc import analyze_clock_domains
from rtl_studio.core.models import PortDirection, PortInfo, WidthMapping, make_inst_ref, make_top_ref, parse_endpoint_ref
from rtl_studio.core.naming import is_scope_name_available, sanitize_identifier
from rtl_studio.core.project import Project
from rtl_studio.generator.surgical_patch import (
    PatchEdit, _Change, _Source, _index_source, _plan, _port_changes, _port_name, _syntax_errors, _verify_semantics,
)
from rtl_studio.parser.reverse_import import reverse_import_top
from rtl_studio.server.export_guard import checked_original
from rtl_studio.server.protocol import instance_package
from rtl_studio.server.yaml_spec import (
    dump_stitch_yaml, edit_stitch_yaml, find_sub_spec, load_spec,
    rename_stitch_net, render_wrapper, snapshot_spec, wrapper_path,
)


_Direction = Literal["input", "output", "inout"]
_Relation = Literal["origin", "fanin", "fanout"]
_Action = Literal["add_top_port_and_wire", "reuse_existing_port", "patch_rtl_port"]
_APPLY_LOCK = RLock()


@dataclass
class CrossTraceHop:
    level_path: list[str]
    module_name: str
    instance_name: str | None
    port_name: str
    net_name: str
    direction: _Direction
    relation: _Relation
    depth: int
    clock_domain: str | None = None
    source_file: str | None = None
    line: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class CrossHierarchyTrace:
    origin: CrossTraceHop
    fanin_hops: list[CrossTraceHop]
    fanout_hops: list[CrossTraceHop]
    levels_visited: list[str]
    total_hops: int
    truncated: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BubbleUpStep:
    level_path: list[str]
    module_name: str
    project_file: str | None
    rtl_file: str | None
    instance_name: str
    child_port: str
    exposed_port: str
    net_name: str
    direction: str
    width: int
    action: _Action

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BubbleUpResult:
    applied: bool
    top_port_name: str
    direction: str
    width: int
    steps: list[BubbleUpStep]
    modified_files: list[str]
    conflicts: list[str]

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class _Level:
    project: Project
    path: tuple[str, ...] = ()
    spec: Path | None = None
    rtl: Path | None = None
    handwritten: bool = False
    port_lines: dict[str, int | None] = field(default_factory=dict)

    @property
    def module(self):
        return self.project.settings.top_module_name

    @property
    def label(self):
        return ".".join(self.path) or self.module


def _root_level(project, root_path=None):
    path = Path(root_path).resolve() if root_path is not None else project.path
    if path is not None and path.suffix.lower() in {".sv", ".v", ".svh", ".vh"}:
        return _Level(project, rtl=path.resolve(), handwritten=True)
    if project.original_rtl:
        source = Path(project.original_rtl).resolve()
        lines = {}
        if source.is_file():
            parsed = _Source(source.read_bytes().decode("utf-8"), project.settings, path=source)
            modules, _, _ = _index_source(parsed.tree)
            top = next((module for module in modules if module.header.name.valueText == project.settings.top_module_name), None)
            if top is not None:
                for port in getattr(top.header.ports, "ports", ()):
                    if isinstance(port, syntax.SyntaxNode):
                        try:
                            lines[_port_name(port)] = parsed.line(parsed.bounds(port)[0])
                        except ValueError:
                            continue
        return _Level(project, spec=path, rtl=source, handwritten=True, port_lines=lines)
    if path is None:
        return _Level(project)
    path = Path(path).resolve()
    return _Level(project, spec=path, rtl=wrapper_path(project, base_dir=path.parent))


class _Hierarchy:
    def __init__(self, root):
        self.levels = {(): root}
        self.ancestors = {(): {(root.spec or root.rtl, root.module, ())}}
        self.imports = {}
        self.recursive = set()

    def child(self, level, owner):
        path = (*level.path, owner)
        if path not in self.levels:
            self.levels[path] = self._load_child(level, owner, path)
        return self.levels[path]

    def _load_child(self, level, owner, path):
        project = level.project
        instance = project.instances[owner]
        module = project.modules.get(instance.module_name)
        if module is None or not module.source_file:
            return None
        source = Path(module.source_file).resolve()
        spec = find_sub_spec(source, module.module_name)
        overrides = tuple(sorted(instance.parameter_overrides.items()))
        loaded = None
        if spec is not None:
            if spec not in self.imports:
                self.imports[spec] = load_spec(spec)
            loaded = self.imports[spec]
            origin = loaded.project.original_rtl
            if (Path(origin).resolve() if origin else wrapper_path(loaded.project)) != source:
                spec = None
        identity = (spec or source, module.module_name, () if spec else overrides)
        ancestry = self.ancestors[level.path]
        if identity in ancestry:
            self.recursive.add(path)
            return None
        self.ancestors[path] = ancestry | {identity}
        if spec is not None:
            return _Level(
                loaded.project, path, spec, source, bool(loaded.project.original_rtl),
                port_lines={name: (loaded.rtl_render.source_line_map if loaded.project.original_rtl else loaded.line_map)
                            .get(f"top_port:{name}") for name in loaded.project.top_ports},
            )
        if not source.is_file():
            return None
        package = instance_package(project, instance)
        files = tuple(dict.fromkeys([
            *(package.rtl_files if package else project.ordered_rtl_files()), str(source),
        ]))
        settings = package or project.settings
        includes, defines = tuple(settings.include_paths), tuple(settings.defines)
        key = (identity, files, includes, defines)
        if key not in self.imports:
            imported, report = reverse_import_top(
                files, module.module_name, include_paths=includes, defines=defines,
                overrides=instance.parameter_overrides,
            )
            # A package can rely on modules supplied by another root input.
            if package is not None and any(item["is_blackbox"] for item in report.hierarchy["children"]):
                all_files = tuple(dict.fromkeys([*files, *project.ordered_rtl_files()]))
                if all_files != files:
                    imported, report = reverse_import_top(
                        all_files, module.module_name,
                        include_paths=list(dict.fromkeys([*includes, *project.settings.include_paths])),
                        defines=list(dict.fromkeys([*defines, *project.settings.defines])),
                        overrides=instance.parameter_overrides,
                    )
            self.imports[key] = imported, report
        imported, report = self.imports[key]
        return _Level(
            imported, path, rtl=source, handwritten=True,
            port_lines={name: info["line"] for name, info in report.port_ranges.items()},
        )

    def at(self, path):
        level = self.levels[()]
        for owner in path:
            if owner not in level.project.instances:
                raise ValueError(f"Unknown instance {owner!r} in {level.label!r}")
            child = self.child(level, owner)
            if child is None:
                raise ValueError(f"No accessible hierarchy for instance {owner!r} in {level.label!r}")
            level = child
        return level


def _net_refs(net):
    return (net.driver, *net.sinks, *net.inout_members)


class _Trace:
    def __init__(self, hierarchy, max_depth):
        self.hierarchy = hierarchy
        self.max_depth = max_depth
        self.net_indexes = {}
        self.domains = {}
        self.truncated = False

    def nets_at(self, level, ref):
        if level.path not in self.net_indexes:
            index = defaultdict(list)
            for net in level.project.nets.values():
                for endpoint in dict.fromkeys(_net_refs(net)):
                    if endpoint:
                        index[endpoint].append(net)
            self.net_indexes[level.path] = index
        return self.net_indexes[level.path].get(ref, ())

    def hop(self, level, ref, net_name, relation, depth):
        project = level.project
        port = project.get_endpoint(ref)
        is_top, owner, name = parse_endpoint_ref(ref)
        if is_top:
            module_name = level.module
            source_file = str(level.rtl if level.handwritten else level.spec or level.rtl) if level.spec or level.rtl else None
            line = level.port_lines.get(name)
        else:
            module_name = project.instances[owner].module_name
            module = project.modules.get(module_name)
            source_file = (module.source_file or None) if module else None
            line = port.source_line or None
        if level.path not in self.domains:
            self.domains[level.path] = analyze_clock_domains(project).port_clock_domains
        return CrossTraceHop(
            list(level.path), module_name, None if is_top else owner, name, net_name,
            port.direction.lower(), relation, depth, self.domains[level.path].get(ref), source_file, line,
        )

    def neighbors(self, level, ref, fanout):
        project = level.project
        for net in self.nets_at(level, ref):
            if net.inout_members:
                peers = net.inout_members
            elif fanout:
                peers = net.sinks if net.driver == ref else ()
            else:
                peers = (net.driver,) if ref in net.sinks else ()
            for peer in peers:
                if peer != ref and project.get_endpoint(peer) is not None:
                    yield level, peer, net.net_name
        if fanout:
            for target, binding in project.concats.items():
                if ref in binding.sources and project.get_endpoint(target) is not None:
                    yield level, target, target
        elif binding := project.concats.get(ref):
            for source in binding.sources:
                if project.get_endpoint(source) is not None:
                    yield level, source, ref

        is_top, owner, name = parse_endpoint_ref(ref)
        direction = project.get_endpoint(ref).direction
        # An input boundary points into the child. An output boundary points
        # into its parent. Inout boundaries can be traversed in either direction.
        into_child = direction == PortDirection.INOUT or (direction == PortDirection.INPUT) == fanout
        if is_top and level.path and (direction == PortDirection.INOUT or not into_child):
            parent = self.hierarchy.levels[level.path[:-1]]
            peer = make_inst_ref(level.path[-1], name)
            if parent.project.get_endpoint(peer) is not None:
                yield parent, peer, self.net_name(parent, peer)
        elif not is_top and into_child:
            child = self.hierarchy.child(level, owner)
            peer = make_top_ref(name)
            if child is not None and child.project.instances and child.project.get_endpoint(peer) is not None:
                yield child, peer, self.net_name(child, peer)
            elif (*level.path, owner) in self.hierarchy.recursive:
                self.truncated = True

    def net_name(self, level, ref):
        return next((net.net_name for net in self.nets_at(level, ref)), "")

    def walk(self, level, ref, relation, visited_levels, origin_net=None):
        hops = []
        visited = {(level.path, ref)}
        pending = deque([(level, ref, 0)])
        while pending:
            current, endpoint, depth = pending.popleft()
            neighbors = self.neighbors(current, endpoint, relation == "fanout")
            if depth == 0 and origin_net is not None:
                # An undriven net (or a net with only inouts) can still expose
                # every endpoint on its selected side.
                peers = ((origin_net.driver,) if relation == "fanin" else origin_net.sinks)
                neighbors = chain(neighbors, (
                    (level, peer, origin_net.net_name) for peer in peers
                    if level.project.get_endpoint(peer) is not None
                ))
            for neighbor, peer, net_name in neighbors:
                key = (neighbor.path, peer)
                if key in visited:
                    continue
                if depth >= self.max_depth:
                    self.truncated = True
                    continue
                visited.add(key)
                visited_levels.setdefault(neighbor.label, None)
                hops.append(self.hop(neighbor, peer, net_name, relation, depth + 1))
                pending.append((neighbor, peer, depth + 1))
        return hops


def trace_signal_across_hierarchy(
    project: Project, *, endpoint_or_net: str, level_path: list[str] | None = None,
    direction: Literal["both", "fanin", "fanout"] = "both", max_depth: int = 8,
) -> CrossHierarchyTrace:
    """Trace connections and wrapper boundaries, counting each edge as one hop.

    Level names use dotted instance paths, with the root module name at the
    root. The origin counts toward total_hops. An unconnected pin has an empty
    net_name. RTL traversal follows the wiring modeled by the reverse importer.
    """
    if direction not in ("both", "fanin", "fanout"):
        raise ValueError(f"Unknown trace direction {direction!r}")
    if type(max_depth) is not int or max_depth < 0:
        raise ValueError("max_depth must be a nonnegative integer")
    hierarchy = _Hierarchy(_root_level(project))
    level = hierarchy.at(level_path or ())
    cursor = level.project
    ref, net = endpoint_or_net, None
    if cursor.get_endpoint(ref) is None:
        net = cursor.nets.get(ref) or next((item for item in cursor.nets.values() if item.net_name == ref), None)
        if net is None:
            ref = make_top_ref(ref)
        else:
            ref = next((peer for peer in _net_refs(net) if cursor.get_endpoint(peer) is not None), None)
    if cursor.get_endpoint(ref) is None:
        raise ValueError(f"No traceable endpoint for {endpoint_or_net!r} in {level.label!r}")
    trace = _Trace(hierarchy, max_depth)
    origin = trace.hop(level, ref, net.net_name if net is not None else trace.net_name(level, ref), "origin", 0)
    levels = {level.label: None}
    fanin = trace.walk(level, ref, "fanin", levels, net) if direction != "fanout" else []
    fanout = trace.walk(level, ref, "fanout", levels, net) if direction != "fanin" else []
    return CrossHierarchyTrace(origin, fanin, fanout, list(levels), 1 + len(fanin) + len(fanout), trace.truncated)


def _port_shape(port):
    return port.direction, port.width


def _boundaries(project, ref, port):
    """Top ports already connected to this pin without a mapping or inversion."""
    if port.direction == PortDirection.INOUT:
        net = project.connection_engine._find_inout_net(ref)
        if net is not None:
            for member in net.inout_members:
                if member.startswith("TOP:") and (other := project.get_endpoint(member)):
                    if _port_shape(other) == _port_shape(port):
                        yield other.port_name, net
        return
    for conn in project.connections.values():
        if conn.width_mapping != WidthMapping.FULL or conn.invert:
            continue
        if ref == conn.source:
            peer = conn.destination
        elif ref == conn.destination:
            peer = conn.source
        else:
            continue
        if peer.startswith("TOP:") and (other := project.get_endpoint(peer)):
            if _port_shape(other) == _port_shape(port):
                yield other.port_name, project.nets[conn.net_id]


def _expose(level, owner, pin_name, requested):
    project = level.project
    ref = make_inst_ref(owner, pin_name)
    pin = project.get_endpoint(ref)
    top_connections = dict(_boundaries(project, ref, pin))
    if requested in top_connections or (requested is None and top_connections):
        name = requested or next(iter(top_connections))
        return name, top_connections[name].net_name, "reuse_existing_port", False

    engine = project.connection_engine
    output = pin.direction == PortDirection.OUTPUT
    inout = pin.direction == PortDirection.INOUT
    existing_net = project.find_net_by_driver(ref) if output else engine._find_inout_net(ref) if inout else None
    net_id = existing_net.net_id if existing_net else None
    if requested is None:
        plain = sanitize_identifier(pin_name)
        qualified = sanitize_identifier(f"{owner}_{plain}")
        candidates = chain((plain, qualified), (f"{qualified}_{number}" for number in count(2)))
        requested = next(name for name in candidates if (
            (name in project.top_ports and _port_shape(project.top_ports[name]) == _port_shape(pin)
             and all(make_top_ref(name) not in _net_refs(net) for net in project.nets.values()))
            or is_scope_name_available(project, name, ignore_net_id=net_id)
        ))

    name = requested
    top_ref = make_top_ref(name)
    top_port = project.top_ports.get(name)
    if top_port is not None and _port_shape(top_port) != _port_shape(pin):
        raise ValueError(
            f"Port {name!r} has incompatible direction or width "
            f"({top_port.direction.lower()} {top_port.width}, expected {pin.direction.lower()} {pin.width})"
        )
    src, dst = (ref, top_ref) if output else (top_ref, ref)
    if not inout and any(dst in net.sinks for net in project.nets.values()):
        raise ValueError(f"{dst} already has a driver")
    if inout and any(top_ref in net.inout_members for net in project.nets.values()):
        raise ValueError(f"{top_ref} already belongs to a different bidirectional connection")
    if top_port is None:
        # A pin can already drive a wire with the desired name. Let the port
        # take that name without disturbing the existing fanout.
        alias = existing_net is not None and existing_net.net_name == name
        if alias:
            existing_net.net_name = ""
        project.add_top_port(
            name, pin.direction, width=pin.width, range="" if level.handwritten else pin.range,
            data_type=pin.data_type, signed=pin.signed,
        )
        if alias:
            existing_net.net_name = name
    if project.is_intentionally_floating(ref):
        project.set_floating_output(ref, False)
    connection = engine.connect(src, dst)
    net = project.nets[connection.net_id]
    if output and not level.handwritten and net.net_name != name and not top_connections:
        rename_stitch_net(project, net.net_id, name, allow_port_alias=True)
    action = "reuse_existing_port" if top_port else "add_top_port_and_wire"
    return name, net.net_name, action, True


def _publish_child_port(parent, owner, child_port):
    """Keep the module catalog and each elaborated instance in sync."""
    project = parent.project
    module = project.modules[project.instances[owner].module_name]
    name = child_port.port_name
    resolved = PortInfo(
        name, child_port.direction, child_port.width, child_port.range, child_port.data_type,
        child_port.signed, declaration_order=max((p.declaration_order for p in module.ports), default=-1) + 1,
    )
    for ports in [module.ports, *(item.resolved_ports for item in project.instances.values()
                                 if item.module_name == module.module_name)]:
        previous = next((port for port in ports if port.port_name == name), None)
        if previous is None:
            ports.append(deepcopy(resolved))
        elif _port_shape(previous) != _port_shape(resolved):
            raise ValueError(f"Published port {module.module_name}.{name} has incompatible direction or width")


def _patch_handwritten(level, text, owner, pin_name, exposed, *, new_port):
    project = level.project
    settings = project.settings
    port = project.top_ports[exposed]
    if new_port:
        edit = PatchEdit(
            "add_top_port", port=exposed, wire_width=port.width, direction=port.direction.lower(),
            wire_type="logic signed" if port.signed else "logic",
        )
        patch = _plan(text, [edit], settings.wrapper_language, settings, path=level.rtl, verify=False)
        if not patch.ok:
            raise ValueError("; ".join(patch.unpatchable_reasons))
        text = patch.patched_text

    source = _Source(text, settings, path=level.rtl)
    modules, _, instances = _index_source(source.tree)
    matches = [item for item in modules if item.header.name.valueText == level.module]
    if len(matches) != 1:
        raise ValueError(f"Cannot identify a unique source module for {level.module!r}")
    module = matches[0]
    candidates = [item for target, _, item in instances[owner] if target == module]
    if len(candidates) != 1:
        raise ValueError(f"Cannot identify a unique source instance for {owner!r}")
    instance = candidates[0]
    items = [item for item in instance.connections if isinstance(item, syntax.SyntaxNode)]
    named = [item for item in items if isinstance(item, syntax.NamedPortConnectionSyntax)
             and item.name.valueText == pin_name]
    positional = any(isinstance(item, (syntax.OrderedPortConnectionSyntax, syntax.EmptyPortConnectionSyntax))
                     for item in items)
    if len(named) > 1:
        raise ValueError(f"{owner}.{pin_name} requires a unique named RTL port binding")

    expression, positional_edit = b"", None
    if positional:
        child = project.get_endpoint(make_inst_ref(owner, pin_name))
        index = child.declaration_order
        connections = list(instance.connections)
        if index < len(items) and isinstance(items[index], syntax.OrderedPortConnectionSyntax):
            start, end = source.bounds(items[index].expr)
            source.guard(start, end)
            expression = source.data[start:end]
        else:
            next_token = connections[2 * index + 1] if index < len(items) - 1 else instance.closeParen
            offset = source.bounds(next_token)[0]
            if index >= len(items):
                # Retain empty positional bindings before the newly appended pin.
                positional_edit = _Change(offset, offset, b", " * (index + 1 - len(items)) + exposed.encode(),
                                          f"Connect positional port {owner}.{pin_name}")
            else:
                positional_edit = _Change(offset, offset, exposed.encode(), f"Connect positional port {owner}.{pin_name}")
    if named:
        binding = named[0]
        if not binding.openParen:
            expression = binding.name.rawText.encode()
        elif binding.expr is not None:
            start, end = source.bounds(binding.expr)
            source.guard(start, end)
            expression = source.data[start:end]
    elif any(isinstance(item, syntax.WildcardPortConnectionSyntax) for item in items):
        raise ValueError(f"Cannot safely change wildcard RTL binding for {owner}.{pin_name}")

    if expression:
        if expression == exposed.encode() and not new_port:
            return text
        if port.direction != PortDirection.OUTPUT:
            raise ValueError(f"{owner}.{pin_name} already has an RTL binding")
        # Preserve every use of the existing signal, including procedural
        # readers that the reverse importer cannot model.
        changes = [source.body_insertion(
            module, [], [b"assign " + exposed.encode() + b" = " + expression + b";"],
        )]
    elif positional_edit is not None:
        changes = [positional_edit]
    elif named:
        changes = _port_changes(source, instance, PatchEdit("rebind_port", owner, pin_name, exposed))
    else:
        binding = f".{pin_name}({exposed})".encode()
        changes = source.append_list(instance, items, [binding], f"Expose {owner}.{pin_name}")

    patched = source.data
    for change in sorted(changes, key=lambda item: item.start, reverse=True):
        patched = patched[:change.start] + change.text + patched[change.end:]
    if _syntax_errors(_Source(patched.decode(), settings, path=level.rtl).tree) - _syntax_errors(source.tree):
        raise ValueError(f"Exposing {owner}.{pin_name} introduced an RTL syntax error")
    return patched.decode()


@dataclass
class _FileEdit:
    before: bytes | None
    after: bytes


def _file_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _stage_file(path, contents):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
            temporary = Path(stream.name)
            mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
            os.chmod(temporary, mode)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        return temporary
    except BaseException:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise


class _FileEdits:
    def __init__(self):
        self.edits = {}
        self.originals = {}

    def read(self, path):
        if path in self.edits:
            return self.edits[path].after
        if path not in self.originals:
            self.originals[path] = _file_bytes(path)
        return self.originals[path]

    def set(self, path, text):
        self.read(path)
        self.edits[path] = _FileEdit(self.originals[path], text.encode())

    def changed(self):
        return {path: edit for path, edit in self.edits.items() if edit.before != edit.after}

    def commit(self):
        """Stage all replacements and restore published paths on an I/O failure."""
        changed = self.changed()
        staged, backups = {}, {}
        published, directories = [], []
        try:
            for path, edit in changed.items():
                missing = []
                for directory in path.parents:
                    if directory.exists():
                        break
                    missing.append(directory)
                for directory in reversed(missing):
                    directory.mkdir()
                    directories.append(directory)
                staged[path] = _stage_file(path, edit.after)
                if edit.before is not None:
                    metadata = path.stat()
                    backups[path] = _stage_file(path, edit.before)
                    os.utime(backups[path], ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
            for path, original in self.originals.items():
                if _file_bytes(path) != original:
                    raise ValueError(f"File changed while preparing the edit: {path}")
            for path, temporary in staged.items():
                os.replace(temporary, path)
                published.append(path)
        except BaseException:
            for path in reversed(published):
                if path in backups:
                    os.replace(backups[path], path)
                else:
                    path.unlink()
            for temporary in chain(staged.values(), backups.values()):
                temporary.unlink(missing_ok=True)
            for directory in reversed(directories):
                directory.rmdir()
            raise
        else:
            for backup in backups.values():
                backup.unlink(missing_ok=True)


def _stage_manifest(level, files):
    project = level.project
    manifest = files.read(level.spec)
    if manifest is None:
        code = dump_stitch_yaml(project, base_dir=level.spec.parent)
    else:
        original = manifest.decode()
        loaded = load_spec(level.spec, text_override=original)
        if loaded.project.settings.top_module_name != level.module:
            raise ValueError(f"Project file describes a different top module: {level.spec}")
        before = snapshot_spec(loaded.project)
        loaded.project = project
        code = edit_stitch_yaml(loaded, original, before)
    files.set(level.spec, code)


def _render_level(level, files):
    project = level.project
    if not getattr(project, "lossless", True):
        raise ValueError("Cannot regenerate a wrapper from a partial RTL import")
    imported = {*project.ordered_rtl_files(), project.original_rtl}
    if level.spec == level.rtl or str(level.rtl) in imported:
        raise ValueError(f"Wrapper output would overwrite a project source: {level.rtl}")
    _stage_manifest(level, files)
    files.set(level.rtl, render_wrapper(project))


def _verify_root_patch(level, edits):
    root_edit = edits[level.rtl]
    before = root_edit.before.splitlines(keepends=True)
    after = root_edit.after.splitlines(keepends=True)
    offsets = list(accumulate(map(len, before), initial=0))
    changes = [
        _Change(offsets[start], offsets[end], b"".join(after[new_start:new_end]), "Expose hierarchy port")
        for tag, start, end, new_start, new_end in SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
        if tag != "equal"
    ]
    files = tuple(Path(path).resolve() for path in level.project.ordered_rtl_files())
    original, patched = root_edit.before.decode(), root_edit.after.decode()
    source = _Source(original, level.project.settings, path=level.rtl, files=files)
    overrides = {path: edit.after.decode() for path, edit in edits.items() if path in files}
    reasons = _verify_semantics(source, original, patched, changes, level.rtl, files, level.module, overrides=overrides)
    if reasons:
        raise ValueError("\n".join(reasons))


def _prepare_bubble(root_project, instance_path, port_name, top_port_name, root_spec_path, *, persist=True,
                    expected_root_text=None):
    result = BubbleUpResult(False, top_port_name if top_port_name is not None else port_name, "", 0, [], [], [])
    files = _FileEdits()
    root = _root_level(deepcopy(root_project), root_spec_path)
    if root.spec is not None and root.project.path != root.spec:
        root.project.path = root.spec
        if not root.handwritten:
            root.rtl = wrapper_path(root.project)
    scope = root.label
    try:
        if not instance_path:
            raise ValueError("Select an instance port to expose")
        if not persist and len(instance_path) > 1:
            raise ValueError("Save the draft before exposing a port across subsystems")
        if expected_root_text is not None and files.read(root.spec) != expected_root_text.encode():
            raise ValueError("The root manifest changed on disk")
        path = tuple(instance_path)
        hierarchy = _Hierarchy(root)
        level = hierarchy.at(path[:-1])
        scope = level.label
        child_port = port_name
        pin = level.project.get_endpoint(make_inst_ref(path[-1], child_port))
        if pin is None or not pin.type_ok:
            raise ValueError(f"Unknown or unresolved instance port {path[-1]}.{child_port}")
        result.direction, result.width = pin.direction.lower(), pin.width
        child = None
        for depth in range(len(path) - 1, -1, -1):
            owner = path[depth]
            original = hierarchy.levels[path[:depth]]
            if depth == 0:
                level = root
            else:
                level = _Level(deepcopy(original.project), original.path, original.spec, original.rtl, original.handwritten)
            scope = level.label
            if child is not None:
                _publish_child_port(level, owner, child.project.top_ports[child_port])
            names_before = set(level.project.top_ports)
            name, net_name, action, changed = _expose(
                level, owner, child_port, top_port_name if depth == 0 else None,
            )
            if changed and persist and level.handwritten:
                if level.project.original_rtl:
                    declared = getattr(level.project, "_declared_original_rtl", level.project.original_rtl)
                    checked_original(declared, level.project.original_rtl, spec_path=level.spec)
                raw = files.read(level.rtl)
                if raw is None:
                    raise ValueError(f"No writable RTL source for {level.module!r}")
                edited = _patch_handwritten(level, raw.decode(), owner, child_port, name, new_port=name not in names_before)
                files.set(level.rtl, edited)
                if level.spec is not None:
                    _stage_manifest(level, files)
                action = "patch_rtl_port"
            elif changed and level.spec is not None and persist:
                _render_level(level, files)
            result.steps.append(BubbleUpStep(
                list(level.path), level.module, str(level.spec) if level.spec else None,
                str(level.rtl) if level.rtl else None, owner, child_port, name, net_name,
                result.direction, result.width, action,
            ))
            child_port, child = name, level
        result.top_port_name = child_port
        edits = files.changed()
        if root.project.original_rtl and root.rtl in edits:
            _verify_root_patch(root, edits)
        result.modified_files = [str(path) for path in edits]
    except (OSError, ValueError) as error:
        result.conflicts.append(f"{scope}: {error}")
    return result, root.project, files


def plan_bubble_up_to_top(
    root_project: Project, *, instance_path: list[str], port_name: str,
    top_port_name: str | None = None, root_spec_path: str | Path | None = None, persist: bool = True,
) -> BubbleUpResult:
    """Validate and preview bottom-up edits. modified_files lists proposed changes."""
    result, _, _ = _prepare_bubble(root_project, instance_path, port_name, top_port_name, root_spec_path, persist=persist)
    return result


def apply_bubble_up_to_top(
    root_project: Project, *, instance_path: list[str], port_name: str,
    top_port_name: str | None = None, root_spec_path: str | Path | None = None,
    persist: bool = True, expected_root_text: str | None = None,
) -> BubbleUpResult:
    """Validate and publish bottom-up edits, then update the caller's root project."""
    with _APPLY_LOCK:
        result, prepared, files = _prepare_bubble(
            root_project, instance_path, port_name, top_port_name, root_spec_path,
            persist=persist, expected_root_text=expected_root_text,
        )
        if result.conflicts:
            return result
        try:
            files.commit()
        except (OSError, ValueError) as error:
            result.modified_files = []
            result.conflicts.append(str(error))
            return result
        with root_project.transaction("Expose instance port to chip top"):
            root_project._restore(prepared._capture())
            root_project._explicit_floating_outputs = prepared._explicit_floating_outputs
        if root_project.modules != prepared.modules:
            root_project.modules = prepared.modules
            root_project._source_revision += 1
        if prepared.path is not None and str(prepared.path) in result.modified_files:
            root_project.path = prepared.path
            root_project.dirty = False
        result.applied = True
        return result
