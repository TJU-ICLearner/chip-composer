"""Newline-delimited JSON-RPC 2.0 service for Chip Composer editors."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import itertools
import json
import logging
import os
import re
import stat
import sys
import tempfile
from collections import OrderedDict
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from time import perf_counter

from rtl_studio import __version__
from rtl_studio.checker.clock_reset_tree import build_clock_reset_trees
from rtl_studio.checker.power_domain import analyze_power_domains
from rtl_studio.core.address_map import build_address_map_and_matrix
from rtl_studio.core.arch_diff import diff_spec_against_git_ref, list_git_refs_for_spec
from rtl_studio.core.bit_slice import apply_bit_slice_connection, connection_slices, parse_bit_slice
from rtl_studio.core.bus_connect import apply_bus_connection, plan_bus_connection
from rtl_studio.core.bus_templates import (
    NamingConvention, TeamConventions, resolve_bus_templates, resolve_naming_convention,
)
from rtl_studio.core.connection_engine import ConnectionEngine, ConnectionValidationError
from rtl_studio.core.cdc_fixer import generate_synchronizer_rtl, insert_synchronizer
from rtl_studio.core.dft_wiring import broadcast_dft_signal, discover_dft_pins
from rtl_studio.core.hierarchy_ops import (
    _FileEdits, apply_bubble_up_to_top, plan_bubble_up_to_top, trace_signal_across_hierarchy,
)
from rtl_studio.core.io_pad_ring import auto_generate_pad_ring, validate_pad_ring
from rtl_studio.core.models import (
    ConnectionStatus, InstanceStatus, NetType, PortDirection, WidthMapping, parse_endpoint_ref,
)
from rtl_studio.core.smart_wiring import (
    allowed_width_mappings, apply_wiring_plan, plan_bus_bundle_match,
    plan_clock_reset_broadcast, plan_exact_name_match,
)
from rtl_studio.core.sv_interface import connect_interface, disconnect_interface, parse_interface_port
from rtl_studio.core.table_io import export_connection_table, import_connection_table
from rtl_studio.generator.ipxact_export import _infer_project_bus_interfaces, write_project_ipxact
from rtl_studio.generator.pad_wrapper import write_pad_ring_pack
from rtl_studio.generator.review_pack import ReviewPackOptions, _safe_filename, build_review_pack
from rtl_studio.generator.sdc_upf import build_sdc_upf, write_sdc_upf
from rtl_studio.generator.smoke_tb import SmokeSource, SmokeTbOptions, run_smoke_simulation
from rtl_studio.generator.surgical_patch import apply_project_surgical_patch
from rtl_studio.generator.verilator import run_verilator_lint, verilator_version
from rtl_studio.generator.wrapper_gen import DrcBlockedError, GenerationOptions, normalize_output_path
from rtl_studio.parser.dependency import collect_source_inputs
from rtl_studio.parser.hierarchy import analyze_hierarchy, analyze_project_hierarchy
from rtl_studio.parser.ipxact import ipxact_to_ip_package, ipxact_to_module_info, parse_ipxact_file
from rtl_studio.parser.reverse_import import reverse_import_top
from rtl_studio.parser.sync_diff import apply_ip_sync_migrations, compute_ip_sync_diff

from .export_guard import ExportGuard, checked_destinations, checked_original
from .protocol import (
    build_canvas_state, instance_package, resolve_bus_groups,
    serialize_address_map, serialize_arch_diff, serialize_clock_reset_trees,
    serialize_dft_pins, serialize_git_refs, serialize_pad_ring, serialize_power_report,
)
from .smart_session import (
    RpcError as _RpcError, apply_stitch, inspect_targets, open_smart, prepare_save_as, project_inputs,
    reverse_issues, snapshot_fingerprint, stitch_plan, validate_choices, validate_doc, validate_tie_off_literal,
)
from .yaml_spec import (
    INTENTIONAL_NC_REASON, _StitchProject, _editor_name_available, _existing_package_for,
    analyze_spec, connect_bus, dump_stitch_yaml, edit_layout, edit_regions, edit_stitch_yaml, find_sub_spec,
    finish_spec, import_stitch_ip,
    import_stitch_sources, is_legacy_text, layout_edge_waypoints, layout_port_order, layout_positions,
    is_partial_import, load_rtl_preview, load_stitch_yaml, normalize_regions,
    parse_bus_template_dict, parse_naming_dict, parse_spec, promote_top_port, read_project_text, reconcile_wrapper,
    rename_stitch_net, rename_top_port, render_project_rtl, require_instance_port, snapshot_spec,
    update_rtl_preview, wrapper_path,
)

_LOG = logging.getLogger(__name__)
_ABSENT = object()
_TIE_OFF_CONSTANT = re.compile(r"\d+'[bBdDhHoO][0-9a-fA-F_xXzZ?]+|'[01xzXZ]|\d+", re.ASCII)
_LAYOUT_CACHE = OrderedDict()
_BASELINE_CACHE = OrderedDict()
_NOTIFY = ContextVar("rpc_notify", default=lambda method, params: None)


def _atomic_write(path, content, *, replace=True, protect_symlinks=False, pre_replace=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent, prefix=f".{path.name}.", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            if replace:
                try:
                    mode = (path.lstat() if protect_symlinks else path.stat()).st_mode
                except FileNotFoundError:
                    pass
                else:
                    if protect_symlinks and stat.S_ISLNK(mode):
                        raise ValueError(f"Wrapper output cannot be a symbolic link: {path}")
                    temporary.chmod(mode & 0o777)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            if protect_symlinks and path.is_symlink():
                raise ValueError(f"Wrapper output cannot be a symbolic link: {path}")
            if pre_replace is not None:
                pre_replace()
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def _loaded(filePath, text=None, *, render_mode="auto"):
    if text is None:
        filePath = Path(filePath).resolve()
    text = read_project_text(filePath) if text is None else text
    return load_stitch_yaml(filePath, text_override=text, render_mode=render_mode), text


def _state(loaded, bundle_buses):
    if loaded.rtl_render is None and not loaded.wrapper_code:
        finish_spec(loaded)
    else:
        analyze_spec(loaded)
    return build_canvas_state(loaded, loaded.drc_report, bundle_buses=bundle_buses)


def _remember_snapshot(key, loaded, payload):
    _LAYOUT_CACHE[key] = (loaded, deepcopy(payload))
    _LAYOUT_CACHE.move_to_end(key)
    while len(_LAYOUT_CACHE) > 4:
        _LAYOUT_CACHE.popitem(last=False)


def _cache_path(path):
    try:
        return Path(path).resolve()
    except OSError:
        return Path(os.path.abspath(path))


def _remember_baseline(path, text, loaded, fingerprint):
    if path is None or loaded.rtl_path is not None:
        return
    key = _cache_path(path)
    _BASELINE_CACHE[key] = (text, deepcopy(loaded), fingerprint)
    _BASELINE_CACHE.move_to_end(key)
    while len(_BASELINE_CACHE) > 8:
        _BASELINE_CACHE.popitem(last=False)


def _baseline_loaded(filePath, text=None, *, preview=True, validate_inputs=True):
    path = Path(filePath).resolve() if text is None else Path(os.path.abspath(filePath))
    original = read_project_text(path) if text is None else text
    cached = _BASELINE_CACHE.get(_cache_path(path))
    if cached is not None and cached[0] == original:
        candidate = cached[1]
        if not validate_inputs or snapshot_fingerprint(candidate, original, project_inputs(candidate, original)) == cached[2]:
            return deepcopy(candidate), original
    return (load_stitch_yaml(path, text_override=original) if preview else parse_spec(path, original)), original


def _response(loaded, text, bundle_buses, *, cache=True):
    paths = project_inputs(loaded, text)
    state = _state(loaded, bundle_buses)
    payload = {
        "state": state, "yamlText": text, "fingerprint": snapshot_fingerprint(loaded, text, paths),
        "inputPaths": paths, "issues": state["issues"], "lossless": loaded.lossless,
    }
    if cache and loaded.yaml_path and loaded.rtl_path is None:
        _remember_snapshot((loaded.yaml_path, bundle_buses), loaded, payload)
        _remember_baseline(loaded.yaml_path, text, loaded, payload["fingerprint"])
    return payload


def _edit(file_path, text, bundle_buses, operation, **options):
    loaded, original = _baseline_loaded(file_path, text, preview=False)
    return _edit_loaded(loaded, original, bundle_buses, operation, **options)


def _edit_loaded(loaded, original, bundle_buses, operation, *, reelaborated_instance=None, renamed_instance=None,
                 cache=True):
    if loaded.edit_mode == "readonly":
        raise _RpcError(-32011, "This project is read-only")
    file_path = loaded.yaml_path
    before = None if is_legacy_text(file_path, original) else snapshot_spec(loaded.project)
    result = operation(loaded.project) or {}
    if result.get("needsWidthMapping"):
        return result
    revised = edit_stitch_yaml(loaded, original, before, reelaborated_instance=reelaborated_instance,
                               renamed_instance=renamed_instance)
    if revised == original:
        current = finish_spec(loaded) if loaded.rtl_render is None else loaded
    else:
        current = load_stitch_yaml(file_path, text_override=revised)
    return {**_response(current, revised, bundle_buses, cache=cache), **result}


def _ping():
    return {
        "ok": True,
        "version": __version__,
        "pyslang": version("pyslang"),
        "verilator": verilator_version(),
        "methods": sorted(_METHODS.keys()),
    }


def _capabilities():
    return {"api": 1, "canvas": 2, "methods": sorted(_METHODS), "pyslang": version("pyslang"),
            "backendVersion": __version__, "previewRtlChanges": True, "losslessSurgicalDefault": True}


def _inspect_targets(scanId, targets, limits):
    return inspect_targets(scanId, targets, limits, lambda params: _NOTIFY.get()("workspace.scanProgress", params))


def _open_smart(scanId, fingerprint, intent, candidateIds, draftPath, bundleBuses, addTo=None):
    loaded, text, mode, original = open_smart(scanId, fingerprint, intent, candidateIds, draftPath, bundleBuses, addTo)
    if mode == "inspect":
        state = _response(loaded, text, bundleBuses, cache=False)
        state["state"]["hierarchyContext"].update(mode="readonly_rtl", canPromoteEditable=bool(text))
    else:
        state = _response(loaded, text, bundleBuses)
    return {**state, "mode": mode, **({"originalRtl": original} if original else {})}


def _prepare_save_as(filePath, text, bundleBuses, destination, originalRtl=None):
    loaded, updated, output = prepare_save_as(filePath, text, bundleBuses, destination, originalRtl)
    return {**_response(loaded, updated, bundleBuses), "outputPath": output}


def _plan_stitch(filePath, text, bundleBuses, scope):
    validate_doc({"filePath": filePath, "text": text, "bundleBuses": bundleBuses})
    loaded, _ = _loaded(filePath, text)
    fingerprint = snapshot_fingerprint(loaded, text, project_inputs(loaded, text))
    plan, _, _ = stitch_plan(loaded.project, scope, fingerprint)
    return plan


def _apply_stitch(filePath, text, bundleBuses, scope, planId, fingerprint, selected):
    validate_doc({"filePath": filePath, "text": text, "bundleBuses": bundleBuses})
    validate_choices(selected)
    if not isinstance(planId, str) or not planId or not isinstance(fingerprint, str) or not fingerprint:
        raise ValueError("Expected a planId and fingerprint")
    try:
        loaded, _ = _loaded(filePath, text)
        current = snapshot_fingerprint(loaded, text, project_inputs(loaded, text))
    except (OSError, ValueError) as error:
        raise _RpcError(-32010, f"The stitch inputs changed: {error}", retryable=True) from error
    if current != fingerprint:
        raise _RpcError(-32010, "The stitch inputs changed", retryable=True)
    plan, native, native_plan = stitch_plan(loaded.project, scope, current)
    if plan["planId"] != planId:
        raise _RpcError(-32010, "The stitch plan no longer matches the current scope", retryable=True)
    if not selected:
        return {**_response(loaded, text, bundleBuses), "applied": 0}
    if loaded.edit_mode == "readonly":
        raise _RpcError(-32011, "This project is read-only")
    return _edit_loaded(
        loaded, text, bundleBuses,
        lambda project: {"applied": apply_stitch(project, plan, native, native_plan, selected)},
    )


def _scan(workspaceRoot):
    root = Path(workspaceRoot).resolve()
    if not root.is_dir():
        raise ValueError(f"Workspace root is not a directory: {root}")
    projects, filelists = [], []
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = sorted(name for name in subdirs if name not in {".git", ".venv", "node_modules", "__pycache__"})
        for name in files:
            lower = name.lower()
            path = str(Path(directory) / name)
            if lower.endswith((".chip.yaml", ".soc.yaml", ".composer.yaml", ".stitch.yaml", ".rtlis", ".ldrit")) or lower == "soc_top.yaml":
                projects.append(path)
            elif lower.endswith(".f"):
                filelists.append(path)
    return {"projects": sorted(projects), "filelists": sorted(filelists)}


def _load(filePath, text=None, bundleBuses=True):
    loaded, original = _loaded(filePath, text)
    return _response(loaded, original, bundleBuses)


def _update(filePath, text, bundleBuses=True):
    return _load(filePath, text, bundleBuses)


@dataclass(frozen=True)
class _RtlInputs:
    files: list[str]
    include_paths: list[str]
    defines: list[str]

    @property
    def options(self):
        return {"include_paths": self.include_paths, "defines": self.defines}

    def hierarchy(self, module):
        return analyze_hierarchy(self.files, top_modules=[module], **self.options)


def _validate_instance_path(instance_path):
    if not isinstance(instance_path, list) or any(not isinstance(step, str) or not step for step in instance_path):
        raise ValueError("instancePath must be a list of nonempty instance names")


def _project_instance_rtl(project, name):
    instance = project.instances.get(name)
    if instance is None:
        raise ValueError(f"Unknown instance {name!r} in {project.settings.top_module_name!r}")
    package = instance_package(project, instance)
    if package is not None and package.rtl_files:
        inputs = _RtlInputs(package.rtl_files, package.include_paths, package.defines)
        report = inputs.hierarchy(instance.module_name)
        if report.roots and not report.unresolved_modules:
            return inputs, report
    inputs = _RtlInputs(project.ordered_rtl_files(), project.settings.include_paths, project.settings.defines)
    return inputs, inputs.hierarchy(instance.module_name)


def _sub_project_target(loaded, instance_path):
    project = loaded.project
    top = project.settings.top_module_name
    source = loaded.rtl_render.original_path if loaded.rtl_render else None
    breadcrumb = [{"instance": top, "module": top, "sourceFile": str(source or wrapper_path(project)),
                   "specPath": str(loaded.yaml_path)}]
    for index, name in enumerate(instance_path):
        if project is not None:
            inputs, report = _project_instance_rtl(project, name)
        else:
            child = next((item for item in root.children if item.instance_name == name), None)
            if child is None:
                raise ValueError(f"Unknown instance {name!r} in {root.module_name!r}")
            report = inputs.hierarchy(child.module_name)
        root = next(iter(report.roots), None)
        if root is None or not root.source_file:
            raise ValueError(f"No RTL definition for {' / '.join(instance_path[:index + 1])}")
        sub_spec = find_sub_spec(root.source_file, root.module_name)
        breadcrumb.append({"instance": name, "module": root.module_name, "sourceFile": root.source_file,
                           "specPath": str(sub_spec) if sub_spec else ""})
        if sub_spec is not None and index < len(instance_path) - 1:
            project = load_stitch_yaml(sub_spec).project
        else:
            project = None
    return breadcrumb, inputs, sub_spec


def _hierarchy_result(loaded, breadcrumb, mode, bundle_buses):
    state = _state(loaded, bundle_buses)
    rtl_file, spec_path = state["wrapperPath"], state["yamlPath"]
    if mode == "readonly_rtl":
        state["editMode"] = "readonly"
    state["hierarchyContext"] = {
        "mode": mode, "canPromoteEditable": mode == "readonly_rtl", "rtlFile": state["originalRtlPath"] or rtl_file,
        "specPath": spec_path, "breadcrumb": breadcrumb,
    }
    return {"state": state, "breadcrumb": breadcrumb, "mode": mode, "rtlFile": rtl_file, "subSpecPath": spec_path}


def _inspect_hierarchy(filePath, instancePath, text=None, bundleBuses=True):
    _validate_instance_path(instancePath)
    root, _ = _loaded(filePath, text)
    if not instancePath:
        state = _state(root, bundleBuses)
        context = state["hierarchyContext"]
        return {"state": state, "breadcrumb": context["breadcrumb"], "mode": context["mode"],
                "rtlFile": context["rtlFile"], "subSpecPath": ""}
    breadcrumb, inputs, sub_spec = _sub_project_target(root, instancePath)
    if sub_spec is not None:
        return _hierarchy_result(load_stitch_yaml(sub_spec), breadcrumb, "editable", bundleBuses)
    target = breadcrumb[-1]
    project, report = reverse_import_top(inputs.files, target["module"], smart_open=True, **inputs.options)
    loaded = load_rtl_preview(project, target["sourceFile"], inputs.files, warnings=report.warnings, **inputs.options)
    return _hierarchy_result(loaded, breadcrumb, "readonly_rtl", bundleBuses)


def _prepare_p0_edit(file_path, text, save_to_disk):
    loaded, original = _baseline_loaded(file_path, text, preview=False)
    if loaded.edit_mode == "readonly":
        raise _RpcError(-32011, "This project is read-only")
    files = None
    if save_to_disk is not None and not isinstance(save_to_disk, bool):
        raise ValueError("saveToDisk must be a boolean")
    if save_to_disk is True or (save_to_disk is None and text is None):
        files = _FileEdits()
        if files.read(loaded.yaml_path) != original.encode():
            raise ValueError("The manifest changed on disk")
    return loaded, original, files


def _save_p0_edit(loaded, files, response):
    if files is not None:
        files.set(loaded.yaml_path, response["yamlText"])
        project, state = loaded.project, response["state"]
        if not state["stats"]["drcErrors"] and not state["patchFallbackReason"] and not project.original_rtl:
            target = _check_wrapper_output(loaded, response["yamlText"], wrapper_path(project, resolve=False))
            files.set(target, state["wrapperCode"])
        files.commit()
    return {**response, "canvasState": response["state"]}


def _insert_synchronizer(filePath, netName, dstEndpoint=None, syncKind="2ff_sync", customModule=None,
                         instanceName=None, text=None, bundleBuses=True, saveToDisk=None):
    loaded, original, files = _prepare_p0_edit(filePath, text, saveToDisk)
    options = {"net_name": netName, "dst_endpoint": dstEndpoint, "sync_kind": syncKind,
               "custom_module": customModule, "instance_name": instanceName}
    if files is None:
        response = _edit_loaded(loaded, original, bundleBuses, lambda project: {
            "result": insert_synchronizer(project, **options).to_dict(),
        })
        return {**response, "canvasState": response["state"]}

    project = loaded.project
    target = None
    if not project.original_rtl:
        target = _check_wrapper_output(loaded, original, wrapper_path(project, resolve=False))
        files.read(target)
    before = None if is_legacy_text(loaded.yaml_path, original) else snapshot_spec(project)
    generated = None
    if customModule is None:
        module, rtl, _ = generate_synchronizer_rtl(syncKind)
        if module not in project.modules:
            generated, = ExportGuard(loaded, original).files(f"{module}.sv", label="Synchronizer RTL")
            if generated.resolve() in (target, loaded.yaml_path):
                raise ValueError(f"Synchronizer RTL would overwrite a project output: {generated}")
            if files.read(generated) not in (None, rtl.encode()):
                raise ValueError(f"Existing RTL differs from the generated synchronizer: {generated}")
            files.set(generated, rtl)

    # Parse and validate the new RTL before publishing it with the manifest and wrapper.
    with tempfile.TemporaryDirectory(prefix="chip-composer-sync-") as staging:
        result = insert_synchronizer(project, **options, rtl_output_dir=staging if generated else None)
        revised = edit_stitch_yaml(loaded, original, before)
        if target is not None:
            staged = load_stitch_yaml(loaded.yaml_path, text_override=revised)
            if staged.drc_report.passed and not staged.rtl_render.reason:
                files.set(target, staged.wrapper_code)
        if generated is not None:
            old_source = str(result.rtl_path)
            project.modules[result.module_name].source_file = str(generated)
            project.settings.rtl_files = [str(generated) if path == old_source else path for path in project.settings.rtl_files]
            result.rtl_path = generated.resolve()
            revised = edit_stitch_yaml(loaded, original, before)
        files.set(loaded.yaml_path, revised)
        files.commit()
    response = _load(loaded.yaml_path, bundleBuses=bundleBuses)
    return {**response, "canvasState": response["state"], "result": result.to_dict()}


def _update_bit_slice(filePath, srcEndpoint, dstEndpoint, netName=None, srcSlice=None, dstSlice=None,
                      replaceExisting=True, originalConnId=None, text=None, bundleBuses=True, saveToDisk=None):
    loaded, original, files = _prepare_p0_edit(filePath, text, saveToDisk)
    if not isinstance(replaceExisting, bool):
        raise ValueError("replaceExisting must be a boolean")
    requested = parse_bit_slice(dstSlice) if dstSlice is not None else None

    def update(project):
        engine = project.connection_engine
        if dstEndpoint in project.tie_offs or dstEndpoint in project.concats:
            raise ValueError(f"{dstEndpoint} already has a Tie value or concatenation")
        candidates = [conn for conn in project.connections.values()
                      if conn.source == srcEndpoint and conn.destination == dstEndpoint]
        named = [conn for conn in candidates if project.nets[conn.net_id].net_name == netName]
        exact = next((conn for conn in candidates if connection_slices(conn)[1] == requested), None)
        existing = None
        if originalConnId is not None:
            existing = next((conn for conn in candidates if conn.conn_id == originalConnId), None)
            if existing is None or not replaceExisting:
                raise ValueError("The selected bit-slice binding has changed")
        elif replaceExisting:
            existing = (named[0] if len(named) == 1 else exact or (candidates[0] if len(candidates) == 1 else None))
            if existing is None and netName is not None and candidates:
                raise ValueError("Select the original bit-slice binding before changing its destination slice")
        if exact is not None and exact is not existing:
            raise ValueError(f"{srcEndpoint} already drives that selection of {dstEndpoint}")
        with project.transaction("Update bit slice"):
            effective_name = netName
            if existing is not None:
                effective_name = netName or project.nets[existing.net_id].net_name
                engine.disconnect(existing.conn_id)
            net = apply_bit_slice_connection(project, src_endpoint=srcEndpoint, dst_endpoint=dstEndpoint,
                                             src_slice=srcSlice, dst_slice=dstSlice, net_name=effective_name)
            if existing is not None and existing.invert:
                for conn in project.connections.values():
                    if conn.net_id == net.net_id and conn.source == srcEndpoint and conn.destination == dstEndpoint:
                        if connection_slices(conn)[1] == requested:
                            conn.invert = True
                            break
        return {"netName": net.net_name}

    if files is not None:
        files.read(wrapper_path(loaded.project))
    response = _edit_loaded(loaded, original, bundleBuses, update, cache=files is None)
    return _save_p0_edit(loaded, files, response)


def _trace_cross_hierarchy(filePath, endpointOrNet, levelPath=None, direction="both", maxDepth=8, text=None,
                           bundleBuses=True):
    if levelPath is not None:
        _validate_instance_path(levelPath)
    loaded, _ = _loaded(filePath, text)
    trace = trace_signal_across_hierarchy(loaded.project, endpoint_or_net=endpointOrNet, level_path=levelPath,
                                          direction=direction, max_depth=maxDepth)

    def hop(item):
        result = {
            "endpoint": f"{item.instance_name}.{item.port_name}" if item.instance_name else f"TOP:{item.port_name}",
            "levelPath": item.level_path, "netName": item.net_name, "moduleName": item.module_name,
            "direction": item.direction, "relation": item.relation, "depth": item.depth,
        }
        if item.clock_domain is not None:
            result["clockDomain"] = item.clock_domain
        if item.source_file and item.line:
            path = Path(item.source_file)
            original = loaded.rtl_render.original_path
            result["source"] = {"file": "rtl" if path.suffix.lower() in (".sv", ".v", ".svh", ".vh")
                                or (original and path.resolve() == original) else "yaml",
                                "path": item.source_file, "line": item.line}
        return result

    return {"trace": {"endpointOrNet": endpointOrNet, "levelPath": trace.origin.level_path, "origin": hop(trace.origin),
                      "fanin": [hop(item) for item in trace.fanin_hops], "fanout": [hop(item) for item in trace.fanout_hops],
                      "levelsVisited": trace.levels_visited, "totalHops": trace.total_hops, "truncated": trace.truncated}}


def _bubble_up_to_top(filePath, instancePath, portName, topPortName=None, dryRun=False, text=None,
                      bundleBuses=True, saveToDisk=None):
    _validate_instance_path(instancePath)
    loaded, original, files = _prepare_p0_edit(filePath, text, saveToDisk)
    args = {"instance_path": instancePath, "port_name": portName, "top_port_name": topPortName,
            "persist": files is not None}
    if dryRun:
        result = plan_bubble_up_to_top(loaded.project, **args)
        response = _response(loaded, original, bundleBuses)
    elif files is not None:
        result = apply_bubble_up_to_top(loaded.project, expected_root_text=original, **args)
        response = _load(loaded.yaml_path, bundleBuses=bundleBuses) if result.applied else _response(loaded, original, bundleBuses)
    else:
        def apply(project):
            return {"bubble": apply_bubble_up_to_top(project, **args)}

        response = _edit_loaded(loaded, original, bundleBuses, apply)
        result = response.pop("bubble")
    return {**response, "canvasState": response["state"], "result": {
        "applied": result.applied, "topPortName": result.top_port_name, "direction": result.direction,
        "width": result.width, "modifiedFiles": result.modified_files, "conflicts": result.conflicts,
        "steps": [{"levelPath": step.level_path, "moduleName": step.module_name, "projectFile": step.project_file,
                   "rtlFile": step.rtl_file, "instanceName": step.instance_name, "childPort": step.child_port,
                   "exposedPort": step.exposed_port, "netName": step.net_name, "direction": step.direction,
                   "width": step.width, "action": step.action} for step in result.steps],
    }}


def _broadcast_dft(
    filePath,
    signalKind="scan_mode",
    topPortName=None,
    targets=None,
    replaceTieOffs=True,
    dryRun=False,
    text=None,
    bundleBuses=True,
    saveToDisk=None,
):
    if not isinstance(signalKind, str) or not signalKind.strip():
        raise ValueError("signalKind must be a nonempty string")
    if topPortName is not None and not isinstance(topPortName, str):
        raise ValueError("topPortName must be a string")
    if targets is not None and (
        not isinstance(targets, list) or any(not isinstance(item, str) or not item for item in targets)
    ):
        raise ValueError("targets must be a list of nonempty endpoint strings")
    if not isinstance(replaceTieOffs, bool):
        raise ValueError("replaceTieOffs must be a boolean")
    if not isinstance(dryRun, bool):
        raise ValueError("dryRun must be a boolean")

    loaded, original, files = _prepare_p0_edit(filePath, text, saveToDisk)
    options = {
        "signal_kind": signalKind,
        "top_port_name": topPortName or None,
        "targets": targets,
        "replace_tie_offs": replaceTieOffs,
    }
    if dryRun:
        result = broadcast_dft_signal(loaded.project, **options, dry_run=True)
        response = _response(loaded, original, bundleBuses)
        return {**response, "canvasState": response["state"], "result": result.to_dict()}

    outcome = {}

    def apply(project):
        res = broadcast_dft_signal(project, **options, dry_run=False)
        outcome["result"] = res
        return {"result": res.to_dict()}

    if files is not None:
        files.read(wrapper_path(loaded.project))
    response = _edit_loaded(loaded, original, bundleBuses, apply, cache=files is None)
    if outcome["result"].applied and files is not None:
        return _save_p0_edit(loaded, files, response)
    return {**response, "canvasState": response["state"]}


def _get_signoff_views(filePath, text=None):
    loaded, _ = _loaded(filePath, text)
    project = loaded.project
    return {
        "clockResetTrees": serialize_clock_reset_trees(build_clock_reset_trees(project)),
        "addressMap": serialize_address_map(build_address_map_and_matrix(project)),
        "powerReport": serialize_power_report(analyze_power_domains(project)),
        "dftPins": serialize_dft_pins(discover_dft_pins(project)),
    }


def _promote_sub_project(filePath, instancePath, text=None, bundleBuses=True):
    _validate_instance_path(instancePath)
    if not instancePath:
        raise ValueError("instancePath must select a sub-project to promote")
    root, _ = _loaded(filePath, text)
    breadcrumb, inputs, sub_spec = _sub_project_target(root, instancePath)
    if sub_spec is not None:
        loaded, yaml_text = _loaded(sub_spec)
    else:
        target = breadcrumb[-1]
        source = Path(target["sourceFile"])
        module = target["module"]
        suffix = ".chip.yaml" if root.yaml_path.name.lower().endswith(".chip.yaml") else ".soc.yaml"
        sub_spec = source.with_name(f"{module}{suffix}")
        project, _ = reverse_import_top(inputs.files, module, smart_open=True, **inputs.options)
        project.path = sub_spec
        project.original_rtl = str(source)
        output = wrapper_path(project)
        for count in itertools.count(1):
            if not output.exists() and output != source and str(output) not in inputs.files:
                break
            suffix = "generated" if count == 1 else f"generated.{count}"
            project.output = f"{module}.{suffix}{output.suffix}"
            output = wrapper_path(project)
        yaml_text = dump_stitch_yaml(project)
        load_stitch_yaml(sub_spec, text_override=yaml_text)
        _atomic_write(sub_spec, yaml_text, replace=False)
        loaded = load_stitch_yaml(sub_spec)
        target["specPath"] = str(sub_spec)
    result = _hierarchy_result(loaded, breadcrumb, "editable", bundleBuses)
    return {**result, "yamlText": yaml_text}


def _add_ip(filePath, sourcePath=None, text=None, ipName=None, autoInstantiate=False, bundleBuses=True, sourcePaths=None):
    raw_paths = []
    if sourcePath is not None:
        if not isinstance(sourcePath, str) or not sourcePath:
            raise ValueError("sourcePath must be a nonempty path string")
        raw_paths.append(sourcePath)
    if sourcePaths is not None:
        if not isinstance(sourcePaths, list) or any(not isinstance(item, str) or not item for item in sourcePaths):
            raise ValueError("sourcePaths must be a list of nonempty path strings")
        raw_paths.extend(sourcePaths)
    if not raw_paths:
        raise ValueError("Expected sourcePath or sourcePaths")

    def add(project):
        packages = import_stitch_sources(project, raw_paths, ip_name=ipName or "")
        if autoInstantiate:
            for package in packages:
                already_placed = any(
                    inst.module_name == package.top_module
                    and (
                        not isinstance(project, _StitchProject)
                        or project.instance_packages.get(inst.instance_name, package.ip_name) == package.ip_name
                    )
                    for inst in project.instances.values()
                )
                if not already_placed:
                    instance = project.add_instance(package.top_module)
                    if isinstance(project, _StitchProject):
                        project.instance_packages[instance.instance_name] = package.ip_name

    return _edit(filePath, text, bundleBuses, add)


def _instantiate_ip(filePath, moduleName=None, text=None, instanceName=None, params=None, bundleBuses=True,
                    packageId=None, position=None):
    if packageId is not None and (not isinstance(packageId, str) or not packageId):
        raise ValueError("packageId must identify an IP package")
    placement = layout_positions({"instance": position})["instance"] if position is not None else None

    def instantiate(project):
        module = moduleName
        if packageId is not None:
            package = project.ip_packages.get(packageId.removeprefix("ip:"))
            if package is None:
                catalog = packageId.removeprefix("ip:")
                if catalog not in project.modules or module is not None and module != catalog:
                    raise ValueError(f"Unknown packageId: {packageId!r}")
                module = catalog
            elif module is not None and module != package.top_module:
                raise ValueError("moduleName and packageId name different module definitions")
            else:
                module = package.top_module
        else:
            package = next((item for item in project.ip_packages.values() if item.top_module == module), None)
        if not isinstance(module, str) or not module:
            raise ValueError("Expected moduleName or packageId")
        if package is None:
            internal = any(module in item.module_names for item in project.ip_packages.values())
            candidates = () if internal else analyze_project_hierarchy(project).top_candidates
            if module not in candidates:
                raise ValueError(f"{module!r} is not an imported IP top module")
        instance = project.add_instance(module, instanceName, {name: str(value) for name, value in (params or {}).items()})
        if isinstance(project, _StitchProject):
            if package is not None:
                project.instance_packages[instance.instance_name] = package.ip_name
            if placement is not None:
                project.saved_positions = {**(project.saved_positions or {}), instance.instance_name: placement}
        elif placement is not None:
            raise ValueError("Manual layout requires a YAML project")

    return _edit(filePath, text, bundleBuses, instantiate)


def _require_instance(project, name):
    if name not in project.instances:
        raise ValueError(f"Unknown instance: {name!r}")
    return project.instances[name]


def _instance_edit(instance_name, new_name, params, *, preview=False):
    if not isinstance(instance_name, str) or (new_name is not None and not isinstance(new_name, str)):
        raise ValueError("Expected instance name strings")
    if params is not None and (
        not isinstance(params, dict) or any(not isinstance(key, str) or not isinstance(value, str)
                                           for key, value in params.items())
    ):
        raise ValueError("Instance overrides must be a mapping of parameter names to strings")

    def update(project):
        instance = _require_instance(project, instance_name)
        name = instance_name
        rename = new_name is not None and new_name != instance_name
        affected = sorted(
            conn.conn_id for conn in project.connections.values()
            if any(parse_endpoint_ref(endpoint)[1] == name for endpoint in (conn.source, conn.destination))
        ) if preview and (rename or params != instance.parameter_overrides) else []
        if params is not None:
            module = project.modules.get(instance.module_name)
            known = {param.name for param in module.parameters if getattr(param, "overridable", True)} if module else set()
            if unknown := params.keys() - known:
                raise ValueError(f"Unknown overridable parameters: {', '.join(sorted(unknown))}")
        if rename:
            project.rename_instance(instance_name, new_name)
            name = new_name
            if isinstance(project, _StitchProject) and project.saved_positions and instance_name in project.saved_positions:
                positions = dict(project.saved_positions)
                positions[name] = positions.pop(instance_name)
                project.saved_positions = positions
            if isinstance(project, _StitchProject) and project.port_order and instance_name in project.port_order:
                order = dict(project.port_order)
                old_entries = order.pop(instance_name)
                order[name] = [
                    (f"{name}.{entry[len(instance_name) + 1:]}" if entry.startswith(f"{instance_name}.")
                     else f"{name}::bus:{entry[len(instance_name) + 6:]}" if entry.startswith(f"{instance_name}::bus:")
                     else entry)
                    for entry in old_entries
                ]
                project.port_order = order
            if isinstance(project, _StitchProject) and project.regions:
                for region in project.regions:
                    region["nodes"] = [name if node == instance_name else node for node in region["nodes"]]
        if params is not None:
            updated = project.update_instance_parameters(name, params)
            if updated.status == InstanceStatus.ERROR:
                raise ValueError(updated.status_message)
        return {"affectedConnIds": affected} if preview else None

    return update


def _update_instance(filePath, instanceName, text=None, newName=None, params=None, bundleBuses=True):
    return _edit(
        filePath, text, bundleBuses, _instance_edit(instanceName, newName, params),
        reelaborated_instance=instanceName if params is not None else None, renamed_instance=newName,
    )


def _preview_instance(filePath, text, bundleBuses, instanceName, params, newName=None):
    validate_doc({"filePath": filePath, "text": text, "bundleBuses": bundleBuses})
    if not isinstance(params, dict):
        raise ValueError("Instance overrides must be a mapping of parameter names to strings")
    return _edit(
        filePath, text, bundleBuses, _instance_edit(instanceName, newName, params, preview=True),
        reelaborated_instance=instanceName, renamed_instance=newName, cache=False,
    )


def _remove_instance(filePath, instanceName, text=None, bundleBuses=True):
    def remove(project):
        _require_instance(project, instanceName)
        project.remove_instance(instanceName)
        if isinstance(project, _StitchProject) and project.saved_positions and instanceName in project.saved_positions:
            project.saved_positions = {
                node: position for node, position in project.saved_positions.items() if node != instanceName
            } or None
        if isinstance(project, _StitchProject) and project.port_order and instanceName in project.port_order:
            project.port_order = {
                node: order for node, order in project.port_order.items() if node != instanceName
            }
        if isinstance(project, _StitchProject) and project.regions:
            project.regions = [
                {**region, "nodes": remaining}
                for region in project.regions
                if (remaining := [node for node in region["nodes"] if node != instanceName])
            ]

    return _edit(filePath, text, bundleBuses, remove)


def _duplicate_instance(filePath, instanceName, text=None, newName=None, bundleBuses=True):
    def duplicate(project):
        source = _require_instance(project, instanceName)
        name = newName
        if name is None:
            candidates = (f"{instanceName}_{index}" for index in itertools.count(1))
            name = next(item for item in candidates if _editor_name_available(project, item))
        project._require_name(name)
        project.add_instance(source.module_name, name, source.parameter_overrides)
        if isinstance(project, _StitchProject):
            project.instance_packages[name] = project.instance_packages[instanceName]
        return {"instanceName": name}

    return _edit(filePath, text, bundleBuses, duplicate)


def _rename_net(filePath, netId, newName, text=None, bundleBuses=True):
    return _edit(filePath, text, bundleBuses, lambda project: rename_stitch_net(project, netId, newName))


def _save_layout(filePath, positions=None, text=None, bundleBuses=True, portOrder=None, edgeWaypoints=None):
    normalized_positions = layout_positions(positions) if positions is not None else {}
    normalized_port_order = layout_port_order(portOrder, keep_empty=True) if portOrder is not None else None
    normalized_waypoints = layout_edge_waypoints(edgeWaypoints) if edgeWaypoints is not None else None
    return _patch_layout(
        filePath, text, bundleBuses, normalized_positions,
        port_order=normalized_port_order,
        edge_waypoints=normalized_waypoints,
    )


def _clear_layout(filePath, text=None, bundleBuses=True):
    return _patch_layout(filePath, text, bundleBuses, {}, clear=True)


def _shift_yaml_lines(value, end, delta):
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "yamlLine" and child > end:
                value[key] = child + delta
            else:
                _shift_yaml_lines(child, end, delta)
    elif isinstance(value, list):
        for child in value:
            _shift_yaml_lines(child, end, delta)


def _patch_layout(file_path, text, bundle_buses, positions, *, port_order=None, edge_waypoints=None, clear=False):
    path = Path(file_path).resolve() if text is None else Path(os.path.abspath(file_path))
    original = read_project_text(path) if text is None else text
    key = path, bundle_buses
    loaded, payload = _LAYOUT_CACHE.get(key, (None, None))
    if is_legacy_text(path, original):
        if clear:
            return _load(str(path), original, bundle_buses)
        raise ValueError("Manual layout requires a YAML project")
    if (payload is None or payload["yamlText"] != original
            or snapshot_fingerprint(loaded, original, project_inputs(loaded, original)) != payload["fingerprint"]):
        loaded, _ = _loaded(path, original)
        payload = _response(loaded, original, bundle_buses, cache=False)
    if loaded.edit_mode == "readonly":
        raise _RpcError(-32011, "This project is read-only")
    revised, saved_positions, saved_port_order, saved_waypoints, end, delta = edit_layout(
        original, positions, port_order=port_order, edge_waypoints=edge_waypoints, clear=clear,
    )
    payload = deepcopy(payload)
    state = payload["state"]
    if delta and end:
        _shift_yaml_lines(state, end, delta)
        line_index = state["lineIndex"]["yaml"]
        state["lineIndex"]["yaml"] = {
            str(int(line) + delta if int(line) > end else int(line)): ids for line, ids in line_index.items()
        }
    state["savedPositions"] = saved_positions
    state["portOrder"] = saved_port_order
    state["edgeWaypoints"] = saved_waypoints
    if isinstance(loaded.project, _StitchProject):
        loaded.project.saved_positions = saved_positions or None
        loaded.project.port_order = deepcopy(saved_port_order)
        loaded.project.edge_waypoints = deepcopy(saved_waypoints)
    payload.update(yamlText=revised, fingerprint=snapshot_fingerprint(loaded, revised, payload["inputPaths"]))
    _BASELINE_CACHE.pop(_cache_path(path), None)
    _remember_snapshot(key, loaded, payload)
    return payload


def _save_regions(filePath, regions, text=None, bundleBuses=True):
    path = Path(filePath).resolve() if text is None else Path(os.path.abspath(filePath))
    original = read_project_text(path) if text is None else text
    if is_legacy_text(path, original):
        raise ValueError("Subsystem regions require a YAML project")
    key = path, bundleBuses
    loaded, payload = _LAYOUT_CACHE.get(key, (None, None))
    if (payload is None or payload["yamlText"] != original
            or snapshot_fingerprint(loaded, original, project_inputs(loaded, original)) != payload["fingerprint"]):
        loaded, _ = _loaded(path, original)
        payload = _response(loaded, original, bundleBuses, cache=False)
    if loaded.edit_mode == "readonly":
        raise _RpcError(-32011, "This project is read-only")
    revised, saved, end, delta = edit_regions(original, regions)
    payload = deepcopy(payload)
    state = payload["state"]
    if delta and end:
        _shift_yaml_lines(state, end, delta)
        line_index = state["lineIndex"]["yaml"]
        state["lineIndex"]["yaml"] = {
            str(int(line) + delta if int(line) > end else int(line)): ids for line, ids in line_index.items()
        }
    region_by_node = {}
    for region in saved:
        for node_id in region["nodes"]:
            region_by_node.setdefault(node_id, region["id"])
    for node in state["nodes"]:
        if node["id"] in region_by_node:
            node["regionId"] = region_by_node[node["id"]]
        else:
            node.pop("regionId", None)
    state["regions"] = [
        {"id": region["id"], "label": region["label"], "nodeIds": list(region["nodes"])}
        for region in saved
    ]
    if isinstance(loaded.project, _StitchProject):
        loaded.project.regions = saved
    _BASELINE_CACHE.pop(_cache_path(path), None)
    payload.update(yamlText=revised, fingerprint=snapshot_fingerprint(loaded, revised, payload["inputPaths"]))
    _remember_snapshot(key, loaded, payload)
    return payload


def _binding_payload(binding):
    return {
        "bindingId": binding.binding_id,
        "interfaceType": binding.interface_type,
        "instanceName": binding.instance_name,
        "source": binding.source,
        "destination": binding.destination,
        "sourceModport": binding.source_modport,
        "destinationModport": binding.destination_modport,
        "params": dict(binding.params),
    }


def _connect_interface(filePath, source, destination, text=None, instanceName="", replaceExisting=False, bundleBuses=True):
    created = {}

    def bind(project):
        binding = connect_interface(
            project, source, destination, instance_name=instanceName or "", replace_existing=replaceExisting,
        )
        created["source"] = binding.source
        created["destination"] = binding.destination
        return {"binding": _binding_payload(binding)}

    response = _edit(filePath, text, bundleBuses, bind)
    edge = next(
        (item for item in response["state"]["edges"]
         if item.get("signalKind") == "sv_interface"
         and item["sourceEndpoint"] == created["source"]
         and item["targetEndpoint"] == created["destination"]),
        None,
    )
    if edge is not None:
        response["binding"]["bindingId"] = edge["netId"]
    return response


def _sync_diff_payload(project, report):
    modules = [
        {
            "module": module_name,
            "addedPorts": list(diff.added_ports),
            "removedPorts": list(diff.removed_ports),
            "widthChangedPorts": list(diff.width_changed_ports),
            "directionChangedPorts": list(diff.direction_changed_ports),
        }
        for module_name, diff in report.module_diffs.items()
    ]
    affected = {}
    for diff in report.instance_diffs.values():
        for row in diff.affected_connections:
            conn = project.connections.get(row["connId"])
            net = project.nets.get(conn.net_id) if conn is not None else None
            enriched = {
                **row,
                **({"netName": net.net_name} if net is not None else {}),
            }
            affected[(row["connId"], row["source"], row["destination"], row["reason"])] = enriched
    suggested = []
    seen_renames = set()
    if report.instance_diffs:
        for owner, diff in report.instance_diffs.items():
            for item in diff.suggested_renames:
                old_ref = f"{owner}.{item['oldPort']}"
                new_ref = f"{owner}.{item['newPort']}"
                key = (old_ref, new_ref)
                if key not in seen_renames:
                    seen_renames.add(key)
                    suggested.append({"oldPort": old_ref, "newPort": new_ref, "confidence": item["confidence"]})
    else:
        for diff in report.module_diffs.values():
            for item in diff.suggested_renames:
                key = (item["oldPort"], item["newPort"])
                if key not in seen_renames:
                    seen_renames.add(key)
                    suggested.append(dict(item))
    return {
        "hasChanges": bool(report.has_changes),
        "modules": modules,
        "affectedConnections": list(affected.values()),
        "suggestedRenames": suggested,
        "diagnostics": list(report.diagnostics),
    }


def _sync_diff(filePath, text=None, bundleBuses=True, fileOverrides=None):
    # Source sync intentionally compares against the last loaded IP catalog.
    loaded, _ = _baseline_loaded(filePath, text, validate_inputs=False)
    report = compute_ip_sync_diff(loaded.project, file_overrides=fileOverrides)
    return _sync_diff_payload(loaded.project, report)


def _apply_sync_diff(filePath, text=None, acceptRenames=None, bundleBuses=True, fileOverrides=None):
    renames = []
    if acceptRenames is not None:
        if not isinstance(acceptRenames, list):
            raise ValueError("acceptRenames must be a list of [oldPort, newPort] pairs")
        for item in acceptRenames:
            if isinstance(item, dict) and isinstance(item.get("oldPort"), str) and isinstance(item.get("newPort"), str):
                renames.append((item["oldPort"], item["newPort"]))
            elif isinstance(item, (list, tuple)) and len(item) == 2 and all(isinstance(part, str) for part in item):
                renames.append((item[0], item[1]))
            else:
                raise ValueError("Each rename entry must be a [oldPort, newPort] pair")

    loaded, original = _baseline_loaded(filePath, text, validate_inputs=False)
    file_path = loaded.yaml_path
    legacy = is_legacy_text(file_path, original)
    before = None if legacy else snapshot_spec(loaded.project)
    report = compute_ip_sync_diff(loaded.project, file_overrides=fileOverrides)
    summary = apply_ip_sync_migrations(loaded.project, report, accept_renames=renames)
    if not legacy:
        engine = loaded.project.connection_engine
        removed_conns = 0
        for conn in list(loaded.project.connections.values()):
            if conn.status == ConnectionStatus.STALE:
                verdict = engine.validate(
                    conn.source, conn.destination, conn.width_mapping, conn.mapping_msb, conn.mapping_lsb,
                    conn.mapping_custom, invert=conn.invert, ignore_connection_id=conn.conn_id,
                )
                if verdict.error_code in ("UNKNOWN_ENDPOINT", "DIRECTION_MISMATCH"):
                    engine.disconnect(conn.conn_id)
                    removed_conns += 1
        if removed_conns:
            summary["removed_connections"] = removed_conns
    revised = edit_stitch_yaml(loaded, original, before)
    if fileOverrides:
        update_rtl_preview(loaded, render_project_rtl(loaded.project))
        return {**_response(loaded, revised, bundleBuses, cache=False), "summary": summary}
    current = load_stitch_yaml(file_path, text_override=revised)
    return {**_response(current, revised, bundleBuses), "summary": summary}


def _surgical_patch(filePath, originalRtl, text=None, oldText=None, bundleBuses=True):
    if not isinstance(originalRtl, str) or not originalRtl.strip():
        raise ValueError("originalRtl must be a nonempty RTL string")
    new_project = parse_spec(filePath, text).project
    if oldText is not None:
        old_project = parse_spec(filePath, oldText).project
    else:
        output = Path(new_project.original_rtl) if new_project.original_rtl else wrapper_path(new_project)
        files = [path for path in new_project.ordered_rtl_files() if Path(path).resolve() != output.resolve()]
        includes = list(dict.fromkeys([str(output.parent), str(new_project.path.parent), *new_project.settings.include_paths]))
        with tempfile.TemporaryDirectory(prefix="chip-composer-patch-") as directory:
            wrapper = Path(directory) / output.name
            wrapper.write_text(originalRtl, encoding="utf-8")
            old_project, _ = reverse_import_top(
                [*files, wrapper], new_project.settings.top_module_name,
                include_paths=includes, defines=new_project.settings.defines,
                smart_open=bool(getattr(new_project, "allow_mixed_timescales", False)),
            )
    result = apply_project_surgical_patch(originalRtl, old_project, new_project)
    return {
        "ok": result.ok,
        "patchedText": result.patched_text,
        "unifiedDiff": result.unified_diff,
        "hunks": [
            {
                "startLine": hunk.start_line,
                "endLine": hunk.end_line,
                "before": hunk.before,
                "after": hunk.after,
                "description": hunk.description,
            }
            for hunk in result.hunks
        ],
        "unpatchableReasons": list(result.unpatchable_reasons),
        "preservedCommentCount": result.preserved_comment_count,
    }


def _apply_surgical_patch(filePath, text=None, expectedOriginalSha256=None, bundleBuses=True):
    if expectedOriginalSha256 is not None and (
        not isinstance(expectedOriginalSha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expectedOriginalSha256)
    ):
        raise ValueError("expectedOriginalSha256 must be a SHA-256 hex digest")
    live_sha = None

    def refuse(reason):
        return {"ok": False, "appliedPath": None, "originalSha256": live_sha,
                "newSha256": None, "hunkCount": 0, "unifiedDiff": "", "reason": str(reason)}

    try:
        path = Path(filePath).resolve(strict=True)
        saved_text = read_project_text(path)
        saved = parse_spec(path, saved_text)
        desired = saved if text is None or text == saved_text else parse_spec(path, text)
        source = getattr(desired.project, "_declared_original_rtl", desired.project.original_rtl)
        saved_source = getattr(saved.project, "_declared_original_rtl", saved.project.original_rtl)
        if not source or not saved_source:
            return refuse("A saved manifest must declare original_rtl")
        target = checked_original(source, saved_source, spec_path=path)
        data = target.read_bytes()
        live_sha = hashlib.sha256(data).hexdigest()
        if expectedOriginalSha256 is not None and live_sha != expectedOriginalSha256.lower():
            return refuse(f"The original RTL SHA-256 changed on disk: {target}")
        render = render_project_rtl(desired.project, mode="surgical_patch", original_rtl_text=data.decode("utf-8"))
        if render.reason or not render.can_apply_patch:
            return refuse(render.reason or "The surgical patch could not be verified")

        def confirm_baseline():
            checked_original(source, saved_source, spec_path=path)
            if target.read_bytes() != data or read_project_text(path) != saved_text:
                raise ValueError(f"The manifest or original RTL changed while preparing the patch: {target}")

        if render.has_changes:
            _atomic_write(target, render.code, protect_symlinks=True, pre_replace=confirm_baseline)
        else:
            confirm_baseline()
        return {
            "ok": True, "appliedPath": str(target), "originalSha256": live_sha,
            "newSha256": hashlib.sha256(render.code.encode("utf-8")).hexdigest(),
            "hunkCount": render.hunk_count, "unifiedDiff": render.unified_diff, "reason": None,
        }
    except (OSError, UnicodeError, ValueError) as error:
        return refuse(error)


def _connect_bus_groups(filePath, sourceGroup, targetGroup, text=None, replaceExisting=False, bundleBuses=True):
    def connect(project):
        source_pins, target_pins = resolve_bus_groups(project, sourceGroup, targetGroup)
        if source_pins == target_pins:
            raise ValueError("Choose two different bus groups")
        preview = project
        if replaceExisting and project.tie_offs:
            # Admit tied targets in the plan. Clear only the ties we actually replace.
            preview = copy(project)
            preview.tie_offs = {}
            preview.connection_engine = ConnectionEngine(preview)
        plan = plan_bus_connection(preview, source_pins, target_pins, replace_existing=replaceExisting)
        with project.transaction("Connect bus groups"):
            if replaceExisting:
                for match in plan.matched:
                    if match.target in project.tie_offs:
                        project.connection_engine.clear_tie_off(match.target)
            applied = apply_bus_connection(project, plan, replace_existing=replaceExisting)
        mismatches = [
            {
                "source": match.source, "target": match.target,
                "sourceWidth": match.source_width, "targetWidth": match.target_width,
                "allowedMappings": match.allowed_mappings, "rule": "Bus / interface bundle",
                "reason": f"Width mismatch: {match.source_width} → {match.target_width}",
            }
            for match in plan.width_mismatches
        ]
        unmatched = set(plan.unmatched)
        skipped = min(len(unmatched.intersection(source_pins)), len(unmatched.intersection(target_pins)))
        return {"applied": len(applied), "skipped": skipped + len(mismatches), "widthMismatches": mismatches}

    return _edit(filePath, text, bundleBuses, connect)


def _connect_pin(project, source, target, mapping, msb, lsb, pad, replace_existing):
    engine = project.connection_engine
    prior = next((conn for conn in project.connections.values()
                  if (conn.source, conn.destination) == (source, target)), None)
    if replace_existing and target in project.tie_offs:
        engine.clear_tie_off(target)
    if mapping is None:
        verdict = engine.validate(
            source, target, replace_existing=replace_existing, ignore_connection_id=prior.conn_id if prior else None,
        )
        if verdict.error_code == "WIDTH_MISMATCH":
            src, dst = project.get_endpoint(source), project.get_endpoint(target)
            allowed = allowed_width_mappings(src, dst)
            if allowed:
                return {
                    "needsWidthMapping": True, "source": source, "target": target,
                    "sourceWidth": src.width, "targetWidth": dst.width, "allowedMappings": allowed,
                }
        mapping = prior.width_mapping if prior else WidthMapping.FULL
        if prior is not None:
            return {"needsWidthMapping": False}
    if prior is not None:
        engine.update_connection_mapping(prior.conn_id, mapping, msb, lsb, pad)
    else:
        engine.connect(source, target, mapping, msb, lsb, pad, replace_existing=replace_existing)
    return {"needsWidthMapping": False}


def _connect(filePath, source, target, text=None, isBus=False, widthMapping=None, msb=None, lsb=None,
             customPad="", replaceExisting=False, bundleBuses=True):
    def connect(project):
        if isBus or "::bus:" in source or "::bus:" in target:
            if not connect_bus(project, source, target, replace_existing=replaceExisting):
                raise ValueError(f"No new compatible bus connections for {source!r} and {target!r}")
            return {"needsWidthMapping": False}
        src_port = project.get_endpoint(source)
        dst_port = project.get_endpoint(target)
        if (src_port is not None and parse_interface_port(src_port) is not None) or (
            dst_port is not None and parse_interface_port(dst_port) is not None
        ):
            binding = connect_interface(project, source, target, replace_existing=replaceExisting)
            return {"needsWidthMapping": False, "binding": _binding_payload(binding)}
        return _connect_pin(project, source, target, widthMapping, msb, lsb, customPad, replaceExisting)

    return _edit(filePath, text, bundleBuses, connect)


def _disconnect(filePath, text=None, connIds=None, endpoint=None, bundleBuses=True):
    def disconnect(project):
        engine = project.connection_engine
        with project.transaction("Disconnect"):
            for conn_id in connIds or ():
                if conn_id in project.interface_bindings:
                    disconnect_interface(project, conn_id)
                else:
                    engine.disconnect(conn_id)
            if endpoint:
                engine.disconnect_endpoint(endpoint)
                for binding_id, binding in list(project.interface_bindings.items()):
                    if endpoint in (binding.source, binding.destination):
                        disconnect_interface(project, binding_id)

    return _edit(filePath, text, bundleBuses, disconnect)


def _toggle_invert(filePath, connId, invert, text=None, bundleBuses=True):
    if not isinstance(connId, str) or not isinstance(invert, bool):
        raise ValueError("Expected a string connection ID and a boolean invert flag")

    def toggle(project):
        connection = project.connections.get(connId)
        if connection is None:
            raise ValueError(f"Unknown connection: {connId!r}")
        if invert and project.nets[connection.net_id].net_type == NetType.INOUT:
            raise ValueError("Inout connections cannot be inverted")
        with project.transaction("Toggle connection inversion"):
            connection.invert = invert

    return _edit(filePath, text, bundleBuses, toggle)


def _set_concat(filePath, target, sources, text=None, bundleBuses=True):
    if not isinstance(target, str) or not isinstance(sources, list) or any(not isinstance(ref, str) for ref in sources):
        raise ValueError("Expected a target endpoint and a list of source endpoints")

    def bind(project):
        engine = project.connection_engine
        if sources:
            prior = project.concats.get(target)
            engine.set_concat(target, sources, comment=prior.comment if prior else "")
        else:
            engine.clear_concat(target)

    return _edit(filePath, text, bundleBuses, bind)


def _set_tie_off(filePath, endpoint, value, text=None, bundleBuses=True):
    if not isinstance(value, str):
        raise ValueError("Tie-off value must be a string")
    value = value.strip()

    def set_tie_off(project):
        require_instance_port(project, endpoint, PortDirection.INPUT)
        engine = project.connection_engine
        if not value:
            engine.clear_tie_off(endpoint)
            return
        port = project.get_endpoint(endpoint)
        validate_tie_off_literal(value, port.width if port else None, project.settings.wrapper_language)
        with project.transaction("Set tie-off"):
            for conn in list(project.connections.values()):
                if conn.destination == endpoint:
                    engine.disconnect(conn.conn_id)
            engine.set_tie_off(endpoint, value)

    return _edit(filePath, text, bundleBuses, set_tie_off)


def _set_floating(filePath, endpoint, floating, text=None, bundleBuses=True):
    if not isinstance(floating, bool):
        raise ValueError("Floating must be a boolean")

    def set_floating(project):
        instance, port = require_instance_port(project, endpoint, PortDirection.OUTPUT)
        waiver_id = f"FLOATING_OUTPUT|{instance}|{port}"
        waiver = project.waivers.get(waiver_id)
        with project.transaction("Set intentional float"):
            if floating:
                for conn in list(project.connections.values()):
                    if conn.source == endpoint:
                        project.connection_engine.disconnect(conn.conn_id)
                for target, binding in list(project.concats.items()):
                    if endpoint in binding.sources:
                        project.connection_engine.clear_concat(target)
                if waiver is None or waiver.reason != INTENTIONAL_NC_REASON:
                    project.add_waiver("FLOATING_OUTPUT", instance, port, INTENTIONAL_NC_REASON)
                project.floating_outputs.add(endpoint)
            else:
                project.floating_outputs.discard(endpoint)
                if waiver is not None:
                    project.remove_waiver(waiver_id)

    return _edit(filePath, text, bundleBuses, set_floating)


def _promote_to_top(filePath, endpoint, text=None, portName=None, bundleBuses=True):
    def promote(project):
        return {"topPortName": promote_top_port(project, endpoint, portName)}

    return _edit(filePath, text, bundleBuses, promote)


def _rename_top_port(filePath, oldName, newName, text=None, bundleBuses=True):
    return _edit(filePath, text, bundleBuses, lambda project: rename_top_port(project, oldName, newName))


def _remove_top_port(filePath, portName, text=None, bundleBuses=True):
    def remove(project):
        if portName not in project.top_ports:
            raise ValueError(f"Unknown top port: {portName!r}")
        project.remove_top_port(portName)

    return _edit(filePath, text, bundleBuses, remove)


def _sync_from_wrapper(filePath, wrapperText, text=None, bundleBuses=True):
    if not isinstance(wrapperText, str) or not wrapperText.strip():
        raise ValueError("wrapperText must contain RTL source")

    loaded, original = _loaded(filePath, text)
    if not loaded.lossless:
        raise _RpcError(-32011, "A partial model cannot synchronize a replacement wrapper")
    if wrapperText == loaded.wrapper_code:
        return {**_response(loaded, original, bundleBuses), "wrapperCode": loaded.wrapper_code}

    def sync(project):
        output = wrapper_path(project)
        files = [path for path in project.ordered_rtl_files() if Path(path) != output]
        includes = list(dict.fromkeys([str(output.parent), str(project.path.parent), *project.settings.include_paths]))
        with tempfile.TemporaryDirectory(prefix="chip-composer-sync-") as directory:
            wrapper = Path(directory) / output.name
            wrapper.write_text(wrapperText, encoding="utf-8")
            try:
                imported, report = reverse_import_top(
                    [*files, wrapper], project.settings.top_module_name, include_paths=includes,
                    defines=project.settings.defines,
                    smart_open=bool(getattr(project, "allow_mixed_timescales", False)),
                )
            except ValueError as error:
                raise ValueError(f"Cannot sync wrapper: {error}") from error
            if report.warnings:
                raise ValueError("Cannot sync wrapper due to RTL errors:\n" + "\n".join(report.warnings))
            if report.unmapped_expressions:
                unmapped = report.unmapped_expressions[0]
                raise ValueError(f"Cannot sync wrapper at line {unmapped.source_line} ({unmapped.location}): "
                                 f"{unmapped.reason}")
        reconcile_wrapper(project, imported)

    response = _edit_loaded(loaded, original, bundleBuses, sync)
    return {**response, "wrapperCode": response["state"]["wrapperCode"]}


def _quick_fix(filePath, action, endpoint, text=None, ruleId=None, reason=None, bundleBuses=True):
    def apply(project):
        engine = project.connection_engine
        if action == "export_to_top":
            engine.output_to_top_port(endpoint)
        elif action == "import_from_top":
            engine.input_from_top_port(endpoint)
        elif action == "tie_off_0":
            port = project.get_endpoint(endpoint)
            if port is None or not port.type_ok:
                raise ValueError(f"No resolved port at {endpoint!r}")
            engine.set_tie_off(endpoint, f"{port.width}'b0")
        elif action == "waive":
            if not ruleId:
                raise ValueError("ruleId is required for a waiver")
            _, instance, port = parse_endpoint_ref(endpoint or "*.*")
            project.add_waiver(ruleId, instance, port, "Waived in Chip Composer" if reason is None else reason)
        else:
            raise ValueError(f"Unknown quick-fix action {action!r}")

    return _edit(filePath, text, bundleBuses, apply)


def _smart_connect(filePath, text=None, mode="auto", dryRun=False, bundleBuses=True):
    if mode not in ("auto", "clk-rst", "exact", "bus"):
        raise ValueError(f"Unknown smart-connect mode {mode!r}")

    def smart(project):
        connected = skipped = 0
        width_mismatches = {}

        def apply(plan):
            nonlocal connected, skipped
            for proposal in plan.width_mismatches:
                pair = (proposal.source, proposal.destination)
                if pair in width_mismatches:
                    continue
                source, target = map(project.get_endpoint, pair)
                width_mismatches[pair] = {
                    "source": pair[0], "target": pair[1],
                    "sourceWidth": source.width, "targetWidth": target.width,
                    "allowedMappings": allowed_width_mappings(source, target),
                    "rule": proposal.rule, "reason": proposal.conflict_reason,
                }
            count, errors = apply_wiring_plan(project, plan)
            connected += count
            skipped += plan.skipped_count + len(errors)

        if mode in ("auto", "clk-rst"):
            apply(plan_clock_reset_broadcast(project))
        if mode in ("auto", "exact"):
            apply(plan_exact_name_match(project))
        if mode in ("auto", "bus"):
            for source, target in itertools.combinations(("TOP", *project.instances), 2):
                apply(plan_bus_bundle_match(project, source_owner=source, target_owner=target))
        return {
            "connectedCount": connected, "planSummary": f"{connected} ready, {skipped} skipped",
            "applied": connected, "skipped": skipped, "widthMismatches": list(width_mismatches.values()),
        }

    if dryRun:
        loaded, original = _loaded(filePath, text)
        response = _response(loaded, original, bundleBuses)
        return {**response, **smart(loaded.project)}
    return _edit(filePath, text, bundleBuses, smart)


def _export_table(filePath, outputPath, text=None, format=None):
    loaded, original = _loaded(filePath, text)
    project = loaded.project
    target, = ExportGuard(loaded, original, generated_wrapper=wrapper_path(project)).files(
        outputPath, label="Table output",
    )
    output = export_connection_table(project, target, fmt=format)
    rows = len(project.top_ports) + len(project.connections) + len(project.tie_offs)
    return {"ok": True, "outputPath": str(output), "rows": rows}


def _import_table(filePath, tablePath, text=None, replaceExisting=False, bundleBuses=True):
    def apply(project):
        report = import_connection_table(project, project.path.parent / tablePath, replace_existing=replaceExisting)
        return {
            "imported": report.added_top_ports + report.added_connections + report.added_tie_offs,
            "skipped": report.skipped, "errors": report.errors,
        }

    return _edit(filePath, text, bundleBuses, apply)


def _check_wrapper_output(loaded, original, target, *, explicit=False):
    if not explicit:
        configured = getattr(loaded.project, "output", "") or loaded.project.settings.output_dir
        if not Path(configured).is_absolute():
            target = target.relative_to(loaded.yaml_path.parent)
    target, = ExportGuard(loaded, original).files(target, label="Wrapper output")
    return target


def _preview_rtl_changes(filePath, text=None, mode="auto", bundleBuses=True):
    loaded, _ = _loaded(filePath, text, render_mode=mode)
    render = loaded.rtl_render
    return {
        "originalRtlPath": str(render.original_path) if render.original_path else None,
        "originalText": render.original_text, "proposedText": render.code,
        "wrapperPath": str(wrapper_path(loaded.project)), "renderMode": render.mode,
        "hasChanges": render.has_changes, "hunkCount": render.hunk_count, "unifiedDiff": render.unified_diff,
        "canApplyPatch": render.can_apply_patch, "reason": render.reason,
        "partialImport": is_partial_import(loaded.project), "lossSummary": list(render.loss_summary),
    }


def _generate(filePath, text=None, outputPath=None, language=None, ansiStyle=None, force=False,
              mode="auto", allowPartialReconstruction=False):
    loaded, original = _loaded(filePath, text, render_mode=mode)
    project = loaded.project
    render = loaded.rtl_render
    if render.mode == "clean_wrapper" and is_partial_import(project):
        if mode != "clean_wrapper" or allowPartialReconstruction is not True:
            raise _RpcError(-32011, "Clean reconstruction of a partial model requires allowPartialReconstruction")
    if mode != "clean_wrapper" and render.reason:
        raise _RpcError(-32011, render.reason)
    options = GenerationOptions.from_project(project)
    options.language = language or options.language
    options.force = force
    if ansiStyle is not None:
        options.ansi_style = ansiStyle
    if outputPath:
        target = normalize_output_path(Path(outputPath), options.language)
    else:
        target = wrapper_path(project, language=options.language, resolve=False)
    target = _check_wrapper_output(loaded, original, target, explicit=bool(outputPath))
    if render.mode == "clean_wrapper":
        report = loaded.drc_report if options.language == project.settings.wrapper_language else None
        code = render_project_rtl(project, mode="clean_wrapper", options=options, preview=False, drc_report=report).code
    else:
        report = loaded.drc_report
        if not report.passed and not force:
            raise DrcBlockedError(report)
        code = render.code
    _atomic_write(target, code, protect_symlinks=True)
    return {"outputPath": str(target), "wrapperCode": code, "renderMode": render.mode}


def _lint(filePath, text=None, language=None):
    start = perf_counter()
    loaded, _ = _loaded(filePath, text)
    options = GenerationOptions.from_project(loaded.project)
    if language:
        options.language = language
    code = render_project_rtl(loaded.project, options=options).code if language else loaded.wrapper_code
    report = run_verilator_lint(loaded.project, code, language=options.language)
    return {
        "available": report.available, "passed": report.passed, "walltimeMs": round((perf_counter() - start) * 1000),
        "exitCode": report.exit_code, "version": report.version, "message": report.message, "stderr": report.stderr,
    }


def _reverse(sources, topModule, outputYamlPath, bundleBuses=True):
    if not isinstance(sources, list) or not sources:
        raise ValueError("sources must be a nonempty list of paths")
    files, options, warnings = collect_source_inputs(sources)
    project, report = reverse_import_top(files, topModule, smart_open=True, **options)
    report.warnings.extend(warnings)
    target, = checked_destinations([outputYamlPath], protected=[*files, *sources, *project.source_fingerprints],
                                   label="YAML output")
    project.path = target
    output = wrapper_path(project)
    if output.exists() or str(output) in files:
        # Preserve the input wrapper when the exported YAML is generated later.
        project.output = f"{topModule}.generated{output.suffix}"
    yaml_text = dump_stitch_yaml(project)
    loaded = load_stitch_yaml(target, text_override=yaml_text)
    loaded.issues.extend(reverse_issues(report, None))
    loaded.lossless = not (report.warnings or report.unmapped_expressions)
    _atomic_write(target, yaml_text)
    return {"report": report.to_dict(), **_response(loaded, yaml_text, bundleBuses)}


def _team_conventions_payload(project):
    naming = resolve_naming_convention(project)
    return {
        "busTemplates": [tpl.to_dict() for tpl in resolve_bus_templates(project)],
        "naming": naming.to_dict() if naming is not None else None,
    }


def _get_team_conventions(filePath, text=None):
    loaded, _ = _loaded(filePath, text)
    return _team_conventions_payload(loaded.project)


def _save_team_conventions(
    filePath,
    busTemplates=_ABSENT,
    naming=_ABSENT,
    teamConventions=None,
    text=None,
    bundleBuses=True,
    saveToDisk=None,
):
    if teamConventions is not None:
        if not isinstance(teamConventions, dict):
            raise ValueError("teamConventions must be a mapping")
        if busTemplates is _ABSENT and ("busTemplates" in teamConventions or "bus_templates" in teamConventions):
            busTemplates = teamConventions.get("busTemplates", teamConventions.get("bus_templates"))
        if naming is _ABSENT and "naming" in teamConventions:
            naming = teamConventions.get("naming")

    loaded, original = _loaded(filePath, text)

    parsed_templates = list(loaded.project.bus_templates)
    if busTemplates is not _ABSENT:
        if busTemplates is None:
            parsed_templates = []
        elif isinstance(busTemplates, list):
            parsed_templates = [parse_bus_template_dict(item) for item in busTemplates]
        else:
            raise ValueError("busTemplates must be a list of bus protocol templates")

    parsed_naming = loaded.project.naming_convention
    if naming is not _ABSENT:
        if naming is None:
            parsed_naming = None
        elif isinstance(naming, dict):
            parsed_naming = parse_naming_dict(naming)
        else:
            raise ValueError("naming must be a mapping or null")

    errors = TeamConventions(
        bus_templates=parsed_templates,
        naming=parsed_naming or NamingConvention(),
    ).validate()
    if errors:
        raise ValueError("; ".join(errors))

    def apply(project):
        project.bus_templates = list(parsed_templates)
        project.naming_convention = deepcopy(parsed_naming)

    response = _edit_loaded(loaded, original, bundleBuses, apply)
    should_save = saveToDisk if saveToDisk is not None else (text is None)
    if should_save and loaded.yaml_path is not None and loaded.yaml_path.exists():
        _atomic_write(loaded.yaml_path, response["yamlText"])
        if loaded.lossless:
            refreshed = load_stitch_yaml(loaded.yaml_path, text_override=response["yamlText"])
            if refreshed.drc_report.passed and not refreshed.rtl_render.reason:
                target = wrapper_path(refreshed.project, resolve=False)
                with contextlib.suppress(ValueError):
                    target = _check_wrapper_output(refreshed, response["yamlText"], target)
                    _atomic_write(target, refreshed.wrapper_code, protect_symlinks=True)
    return {
        **response,
        "canvasState": response["state"],
        "teamConventions": response["state"]["teamConventions"],
    }


def _import_ipxact(filePath, xmlPath, place=False, text=None, bundleBuses=True, saveToDisk=None):
    if not isinstance(xmlPath, str) or not xmlPath.strip():
        raise ValueError("xmlPath must be a nonempty path string")
    if not isinstance(place, bool):
        raise ValueError("place must be a boolean")

    loaded, original = _loaded(filePath, text)
    base = loaded.yaml_path.parent if loaded.yaml_path is not None else Path.cwd()
    raw_path = Path(xmlPath)
    resolved_xml = (raw_path if raw_path.is_absolute() else base / raw_path).resolve()
    if not resolved_xml.is_file():
        raise FileNotFoundError(f"IP-XACT XML file does not exist: {resolved_xml}")

    comp = parse_ipxact_file(resolved_xml)
    mod = ipxact_to_module_info(comp)
    ipxact_to_ip_package(comp)

    def apply(project):
        existing = _existing_package_for(project, str(resolved_xml))
        if existing is not None:
            package = existing
        else:
            package = import_stitch_ip(project, str(resolved_xml))
        if place:
            instance = project.add_instance(package.top_module)
            if isinstance(project, _StitchProject):
                project.instance_packages[instance.instance_name] = package.ip_name
        elif isinstance(project, _StitchProject):
            project.declared_packages.add(package.ip_name)

    response = _edit_loaded(loaded, original, bundleBuses, apply)
    should_save = saveToDisk if saveToDisk is not None else (text is None)
    if should_save and loaded.yaml_path is not None and loaded.yaml_path.exists():
        _atomic_write(loaded.yaml_path, response["yamlText"])
    return {
        **response,
        "vlnv": comp.vlnv.as_id(),
        "moduleName": mod.module_name,
        "portCount": len(mod.ports),
        "busInterfaceCount": len(comp.bus_interfaces),
        "warnings": list(comp.warnings),
        "canvasState": response["state"],
    }


def _export_ipxact(
    filePath,
    outputPath=None,
    vendor="soc.composer",
    library="soc",
    version="1.0",
    schemaVersion="1685-2014",
    text=None,
):
    if schemaVersion not in ("1685-2014", "1685-2009"):
        raise ValueError(f"Unsupported IP-XACT schemaVersion: {schemaVersion!r}")
    loaded, original = _loaded(filePath, text)
    project = loaded.project
    top_name = project.settings.top_module_name
    target, = ExportGuard(loaded, original, generated_wrapper=wrapper_path(project)).files(
        outputPath or f"{top_name}.ipxact.xml", label="IP-XACT output",
    )
    write_project_ipxact(
        project,
        target,
        vendor=vendor,
        library=library,
        version=version,
        schema_version=schemaVersion,
    )
    bus_interfaces = _infer_project_bus_interfaces(project)
    return {
        "xmlPath": str(target),
        "vlnv": f"{vendor}:{library}:{top_name}:{version}",
        "schemaVersion": schemaVersion,
        "portCount": len(project.top_ports),
        "busInterfaceCount": len(bus_interfaces),
    }


def _handoff_directory(loaded, text, output_dir, filenames):
    return ExportGuard(loaded, text, generated_wrapper=wrapper_path(loaded.project)).directory(
        output_dir or "handoff", filenames,
    )[0]


def _export_sdc_upf(filePath, outputDir=None, clockPeriodsNs=None, defaultPeriodNs=10.0, text=None):
    loaded, original = _loaded(filePath, text)
    project = loaded.project
    top = project.settings.top_module_name
    if clockPeriodsNs is not None and not isinstance(clockPeriodsNs, dict):
        raise ValueError("clockPeriodsNs must be an object keyed by clock name")
    directory = _handoff_directory(loaded, original, outputDir, (f"{top}_constraints.sdc", f"{top}_power.upf"))
    result = build_sdc_upf(project, clock_periods_ns=clockPeriodsNs, default_period_ns=defaultPeriodNs)
    paths = write_sdc_upf(project, directory, result=result)
    return {
        "outputDir": str(directory), "sdcPath": str(paths["sdc"]), "upfPath": str(paths["upf"]),
        "clockCount": result.clock_count, "asyncGroupCount": result.async_group_count,
        "cdcExceptionCount": result.cdc_exception_count, "powerDomainCount": result.power_domain_count,
        "isoRuleCount": result.iso_rule_count, "lsRuleCount": result.ls_rule_count,
        "issues": [issue.to_dict() for issue in result.issues],
        "summary": f"{result.clock_count} clocks, {result.power_domain_count} power domains",
    }


def _export_pad_wrapper(filePath, outputDir=None, packageName=None, text=None):
    loaded, original = _loaded(filePath, text)
    project = loaded.project
    top = project.settings.top_module_name
    config = project.io_pad_ring or auto_generate_pad_ring(project)
    if packageName is not None:
        if not isinstance(packageName, str) or not packageName.strip():
            raise ValueError("packageName must be a nonempty string")
        config = replace(config, package_name=packageName)
    directory = _handoff_directory(loaded, original, outputDir, (
        f"{top}_pad_top.sv", "asic_io_pads.sv", f"{top}_pinout.csv", f"{top}_pinout.md",
    ))
    paths = write_pad_ring_pack(project, directory, config)
    return {
        "outputDir": str(directory), "padWrapperPath": str(paths["wrapper"]),
        "padCellsPath": str(paths["pad_cells"]), "pinoutCsvPath": str(paths["pinout_csv"]),
        "pinoutMdPath": str(paths["pinout_md"]), "report": serialize_pad_ring(validate_pad_ring(project, config)),
    }


def _run_smoke_sim(filePath, cycles=40, resetCycles=5, checkUnknowns=True, traceVcd=False, text=None):
    if type(checkUnknowns) is not bool or type(traceVcd) is not bool:
        raise ValueError("checkUnknowns and traceVcd must be booleans")
    loaded, _ = _loaded(filePath, text)
    source = None
    if loaded.project.original_rtl:
        render = loaded.rtl_render
        if render.reason or not render.can_apply_patch or render.original_path is None:
            raise _RpcError(-32011, render.reason or "Smoke simulation requires verified original RTL")
        data = render.code.encode("utf-8")
        source = SmokeSource(render.original_path, data, render.mode, hashlib.sha256(data).hexdigest())
    result = run_smoke_simulation(loaded.project, source=source, options=SmokeTbOptions(
        cycles=cycles, reset_cycles=resetCycles, check_unknowns=checkUnknowns, trace_vcd=traceVcd,
    ))
    return {
        "passed": result.passed, "exitCode": result.exit_code, "topModule": result.top_module,
        "cyclesRun": result.cycles_run, "clocksDriven": result.clocks_driven,
        "resetsDriven": result.resets_driven, "outputsChecked": result.outputs_checked,
        "summary": result.summary, "stdout": result.stdout, "stderr": result.stderr,
        "durationMs": result.duration_ms,
        "simulatedSourceMode": result.simulated_source_mode, "simulatedSourceSha256": result.simulated_source_sha256,
        "simulatedSourcePath": result.simulated_source_path,
        **({"vcdPath": result.vcd_path} if result.vcd_path else {}),
    }


def _export_review_pack(
    filePath,
    outputDir=None,
    lang="en",
    canvasSvg=None,
    title=None,
    author="",
    revision="v1.0",
    text=None,
    includeDrc=True,
    includeCdc=True,
):
    loaded, original = _loaded(filePath, text)
    project = loaded.project
    top = _safe_filename(project.settings.top_module_name)
    out_dir, (markdown, html, svg) = ExportGuard(
        loaded, original, generated_wrapper=wrapper_path(project),
    ).directory(outputDir or "review_pack", (f"{top}_review_pack.md", f"{top}_review_pack.html", f"{top}_architecture.svg"))
    effective_author = author or (project.naming_convention.author if project.naming_convention else "")
    generated_at = datetime.now(timezone.utc).date().isoformat()
    options = ReviewPackOptions(
        lang="zh" if str(lang).lower().startswith("zh") else "en",
        title=title,
        author=effective_author,
        revision=revision or "v1.0",
        canvas_svg=canvasSvg,
        include_drc=bool(includeDrc),
        include_cdc=bool(includeCdc),
        generated_at=generated_at,
    )
    pack = build_review_pack(project, options)
    for target, content in ((markdown, pack.markdown), (html, pack.html), (svg, pack.svg)):
        _atomic_write(target, content, protect_symlinks=True)
    return {
        "outputDir": str(out_dir),
        "markdownPath": str(markdown),
        "htmlPath": str(html),
        "svgPath": str(svg),
        "summary": pack.summary,
    }


def _list_git_refs(filePath, limit=12):
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        raise ValueError("limit must be a non-negative integer")
    try:
        raw_refs = list_git_refs_for_spec(filePath, limit=limit) if filePath else []
    except (OSError, ValueError):
        raw_refs = []
    return {"gitRefs": serialize_git_refs(raw_refs)}


def _empty_arch_diff_error(base_label: str, error_message: str) -> dict:
    return {
        "baseLabel": base_label,
        "headLabel": "working",
        "instanceDiffs": [],
        "netDiffs": [],
        "topPortDiffs": [],
        "tieOffDiffs": [],
        "crossingDiffs": [],
        "interfaceDiffs": [],
        "floatingDiffs": [],
        "nodeStatuses": {},
        "edgeStatuses": {},
        "summary": {
            "addedInstances": 0,
            "removedInstances": 0,
            "modifiedInstances": 0,
            "addedNets": 0,
            "removedNets": 0,
            "modifiedNets": 0,
            "addedTopPorts": 0,
            "removedTopPorts": 0,
            "modifiedTopPorts": 0,
            "tieOffChanges": 0,
            "resolvedCrossings": 0,
            "newCrossings": 0,
            "introducedCrossings": 0,
            "totalChanges": 0,
        },
        "error": error_message,
    }


def _compute_arch_diff(filePath=None, gitRef="HEAD", text=None, bundleBuses=True, limit=12):
    effective_ref = (gitRef.strip() if isinstance(gitRef, str) else "") or "HEAD"
    if not filePath or not isinstance(filePath, str):
        return {
            "diff": _empty_arch_diff_error(
                effective_ref,
                "Save this draft to a Git-tracked .chip.yaml / .soc.yaml file before running Git Architecture Diff.",
            ),
            "gitRefs": [],
        }
    spec = Path(filePath)
    git_refs = _list_git_refs(filePath, limit=limit)["gitRefs"] if spec.is_file() else []
    if not spec.is_file():
        return {
            "diff": _empty_arch_diff_error(
                effective_ref,
                "Save this draft to disk inside a Git repository before running Git Architecture Diff.",
            ),
            "gitRefs": [],
        }
    try:
        loaded, _ = _baseline_loaded(spec, text, preview=False)
        analyze_spec(loaded)
        report = diff_spec_against_git_ref(spec, git_ref=effective_ref, head_project=loaded.project,
                                           head_domains=loaded.domain_report)
    except (ValueError, FileNotFoundError, OSError) as exc:
        return {
            "diff": _empty_arch_diff_error(effective_ref, str(exc)),
            "gitRefs": git_refs,
        }
    edges = None
    try:
        if loaded.rtl_render is None:
            finish_spec(loaded)
        edges = _state(loaded, bundleBuses)["edges"]
    except (ValueError, OSError):
        edges = None
    return {
        "diff": serialize_arch_diff(report, edges=edges),
        "gitRefs": git_refs,
    }


_METHODS = {
    "ping": _ping,
    "backend.capabilities": _capabilities,
    "workspace.inspectTargets": _inspect_targets,
    "workspace.scan": _scan,
    "project.load": _load,
    "project.updateText": _update,
    "project.openSmart": _open_smart,
    "project.prepareSaveAs": _prepare_save_as,
    "project.planStitch": _plan_stitch,
    "project.applyStitch": _apply_stitch,
    "project.previewInstance": _preview_instance,
    "project.previewRtlChanges": _preview_rtl_changes,
    "project.inspectHierarchy": _inspect_hierarchy,
    "project.insertSynchronizer": _insert_synchronizer,
    "project.updateBitSlice": _update_bit_slice,
    "project.traceCrossHierarchy": _trace_cross_hierarchy,
    "project.bubbleUpToTop": _bubble_up_to_top,
    "project.broadcastDft": _broadcast_dft,
    "project.getSignoffViews": _get_signoff_views,
    "project.promoteSubProject": _promote_sub_project,
    "project.addIp": _add_ip,
    "project.instantiateIp": _instantiate_ip,
    "project.updateInstance": _update_instance,
    "project.removeInstance": _remove_instance,
    "project.duplicateInstance": _duplicate_instance,
    "project.renameNet": _rename_net,
    "project.saveLayout": _save_layout,
    "project.clearLayout": _clear_layout,
    "project.saveRegions": _save_regions,
    "project.connectBus": _connect_bus_groups,
    "project.connectInterface": _connect_interface,
    "project.connect": _connect,
    "project.disconnect": _disconnect,
    "project.syncDiff": _sync_diff,
    "project.applySyncDiff": _apply_sync_diff,
    "project.surgicalPatch": _surgical_patch,
    "project.applySurgicalPatch": _apply_surgical_patch,
    "project.toggleInvert": _toggle_invert,
    "project.setConcat": _set_concat,
    "project.setTieOff": _set_tie_off,
    "project.setFloating": _set_floating,
    "project.promoteToTop": _promote_to_top,
    "project.renameTopPort": _rename_top_port,
    "project.removeTopPort": _remove_top_port,
    "project.syncFromWrapper": _sync_from_wrapper,
    "project.applyQuickFix": _quick_fix,
    "project.smartConnect": _smart_connect,
    "project.exportTable": _export_table,
    "project.importTable": _import_table,
    "project.generateWrapper": _generate,
    "project.runVerilator": _lint,
    "project.reverseImport": _reverse,
    "project.getTeamConventions": _get_team_conventions,
    "project.saveTeamConventions": _save_team_conventions,
    "project.importIpxact": _import_ipxact,
    "project.exportIpxact": _export_ipxact,
    "project.exportReviewPack": _export_review_pack,
    "project.exportSdcUpf": _export_sdc_upf,
    "project.exportPadWrapper": _export_pad_wrapper,
    "project.runSmokeSim": _run_smoke_sim,
    "project.computeArchDiff": _compute_arch_diff,
    "project.listGitRefs": _list_git_refs,
}


def _error(code, message, request_id=None, data=None):
    body = {"code": code, "message": message}
    if data is not None:
        body["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": body}


def _dispatch(request):
    if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)):
        return _error(-32600, "Invalid Request")
    request_id = request.get("id", _ABSENT)
    if request_id is not _ABSENT and request_id is not None and type(request_id) not in (str, int, float):
        return _error(-32600, "Invalid Request")
    try:
        method = _METHODS.get(request["method"])
        if method is None:
            raise _RpcError(-32601, "Method not found")
        params = request.get("params", {})
        try:
            if isinstance(params, dict):
                arguments = inspect.signature(method).bind(**params)
            elif isinstance(params, list):
                arguments = inspect.signature(method).bind(*params)
            else:
                raise TypeError("params must be an object or an array")
            result = method(*arguments.args, **arguments.kwargs)
        except ConnectionValidationError as error:
            raise _RpcError(-32602, str(error), {"reason": error.result.error_code}) from error
        except (ValueError, TypeError, AttributeError, OSError) as error:
            raise _RpcError(-32602, str(error)) from error
        response = {"jsonrpc": "2.0", "id": request_id, "result": result}
    except _RpcError as error:
        response = _error(error.code, str(error), request_id, error.data)
    except Exception:
        _LOG.exception("JSON-RPC method failed: %s", request["method"])
        response = _error(-32603, "Internal error", request_id)
    return None if request_id is _ABSENT else response


def _message(request):
    if isinstance(request, list):
        if not request:
            return _error(-32600, "Invalid Request")
        return [response for item in request if (response := _dispatch(item)) is not None] or None
    return _dispatch(request)


def _invalid_number(token):
    raise ValueError(f"Invalid JSON number: {token}")


def main():
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    output = sys.stdout

    def send(message):
        print(json.dumps(message, ensure_ascii=True), file=output, flush=True)

    token = _NOTIFY.set(lambda method, params: send({"jsonrpc": "2.0", "method": method, "params": params}))
    try:
        with contextlib.redirect_stdout(sys.stderr):
            for line in sys.stdin:
                try:
                    request = json.loads(line, parse_constant=_invalid_number)
                except (ValueError, RecursionError):
                    response = _error(-32700, "Parse error")
                else:
                    response = _message(request)
                if response is not None:
                    send(response)
    finally:
        _NOTIFY.reset(token)


if __name__ == "__main__":
    main()
