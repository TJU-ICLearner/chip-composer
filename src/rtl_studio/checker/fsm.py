"""Extract module-level case-based FSM graphs from RTL syntax and lint their topology."""

from collections import defaultdict, deque
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal

from pyslang import SourceManager, parsing, syntax

from rtl_studio.core.naming import classify_timing, project_preprocessor
from rtl_studio.parser.slang_parser import _line_at, _preprocess_options


@dataclass
class FsmState:
    name: str
    is_reset: bool = False
    is_reachable: bool = True
    is_deadlock: bool = False
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FsmTransition:
    src: str
    dst: str
    condition: str = ""
    line: int | None = None
    full_condition: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["fullCondition"] = data.pop("full_condition")
        return data


@dataclass
class FsmIssue:
    code: Literal["FSM_MISSING_RESET", "FSM_UNREACHABLE_STATE", "FSM_DEADLOCK_STATE"]
    severity: Literal["ERROR", "WARNING"]
    message: str
    state: str | None = None
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FsmInfo:
    module_name: str
    fsm_name: str
    state_var: str
    next_state_var: str | None
    reset_state: str | None
    states: list[FsmState]
    transitions: list[FsmTransition]
    issues: list[FsmIssue]
    source_file: str | None = None
    line: int | None = None
    common_guard: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "transitions": [edge.to_dict() for edge in self.transitions]}


type _Guard = tuple[syntax.ConditionalPredicateSyntax, bool]
type _Guards = tuple[_Guard, ...]


@dataclass(frozen=True)
class _Write:
    target: str
    value: str | None
    guards: _Guards
    line: int | None


@dataclass
class _Case:
    sequential: bool
    guards: _Guards
    line: int | None
    # None denotes a default branch. None within a tuple denotes a non-name label.
    branches: list[tuple[tuple[str | None, ...] | None, list[_Write]]]
    holds: set[str]

    @property
    def targets(self) -> set[str]:
        return self.holds | {write.target for _, writes in self.branches for write in writes}


def _unwrap(expr):
    while isinstance(expr, syntax.ParenthesizedExpressionSyntax):
        expr = expr.expression
    return expr


def _name(expr) -> str | None:
    expr = _unwrap(expr)
    if isinstance(expr, syntax.IdentifierNameSyntax):
        return expr.identifier.valueText or None
    return None


def _predicate_expr(predicate):
    conditions = predicate.conditions
    if len(conditions) == 1 and conditions[0].matchesClause is None:
        return _unwrap(conditions[0].expr)
    return None


_INVERTING_OPERATORS = {syntax.SyntaxKind.UnaryLogicalNotExpression, syntax.SyntaxKind.UnaryBitwiseNotExpression}


@dataclass(frozen=True)
class _ConditionTerm:
    text: str
    group_when_joined: bool = False


_DEFAULT_TERM = _ConditionTerm("default")


def _spelling(expression) -> str:
    tokens = []

    def append_token(node):
        if isinstance(node, parsing.Token):
            if tokens and node.trivia:
                tokens.append(" ")
            tokens.append(node.rawText)

    expression.visit(append_token)
    return "".join(tokens)


def _simplify_inversion(expr):
    while expr.kind in _INVERTING_OPERATORS:
        operand = _unwrap(expr.operand)
        if operand.kind != expr.kind:
            break
        expr = _unwrap(operand.operand)
    return expr


def _expression_terms(expr, *, positive: bool = True) -> Iterator[_ConditionTerm]:
    expr = _simplify_inversion(_unwrap(expr))
    if not positive:
        if expr.kind == syntax.SyntaxKind.UnaryLogicalNotExpression:
            yield from _expression_terms(expr.operand)
        else:
            spelling = _spelling(expr)
            yield _ConditionTerm(f"!{spelling}" if _name(expr) is not None else f"!({spelling})")
    elif expr.kind == syntax.SyntaxKind.LogicalAndExpression:
        # Split only conjunctions at the root. An AND under an OR, ternary,
        # comparison or negation must stay inside its original expression.
        yield from _expression_terms(expr.left)
        yield from _expression_terms(expr.right)
    else:
        yield _ConditionTerm(_spelling(expr), _name(expr) is None and expr.kind not in _INVERTING_OPERATORS)


