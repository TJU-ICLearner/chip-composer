"""RTL source discovery and stable package/interface/source/header ordering."""

import re
from os import walk
from pathlib import Path

from .analysis_cache import cached_analysis, source_context

HEADER_SUFFIXES = frozenset({".svh", ".vh"})
RTL_SUFFIXES = HEADER_SUFFIXES | {".sv", ".v"}
PRUNED_DIRECTORIES = frozenset({".git", "node_modules", ".venv", "out", "build", "sim", "__pycache__"})

_COMMENTS_AND_STRINGS = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"', re.DOTALL)
_PACKAGE = re.compile(r"\bpackage\s+(?:(?:automatic|static)\s+)?([A-Za-z_][\w$]*)\s*;")
_PACKAGE_REFERENCE = re.compile(r"\b([A-Za-z_][\w$]*)\s*::")
# The closing keyword distinguishes definitions from generic ports and virtual interface types.
_END_INTERFACE = re.compile(r"(?<![\w$\\])endinterface(?![\w$])")
_C_HEADER_PATTERN = re.compile(
    r"(?:^\s*#\s*(?:include|define|ifdef|ifndef|if|elif|else|endif|pragma|undef|error|warning)\b"
    r'|\bextern\s+"C"'
    r"|\b(?:typedef\s+(?:struct|enum|union)|struct\s+\w+\s*\{|class\s+\w+|namespace\s+\w+)\b"
    r"|\b(?:void|char|short|double|float|size_t|ssize_t|ptrdiff_t|u?int(?:8|16|32|64)_t)\s+\w+)",
    re.MULTILINE,
)


def _looks_like_c_header(path: Path) -> bool:
    try:
        snippet = path.read_text(encoding="utf-8", errors="replace")[:8192]
    except OSError:
        return True
    return bool(_C_HEADER_PATTERN.search(snippet))


def walk_files(directory, *, visited=None, max_depth=None, on_depth=None, on_error=None):
    """Walk each real directory once and prune children before descent."""
    root = Path(directory).resolve()
    if visited is None:
        visited = set()
    for current, directories, files in walk(root, onerror=on_error, followlinks=False):
        path = Path(current)
        if path in visited:
            directories.clear()
            continue
        visited.add(path)
        directories[:] = sorted(
            name for name in directories
            if name.lower() not in PRUNED_DIRECTORIES and not (path / name).is_symlink()
        )
        depth = len(path.relative_to(root).parts)
        if max_depth is not None and depth >= max_depth and directories:
            if on_depth is not None:
                on_depth(path)
            directories.clear()
        yield from (path / name for name in sorted(files))


def collect_rtl_files(paths) -> list[str]:
    discovered = {}
    visited = set()
    for value in paths:
        path = Path(value)
        candidates = walk_files(path, visited=visited) if path.is_dir() else (path,)
        for candidate in candidates:
            suffix = candidate.suffix.lower()
            if suffix not in RTL_SUFFIXES and not (suffix == ".h" and not _looks_like_c_header(candidate)):
                continue
            try:
                info = candidate.stat()
                if candidate.is_file():
                    discovered.setdefault((info.st_dev, info.st_ino), str(candidate.resolve()))
            except OSError:
                continue
    return list(discovered.values())


def order_files(files) -> list[str]:
    packages, interfaces, sources, headers = {}, [], [], []
    providers = {}
    for value in files:
        path = Path(value)
        try:
            contents = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            contents = ""
        code = _COMMENTS_AND_STRINGS.sub(" ", contents)
        declarations = _PACKAGE.findall(code)
        if declarations:
            packages[value] = _PACKAGE_REFERENCE.findall(code)
            for name in declarations:
                providers.setdefault(name, value)
        elif _END_INTERFACE.search(code):
            interfaces.append(value)
        elif path.suffix.lower() in HEADER_SUFFIXES or path.suffix.lower() == ".h":
            headers.append(value)
        else:
            sources.append(value)
    ordered = {}
    visited = set()

    def add_package(value):
        if value in visited:
            return
        visited.add(value)
        for dependency in packages[value]:
            if dependency in providers:
                add_package(providers[dependency])
        ordered[value] = None

    for value in packages:
        add_package(value)
    return list(ordered) + interfaces + sources + headers


def project_rtl_files(settings) -> list[str]:
    """Honor explicit order and append any discovered files it omits."""
    if settings.file_order:
        ordered = collect_rtl_files(settings.file_order)
        return ordered + [path for path in collect_rtl_files(settings.rtl_files) if path not in ordered]
    return order_files(collect_rtl_files(settings.rtl_files))


