"""Plan atomic, source-range edits to a handwritten Verilog wrapper."""

import re
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import unified_diff
from pathlib import Path
from typing import Literal

import pyslang as slang
from pyslang import ast, parsing, syntax

from rtl_studio.core.models import NetType, PortDirection, make_inst_ref
from rtl_studio.core.naming import is_valid_identifier
from rtl_studio.core.project import Project
from rtl_studio.parser.dependency import HEADER_SUFFIXES
from rtl_studio.parser.slang_parser import _path_at, _preprocess_options

from .wrapper_gen import _normalize_language, _port_range, _range, _WrapperLayout, has_intentional_float_waiver


@dataclass
class PatchEdit:
    kind: Literal[
        "rebind_port", "set_tie_off", "set_nc", "update_param", "add_wire", "add_top_port",
        "remove_top_port", "add_instance", "remove_instance", "add_assign",
    ]
    instance: str = ""
    port: str = ""
    expr: str = ""
    param_name: str = ""
    param_value: str = ""
    wire_name: str = ""
    wire_width: int = 1
    wire_type: str = "logic"
    direction: str = ""
    module_name: str = ""
    parameters: tuple[tuple[str, str], ...] = ()
    bindings: tuple[tuple[str, str], ...] = ()


@dataclass
class PatchHunk:
    start_line: int
    end_line: int
    before: str
    after: str
    description: str


@dataclass
class SurgicalPatchResult:
    ok: bool
    patched_text: str
    unified_diff: str
    hunks: list[PatchHunk]
    unpatchable_reasons: list[str]
    preserved_comment_count: int


@dataclass(frozen=True)
class _Change:
    start: int
    end: int
    text: bytes
    description: str


_COMMENTS = {parsing.TriviaKind.LineComment, parsing.TriviaKind.BlockComment}
_NEWLINE = re.compile(rb"\r\n|\n|\r")
_NC_MARKER = re.compile(rb"[ \t]*/\*\s*NC\s*\*/")
_CONDITIONAL_START = {"`ifdef", "`ifndef"}
_PORT_EDITS = {"rebind_port", "set_tie_off", "set_nc"}


class _Unpatchable(ValueError):
    pass


