"""Build an editable wrapper project from the direct bindings in existing RTL."""

import re
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from json import dumps
from pathlib import Path

import pyslang as slang
from pyslang import ast, syntax

from rtl_studio.core.bit_slice import (
    BitSliceRange, apply_bit_slice_connection, connection_slices, encode_slice_mapping, range_coverage,
)
from rtl_studio.core.models import ConcatTerm, PortDirection, ProjectSettings, WidthMapping, make_inst_ref, make_top_ref
from rtl_studio.core.naming import is_scope_name_available
from rtl_studio.core.project import Project
from rtl_studio.core.sv_interface import connect_interface, parse_interface_port

from .analysis_cache import analysis_scope
from .hierarchy import _hierarchy_node, _override_arguments
from .slang_parser import (
    _compile,
    _diagnostic_issues,
    _expanded,
    _line_at,
    _module_definitions,
    _module_ports,
    _parameter_info,
    _parameter_metadata,
    _path_at,
    _port_range_expressions,
    _read_sources,
    parse_files,
)


@dataclass
class UnmappedExpression:
    location: str
    expression: str
    reason: str
    source_line: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ReverseImportReport:
    top_module: str
    imported_top_ports: int = 0
    imported_instances: int = 0
    imported_connections: int = 0
    imported_tie_offs: int = 0
    unmapped_expressions: list[UnmappedExpression] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)
    lossless: bool = True
    parameters: list[dict] = field(default_factory=list)
    port_ranges: dict[str, dict] = field(default_factory=dict)
    hierarchy: dict = field(default_factory=dict)
    imported_concats: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    def summary(self) -> str:
        return (
            f"Imported {self.top_module}: {self.imported_top_ports} top ports, "
            f"{self.imported_instances} instances, {self.imported_connections} connections, "
            f"{self.imported_tie_offs} tie-offs, {len(self.unmapped_expressions)} unmapped "
            f"expressions, {len(self.warnings)} warnings"
        )


@dataclass(frozen=True)
class _Binding:
    location: str
    text: str
    line: int
    path: str


@dataclass(frozen=True)
class _Mapping:
    signal: ast.ValueSymbol
    mode: WidthMapping = WidthMapping.FULL
    msb: int | None = None
    lsb: int | None = None
    custom_pad: str = ""
    invert: bool = False


@dataclass(frozen=True)
class _Concat:
    terms: tuple[_Mapping, ...]


@dataclass(frozen=True)
class _PinDriver:
    ref: str
    source_slice: BitSliceRange | None = None
    signal_slice: BitSliceRange | None = None


@dataclass(frozen=True)
class _GlueDriver:
    description: str
    signal_slice: BitSliceRange | None = None


@dataclass(frozen=True)
class _PinBinding:
    source: str
    mapping: _Mapping
    signal: ast.ValueSymbol
    source_slice: BitSliceRange | None = None
    target_slice: BitSliceRange | None = None


def _unwrap(expression):
    while isinstance(expression, ast.ConversionExpression) and expression.isImplicit:
        expression = expression.operand
    return expression


def _signal(expression):
    if isinstance(expression, ast.NamedValueExpression) and isinstance(
        expression.symbol, (ast.NetSymbol, ast.VariableSymbol)
    ):
        return expression.symbol
    return None


def _constant_int(expression, scope):
    if expression.bad:
        return None
    value = expression.eval(ast.EvalContext(scope)).value
    if isinstance(value, slang.SVInt) and not value.hasUnknown:
        return int(value)
    return None


def _bit_offset(expression, index):
    if index is None or not expression.type.isSimpleBitVector:
        return None
    bounds = expression.type.fixedRange
    return bounds.translateIndex(index) if bounds.lower <= index <= bounds.upper else None


def _selection(expression, scope):
    if isinstance(expression, ast.ElementSelectExpression):
        index = _bit_offset(expression.value, _constant_int(expression.selector, scope))
        return BitSliceRange(index, index) if index is not None else None
    if not isinstance(expression, ast.RangeSelectExpression) or not expression.value.type.isSimpleBitVector:
        return None
    left = _constant_int(expression.left, scope)
    right = _constant_int(expression.right, scope)
    if left is None or right is None:
        return None
    if expression.selectionKind != ast.RangeSelectionKind.Simple:
        bounds = expression.value.type.fixedRange
        up = expression.selectionKind == ast.RangeSelectionKind.IndexedUp
        low, high = (left, left + right - 1) if up else (left - right + 1, left)
        left, right = (high, low) if bounds.isDescending else (low, high)
    msb, lsb = _bit_offset(expression.value, left), _bit_offset(expression.value, right)
    if msb is not None and lsb is not None and msb - lsb + 1 == expression.type.bitWidth:
        return BitSliceRange(msb, lsb)
    return None