def reachable_modules(root):
    """Yield the module names in the active elaborated hierarchy."""
    if not root.is_blackbox:
        yield root.module_name
        for child in root.children:
            yield from reachable_modules(child)


def smart_library_sources(files, anchor, root, include_paths, defines, *, library_flags=()):
    """Narrow an opened filelist to local sources and active library dependencies."""
    if root is None or root.truncated or all(Path(path).is_relative_to(anchor) for path in files):
        return files, include_paths, {}, frozenset()

    context = source_context(files, include_paths, defines)
    reachable = frozenset(reachable_modules(root))
    return cached_analysis("library pruning", (context,), (anchor, reachable, library_flags),
                           lambda: _prune_library_sources(anchor, reachable, *context))


def _prune_library_sources(anchor, reachable, files, include_paths, defines):
    from pyslang import syntax

    from .slang_parser import _declared_modules, _path_at, _read_sources

    manager, trees, _, read = _read_sources(files, include_paths, defines)
    kept = {path for path in files if Path(path).is_relative_to(anchor)}
    modules_by_path = {}
    included = set()
    for path, tree in zip(read.source_paths, trees):
        modules = _declared_modules([tree])
        members = tree.root.members if isinstance(tree.root, syntax.CompilationUnitSyntax) else [tree.root]
        has_support_code = any(member.kind not in {
            syntax.SyntaxKind.ModuleDeclaration, syntax.SyntaxKind.PackageImportDeclaration,
        } for member in members)
        if path not in kept and not (modules.keys() & reachable or has_support_code or not modules):
            continue
        kept.add(path)
        included.update(Path(manager.getFullPath(item.buffer.id)) for item in tree.getIncludeDirectives() if item.buffer)
        for name, declarations in modules.items():
            for declaration in declarations:
                origin = _path_at(manager, declaration.header.name.location)
                if origin and not Path(origin).is_relative_to(anchor):
                    modules_by_path.setdefault(origin, set()).add(name)

    # If an include was found through a dropped source's directory, keep the
    # original include search order. The header remains available on disk.
    if any(header.is_relative_to(Path(path).parent) for path in set(files) - kept for header in included):
        include_paths = list(dict.fromkeys([*include_paths, *(str(Path(path).parent) for path in files)]))

    # A file shared by multiple definitions must stay intact for compilation.
    # Record its visible module names so reloading YAML keeps the same catalog.
    scope = {path: sorted(names & reachable) for path, names in modules_by_path.items() if names - reachable}
    pruned = frozenset(path for path in files if path not in kept and Path(path) not in included)
    return [path for path in files if path in kept], list(include_paths), scope, pruned


def scope_library_diagnostics(issues, pruned):
    """Keep compiler diagnostics from every retained source, package and include."""
    return [issue for issue in issues if not (
        issue.get("category") == "slang_diagnostic" and issue.get("path") in pruned
    )]


def restrict_source_modules(project, scope):
    """Apply a Smart Open catalog scope while honoring explicit package tops."""
    if not scope:
        return
    required = {package.top_module for package in project.ip_packages.values()}
    hidden = {
        name for name, module in project.modules.items() if name not in required
        and module.source_file in scope and name not in scope[module.source_file]
    }
    for name in hidden:
        del project.modules[name]
    for package in project.ip_packages.values():
        package.module_names = [name for name in package.module_names if name not in hidden]
        package.candidate_tops = [name for name in package.candidate_tops if name not in hidden]
        package.internal_modules = [name for name in package.internal_modules if name not in hidden]


def collect_source_inputs(sources):
    """Collect RTL sources and compilation options from paths and filelists."""
    from rtl_studio.parser.filelist import parse_filelist

    inputs, loose, includes, defines, diagnostics = [], [], [], [], []
    for value in sources:
        source = Path(value)
        if not source.exists():
            raise FileNotFoundError(f"Source does not exist: {source}")
        if not source.is_dir() and source.suffix.lower() == ".f":
            filelist = parse_filelist(source)
            inputs.append(filelist)
            includes.extend(filelist.include_paths)
            defines.extend(filelist.defines)
            diagnostics.extend(filelist.warnings)
        else:
            discovered = collect_rtl_files([source])
            if not discovered:
                raise ValueError(f"No RTL sources found at {source}")
            inputs.append(discovered)
            loose.extend(discovered)
    files = []
    for value in inputs:
        files.extend(value if isinstance(value, list) else value.compilation_files(loose))
    return list(dict.fromkeys(files)), {
        "include_paths": list(dict.fromkeys(includes)),
        "defines": list(dict.fromkeys(defines)),
    }, diagnostics