class _Source:
    def __init__(self, text, settings, *, path=None, files=()):
        self.data = text.encode("utf-8")
        self.line_ends = [match.end() for match in _NEWLINE.finditer(self.data)]
        self.newline = next((match[0] for match in _NEWLINE.finditer(self.data)), b"\n")
        self.manager = slang.SourceManager()
        self.options = _preprocess_options(
            (*files, path) if path else files, settings.include_paths if settings else (), settings.defines if settings else (),
        )
        self.tree = self.parse(text, self.manager, path)
        self.buffer = self.manager.getAllBuffers()[0]

        # Lex the unpreprocessed text for original trivia, including inactive branches.
        allocator = slang.BumpAllocator()
        diagnostics = slang.Diagnostics()
        buffer = self.manager.assignText(text)
        lexer = parsing.Lexer(buffer, allocator, diagnostics, self.manager)
        self.comments = []
        self.directives = []
        while True:
            token = lexer.lex()
            offset = token.location.offset
            for trivia in reversed(token.trivia):
                start = offset - len(trivia.getRawText().encode("utf-8"))
                if trivia.kind in _COMMENTS:
                    self.comments.append((start, offset))
                offset = start
            if token.kind == parsing.TokenKind.Directive:
                self.directives.append((token.location.offset, token.rawText))
            if token.kind == parsing.TokenKind.EndOfFile:
                break
        self.comments.sort()
        self.comment_starts = [start for start, _ in self.comments]
        self.directive_starts = [offset for offset, _ in self.directives]

    def parse(self, text, manager, path):
        return syntax.SyntaxTree.fromText(
            text, manager, name=path.name if path else "wrapper.sv",
            path=str(path) if path else "", options=self.options,
        )

    def bounds(self, item):
        if isinstance(item, parsing.Token):
            if item.isMissing or not item.rawText:
                raise _Unpatchable("Required source token is missing")
            span = item.range
        else:
            span = item.sourceRange
        for location in (span.start, span.end):
            if self.manager.isMacroLoc(location):
                raise _Unpatchable("Target is part of a macro expansion")
            if not location or location.buffer != self.buffer or not self.manager.isFileLoc(location):
                raise _Unpatchable("Target has no range in the supplied source")
        start, end = span.start.offset, span.end.offset
        if not 0 <= start <= end <= len(self.data):
            raise _Unpatchable("Target has an invalid source range")
        return start, end

    def guard(self, start, end):
        index = bisect_right(self.directive_starts, start - 1)
        if index < len(self.directives) and self.directive_starts[index] < end:
            raise _Unpatchable("Target crosses a preprocessor directive or macro invocation")

    def line(self, offset):
        return bisect_right(self.line_ends, offset) + 1

    def line_start(self, offset):
        line = self.line(offset)
        return self.line_ends[line - 2] if line > 1 else 0

    def indent(self, offset):
        return re.match(rb"[ \t]*", self.data[self.line_start(offset):offset])[0]

    def expression_change(self, binding, replacement, description):
        replacement = _NEWLINE.sub(self.newline, replacement)
        left = self.bounds(binding.openParen)[1]
        right = self.bounds(binding.closeParen)[0]
        self.guard(self.bounds(binding.name)[1], right)
        if binding.expr is None:
            return _Change(left, left, replacement, description)
        start, end = self.bounds(binding.expr)
        if not left <= start < end <= right:
            raise _Unpatchable("Expression is outside its named binding")
        if self.data[start:end] == replacement:
            return _Change(start, end, replacement, description)
        index = bisect_right(self.comment_starts, start - 1)
        if index < len(self.comments) and self.comment_starts[index] < end:
            # Replace tokens while retaining the original gaps and comment bytes.
            token_ranges = []

            def collect(token):
                if isinstance(token, parsing.Token) and token.rawText:
                    token_ranges.append(self.bounds(token))

            binding.expr.visit(collect)
            gaps = [self.data[a_end:b_start] for (_, a_end), (b_start, _) in zip(token_ranges, token_ranges[1:])]
            replacement += b"".join(gaps)
        return _Change(start, end, replacement, description)

    def append_list(self, node, items, additions, description):
        left = self.bounds(node.openParen)[1]
        right = self.bounds(node.closeParen)[0]
        last_end = self.bounds(items[-1])[1] if items else left
        self.guard(last_end, right)
        close_line = self.line_start(right)
        if close_line >= last_end and not self.data[close_line:right].strip():
            close_indent = self.data[close_line:right]
            indent = self.indent(self.bounds(items[-1])[0]) if items else close_indent + b"    "
            if not indent.startswith(close_indent) or indent == close_indent:
                indent = close_indent + b"    "
            block = (b"," + self.newline).join(indent + item for item in additions) + self.newline
            changes = [_Change(close_line, close_line, block, description)]
            if items:
                changes.insert(0, _Change(last_end, last_end, b",", description))
            return changes
        if items and self.data[last_end:right].strip():
            # Keep a trailing comment next to the original final entry.
            return [_Change(last_end, last_end, b",", description),
                    _Change(right, right, b" " + b", ".join(additions), description)]
        prefix = b", " if items else b""
        return [_Change(last_end, last_end, prefix + b", ".join(additions), description)]

    def delete_tokens(self, item, description):
        start, end = self.bounds(item)
        self.guard(start, end)
        # Retain trivia within deleted declarations, including standalone comments.
        ranges = []
        if isinstance(item, parsing.Token):
            ranges.append((start, end))
        else:
            item.visit(lambda token: ranges.append(self.bounds(token)) if isinstance(token, parsing.Token) else None)
        retained = bytearray()
        for left, right in sorted(ranges):
            retained.extend(self.data[start:left])
            start = right
        return _Change(self.bounds(item)[0], end, bytes(retained), description)

    def delete_list_items(self, items, removed, description):
        entries = [index for index, item in enumerate(items) if isinstance(item, syntax.SyntaxNode)]
        survivors = [index for index in entries if index not in removed]
        commas = {index + 1 for index in survivors[:-1]}
        return [
            self.delete_tokens(item, description) for index, item in enumerate(items)
            if index in removed or (isinstance(item, parsing.Token) and index not in commas)
        ]

    def body_insertion(self, module, statements, declarations):
        anchor = module.endmodule
        if statements:
            member = statements[0]
            while member.parent != module:
                member = member.parent
            anchor = member.getFirstToken()
        offset, _ = self.bounds(anchor)
        header_end = self.bounds(module.header.semi)[1]
        indent = self.indent(offset)
        if not statements:
            indent += b"    "

        # Put the declarations in the module scope even if its first instance
        # is in a conditional branch. Ignore directives in macro definitions.
        conditionals = []
        macro_end = 0
        for position, directive in self.directives:
            if position >= offset:
                break
            if position < header_end or position < macro_end:
                continue
            if directive == "`define":
                for newline in _NEWLINE.finditer(self.data, position):
                    macro_end = newline.end()
                    if self.data[newline.start() - 1:newline.start()] != b"\\":
                        break
            elif directive in _CONDITIONAL_START:
                conditionals.append(position)
            elif directive == "`endif" and conditionals:
                conditionals.pop()
        if conditionals:
            offset = conditionals[0]

        # Insert above contiguous standalone comments attached to the instance.
        for start, end in reversed(self.comments[:bisect_right(self.comment_starts, offset - 1)]):
            gap = self.data[end:offset]
            if start < header_end or end > offset or gap.strip() or len(_NEWLINE.findall(gap)) > 1:
                break
            if self.data[self.line_start(start):start].strip():
                break
            offset = start
        line_start = self.line_start(offset)
        description = "Insert declarations before the first instance" if statements else "Insert module declarations"
        if line_start >= header_end and not self.data[line_start:offset].strip():
            block = b"".join(indent + declaration + self.newline for declaration in declarations)
            return _Change(line_start, line_start, block, description)
        return _Change(offset, offset, b" ".join(declarations) + b" ", description)


