"""Digest-validated RTL analysis snapshots and short-lived request resources."""

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import file_digest
from os import fstat
from pathlib import Path
from pickle import dumps, loads
from threading import RLock


@dataclass
class _Request:
    fingerprints: dict = field(default_factory=dict)
    sources: OrderedDict = field(default_factory=OrderedDict)
    compilations: OrderedDict = field(default_factory=OrderedDict)


_REQUEST = ContextVar("rtl_analysis_request", default=None)
_DEPENDENCIES = ContextVar("rtl_analysis_dependencies", default=None)
_RESULTS = OrderedDict()
_LOCK = RLock()
_MAX_RESULTS = 128
_MAX_SNAPSHOT_BYTES = 2 * 1024**2


@contextmanager
def analysis_scope():
    """Share reads and native objects only for the duration of this request."""
    if _REQUEST.get() is not None:
        yield
        return
    request = _Request()
    token = _REQUEST.set(request)
    try:
        yield
    finally:
        request.compilations.clear()
        request.sources.clear()
        request.fingerprints.clear()
        _REQUEST.reset(token)


def fingerprint(path):
    """Return size, nanosecond timestamp, and content digest for a file."""
    request = _REQUEST.get()
    if request is not None and path in request.fingerprints:
        return request.fingerprints[path]
    with Path(path).open("rb") as stream:
        info = fstat(stream.fileno())
        result = info.st_size, info.st_mtime_ns, file_digest(stream, "sha256").hexdigest()
    if request is not None:
        request.fingerprints[path] = result
    return result


def _stamp(path):
    try:
        return fingerprint(path)
    except OSError:
        return None


def watch_dependency(path):
    """Watch a preprocessor input or an include candidate that may appear later."""
    dependencies = _DEPENDENCIES.get()
    if dependencies is not None and path not in dependencies:
        dependencies[path] = _stamp(path)


def remember_request(resource, key, create):
    request = _REQUEST.get()
    if request is None:
        return create()
    cache = getattr(request, resource)
    if key not in cache:
        cache[key] = create()
        if len(cache) > 64:
            cache.popitem(last=False)
    cache.move_to_end(key)
    return cache[key]


def source_context(files, include_paths=(), defines=()):
    return (
        tuple(dict.fromkeys(str(Path(path).resolve()) for path in files)),
        tuple(dict.fromkeys(str(Path(path).resolve()) for path in include_paths)),
        tuple(defines),
    )


@analysis_scope()
def cached_analysis(operation, contexts, options, extract):
    """Cache only snapshots made from extracted Python models and collections.

    Serialized snapshots are immutable, and callers always receive independent
    model objects. Deserialization only reads snapshots created in this process.
    """
    inputs = tuple((path, _stamp(path)) for files, _, _ in contexts for path in files)
    key = operation, contexts, inputs, options
    parent_dependencies = _DEPENDENCIES.get()
    with _LOCK:
        entry = _RESULTS.get(key)
        if entry is not None:
            _RESULTS.move_to_end(key)
    if entry is not None:
        dependencies, snapshot = entry
        if all(_stamp(path) == expected for path, expected in dependencies):
            if parent_dependencies is not None:
                parent_dependencies.update(inputs)
                parent_dependencies.update(dependencies)
            return loads(snapshot)

    observed = {}
    token = _DEPENDENCIES.set(observed)
    try:
        result = extract()
    finally:
        _DEPENDENCIES.reset(token)
    if parent_dependencies is not None:
        parent_dependencies.update(inputs)
        parent_dependencies.update(observed)
    snapshot = dumps(result)
    if len(snapshot) <= _MAX_SNAPSHOT_BYTES:
        with _LOCK:
            _RESULTS[key] = tuple(observed.items()), snapshot
            _RESULTS.move_to_end(key)
            if len(_RESULTS) > _MAX_RESULTS:
                _RESULTS.popitem(last=False)
    return result