def _lvalue_terms(expression, scope):
    """Return packed lvalue operands with ranges relative to each signal's LSB."""
    if expression.bad:
        return ()
    if isinstance(expression, ast.ConcatenationExpression):
        operands = [_lvalue_terms(operand, scope) for operand in expression.operands]
        return tuple(term for operand in operands for term in operand) if all(operands) else ()
    signal = _signal(expression)
    if signal is not None and signal.type.isSimpleBitVector:
        return ((signal, None),)
    if isinstance(expression, (ast.ElementSelectExpression, ast.RangeSelectExpression)):
        signal = _signal(expression.value)
        selection = _selection(expression, scope)
        if signal is not None and selection is not None:
            return ((signal, selection),)
    return ()


def _width_mapping(expression, width, scope):
    if expression is None or expression.bad or expression.type.bitWidth != width:
        return None
    signal = _signal(expression)
    if signal is not None:
        return _Mapping(signal)

    if isinstance(expression, (ast.ElementSelectExpression, ast.RangeSelectExpression)):
        signal = _signal(expression.value)
        selection = _selection(expression, scope)
        if signal is not None and selection is not None:
            if isinstance(expression, ast.ElementSelectExpression) and width == 1:
                return _Mapping(signal, WidthMapping.BIT_SELECT, lsb=selection.lsb)
            if selection.lsb == 0 and width < signal.type.bitWidth:
                return _Mapping(signal, WidthMapping.TRUNCATE)
            return _Mapping(signal, WidthMapping.PART_SELECT, msb=selection.msb, lsb=selection.lsb)

    if isinstance(expression, ast.ConcatenationExpression) and len(expression.operands) == 2:
        pad, value = (_unwrap(operand) for operand in expression.operands)
        signal = _signal(value)
        if signal is None:
            return None
        if isinstance(pad, ast.ReplicationExpression) and len(pad.concat.operands) == 1:
            bit = pad.concat.operands[0]
            if isinstance(bit, ast.IntegerLiteral) and bit.type.bitWidth == 1 and _constant_int(bit, scope) == 0:
                return _Mapping(signal, WidthMapping.EXTEND_ZERO)
            if (
                isinstance(bit, ast.ElementSelectExpression)
                and _signal(bit.value) == signal
                and _bit_offset(bit.value, _constant_int(bit.selector, scope)) == signal.type.bitWidth - 1
            ):
                return _Mapping(signal, WidthMapping.EXTEND_SIGN)
        if isinstance(pad, ast.IntegerLiteral) and pad.syntax is not None:
            literal = re.sub(r"[\s_]", "", _expanded(pad.syntax))
            if re.fullmatch(r"\d+'[bB][01xzXZ?]+", literal):
                bits = "".join(str(pad.value[index]) for index in reversed(range(pad.value.bitWidth)))
                return _Mapping(signal, WidthMapping.EXTEND_CUSTOM, custom_pad=bits)
    return None


def _inversion(expression):
    invert = False
    while isinstance(expression, ast.UnaryExpression):
        if expression.op != ast.UnaryOperator.BitwiseNot and not (
            expression.op == ast.UnaryOperator.LogicalNot and expression.operand.type.bitWidth == 1
        ):
            break
        invert = not invert
        expression = _unwrap(expression.operand)
    return expression, invert


def _connection_expression(expression, width, scope):
    if expression is None or expression.bad:
        return None
    expression, invert = _inversion(expression)
    mapping = _width_mapping(expression, width, scope)
    if mapping is not None:
        return replace(mapping, invert=invert)
    if not invert and isinstance(expression, ast.ConcatenationExpression) and expression.type.bitWidth == width:
        terms = []
        for operand in expression.operands:
            value, term_invert = _inversion(_unwrap(operand))
            term = _width_mapping(value, operand.type.bitWidth, scope)
            if term is None or term.mode != WidthMapping.FULL:
                return None
            terms.append(replace(term, invert=term_invert))
        if terms:
            return _Concat(tuple(terms))
    return None


def _parameter_overrides(instance):
    assignments = instance.syntax.parent.parameters
    if assignments is None:
        return {}
    parameters = {param.name: param for param in instance.body.parameters if not param.isLocalParam}
    ordered = iter(parameters)
    overrides = {}
    for assignment in assignments.parameters:
        if not isinstance(assignment, (syntax.NamedParamAssignmentSyntax, syntax.OrderedParamAssignmentSyntax)):
            continue
        if isinstance(assignment, syntax.NamedParamAssignmentSyntax):
            name = assignment.name.valueText
        else:
            name = next(ordered, "")
        param = parameters.get(name)
        if param is None or not param.isOverridden or assignment.expr is None:
            continue
        value = _expanded(assignment.expr).strip()
        # Wrapper-local constants are absent when the IP is elaborated by itself.
        if isinstance(param, ast.ParameterSymbol) and param.initializer is not None:
            references = []
            param.initializer.visit(
                lambda node: references.append(node)
                if isinstance(node, (ast.ValueExpressionBase, ast.CallExpression)) else None
            )
            if references:
                constant = param.value.value
                if isinstance(constant, (slang.SVInt, int, float)):
                    value = str(param.value)
                elif isinstance(constant, str):
                    value = dumps(constant, ensure_ascii=False)
        elif isinstance(param, ast.TypeParameterSymbol) and param.typeAlias.canonicalType.isSimpleBitVector:
            target = param.targetType.type
            if target.isAlias and target.lexicalPath.startswith(f"{instance.parentScope.containingInstance.name}."):
                value = str(target.canonicalType)
        overrides[name] = value
    return overrides