def _syntax_errors(tree):
    return Counter(str(diag.code) for diag in tree.diagnostics if diag.isError())


def _semantic_diagnostics(source, text, path, files, top, overrides):
    manager = slang.SourceManager()
    tree = source.parse(text, manager, path)
    main_buffer = manager.getAllBuffers()[0]
    options = ast.CompilationOptions()
    if top:
        options.topModules = {top}
    options.flags |= ast.CompilationFlags.AllowInvalidTop | ast.CompilationFlags.AllowTopLevelIfacePorts
    compilation = ast.Compilation(slang.Bag([options]))
    compilation.addSyntaxTree(tree)
    included = set()

    def add_includes(unit):
        included.update(str(manager.getFullPath(directive.buffer.id))
                        for directive in unit.getIncludeDirectives() if directive.buffer)

    add_includes(tree)
    for file in sorted(files, key=lambda file: file.suffix.lower() in HEADER_SUFFIXES | {".h"}):
        if file == path or str(file) in included:
            continue
        if file in overrides:
            unit = source.parse(overrides[file], manager, file)
        else:
            unit = syntax.SyntaxTree.fromFile(str(file), manager, source.options)
        compilation.addSyntaxTree(unit)
        add_includes(unit)
    return manager, main_buffer, [
        diagnostic for diagnostic in compilation.getAllDiagnostics()
        if diagnostic.isError() or str(diagnostic.code) in {
            "DiagCode(ImplicitNet)", "DiagCode(PortWidthTruncate)", "DiagCode(PortWidthExpand)",
        }
    ]


def _verify_semantics(source, original, patched, changes, path, files, top, *, overrides=None):
    def key(manager, main_buffer, diagnostic, offset_shift=0):
        loc = manager.getFullyOriginalLoc(diagnostic.location) if diagnostic.location else None
        return (
            str(diagnostic.code), tuple(map(str, diagnostic.args)),
            (None, loc.offset + offset_shift) if loc and loc.buffer == main_buffer else
            (_path_at(manager, loc), loc.offset) if loc else ("", 0),
        )

    try:
        manager, main_buffer, before = _semantic_diagnostics(source, original, path, files, top, {})
        # The standalone planner also accepts source snippets without their IP
        # definitions. In these snippets Slang cannot type-check unknown cells.
        incomplete_snippet = top is None and any(str(diag.code) == "DiagCode(UnknownModule)" for diag in before)
        baseline = Counter()
        for diagnostic in before:
            loc = manager.getFullyOriginalLoc(diagnostic.location) if diagnostic.location else None
            shift = 0
            if loc and loc.buffer == main_buffer:
                if any(change.start <= loc.offset < change.end for change in changes):
                    continue
                shift = sum(len(change.text) - (change.end - change.start)
                            for change in changes if change.end <= loc.offset)
            baseline[key(manager, main_buffer, diagnostic, shift)] += 1
        manager, main_buffer, after = _semantic_diagnostics(source, patched, path, files, top, overrides or {})
    except (OSError, ValueError, RuntimeError) as error:
        return [f"{path or 'wrapper.sv'}: could not re-elaborate the patch: {error}"]
    reasons = []
    for diagnostic in after:
        if incomplete_snippet and str(diagnostic.code) == "DiagCode(ImplicitNet)":
            continue
        signature = key(manager, main_buffer, diagnostic)
        if baseline[signature]:
            baseline[signature] -= 1
        else:
            reasons.append("Patch introduced a semantic issue at " +
                           slang.DiagnosticEngine.reportAll(manager, [diagnostic]).strip())
    return reasons


def _value(text, *, parameter=False):
    value = text.strip()
    if not value:
        return b""
    prefix = "module m; c #(.P(" if parameter else "module m; c u (.p("
    suffix = ")) u (); endmodule" if parameter else ")); endmodule"
    tree = syntax.SyntaxTree.fromText(prefix + value + " " + suffix, slang.SourceManager())
    if not _syntax_errors(tree):
        bindings = []
        kind = syntax.SyntaxKind.NamedParamAssignment if parameter else syntax.SyntaxKind.NamedPortConnection
        tree.root.visit(lookup_table={kind: bindings.append})
        expr = bindings[0].expr if len(bindings) == 1 else None
        if expr is not None:
            bounds = expr.sourceRange
            main_buffer = tree.sourceManager.getAllBuffers()[0]
            encoded = value.encode("utf-8")
            if (bounds.start.buffer == bounds.end.buffer == main_buffer
                    and bounds.start.offset == len(prefix)
                    and bounds.end.offset == len(prefix) + len(encoded)):
                return encoded + b" " if expr.getLastToken().rawText.startswith("\\") else encoded
    raise _Unpatchable(f"Invalid {'parameter value' if parameter else 'connection expression'}: {text!r}")