def _guard_terms(guards: _Guards) -> Iterator[_ConditionTerm]:
    for predicate, positive in guards:
        if (expr := _predicate_expr(predicate)) is not None:
            yield from _expression_terms(expr, positive=positive)
        else:
            spelling = _spelling(predicate)
            yield _ConditionTerm(spelling, True) if positive else _ConditionTerm(f"!({spelling})")


def _condition_text(terms: tuple[_ConditionTerm, ...]) -> str:
    return " && ".join(f"({term.text})" if term.group_when_joined and len(terms) > 1 else term.text for term in terms)


def _walk_logic(statement, guards: _Guards = ()) -> Iterator[tuple[syntax.SyntaxNode, _Guards]]:
    """Walk straight-line and if/else logic up to a case or an assignment."""
    if isinstance(statement, syntax.BlockStatementSyntax):
        for item in statement.items:
            yield from _walk_logic(item, guards)
    elif isinstance(statement, syntax.ConditionalStatementSyntax):
        yield from _walk_logic(statement.statement, (*guards, (statement.predicate, True)))
        if statement.elseClause is not None:
            yield from _walk_logic(statement.elseClause.clause, (*guards, (statement.predicate, False)))
    elif isinstance(statement, syntax.CaseStatementSyntax):
        yield statement, guards
    elif isinstance(statement, syntax.ExpressionStatementSyntax) and statement.expr.kind in {
        syntax.SyntaxKind.AssignmentExpression, syntax.SyntaxKind.NonblockingAssignmentExpression,
    }:
        yield statement.expr, guards


def _assigned_values(expr, guards: _Guards) -> Iterator[tuple[str | None, _Guards]]:
    expr = _unwrap(expr)
    if isinstance(expr, syntax.ConditionalExpressionSyntax):
        yield from _assigned_values(expr.left, (*guards, (expr.predicate, True)))
        yield from _assigned_values(expr.right, (*guards, (expr.predicate, False)))
    else:
        yield _name(expr), guards


def _writes(assignment, guards: _Guards, line_at) -> Iterator[_Write]:
    if target := _name(assignment.left):
        line = line_at(assignment.getFirstToken())
        for value, value_guards in _assigned_values(assignment.right, guards):
            yield _Write(target, value, value_guards, line)


def _reset_level(predicate, async_levels: dict[str, bool]) -> bool | None:
    """Return the predicate's truth value when a recognized reset is asserted."""
    expr = _predicate_expr(predicate)
    inverted = getattr(expr, "kind", None) in {
        syntax.SyntaxKind.UnaryLogicalNotExpression, syntax.SyntaxKind.UnaryBitwiseNotExpression,
    }
    name = _name(expr.operand if inverted else expr)
    if name in async_levels:
        return async_levels[name] != inverted
    timing = classify_timing(name) if name else None
    if timing and timing.kind == "reset":
        return (timing.polarity == "active_high") != inverted
    return None


def _edge_signals(timing_control) -> dict[str, bool]:
    edges = {}

    def record(event):
        if event.edge.valueText in {"posedge", "negedge"} and (name := _name(event.expr)):
            edges[name] = event.edge.valueText == "posedge"

    timing_control.visit(lookup_table={syntax.SyntaxKind.SignalEventExpression: record})
    return edges


def _case_branches(case, line_at):
    for item in case.items:
        if isinstance(item, syntax.StandardCaseItemSyntax):
            labels = tuple(_name(expr) for expr in item.expressions if isinstance(expr, syntax.SyntaxNode))
        elif isinstance(item, syntax.DefaultCaseItemSyntax):
            labels = None
        else:
            continue
        writes = [
            write
            for statement, guards in _walk_logic(item.clause)
            if not isinstance(statement, syntax.CaseStatementSyntax)
            for write in _writes(statement, guards, line_at)
        ]
        yield labels, writes