def _top_parameter(parameter, manager):
    info = _parameter_info(parameter, manager)
    declarator = parameter.syntax
    declaration = declarator.parent
    if isinstance(declaration, syntax.TypeParameterDeclarationSyntax):
        data_type = "type"
        if declaration.typeRestriction is not None:
            data_type += f" {_expanded(declaration.typeRestriction).strip()}"
    else:
        data_type = _expanded(declaration.type).strip() if declaration.type is not None else ""
    name = declarator.name.rawText + "".join(_expanded(dim).strip() for dim in getattr(declarator, "dimensions", ()))
    return replace(info, declaration=" ".join(filter(None, (data_type, name))))


class _WrapperBindings:
    def __init__(self, project, report, manager, scope):
        self.project = project
        self.engine = project.connection_engine
        self.report = report
        self.manager = manager
        self.scope = scope
        self.drivers = defaultdict(list)
        self.inouts = defaultdict(list)
        self.readers = []
        self.top_outputs = {}
        self.assignments = {}
        self.glue_reads = {}
        self.interface_instances = {}
        self.interface_ports = defaultdict(list)

    def binding(self, location, node, fallback=None):
        if node is None:
            return _Binding(location, "", _line_at(self.manager, fallback), _path_at(self.manager, fallback))
        printer = syntax.SyntaxPrinter(self.manager).setIncludeDirectives(False)
        raw = printer.print(node).str().strip() or _expanded(node).strip()
        start = self.manager.getFullyExpandedLoc(node.sourceRange.start)
        source = start or fallback
        return _Binding(location, raw, _line_at(self.manager, source), _path_at(self.manager, source))

    def unmapped(self, binding, reason, code="unsupported_expression"):
        self.report.unmapped_expressions.append(
            UnmappedExpression(binding.location, binding.text, reason, binding.line)
        )
        self.loss(binding, reason, code, category="unmapped_rtl")

    def loss(self, binding, reason, code, *, category="import_note"):
        issue = {"code": code, "severity": "warning", "message": reason, "expression": binding.text,
                 "category": category}
        if binding.path and binding.line:
            issue.update(path=binding.path, line=binding.line)
        self.report.issues.append(issue)
        self.report.lossless = False

    def add_port(self, port, symbol):
        binding = self.binding(port.port_name, symbol.syntax, symbol.location)
        if not is_scope_name_available(self.project, port.port_name):
            self.unmapped(binding, "The project cannot represent this port name")
            return
        self.project.add_top_port(
            port.port_name, port.direction, width=port.width, range=port.range,
            data_type=port.data_type, signed=port.signed, order=port.declaration_order,
        )
        ref = make_top_ref(port.port_name)
        if isinstance(symbol, ast.InterfacePortSymbol) and parse_interface_port(port) is not None:
            target, modport = symbol.connection
            self.interface_ports[target].append((ref, modport, binding))
            return
        signal = getattr(symbol, "internalSymbol", None)
        if not port.type_ok or signal is None:
            self.unmapped(binding, port.type_reason or "The port has no single internal signal")
            return
        if port.direction == PortDirection.INPUT:
            self.drivers[signal].append(_PinDriver(ref))
        elif port.direction == PortDirection.INOUT:
            self.inouts[signal].append((ref, binding))
        else:
            self.top_outputs[ref] = (signal, binding)

    def add_connection(self, instance, connection: ast.PortConnection):
        ref = make_inst_ref(instance.name, connection.port.name)
        expression = connection.expression
        if isinstance(connection.port, ast.InterfacePortSymbol):
            if expression is not None and not expression.bad:
                target, modport = connection.port.connection
                binding = self.binding(ref, expression.syntax, expression.sourceRange.start or instance.location)
                self.interface_ports[target].append((ref, modport, binding))
            return
        if isinstance(expression, ast.AssignmentExpression):
            expression = expression.left
        original = expression
        expression = _unwrap(expression)
        if expression is None or isinstance(expression, ast.EmptyArgumentExpression):
            return
        binding = self.binding(ref, expression.syntax or original.syntax, instance.location)
        port = self.project.get_endpoint(ref)
        if port is None or not port.type_ok:
            self.unmapped(binding, (port.type_reason if port else "") or "The IP port type could not be resolved")
        elif port.direction == PortDirection.INPUT:
            if isinstance(expression, (ast.IntegerLiteral, ast.UnbasedUnsizedIntegerLiteral)):
                self.engine.set_tie_off(ref, _expanded(expression.syntax).strip())
            else:
                mapping = _connection_expression(expression, port.width, self.scope)
                if mapping is None:
                    self.unmapped(binding, "Expected a signal, concatenation, supported width mapping, or integer literal")
                    if not expression.bad and _signal(expression) is None:
                        description = f"expr: {binding.text}"
                        self.record_reads(expression, description)
                        self.project.source_glue_inputs[ref] = description
                else:
                    self.readers.append((ref, mapping, binding))
        elif port.direction == PortDirection.OUTPUT:
            self.add_output(ref, port.width, expression, binding)
        else:
            signal = _signal(expression)
            if signal is None or signal.type.bitWidth != port.width:
                self.unmapped(binding, "Expected a whole signal matching the port width")
            else:
                self.inouts[signal].append((ref, binding))

    def add_output(self, ref, width, expression, binding):
        signal = _signal(expression)
        if signal is not None and signal.type.bitWidth == width:
            self.drivers[signal].append(_PinDriver(ref))
            return
        terms = _lvalue_terms(expression, self.scope)
        widths = [selection.width if selection else signal.type.bitWidth for signal, selection in terms]
        if not terms or sum(widths) != width:
            self.unmapped(binding, "Expected a signal or packed lvalue matching the output port width")
            return
        end = width
        for (signal, selection), term_width in zip(terms, widths, strict=True):
            start = end - term_width
            source_slice = BitSliceRange(end - 1, start)
            self.drivers[signal].append(_PinDriver(ref, source_slice, selection))
            end = start

    def add_explicit_nc(self, instance):
        for node in instance.syntax.connections:
            if not isinstance(node, syntax.NamedPortConnectionSyntax):
                continue
            if not node.closeParen or node.expr is not None:
                continue
            endpoint = self.project.get_endpoint(make_inst_ref(instance.name, node.name.valueText))
            if endpoint is None or endpoint.direction != PortDirection.OUTPUT:
                continue
            end = self.manager.getFullyOriginalLoc(node.sourceRange.end)
            tail = self.manager.getSourceText(end.buffer)[end.offset:]
            if re.match(r"[ \t]*/\*\s*NC\s*\*/", tail):
                self.project.add_waiver("FLOATING_OUTPUT", instance.name, endpoint.port_name, "Intentional NC")

    def record_reads(self, node, description):
        def visit(expression):
            signal = _signal(expression)
            if signal is not None:
                self.glue_reads.setdefault(signal, description)

        if node is not None:
            node.visit(visit)

    def add_assignment(self, targets, expression, binding, *, timed=False, kind="assign"):
        description = f"{kind}: {', '.join(dict.fromkeys(signal.name for signal, _ in targets))}"
        mapping = None
        if len(targets) == 1 and targets[0][1] is None and not timed:
            mapping = _connection_expression(_unwrap(expression), targets[0][0].type.bitWidth, self.scope)
        if mapping is None and not expression.bad:
            self.record_reads(expression, description if targets else f"{kind}: {binding.text}")
        for signal, selection in targets:
            self.assignments[signal] = binding
            if mapping is not None:
                self.drivers[signal].append(mapping)
            elif not expression.bad:
                self.drivers[signal].append(_GlueDriver(description, selection))
        if mapping is None:
            self.unmapped(binding, "Expected an untimed signal assignment with a supported width mapping")

    def add_assign_symbol(self, symbol):
        assignment = symbol.assignment
        if not isinstance(assignment, ast.AssignmentExpression):
            self.unmapped(self.binding("assign", symbol.syntax, symbol.location), "Invalid continuous assignment")
            return
        targets = _lvalue_terms(assignment.left, self.scope)
        location = f"assign {targets[0][0].name}" if len(targets) == 1 else "assign"
        self.add_assignment(
            targets, assignment.right,
            self.binding(location, assignment.syntax, symbol.location),
            timed=symbol.delay is not None or any(strength is not None for strength in symbol.driveStrength),
        )

    def add_procedural_block(self, symbol):
        keyword = symbol.syntax.getFirstToken().valueText
        binding = self.binding(keyword, symbol.syntax, symbol.location)
        self.unmapped(binding, "Procedural glue logic requires manual implementation", "procedural_block")
        if symbol.procedureKind == ast.ProceduralBlockKind.Final:
            return

        targets = {}
        reads = {}

        def visit_lvalue(expression):
            if isinstance(expression, ast.ConcatenationExpression):
                for operand in expression.operands:
                    visit_lvalue(operand)
            elif isinstance(expression, ast.ElementSelectExpression):
                visit_lvalue(expression.value)
                expression.selector.visit(visit)
            elif isinstance(expression, ast.RangeSelectExpression):
                visit_lvalue(expression.value)
                expression.left.visit(visit)
                expression.right.visit(visit)
            elif isinstance(expression, ast.MemberAccessExpression):
                visit_lvalue(expression.value)

        def visit(node):
            if isinstance(node, ast.AssignmentExpression) and not node.bad:
                targets.update(dict.fromkeys(_lvalue_terms(node.left, self.scope)))
                if node.isCompound:
                    node.left.visit(visit)
                else:
                    visit_lvalue(node.left)
                node.right.visit(visit)
                if node.timingControl is not None:
                    node.timingControl.visit(visit)
                return ast.VisitAction.Skip
            if isinstance(node, ast.UnaryExpression) and not node.bad and node.op in (
                ast.UnaryOperator.Preincrement, ast.UnaryOperator.Predecrement,
                ast.UnaryOperator.Postincrement, ast.UnaryOperator.Postdecrement,
            ):
                targets.update(dict.fromkeys(_lvalue_terms(node.operand, self.scope)))
            signal = _signal(node)
            if signal is not None:
                reads[signal] = None

        symbol.body.visit(visit)
        descriptions = {signal: f"procedural: {signal.name}" for signal, _ in targets}
        for signal, selection in targets:
            self.drivers[signal].append(_GlueDriver(descriptions[signal], selection))
        description = f"procedural: {', '.join(signal.name for signal in descriptions)}" if descriptions else keyword
        for signal in reads:
            self.glue_reads.setdefault(signal, description)

    def connect_interfaces(self):
        for target, members in self.interface_ports.items():
            local = self.interface_instances.get(target)
            has_boundary = any(ref.startswith("TOP:") for ref, _, _ in members)
            if len(members) == 1 and has_boundary:
                continue
            if len(members) != 2 or not (local is not None or has_boundary):
                for _, _, site in members:
                    self.unmapped(site, "Expected two ports sharing a local or top-level interface", "interface_binding")
                continue
            members.sort(key=lambda item: not item[0].startswith("TOP:"))
            (source, source_modport, _), (destination, destination_modport, site) = members
            try:
                for ref, modport in ((source, source_modport), (destination, destination_modport)):
                    port = self.project.get_endpoint(ref)
                    metadata = parse_interface_port(port) if port is not None else None
                    if metadata is None or (modport is not None and modport.name != metadata[1]):
                        raise ValueError(f"Cannot represent the interface type or modport at {ref}")
                binding = connect_interface(self.project, source, destination,
                                            instance_name=local.name if local is not None else "")
                if local is not None:
                    binding.params = _parameter_overrides(local)
            except ValueError as error:
                self.unmapped(site, str(error), "interface_binding")

        for target in self.interface_instances.values():
            site = self.binding(target.name, target.syntax, target.location)
            if target not in self.interface_ports:
                self.unmapped(site, "The local interface has no imported bindings", "interface_instance")
            if any(connection.expression is not None for connection in target.portConnections):
                self.unmapped(site, "Interface constructor connections require the original RTL", "interface_instance")

    def connect(self):
        self.connect_interfaces()
        for ref, (signal, binding) in self.top_outputs.items():
            if signal in self.drivers or signal in self.inouts:
                self.readers.append((ref, _Mapping(signal), self.assignments.get(signal, binding)))

        for ref, mapping, binding in self.readers:
            self.connect_reader(ref, mapping, binding)
        for signal, members in self.inouts.items():
            if signal in self.drivers:
                for _, binding in members:
                    self.unmapped(binding, "The signal mixes bidirectional and directional drivers")
                continue
            first, _ = members[0]
            for ref, binding in members[1:]:
                self.connect_endpoints(first, ref, _Mapping(signal), signal, binding)

        consumed = {conn.source for conn in self.project.connections.values()}
        consumed.update(ref for concat in self.project.concats.values() for ref in concat.sources)
        pending = deque(self.glue_reads.items())
        seen = set()
        while pending:
            signal, description = pending.popleft()
            if signal in seen:
                continue
            seen.add(signal)
            for driver in self.drivers.get(signal, ()):
                if isinstance(driver, _PinDriver):
                    if not driver.ref.startswith("TOP:") and driver.ref not in consumed:
                        self.project.source_glue_outputs.setdefault(driver.ref, description)
                elif isinstance(driver, _Mapping):
                    pending.append((driver.signal, description))
                elif isinstance(driver, _Concat):
                    pending.extend((term.signal, description) for term in driver.terms)
        if self.project.source_glue_inputs or self.project.source_glue_outputs:
            self.report.lossless = False

    def resolve_reader(self, mapping, binding, width, seen=()):
        if isinstance(mapping, _Concat):
            return self.resolve_concat(mapping, binding, seen)
        signal = mapping.signal
        seen = set(seen)
        while signal not in seen:
            seen.add(signal)
            drivers = self.drivers.get(signal, ())
            if not drivers or signal in self.inouts:
                break
            if all(isinstance(driver, _GlueDriver) for driver in drivers):
                selection = self.read_selection(mapping, signal, width)
                ranges = [
                    driver.signal_slice or BitSliceRange(signal.type.bitWidth - 1, 0) for driver in drivers
                ]
                covered, _, _ = range_coverage(signal.type.bitWidth, ranges)
                if any(span.lsb <= selection.lsb <= selection.msb <= span.msb for span in covered):
                    return drivers[0].description
                break
            if all(isinstance(driver, _PinDriver) for driver in drivers):
                if len(drivers) == 1 and drivers[0].source_slice is None:
                    return [_PinBinding(drivers[0].ref, mapping, signal)]
                if any(driver.source_slice is not None for driver in drivers):
                    pins = self.resolve_sliced_pins(drivers, mapping, signal, width)
                    if pins:
                        return pins
                break
            if len(drivers) != 1:
                break
            driver = drivers[0]
            if isinstance(driver, _Concat):
                if mapping.mode != WidthMapping.FULL or mapping.invert:
                    self.unmapped(binding, "A concatenation also has a width mapping or inversion")
                    return
                return self.resolve_concat(driver, binding, seen)
            if driver.mode != WidthMapping.FULL and mapping.mode != WidthMapping.FULL:
                self.unmapped(binding, "The signal passes through multiple width mappings")
                return
            if driver.invert and mapping.mode in (WidthMapping.EXTEND_ZERO, WidthMapping.EXTEND_CUSTOM):
                self.unmapped(binding, "The signal is inverted before constant extension")
                return
            mode = driver if driver.mode != WidthMapping.FULL else mapping
            mapping = replace(mode, invert=driver.invert != mapping.invert)
            signal = driver.signal
        self.unmapped(binding, f"Could not resolve a single directional driver for {signal.name!r}")

    @staticmethod
    def read_selection(mapping, signal, width):
        if mapping.mode == WidthMapping.BIT_SELECT:
            return BitSliceRange(mapping.lsb, mapping.lsb)
        if mapping.mode == WidthMapping.PART_SELECT:
            return BitSliceRange(mapping.msb, mapping.lsb)
        if mapping.mode == WidthMapping.TRUNCATE:
            return BitSliceRange(width - 1, 0)
        return BitSliceRange(signal.type.bitWidth - 1, 0)

    def resolve_sliced_pins(self, drivers, mapping, signal, width):
        requested = self.read_selection(mapping, signal, width)
        extension = mapping.mode in (WidthMapping.EXTEND_ZERO, WidthMapping.EXTEND_SIGN, WidthMapping.EXTEND_CUSTOM)
        pins = []
        for driver in drivers:
            driven = driver.signal_slice or BitSliceRange(signal.type.bitWidth - 1, 0)
            high, low = min(requested.msb, driven.msb), max(requested.lsb, driven.lsb)
            if low > high or (extension and driven != requested):
                continue
            offset = (driver.source_slice.lsb if driver.source_slice else 0) - driven.lsb
            src = BitSliceRange(high + offset, low + offset)
            dst = BitSliceRange(high - requested.lsb, low - requested.lsb) if high - low + 1 < width else None
            if extension:
                pins.append(_PinBinding(driver.ref, mapping, signal, src))
            else:
                direct = _Mapping(signal, invert=mapping.invert)
                pins.append(_PinBinding(driver.ref, direct, signal, src, dst))
        return pins

    def resolve_concat(self, concat, binding, seen=()):
        sources = []
        source_only = False
        for term in concat.terms:
            resolved = self.resolve_reader(term, binding, term.signal.type.bitWidth, seen)
            if resolved is None:
                return None
            if isinstance(resolved, list) and len(resolved) == 1:
                pin = resolved[0]
                if pin.source_slice is None and pin.mapping.mode == WidthMapping.FULL:
                    sources.append(ConcatTerm(pin.source, pin.mapping.invert))
                    continue
            source_only = True
        if source_only:
            description = f"expr: {binding.text}"
            for term in concat.terms:
                self.glue_reads.setdefault(term.signal, description)
            self.unmapped(binding, "Concatenation operands require mappings beyond whole endpoints")
            return description
        return tuple(sources)

    def connect_reader(self, ref, mapping, binding):
        resolved = self.resolve_reader(mapping, binding, self.project.get_endpoint(ref).width)
        if isinstance(resolved, str):
            self.project.source_glue_inputs[ref] = resolved
        elif isinstance(resolved, tuple):
            sources = [term.source for term in resolved]
            validation = self.engine.validate_concat(ref, sources)
            if validation.ok:
                concat = self.engine.set_concat(ref, sources)
                concat.inverted_terms = [index for index, term in enumerate(resolved) if term.invert]
            else:
                self.unmapped(binding, validation.message)
        elif resolved is not None:
            for pin in resolved:
                if pin.source_slice is not None:
                    self.connect_sliced_pin(pin, ref, binding)
                else:
                    self.connect_endpoints(pin.source, ref, pin.mapping, pin.signal, binding)

    def connect_sliced_pin(self, pin, target, binding):
        try:
            net = apply_bit_slice_connection(
                self.project, src_endpoint=pin.source, dst_endpoint=target,
                src_slice=pin.source_slice.as_sv(), dst_slice=pin.target_slice.as_sv() if pin.target_slice else None,
            )
        except ValueError as error:
            self.unmapped(binding, str(error))
            return
        conn = next(
            conn for conn in self.project.connections.values()
            if conn.net_id == net.net_id and conn.destination == target and conn.source == pin.source
            and connection_slices(conn)[1] == pin.target_slice
        )
        conn.invert = pin.mapping.invert
        conn.width_mapping = pin.mapping.mode
        conn.mapping_custom = encode_slice_mapping(pin.source_slice, pin.target_slice, pin.mapping.custom_pad)

    def connect_endpoints(self, source, target, mapping, signal, binding):
        args = (source, target, mapping.mode, mapping.msb, mapping.lsb, mapping.custom_pad)
        result = self.engine.validate(*args, invert=mapping.invert)
        if not result.ok:
            self.unmapped(binding, result.message)
            return
        connection = self.engine.connect(*args, invert=mapping.invert)
        net = self.project.nets[connection.net_id]
        refs = [net.driver, *net.sinks, *net.inout_members]
        if net.net_name != signal.name and is_scope_name_available(
            self.project, signal.name, ignore_net_id=net.net_id,
            allow_top_port=signal.name if make_top_ref(signal.name) in refs else None,
        ):
            self.engine.rename_net(net.net_id, signal.name)