def _port_changes(source, instance, edit, additions=None):
    for token in (instance.decl.name, instance.openParen, instance.closeParen):
        source.bounds(token)
    connections = [item for item in instance.connections if isinstance(item, syntax.SyntaxNode)]
    if any(isinstance(item, (syntax.OrderedPortConnectionSyntax, syntax.EmptyPortConnectionSyntax))
           for item in connections):
        raise _Unpatchable("Instance uses positional port connections")
    matches = [item for item in connections if isinstance(item, syntax.NamedPortConnectionSyntax)
               and item.name.valueText == edit.port]
    description = f"{edit.kind} {edit.instance}.{edit.port}"
    replacement = b"" if edit.kind == "set_nc" else _value(edit.expr)
    if edit.kind == "set_tie_off" and not replacement:
        raise _Unpatchable("Tie-off expression is empty")
    if not matches and replacement and is_valid_identifier(edit.port):
        binding = b"." + edit.port.encode() + b"(" + replacement + b")"
        if additions is not None:
            additions.append(binding)
            return []
        return source.append_list(instance, connections, [binding], description)
    if len(matches) != 1:
        raise _Unpatchable(f"Expected a unique named port {edit.port!r} in the source")
    binding = matches[0]
    start, end = source.bounds(binding)
    source.guard(start, end)
    if not binding.openParen:
        annotation = b" /* NC */" if edit.kind == "set_nc" else b""
        space = b" " if binding.name.rawText.startswith("\\") else b""
        return [_Change(end, end, space + b"(" + replacement + b")" + annotation, description)]

    changes = [source.expression_change(binding, replacement, description)]
    marker = _NC_MARKER.match(source.data, end)
    if edit.kind == "set_nc" and marker is None:
        changes.append(_Change(end, end, b" /* NC */", description))
    elif edit.kind != "set_nc" and binding.expr is None and marker is not None:
        changes.append(_Change(end, marker.end(), b"", description))
    return changes


def _parameter_changes(source, statement, edits):
    source.bounds(statement.type)
    if sum(isinstance(item, syntax.HierarchicalInstanceSyntax) for item in statement.instances) != 1:
        raise _Unpatchable("Parameter overrides are shared by multiple instances in one declaration")
    params = statement.parameters
    items = [item for item in params.parameters if isinstance(item, syntax.SyntaxNode)] if params else []
    if any(not isinstance(item, syntax.NamedParamAssignmentSyntax) for item in items):
        raise _Unpatchable("Instance uses positional parameter overrides")
    changes = []
    additions = []
    for edit in edits:
        replacement = _value(edit.param_value, parameter=True)
        matches = [item for item in items if item.name.valueText == edit.param_name]
        description = f"Update {edit.instance} parameter {edit.param_name}"
        if len(matches) > 1:
            raise _Unpatchable(f"Parameter {edit.param_name!r} is ambiguous")
        if matches:
            source.guard(*source.bounds(matches[0]))
            changes.append(source.expression_change(matches[0], replacement, description))
        elif replacement:
            if not is_valid_identifier(edit.param_name):
                raise _Unpatchable(f"Invalid parameter name {edit.param_name!r}")
            additions.append(b"." + edit.param_name.encode() + b"(" + replacement + b")")
    if not additions:
        return changes
    description = f"Add named parameter overrides to {edits[0].instance}"
    if params:
        return changes + source.append_list(params, items, additions, description)
    offset = source.bounds(statement.type)[1]
    return changes + [_Change(offset, offset, b" #(" + b", ".join(additions) + b")", description)]


def _declaration(edit, name, language):
    if not is_valid_identifier(name):
        raise _Unpatchable(f"Invalid declaration name {name!r}")
    if type(edit.wire_width) is not int or edit.wire_width < 1:
        raise _Unpatchable(f"Invalid width for {name!r}")
    wire_type = edit.wire_type.split()
    if not re.fullmatch(r"[A-Za-z_][\w$]*(?: (?:signed|unsigned))?", " ".join(wire_type), re.ASCII):
        raise _Unpatchable(f"Invalid wire type for {name!r}: {edit.wire_type!r}")
    direction = edit.direction.lower() if edit.kind == "add_top_port" else ""
    if edit.kind == "add_top_port" and direction not in {"input", "output", "inout"}:
        raise _Unpatchable(f"Invalid port direction for {name!r}: {edit.direction!r}")
    if wire_type[0] == "logic" and (language == "verilog" or direction == "inout"):
        wire_type[0] = "wire"
    return " ".join(filter(None, (direction, *wire_type, _range(edit.wire_width), name))).encode("utf-8")