def _declaration_catalog(module, line_at):
    def names(declarators):
        return {
            decl.name.valueText: line_at(decl.name) for decl in declarators
            if isinstance(decl, syntax.DeclaratorSyntax) and decl.name.valueText
        }

    enum_types = {}
    enum_variables = {}
    parameters = {}
    if module.header.parameters is not None:
        for parameter in module.header.parameters.declarations:
            if isinstance(parameter, syntax.ParameterDeclarationSyntax):
                parameters.update(names(parameter.declarators))
    for member in module.members:
        if isinstance(member, syntax.TypedefDeclarationSyntax) and isinstance(member.type, syntax.EnumTypeSyntax):
            enum_types[member.name.valueText] = names(member.type.members)
        elif isinstance(member, syntax.DataDeclarationSyntax):
            states = None
            if isinstance(member.type, syntax.EnumTypeSyntax):
                states = names(member.type.members)
            elif isinstance(member.type, syntax.NamedTypeSyntax):
                states = enum_types.get(_name(member.type.name))
            if states:
                enum_variables.update(dict.fromkeys(names(member.declarators), states))
        elif isinstance(member, syntax.ParameterDeclarationStatementSyntax):
            if isinstance(member.parameter, syntax.ParameterDeclarationSyntax):
                parameters.update(names(member.parameter.declarators))
    return enum_variables, parameters


def _procedural_catalog(module, line_at):
    cases = defaultdict(list)
    register_inputs = defaultdict(list)
    reset_values = defaultdict(list)
    guarded_writes = defaultdict(list)
    for member in module.members:
        if member.kind not in {
            syntax.SyntaxKind.AlwaysBlock, syntax.SyntaxKind.AlwaysCombBlock, syntax.SyntaxKind.AlwaysFFBlock,
        }:
            continue
        body = member.statement
        edges = {}
        if isinstance(body, syntax.TimingControlStatementSyntax):
            timing_control = body.timingControl
            if not isinstance(timing_control, (syntax.EventControlWithExpressionSyntax, syntax.ImplicitEventControlSyntax)):
                continue
            edges = _edge_signals(timing_control)
            body = body.statement
        elif member.kind == syntax.SyntaxKind.AlwaysBlock:
            continue
        sequential = bool(edges) or member.kind == syntax.SyntaxKind.AlwaysFFBlock
        clocks = [name for name in edges if (timing := classify_timing(name)) and timing.kind == "clock"]
        clock_names = clocks or list(edges)[:1]
        async_levels = {name: level for name, level in edges.items() if name not in clock_names}
        process_cases = []
        feedback = defaultdict(set)
        for statement, guards in _walk_logic(body):
            if isinstance(statement, syntax.CaseStatementSyntax):
                if selector := _name(statement.expr):
                    active_guards = tuple(
                        guard for guard in guards if not sequential or _reset_level(guard[0], async_levels) is None
                    )
                    process_cases.append((selector, statement, active_guards))
            else:
                for write in _writes(statement, guards, line_at):
                    if not sequential:
                        feedback[write.value].add(write.target)
                    elif any(_reset_level(test, async_levels) == truth for test, truth in write.guards):
                        reset_values[write.target].append(write.value)
                    else:
                        register_inputs[write.target].append(write.value)
                        active_guards = tuple(
                            guard for guard in write.guards if _reset_level(guard[0], async_levels) is None
                        )
                        guarded_writes[write.target].append(replace(write, guards=active_guards))
        for selector, statement, guards in process_cases:
            cases[selector].append(_Case(
                sequential, guards, line_at(statement.caseKeyword), list(_case_branches(statement, line_at)),
                feedback[selector],
            ))
    return cases, register_inputs, reset_values, guarded_writes


