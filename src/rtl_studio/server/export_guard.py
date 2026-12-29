"""Check write destinations against the files used to build a project."""

import stat
from pathlib import Path

from .smart_session import project_inputs
from .yaml_spec import parse_spec, read_project_text


def _identity(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino


def _checked_path(path, *, base=None, label="Export output"):
    path = Path(path)
    relative = not path.is_absolute()
    if relative:
        path = (base or Path.cwd()) / path
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError(f"{label} cannot traverse a symbolic link: {part}")
    canonical = path.resolve()
    if relative and base is not None and not canonical.is_relative_to(base.resolve()):
        raise ValueError(f"{label} escapes the project directory: {path}")
    return canonical


def checked_destinations(paths, *, base=None, protected=(), label="Export output"):
    protected = {Path(path).resolve() for path in protected if path}
    identities = {identity for path in protected if (identity := _identity(path)) is not None}
    targets = []
    for path in paths:
        target = _checked_path(path, base=base, label=label)
        if target in protected or _identity(target) in identities:
            raise ValueError(f"{label} would overwrite a project input: {target}")
        targets.append(target)
    if len(set(targets)) != len(targets):
        raise ValueError(f"{label} paths collide")
    return targets


class ExportGuard:
    def __init__(self, loaded, text, *, generated_wrapper=None):
        self.base = loaded.yaml_path.parent if loaded.yaml_path else Path.cwd()
        self.protected = [loaded.yaml_path, generated_wrapper, *project_inputs(loaded, text)]
        if loaded.yaml_path is not None and loaded.yaml_path.is_file():
            saved = read_project_text(loaded.yaml_path)
            if saved != text:
                self.protected.extend(project_inputs(parse_spec(loaded.yaml_path, saved), saved))

    def files(self, *paths, label="Export output"):
        return checked_destinations(paths, base=self.base, protected=self.protected, label=label)

    def directory(self, path, filenames):
        directory = _checked_path(path, base=self.base, label="Export directory")
        outputs = self.files(*(directory / name for name in filenames))
        if any(target.parent != directory for target in outputs):
            raise ValueError("Export filename escapes the output directory")
        return directory, outputs


def checked_original(path, declared_path, *, spec_path):
    """Admit only the regular, unaliased source declared in the saved manifest."""
    original = _checked_path(path, label="Original RTL")
    saved = _checked_path(declared_path, label="Saved original RTL")
    if original != saved or (spec_path is not None and original == Path(spec_path).resolve()):
        raise ValueError("The original RTL path does not match the saved manifest")
    info = original.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"Original RTL must be a regular file with one link: {original}")
    return original