def _port_name(item):
    if hasattr(item, "declarator"):
        return item.declarator.name.valueText
    if hasattr(item, "name"):
        return item.name.valueText
    expr = getattr(item, "expr", None)
    if isinstance(expr, syntax.IdentifierNameSyntax):
        return expr.identifier.valueText
    return ""


def _declaration_changes(source, module, statements, wire_edits, port_edits, body_edits, language):
    header = module.header
    port_list = header.ports
    raw_items = list(getattr(port_list, "ports", ()))
    items = [item for item in raw_items if isinstance(item, syntax.SyntaxNode)]
    names = {_port_name(item) for item in items}
    for member in module.members:
        if isinstance(member, syntax.HierarchyInstantiationSyntax):
            names.update(item.decl.name.valueText for item in member.instances
                         if isinstance(item, syntax.HierarchicalInstanceSyntax) and item.decl is not None)
        if isinstance(member, syntax.ParameterDeclarationStatementSyntax):
            member = member.parameter
        names.update(item.name.valueText for item in getattr(member, "declarators", ())
                     if isinstance(item, syntax.DeclaratorSyntax))
    for item in getattr(header.parameters, "declarations", ()):
        names.update(part.name.valueText for part in getattr(item, "declarators", ())
                     if isinstance(part, syntax.DeclaratorSyntax))

    declarations = []
    additions = []
    changes = []
    removed = {edit.port for edit in port_edits if edit.kind == "remove_top_port"}
    if removed:
        if not removed <= {_port_name(item) for item in items}:
            raise _Unpatchable("Could not find every top-level port to remove")
        # Supply the inherited ANSI header if its original declarator is deleted.
        inherited = None
        for item in items:
            name = _port_name(item)
            header = getattr(item, "header", None)
            if header is not None and str(header).strip():
                inherited = header if name in removed else None
            elif inherited is not None and name not in removed:
                offset = source.bounds(item)[0]
                source.guard(source.bounds(inherited)[0], offset)
                tokens = []
                inherited.visit(lambda token: tokens.append(token.rawText) if isinstance(token, parsing.Token) else None)
                changes.append(_Change(offset, offset, " ".join(filter(None, tokens)).encode() + b" ",
                                       "Preserve inherited ANSI port declaration"))
                inherited = None
        indices = {index for index, item in enumerate(raw_items)
                   if isinstance(item, syntax.SyntaxNode) and _port_name(item) in removed}
        changes.extend(source.delete_list_items(raw_items, indices, "Remove top-level ports"))
        items = [item for item in items if _port_name(item) not in removed]
        if isinstance(port_list, syntax.NonAnsiPortListSyntax):
            for member in module.members:
                if not isinstance(member, syntax.PortDeclarationSyntax):
                    continue
                parts = list(member.declarators)
                indices = {index for index, item in enumerate(parts)
                           if isinstance(item, syntax.DeclaratorSyntax) and item.name.valueText in removed}
                if indices and len(indices) == sum(isinstance(item, syntax.DeclaratorSyntax) for item in parts):
                    changes.append(source.delete_tokens(member, "Remove top-level port declaration"))
                elif indices:
                    changes.extend(source.delete_list_items(parts, indices, "Remove top-level port declarator"))
    for edit in [*(edit for edit in port_edits if edit.kind == "add_top_port"), *wire_edits]:
        name = (edit.port or edit.wire_name) if edit.kind == "add_top_port" else edit.wire_name
        declaration = _declaration(edit, name, language)
        if name in names:
            raise _Unpatchable(f"Declaration name {name!r} already exists in the module")
        names.add(name)
        if edit.kind == "add_wire":
            declarations.append(declaration + b";")
        elif isinstance(port_list, syntax.NonAnsiPortListSyntax):
            additions.append(name.encode("utf-8"))
            declarations.append(declaration + b";")
        else:
            additions.append(declaration)

    if additions:
        description = "Append top-level ports"
        if port_list is None:
            offset = source.bounds(header.semi)[0]
            changes.append(_Change(offset, offset, b" (" + b", ".join(additions) + b")", description))
        elif isinstance(port_list, (syntax.AnsiPortListSyntax, syntax.NonAnsiPortListSyntax)):
            changes.extend(source.append_list(port_list, items, additions, description))
        else:
            raise _Unpatchable("Module uses a wildcard header port list")
    if declarations:
        if statements:
            changes.append(source.body_insertion(module, statements, declarations))
    appended = ([] if statements else declarations) + [_body_statement(edit, names) for edit in body_edits]
    if appended:
        changes.append(source.body_insertion(module, [], appended))
    return changes