def _guarded_state_branches(writes, state_var, states):
    """Capture state transitions expressed as equality branches outside the case."""
    for write in writes:
        for index, (predicate, positive) in enumerate(write.guards):
            expr = _predicate_expr(predicate)
            kind = getattr(expr, "kind", None)
            expected = (syntax.SyntaxKind.EqualityExpression if positive
                        else syntax.SyntaxKind.InequalityExpression)
            if kind != expected:
                continue
            left, right = _name(expr.left), _name(expr.right)
            state = right if left == state_var else left if right == state_var else None
            if state in states:
                remaining = write.guards[:index] + write.guards[index + 1:]
                yield (state,), [replace(write, guards=remaining)]
                break


def _transitions(cases: list[_Case], states: Mapping[str, int | None], state_var: str, next_var: str | None):
    edges = {}
    for case in cases:
        explicit = {label for labels, _ in case.branches if labels is not None for label in labels}
        for labels, writes in case.branches:
            if labels is None:
                # A numeric or otherwise unresolved case item may cover a declared state.
                sources = [state for state in states if state not in explicit] if explicit <= states.keys() else []
            else:
                sources = [label for label in labels if label in states]
            for src in sources:
                for write in writes:
                    if write.target != (state_var if case.sequential else next_var):
                        continue
                    dst = src if write.value == state_var else write.value
                    if dst in states:
                        terms = (
                            *_guard_terms(case.guards),
                            *((_DEFAULT_TERM,) if labels is None else ()),
                            *_guard_terms(write.guards),
                        )
                        edges.setdefault((src, dst, terms), FsmTransition(src, dst, line=write.line))

    common: list[_ConditionTerm] = []
    if len(edges) >= 2:
        for first, *rest in zip(*(terms for _, _, terms in edges)):
            if first == _DEFAULT_TERM or any(term != first for term in rest):
                break
            common.append(first)
    for (_, _, terms), edge in edges.items():
        edge.full_condition = _condition_text(terms)
        edge.condition = _condition_text(terms[len(common):]) or ("always" if common else "")
    return list(edges.values()), _condition_text(tuple(common))


def _lint(state_var: str, reset: str | None, states: list[FsmState], edges: list[FsmTransition], line: int | None):
    issues = []
    outgoing = defaultdict(set)
    for edge in edges:
        if edge.src != edge.dst:
            outgoing[edge.src].add(edge.dst)

    reachable = set()
    if reset is None:
        issues.append(FsmIssue(
            "FSM_MISSING_RESET", "ERROR", f"No reset assignment to a known state for {state_var}.", line=line,
        ))
    else:
        reachable.add(reset)
        queue = deque([reset])
        while queue:
            for target in outgoing[queue.popleft()] - reachable:
                reachable.add(target)
                queue.append(target)

    for state in states:
        state.is_reset = state.name == reset
        state.is_reachable = reset is None or state.name in reachable
        state.is_deadlock = state.is_reachable and not outgoing[state.name]
        if not state.is_reachable:
            issues.append(FsmIssue(
                "FSM_UNREACHABLE_STATE", "WARNING", f"State {state.name} is unreachable from {reset}.",
                state.name, state.line,
            ))
        elif state.is_deadlock:
            issues.append(FsmIssue(
                "FSM_DEADLOCK_STATE", "WARNING", f"State {state.name} has no transition to another state.",
                state.name, state.line,
            ))
    return issues