def _source_chain(manager, location):
    """Return the definition's file and the files that included it."""
    while location:
        location = manager.getFullyExpandedLoc(location)
        yield _path_at(manager, location)
        location = manager.getIncludedFrom(location.buffer)


@analysis_scope()
def reverse_import_top(
    rtl_files: Sequence[str | Path], top_module: str, *,
    include_paths: Sequence[str | Path] = (), defines: Sequence[str] = (), project_name: str = "",
    overrides: Mapping[str, str] | None = None,
    smart_open: bool = False,
) -> tuple[Project, ReverseImportReport]:
    """Read a wrapper's direct IP instances, ports, and representable wiring."""
    files = list(dict.fromkeys(str(Path(path).resolve()) for path in rtl_files))
    includes = [str(Path(path).resolve()) for path in include_paths]
    manager, trees, options, read_result = _read_sources(files, includes, defines)
    compilation = _compile(trees, [top_module])
    definitions = _module_definitions(compilation)
    if top_module not in definitions:
        details = "\n".join(read_result.diagnostics)
        raise ValueError(f"Top module {top_module!r} was not found" + (f"\n{details}" if details else ""))
    top = next(instance for instance in compilation.getRoot().topInstances if instance.name == top_module)
    if overrides:
        arguments = _override_arguments(top, overrides, options)
        compilation = _compile(trees, [top_module], arguments)
        top = next(instance for instance in compilation.getRoot().topInstances if instance.name == top_module)
        definitions = _module_definitions(compilation)
    definition = definitions[top_module]
    wrapper_file, *including_files = _source_chain(manager, definition.location)
    related_files = {wrapper_file, *including_files}
    for item in [*compilation.getDefinitions(), *compilation.getPackages()]:
        if item != definition:
            related_files.difference_update(_source_chain(manager, item.location))
    files = [path for path in files if path not in related_files]

    is_ansi = not isinstance(definition.syntax.header.ports, syntax.NonAnsiPortListSyntax)
    settings = ProjectSettings(
        rtl_files=files, include_paths=includes, defines=list(defines), top_module_name=top_module,
        wrapper_language="sv" if Path(wrapper_file).suffix.lower() == ".sv" else "verilog", ansi_style=is_ansi,
    )
    project = Project(project_name or top_module, settings=settings)
    project.allow_mixed_timescales = smart_open
    parsed = parse_files(files, includes, defines)
    project.modules = {name: module for name, module in parsed.modules.items() if name != top_module}
    project.source_fingerprints = parsed.file_fingerprints
    diagnostics = [diag for diag in compilation.getAllDiagnostics() if diag.isError()]
    report = ReverseImportReport(top_module, warnings=list(read_result.diagnostics))
    report.issues.extend(
        {"code": "unreadable_source", "severity": "error", "message": message, "category": "import_note"}
        for message in read_result.diagnostics
    )
    report.issues.extend(_diagnostic_issues(manager, diagnostics, smart_open=smart_open))
    report.lossless = not any(issue["severity"] == "error" for issue in report.issues)
    report.parameters = _parameter_metadata(top.body, manager)
    report.hierarchy = _hierarchy_node(top, manager, "", 32, set()).to_dict()
    if smart_open:
        diagnostics = [diag for diag in diagnostics if diag.code != slang.Diags.MissingTimeScale]
    if diagnostics:
        report.warnings.append(slang.DiagnosticEngine.reportAll(manager, diagnostics).strip())
    bindings = _WrapperBindings(project, report, manager, top)
    unsupported_members = (
        ast.InstanceArraySymbol, ast.UninstantiatedDefSymbol, ast.PrimitiveInstanceSymbol,
        ast.GenerateBlockSymbol, ast.GenerateBlockArraySymbol,
    )
    with project.transaction("Import RTL wrapper"):
        if hasattr(project, "top_parameters"):
            project.top_parameters = [
                _top_parameter(parameter, manager) for parameter in top.body.parameters
                if parameter.syntax is not None and not parameter.isLocalParam
            ]
        if definition.syntax.header.parameters is not None or any(
            parameter["overridable"] for parameter in report.parameters
        ):
            parameter_list = definition.syntax.header.parameters
            bindings.loss(
                bindings.binding(top_module, parameter_list, definition.location),
                "The wrapper's public parameter declarations require the original RTL",
                "top_parameters",
            )
        if wrapper_file in files:
            bindings.loss(
                bindings.binding(top_module, None, definition.location),
                "A source containing the original wrapper also provides imported dependencies",
                "shared_wrapper_source",
            )
        for port in _module_ports(top.body, manager, is_ansi):
            symbol = top.body.portList[port.declaration_order]
            expression = _port_range_expressions(symbol)
            report.port_ranges[port.port_name] = {
                "expression": expression, "range": port.range, "width": port.width,
                "path": _path_at(manager, symbol.location), "line": port.source_line,
            }
            bindings.add_port(port, symbol)
            normalized = f"[{port.width - 1}:0]" if port.width and port.width > 1 else ""
            if port.type_ok and port.range and port.range != normalized:
                bindings.loss(
                    bindings.binding(port.port_name, symbol.syntax, symbol.location),
                    "The wrapper's original port range requires preservation",
                    "original_port_range",
                )
        for symbol in top.body:
            if isinstance(symbol, ast.InstanceSymbol):
                if symbol.isInterface:
                    bindings.interface_instances[symbol] = symbol
                    continue
                if (
                    symbol.definition.name not in project.modules
                    or not is_scope_name_available(project, symbol.name)
                ):
                    bindings.unmapped(
                        bindings.binding(symbol.name, symbol.syntax, symbol.location),
                        "Expected a module and instance name supported by the project",
                    )
                    continue
                project.add_instance(symbol.definition.name, symbol.name, _parameter_overrides(symbol))
                bindings.add_explicit_nc(symbol)
                for connection in symbol.portConnections:
                    bindings.add_connection(symbol, connection)
            elif isinstance(symbol, ast.ContinuousAssignSymbol):
                bindings.add_assign_symbol(symbol)
            elif isinstance(symbol, ast.NetSymbol) and symbol.initializer is not None:
                bindings.add_assignment(
                    ((symbol, None),), symbol.initializer,
                    bindings.binding(f"assign {symbol.name}", symbol.syntax, symbol.location),
                    timed=symbol.delay is not None or any(strength is not None for strength in symbol.driveStrength),
                )
            elif isinstance(symbol, ast.VariableSymbol) and symbol.initializer is not None:
                binding = bindings.binding(symbol.name, symbol.syntax, symbol.location)
                bindings.unmapped(binding, "A variable initializer requires manual implementation")
                description = f"initializer: {symbol.name}"
                if not symbol.initializer.bad:
                    bindings.drivers[symbol].append(_GlueDriver(description))
                    bindings.record_reads(symbol.initializer, description)
            elif isinstance(symbol, ast.ProceduralBlockSymbol):
                bindings.add_procedural_block(symbol)
            elif isinstance(symbol, unsupported_members):
                code = "unsupported_generate" if isinstance(
                    symbol, (ast.GenerateBlockSymbol, ast.GenerateBlockArraySymbol, ast.InstanceArraySymbol),
                ) else "blackbox" if isinstance(symbol, ast.UninstantiatedDefSymbol) else "unsupported_member"
                bindings.unmapped(
                    bindings.binding(symbol.name or symbol.kind.name, symbol.syntax, symbol.location),
                    "Unsupported wrapper member", code,
                )
        bindings.connect()

    project.refresh_connection_states()
    project._undo_stack.clear()
    project.dirty = False
    project.partial_import = not report.lossless
    project.original_rtl = wrapper_file
    project.unmapped_sites = [site.to_dict() for site in report.unmapped_expressions]
    report.imported_top_ports = len(project.top_ports)
    report.imported_instances = len(project.instances)
    report.imported_connections = len(project.connections)
    report.imported_tie_offs = len(project.tie_offs)
    report.imported_concats = len(project.concats)
    return project, report