def _body_statement(edit, names):
    if edit.kind == "add_assign":
        left = _value(edit.port)
        right = _value(edit.expr)
        if not left or not right:
            raise _Unpatchable("Assignment requires a destination and value")
        return b"assign " + left + b" = " + right + b";"
    if not all(map(is_valid_identifier, (edit.module_name, edit.instance))) or edit.instance in names:
        raise _Unpatchable(f"Invalid or duplicate instance name {edit.module_name} {edit.instance}")
    names.add(edit.instance)

    def named(entries, parameter=False):
        if any(not is_valid_identifier(name) for name, _ in entries):
            raise _Unpatchable(f"Invalid named binding on {edit.instance}")
        return b", ".join(b"." + name.encode() + b"(" + _value(value, parameter=parameter) + b")"
                          for name, value in entries)

    overrides = b" #(" + named(edit.parameters, parameter=True) + b")" if edit.parameters else b""
    return (edit.module_name.encode() + overrides + b" " + edit.instance.encode() +
            b" (" + named(edit.bindings) + b");")


def _index_source(tree):
    modules = []
    statements = defaultdict(list)
    instances = defaultdict(list)

    def record_statement(statement):
        owner = statement.parent
        while owner is not None and owner.kind != syntax.SyntaxKind.ModuleDeclaration:
            owner = owner.parent
        if owner is None:
            return
        statements[owner].append(statement)
        for item in statement.instances:
            if isinstance(item, syntax.HierarchicalInstanceSyntax) and item.decl is not None:
                instances[item.decl.name.valueText].append((owner, statement, item))

    tree.root.visit(lookup_table={
        syntax.SyntaxKind.ModuleDeclaration: modules.append,
        syntax.SyntaxKind.HierarchyInstantiation: record_statement,
    })
    return modules, statements, instances


def _plan(original_rtl, edits, language, settings=None, *, path=None, files=(), verify=True):
    language = _normalize_language(language)
    source = _Source(original_rtl, settings, path=path, files=files)
    if not edits:
        return SurgicalPatchResult(True, original_rtl, "", [], [], len(source.comments))
    modules, statements, instances = _index_source(source.tree)
    module = None
    if settings is not None:
        matches = [item for item in modules if item.header.name.valueText == settings.top_module_name]
        if len(matches) != 1:
            reason = f"{path or 'wrapper.sv'}: expected a unique source module {settings.top_module_name!r}"
            return SurgicalPatchResult(False, original_rtl, "", [], [reason], len(source.comments))
        module = matches[0]
    changes, reasons = [], []
    owners = set()
    parameters = defaultdict(list)
    wires, ports, body = [], [], []
    omissions = defaultdict(list)
    removed_instances = defaultdict(set)
    seen = set()
    for edit in edits:
        if edit.kind == "add_wire":
            wires.append(edit)
            continue
        if edit.kind in {"add_top_port", "remove_top_port"}:
            ports.append(edit)
            continue
        if edit.kind in {"add_instance", "add_assign"}:
            body.append(edit)
            continue
        label = f"{edit.kind} {edit.instance}.{edit.param_name if edit.kind == 'update_param' else edit.port}"
        try:
            if edit.kind not in _PORT_EDITS | {"update_param", "remove_instance"}:
                raise _Unpatchable("Unknown patch edit")
            key = (edit.instance, edit.kind if edit.kind not in _PORT_EDITS else "port",
                   edit.param_name if edit.kind == "update_param" else edit.port)
            if key in seen:
                raise _Unpatchable("Multiple edits target the same binding")
            seen.add(key)
            matches = [match for match in instances[edit.instance] if module is None or match[0] == module]
            if not matches:
                raise _Unpatchable(f"Instance {edit.instance!r} was not found in active source")
            if len(matches) != 1:
                raise _Unpatchable(f"Instance {edit.instance!r} is ambiguous in the source")
            owner, statement, instance = matches[0]
            owners.add(owner)
            if edit.kind == "update_param":
                parameters[statement].append(edit)
            elif edit.kind == "remove_instance":
                if statement.parent != owner:
                    raise _Unpatchable("Instance is nested inside a generate or other scope")
                removed_instances[statement].add(instance.decl.name.valueText)
            else:
                changes.extend(_port_changes(source, instance, edit, omissions[instance]))
        except _Unpatchable as error:
            reasons.append(f"{label}: {error}")
    for statement, group in parameters.items():
        try:
            changes.extend(_parameter_changes(source, statement, group))
        except _Unpatchable as error:
            reasons.append(f"Update parameters on {group[0].instance}: {error}")
    for instance, bindings in omissions.items():
        if bindings:
            try:
                items = [item for item in instance.connections if isinstance(item, syntax.SyntaxNode)]
                changes.extend(source.append_list(instance, items, bindings, "Append named port bindings"))
            except _Unpatchable as error:
                reasons.append(f"Append ports on {instance.decl.name.valueText}: {error}")
    for statement, names in removed_instances.items():
        try:
            items = list(statement.instances)
            indices = {index for index, item in enumerate(items) if isinstance(item, syntax.HierarchicalInstanceSyntax)
                       and item.decl.name.valueText in names}
            if len(indices) == sum(isinstance(item, syntax.HierarchicalInstanceSyntax) for item in items):
                changes.append(source.delete_tokens(statement, "Remove instance declaration"))
            else:
                changes.extend(source.delete_list_items(items, indices, "Remove instance from declaration"))
        except _Unpatchable as error:
            reasons.append(f"Remove instances: {error}")
    if wires or ports or body:
        try:
            if module is None:
                referenced = {item.type.valueText for members in statements.values() for item in members}
                candidates = list(owners) if owners else [m for m in modules if m.header.name.valueText not in referenced]
                if len(candidates) != 1:
                    raise _Unpatchable("Cannot identify a unique module for new declarations")
                module = candidates[0]
            changes.extend(_declaration_changes(source, module, statements[module], wires, ports, body, language))
        except _Unpatchable as error:
            reasons.append(f"Add declarations: {error}")

    count = len(source.comments)
    changes = sorted((change for change in changes if source.data[change.start:change.end] != change.text),
                     key=lambda change: (change.start, change.end))
    for first, second in zip(changes, changes[1:]):
        if first.end > second.start or first.start == second.start == second.end:
            reasons.append(f"Overlapping source edits: {first.description} and {second.description}")
    if reasons or not changes:
        return SurgicalPatchResult(not reasons, original_rtl, "", [], reasons, count)

    patched = source.data
    for change in reversed(changes):
        patched = patched[:change.start] + change.text + patched[change.end:]
    patched_text = patched.decode("utf-8")
    patched_tree = source.parse(patched_text, slang.SourceManager(), path)
    if errors := _syntax_errors(patched_tree) - _syntax_errors(source.tree):
        reasons = [f"Patch introduced a syntax error: {code}" for code in errors]
        return SurgicalPatchResult(False, original_rtl, "", [], reasons, count)
    if verify:
        top = settings.top_module_name if settings else None
        reasons = _verify_semantics(source, original_rtl, patched_text, changes, path, files, top)
        if reasons:
            return SurgicalPatchResult(False, original_rtl, "", [], reasons, count)

    hunks = [PatchHunk(
        source.line(change.start), source.line(max(change.start, change.end - 1)),
        source.data[change.start:change.end].decode("utf-8"), change.text.decode("utf-8"), change.description,
    ) for change in changes]
    lines = unified_diff(original_rtl.splitlines(keepends=True), patched_text.splitlines(keepends=True),
                         f"a/wrapper.{language if language == 'sv' else 'v'}",
                         f"b/wrapper.{language if language == 'sv' else 'v'}")
    diff = "".join(line if line.endswith(("\n", "\r")) else line + "\n\\ No newline at end of file\n" for line in lines)
    removed_comments = sum(not change.text and _NC_MARKER.fullmatch(source.data[change.start:change.end]) is not None
                           for change in changes)
    return SurgicalPatchResult(True, patched_text, diff, hunks, [], count - removed_comments)