def _extract_module(module, source_file, line_at) -> Iterator[FsmInfo]:
    enum_variables, parameters = _declaration_catalog(module, line_at)
    cases, register_inputs, reset_values, guarded_writes = _procedural_catalog(module, line_at)
    module_name = module.header.name.valueText
    for state_var, candidates in cases.items():
        enum_states = enum_variables.get(state_var)
        known = enum_states if enum_states is not None else parameters
        if not known:
            continue
        valid_resets = [name for name in reset_values[state_var] if name in known]
        next_vars = [name for name in register_inputs[state_var] if name and name != state_var and name not in known]
        targets = [case.targets for case in candidates]
        comb_targets = set().union(*(names for case, names in zip(candidates, targets) if not case.sequential))
        next_var = next((name for name in next_vars if name in comb_targets), None)
        selected = [
            case for case, names in zip(candidates, targets)
            if (state_var if case.sequential else next_var) in names
        ]
        if not selected and valid_resets and not register_inputs[state_var]:
            selected = [case for case in candidates if case.sequential]
        if not selected:
            continue
        branches = list(_guarded_state_branches(guarded_writes[state_var], state_var, known))
        if branches:
            selected.append(_Case(True, (), selected[0].line, branches, set()))
        if enum_states is None:
            labels = {label for case in selected for names, _ in case.branches for label in names or ()}
            if not known.keys() & labels:
                continue
            destinations = {
                write.value for case in selected for _, writes in case.branches for write in writes
                if write.target == (state_var if case.sequential else next_var)
            }
            used = labels | destinations | set(valid_resets)
            known = {name: line for name, line in parameters.items() if name in used}

        reset = next(iter(valid_resets), None)
        states = [FsmState(name, line=line) for name, line in known.items()]
        transitions, common_guard = _transitions(selected, known, state_var, next_var)
        line = selected[0].line
        issues = _lint(state_var, reset, states, transitions, line)
        yield FsmInfo(
            module_name, state_var, state_var, next_var, reset, states, transitions, issues, source_file, line,
            common_guard=common_guard,
        )


def extract_fsms_from_source(
    source_text: str, *, module_name: str | None = None, source_file: str | None = None,
    include_paths=(), defines=(),
) -> list[FsmInfo]:
    """Read declared modules without elaborating dependencies or evaluating guards."""
    manager = SourceManager()
    options = _preprocess_options([source_file] if source_file else [], include_paths, defines)
    tree = syntax.SyntaxTree.fromText(source_text, manager, path=source_file or "", options=options)
    result = []

    def line_at(token):
        return _line_at(manager, token.location) or None

    def visit(module):
        if module.header.name.valueText and (module_name is None or module.header.name.valueText == module_name):
            result.extend(_extract_module(module, source_file, line_at))

    tree.root.visit(lookup_table={syntax.SyntaxKind.ModuleDeclaration: visit})
    return result


def extract_fsms_from_file(path: str | Path, *, module_name: str | None = None, include_paths=(), defines=()) -> list[FsmInfo]:
    path = Path(path)
    return extract_fsms_from_source(
        path.read_text(encoding="utf-8"), module_name=module_name, source_file=str(path),
        include_paths=include_paths, defines=defines,
    )


def extract_project_fsms(project: Any) -> dict[str, list[FsmInfo]]:
    """Scan each readable catalog source once and group the results by catalog module."""
    result = {}
    by_file = {}
    includes, defines = project_preprocessor(project)
    project_path = getattr(project, "path", None)
    base = Path(project_path).parent if project_path else Path.cwd()
    for attribute in ("modules", "ip_library"):
        catalog = getattr(project, attribute, None) or {}
        entries = catalog.items() if isinstance(catalog, Mapping) else ((None, module) for module in catalog)
        for key, module in entries:
            if isinstance(module, Mapping):
                name = module.get("module_name") or key
                source = module.get("source_file")
            else:
                name = getattr(module, "module_name", None) or key
                source = getattr(module, "source_file", None)
            if not name or not source or name in result:
                continue
            path = base / source
            if path not in by_file:
                try:
                    fsms = extract_fsms_from_file(path, include_paths=includes, defines=defines)
                except (OSError, UnicodeError):
                    by_file[path] = None
                else:
                    grouped = defaultdict(list)
                    for fsm in fsms:
                        grouped[fsm.module_name].append(fsm)
                    by_file[path] = grouped
            if by_file[path] is not None:
                result[name] = by_file[path][name]
    return result