def plan_surgical_patch(original_rtl: str, edits: Sequence[PatchEdit], *, language: str = "sv") -> SurgicalPatchResult:
    """Plan edits against the original source. If any edit fails, return it unchanged."""
    return _plan(original_rtl, edits, language)


def _binding(project, layout, instance, port):
    ref = make_inst_ref(instance, port.port_name)
    if port.direction == PortDirection.INPUT:
        if ref in project.tie_offs:
            return "set_tie_off", project.tie_offs[ref]
        if ref in layout.concat_expressions:
            return "rebind_port", layout.concat_expressions[ref]
        return "rebind_port", layout._sink_expression(ref, port)
    elif port.direction == PortDirection.OUTPUT:
        if name := layout.by_driver.get(ref):
            return "rebind_port", name
        if has_intentional_float_waiver(project, instance, port.port_name):
            return "set_nc", ""
    elif name := layout.by_inout.get(ref):
        return "rebind_port", name
    # Both omitted connections and source expressions the importer could not
    # model have no project binding. A pair of absent bindings is no delta.
    return "rebind_port", ""


def _internal_signals(project, layout):
    signals = {}
    for net in project.nets.values():
        name = layout.net_names.get(net.net_id)
        if name is None and not net.driver and not net.sinks and not net.inout_members:
            name = net.net_name
        if name and name not in project.top_ports:
            kind = "wire" if layout.language == "verilog" or net.net_type == NetType.INOUT else "logic"
            signals[name] = (net.width, kind + (" signed" if net.signed else ""))
    # Concatenations can require a signal for an otherwise unconnected output.
    for ref, name in layout.by_driver.items():
        if name not in signals and name not in project.top_ports:
            port = project.get_endpoint(ref)
            kind = "wire" if layout.language == "verilog" else "logic"
            signals[name] = (port.width, kind + (" signed" if port.signed else ""))
    return signals


def _project_edits(old_project, new_project, old_layout, new_layout):
    edits = []
    for name, new in new_project.instances.items():
        old = old_project.instances.get(name)
        if old is None:
            bindings = [(port.port_name, _binding(new_project, new_layout, name, port)[1])
                        for port in new.resolved_ports]
            edits.append(PatchEdit("add_instance", instance=name, module_name=new.module_name,
                                   parameters=tuple(new.parameter_overrides.items()), bindings=tuple(bindings)))
            continue
        for parameter in dict.fromkeys([*new.parameter_overrides, *old.parameter_overrides]):
            value = new.parameter_overrides.get(parameter, "")
            if value != old.parameter_overrides.get(parameter, ""):
                edits.append(PatchEdit("update_param", instance=name, param_name=parameter, param_value=value))

        old_ports = {port.port_name: port for port in old.resolved_ports}
        for port in new.resolved_ports:
            previous = old_ports.get(port.port_name, port)
            kind, expr = _binding(new_project, new_layout, name, port)
            if (kind, expr) != _binding(old_project, old_layout, name, previous):
                edits.append(PatchEdit(kind, instance=name, port=port.port_name, expr=expr))

    edits.extend(PatchEdit("remove_instance", instance=name)
                 for name in old_project.instances if name not in new_project.instances)
    old_signals = _internal_signals(old_project, old_layout)
    for name, (width, kind) in _internal_signals(new_project, new_layout).items():
        if name not in old_signals:
            edits.append(PatchEdit("add_wire", wire_name=name, wire_width=width, wire_type=kind))

    for name, port in sorted(new_project.top_ports.items(), key=lambda entry: entry[1].order):
        if name not in old_project.top_ports:
            kind = "wire" if port.direction == PortDirection.INOUT else "logic"
            edits.append(PatchEdit("add_top_port", port=name, direction=port.direction.lower(),
                                   wire_width=port.width, wire_type=kind + (" signed" if port.signed else "")))
    edits.extend(PatchEdit("remove_top_port", port=name)
                 for name in old_project.top_ports if name not in new_project.top_ports)
    for assignment in Counter(new_layout.assignments()) - Counter(old_layout.assignments()):
        if match := re.fullmatch(r"\s*assign (.+?) = (.+);", assignment):
            edits.append(PatchEdit("add_assign", port=match[1], expr=match[2]))
    return edits


def diff_projects_to_patch_edits(old_project: Project, new_project: Project) -> list[PatchEdit]:
    """Compare the source-facing bindings and declarations of two project snapshots."""
    language = _normalize_language(new_project.settings.wrapper_language)
    old_layout = _WrapperLayout(old_project, language)
    new_layout = _WrapperLayout(new_project, language)
    return _project_edits(old_project, new_project, old_layout, new_layout)


def _port_shape(port):
    # The YAML dialect omits the default wire/logic distinction.
    kind = "" if port.data_type in ("wire", "logic") else port.data_type
    return port.direction, port.width, _port_range(port), port.signed, kind


def _interface_signature(project):
    return {
        (item.source, item.destination): (
            item.interface_type, item.instance_name, item.source_modport, item.destination_modport, item.params,
        )
        for item in project.interface_bindings.values()
    }


def apply_project_surgical_patch(original_rtl: str, old_project: Project, new_project: Project) -> SurgicalPatchResult:
    """Plan project changes against the wrapper using its configured preprocessor options."""
    settings = new_project.settings
    language = _normalize_language(settings.wrapper_language)
    old_layout = _WrapperLayout(old_project, language)
    new_layout = _WrapperLayout(new_project, language)
    reasons = []
    if any(old_project.instances[name].module_name != new_project.instances[name].module_name
           for name in old_project.instances.keys() & new_project.instances.keys()):
        reasons.append("Replacing the module of an existing instance is unsupported")
    if any(_port_shape(old_project.top_ports[name]) != _port_shape(new_project.top_ports[name])
           for name in old_project.top_ports.keys() & new_project.top_ports.keys()):
        reasons.append("Changing a top-level port declaration requires a structural edit")
    if _interface_signature(old_project) != _interface_signature(new_project):
        reasons.append("Changing interface bindings requires editing an interface declaration")
    old_assignments = Counter(old_layout.assignments())
    new_assignments = Counter(new_layout.assignments())
    if old_assignments - new_assignments or any(not line.lstrip().startswith("assign ")
                                                for line in new_assignments - old_assignments):
        reasons.append("Removing or replacing a top-level assignment or adding a tran is unsupported")
    if reasons:
        count = len(_Source(original_rtl, settings).comments)
        return SurgicalPatchResult(False, original_rtl, "", [], reasons, count)
    edits = _project_edits(old_project, new_project, old_layout, new_layout)
    origin = new_project.original_rtl or old_project.original_rtl
    path = Path(origin).resolve() if origin else None
    files = tuple(dict.fromkeys(Path(file).resolve() for file in (
        *old_project.ordered_rtl_files(), *new_project.ordered_rtl_files(),
    ))) if edits else ()
    return _plan(original_rtl, edits, language, settings, path=path, files=files)
