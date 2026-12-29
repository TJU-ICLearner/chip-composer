"""One-click Design Review Pack exporter (GitHub-Flavored Markdown + standalone HTML + SVG)."""

from __future__ import annotations

import html
import os
import shutil
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import Any, Literal

from rtl_studio.checker.cdc import CdcCrossing, DomainReport, analyze_domains
from rtl_studio.checker.clock_reset_tree import build_clock_reset_trees
from rtl_studio.checker.drc import DrcChecker, DrcFinding, DrcSeverity
from rtl_studio.checker.fsm import FsmInfo, extract_project_fsms
from rtl_studio.checker.power_domain import PowerDomainReport, analyze_power_domains
from rtl_studio.core.address_map import AddressMapReport, build_address_map_and_matrix
from rtl_studio.core.connection_engine import ConnectionIndex
from rtl_studio.core.io_pad_ring import IoPadRingReport, validate_pad_ring
from rtl_studio.core.models import (
    NetType,
    PortDirection,
    make_inst_ref,
    make_top_ref,
    parse_endpoint_ref,
)
from rtl_studio.core.bus_templates import recognize_interfaces_with_templates, resolve_bus_templates
from rtl_studio.core.naming import classify_timing, recognize_interfaces
from rtl_studio.core.project import INTENTIONAL_NC_REASON, Project
from rtl_studio.core.sv_interface import parse_interface_port
from rtl_studio.generator.sdc_upf import SdcUpfResult, build_sdc_upf
from rtl_studio.schematic.builder import build_schematic_graph
from rtl_studio.schematic.models import SchematicBlock, SchematicGraph, SchematicPin, SchematicWire

SignoffStatus = Literal["PASS", "WARNING", "BLOCKED"]

SEMANTIC_COLORS: dict[str, str] = {
    "clock": "#0284c7",
    "reset": "#dc2626",
    "bus_data": "#2563eb",
    "control_irq": "#d97706",
    "sv_interface": "#4f46e5",
    "general": "#475569",
}

_CONTROL_IRQ_RE = re.compile(
    r"(^|_)(irq|intr|interrupt|err|pslverr|fault|evt|event|en|enable|sel|cs|req|ack|valid|ready|penable|pwrite|psel|we|oe)(_|$)",
    re.IGNORECASE,
)
_BUS_HINT_TOKENS = frozenset(
    "apb ahb axi axi4 wishbone wb sram mem fifo dma stream axis ram ddr m0 m1 m2 paddr pwdata prdata haddr hwdata hrdata".split()
)
_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>\s*", re.IGNORECASE)
_SVG_XMLNS_RE = re.compile(r'\s+xmlns="http://www\.w3\.org/2000/svg"')


@dataclass
class ReviewPackOptions:
    """Configuration options for generating a Design Review Pack."""

    lang: Literal["en", "zh"] = "en"
    title: str | None = None
    author: str = ""
    revision: str = "v1.0"
    canvas_svg: str | None = None
    include_drc: bool = True
    include_cdc: bool = True
    generated_at: str | None = None


@dataclass
class ReviewPackResult:
    """Generated Design Review Pack artifacts and summary KPIs."""

    summary: dict[str, Any]
    markdown: str
    html: str
    svg: str


_I18N: dict[str, dict[str, str]] = {
    "en": {
        "default_title_suffix": "Design Review Pack",
        "html_lang": "en",
        "sec1_title": "1. Header & Executive Sign-Off KPIs",
        "sec2_title": "2. Architecture Block Diagram",
        "sec3_title": "3. Top-Level Pinout Table",
        "sec4_title": "4. IP Hierarchy & Instance Inventory",
        "sec5_title": "5. Interconnect, SV Interfaces, Tie Values & Intentional Float (NC) Matrix",
        "sec5_1_title": "5.1 SystemVerilog Interface Bindings",
        "sec5_2_title": "5.2 Tie Values",
        "sec5_3_title": "5.3 Intentional Floating (⊘ NC) Outputs",
        "sec6_title": "6. DRC / CDC / RDC Sign-Off Audit Table",
        "fsm_title": "FSM Static Audit",
        "fsm_state_var": "State variable",
        "fsm_reset_state": "Reset state",
        "fsm_states": "States",
        "fsm_transitions": "Transitions",
        "fsm_findings": "Findings",
        "fsm_empty": "No FSMs extracted.",
        "addr_title": "Address Space Map & Bus Interconnect Matrix",
        "addr_regions_title": "Address Regions",
        "addr_matrix_title": "Master × Slave Bus Interconnect Matrix",
        "addr_issues_title": "Address Map Findings",
        "col_addr_space": "Address Space",
        "col_bus": "Bus",
        "col_base_addr": "Base Address",
        "col_end_addr": "End Address",
        "col_size": "Size",
        "col_access": "Access",
        "col_via_bridge": "Via Bridge",
        "pwr_title": "Power Domain & Isolation/Level-Shifter Audit",
        "sdc_upf_title": "SDC / UPF Intent Summary",
        "pad_ring_title": "IO Pad Ring Pinout Summary",
        "intent_counts": "Clocks / Async groups / CDC exceptions",
        "power_intent_counts": "Power domains / Isolation / Level shifters",
        "validation": "Validation",
        "validation_clean": "No issues",
        "pad_package": "Package",
        "pad_side_counts": "Pads by side",
        "pwr_domains_title": "Power Domain Inventory",
        "pwr_crossings_title": "Cross-Domain Signal Audit",
        "col_domain": "Power Domain",
        "col_voltage": "Voltage (V)",
        "col_always_on": "Always-On",
        "col_instances": "Instances",
        "col_net": "Net",
        "col_src_dst": "Source → Destination",
        "col_pwr_domains": "Domain Crossing",
        "col_iso": "ISO",
        "col_ls": "LS",
        "pwr_protected": "Protected",
        "pwr_unprotected": "Unprotected",
        "pwr_not_required": "Protection not required",
        "yes": "Yes",
        "no": "No",
        "sec7_title": "7. Unconnected / Unmapped Port Checklist",
        "meta_top": "Top Module",
        "meta_lang": "HDL Language",
        "meta_rev": "Revision",
        "meta_author": "Author",
        "meta_generated": "Generated At",
        "meta_signoff": "Sign-Off Status",
        "partial_import": "This project was partially imported. Review omitted RTL before sign-off.",
        "kpi_instances": "IP Instances",
        "kpi_top_ports": "Top Ports",
        "kpi_nets": "Nets",
        "kpi_sv_if": "SV Interfaces",
        "kpi_ties": "Tie Values",
        "kpi_nc": "Intentional NC",
        "kpi_drc": "DRC Errors / Warnings",
        "kpi_cdc": "CDC Crossings",
        "kpi_rdc": "RDC Crossings",
        "col_metric": "Metric",
        "col_value": "Value",
        "col_port": "Port Name",
        "col_dir": "Direction",
        "col_width": "Width",
        "col_proto": "Protocol / Bus Group",
        "col_net_target": "Connected Net / Target",
        "col_clk_domain": "Clock Domain",
        "col_notes": "Notes",
        "col_inst": "Instance Name",
        "col_module": "Module Name",
        "col_params": "Parameter Overrides",
        "col_region": "Subsystem Region",
        "col_source_file": "Source File",
        "col_if_type": "Interface Type",
        "col_if_inst": "Instance Name",
        "col_master": "Master / Source",
        "col_slave": "Slave / Destination",
        "col_modports": "Modports",
        "col_endpoint": "Endpoint",
        "col_tie_value": "Tie Value",
        "col_status": "Status",
        "col_severity": "Severity",
        "col_code": "Code",
        "col_message": "Message",
        "col_endpoints_domains": "Endpoints / Clock Domains",
        "col_waiver": "Waiver Status",
        "status_nc": "⊘ NC · Intentional NC",
        "waiver_unwaived": "Unwaived",
        "waived_findings": "Waived findings",
        "waiver_waived": "Waived",
        "empty_top_ports": "No top-level ports defined.",
        "empty_instances": "No IP instances placed.",
        "empty_sv_if": "No SystemVerilog interface bindings.",
        "empty_ties": "No tie values configured.",
        "empty_nc": "No intentional floating (⊘ NC) outputs.",
        "empty_audit": "No DRC or CDC findings reported.",
        "empty_checklist": "All ports are connected, tied off, or marked Intentional NC.",
        "audit_disabled_note": "The detailed DRC and CDC findings are hidden. Sign-off status includes both checks.",
        "drc_disabled_note": "Detailed DRC findings are hidden. Sign-off status includes DRC.",
        "cdc_disabled_note": "Detailed CDC findings are hidden. Sign-off status includes CDC.",
        "diagram_alt": "Architecture Block Diagram",
        "diagram_summary": "Diagram Overview",
        "legend_clock": "Clock",
        "legend_reset": "Reset",
        "legend_bus": "Bus / Data",
        "legend_ctrl": "Control / IRQ",
        "legend_sv_if": "SV Interface",
        "legend_general": "General",
        "legend_tie": "Tie Value",
        "legend_nc": "⊘ NC",
        "svg_empty_msg": "No instances or top-level ports defined",
        "svg_top_inputs": "Top Inputs",
        "svg_top_inouts": "Top Inouts",
        "svg_top_outputs": "Top Outputs",
        "checklist_inst_in": "Unconnected instance input (no driver or tie value)",
        "checklist_inst_out": "Floating instance output (not connected and not marked Intentional NC)",
        "checklist_inst_inout": "Unconnected instance inout",
        "checklist_top_unused": "Unused top-level port",
        "footer_note": "Generated by Chip Composer Design Review Pack Exporter",
    },
    "zh": {
        "default_title_suffix": "设计评审包",
        "html_lang": "zh-CN",
        "sec1_title": "1. 文档头与签核关键指标 (KPI)",
        "sec2_title": "2. 架构框图",
        "sec3_title": "3. 顶层引脚表 (Top-Level Pinout)",
        "sec4_title": "4. IP 层次与实例清单",
        "sec5_title": "5. 互连、SV 接口、Tie 值与主动悬空 (NC) 矩阵",
        "sec5_1_title": "5.1 SystemVerilog 接口绑定",
        "sec5_2_title": "5.2 Tie 值配置",
        "sec5_3_title": "5.3 主动悬空 (⊘ NC) 输出",
        "sec6_title": "6. DRC / CDC / RDC 签核审计表",
        "fsm_title": "FSM 静态审计",
        "fsm_state_var": "状态变量",
        "fsm_reset_state": "复位状态",
        "fsm_states": "状态数",
        "fsm_transitions": "转换数",
        "fsm_findings": "检查结果",
        "fsm_empty": "未提取到 FSM。",
        "addr_title": "地址空间映射与总线互连矩阵",
        "addr_regions_title": "地址区间映射表",
        "addr_matrix_title": "Master × Slave 总线互连矩阵",
        "addr_issues_title": "地址空间检查项",
        "col_addr_space": "地址空间",
        "col_bus": "总线接口",
        "col_base_addr": "起始地址",
        "col_end_addr": "结束地址",
        "col_size": "空间大小",
        "col_access": "访问权限",
        "col_via_bridge": "经由桥接",
        "pwr_title": "电源域与隔离/电平转换 (ISO/LS) 审计",
        "sdc_upf_title": "SDC / UPF 意图摘要",
        "pad_ring_title": "IO Pad Ring 引脚分配摘要",
        "intent_counts": "时钟 / 异步组 / CDC 例外",
        "power_intent_counts": "电源域 / 隔离规则 / 电平转换规则",
        "validation": "校验",
        "validation_clean": "无问题",
        "pad_package": "封装",
        "pad_side_counts": "各侧引脚数",
        "pwr_domains_title": "电源域清单",
        "pwr_crossings_title": "跨电源域信号审计",
        "col_domain": "电源域",
        "col_voltage": "电压 (V)",
        "col_always_on": "常开 (AON)",
        "col_instances": "归属实例",
        "col_net": "线网",
        "col_src_dst": "源端 → 目标端",
        "col_pwr_domains": "跨域路径",
        "col_iso": "隔离 (ISO)",
        "col_ls": "电平转换 (LS)",
        "pwr_protected": "已保护",
        "pwr_unprotected": "未保护",
        "pwr_not_required": "无需保护",
        "yes": "是",
        "no": "否",
        "sec7_title": "7. 未连接 / 未映射端口核对清单",
        "meta_top": "顶层模块",
        "meta_lang": "HDL 语言",
        "meta_rev": "修订版本",
        "meta_author": "作者",
        "meta_generated": "生成时间",
        "meta_signoff": "签核状态",
        "partial_import": "此项目仅完成部分导入。签核前请审核未导入的 RTL。",
        "kpi_instances": "IP 实例数",
        "kpi_top_ports": "顶层端口",
        "kpi_nets": "线网 (Nets)",
        "kpi_sv_if": "SV 接口",
        "kpi_ties": "Tie 值",
        "kpi_nc": "主动悬空 (NC)",
        "kpi_drc": "DRC 错误 / 警告",
        "kpi_cdc": "CDC 跨时钟域",
        "kpi_rdc": "RDC 跨复位域",
        "col_metric": "指标",
        "col_value": "数值",
        "col_port": "端口名",
        "col_dir": "方向",
        "col_width": "位宽",
        "col_proto": "协议 / 总线组",
        "col_net_target": "连接线网 / 目标",
        "col_clk_domain": "时钟域",
        "col_notes": "说明",
        "col_inst": "实例名",
        "col_module": "模块名",
        "col_params": "参数覆盖",
        "col_region": "子系统区域",
        "col_source_file": "源文件",
        "col_if_type": "接口类型",
        "col_if_inst": "接口实例名",
        "col_master": "主端 / 源端",
        "col_slave": "从端 / 目标端",
        "col_modports": "Modport 角色",
        "col_endpoint": "端点",
        "col_tie_value": "Tie 值",
        "col_status": "状态",
        "col_severity": "严重级别",
        "col_code": "规则代码",
        "col_message": "详情描述",
        "col_endpoints_domains": "涉及端点 / 时钟域",
        "col_waiver": "豁免状态",
        "status_nc": "⊘ NC · Intentional NC (主动悬空)",
        "waiver_unwaived": "未豁免",
        "waived_findings": "已豁免检查结果",
        "waiver_waived": "已豁免",
        "empty_top_ports": "未定义顶层端口。",
        "empty_instances": "尚未例化 IP 实例。",
        "empty_sv_if": "无 SystemVerilog 接口绑定。",
        "empty_ties": "未配置 Tie 值。",
        "empty_nc": "无主动悬空 (⊘ NC) 输出。",
        "empty_audit": "未发现 DRC 或 CDC 问题。",
        "empty_checklist": "所有端口均已连接、配置 Tie 值或标记为 Intentional NC。",
        "audit_disabled_note": "已隐藏 DRC 与 CDC 详情。签核状态仍涵盖这两项检查。",
        "drc_disabled_note": "已隐藏 DRC 详情。签核状态仍涵盖 DRC。",
        "cdc_disabled_note": "已隐藏 CDC 详情。签核状态仍涵盖 CDC。",
        "diagram_alt": "架构框图",
        "diagram_summary": "架构概览",
        "legend_clock": "时钟",
        "legend_reset": "复位",
        "legend_bus": "总线 / 数据",
        "legend_ctrl": "控制 / 中断",
        "legend_sv_if": "SV 接口",
        "legend_general": "普通信号",
        "legend_tie": "Tie 值",
        "legend_nc": "⊘ NC",
        "svg_empty_msg": "尚未定义 IP 实例或顶层端口",
        "svg_top_inputs": "顶层输入",
        "svg_top_inouts": "顶层双向口",
        "svg_top_outputs": "顶层输出",
        "checklist_inst_in": "未连接的实例输入（无驱动且无 Tie 值）",
        "checklist_inst_out": "悬空的实例输出（未连接且未标记 Intentional NC）",
        "checklist_inst_inout": "未连接的实例双向端口",
        "checklist_top_unused": "未使用的顶层端口",
        "footer_note": "由 Chip Composer 设计评审包导出器自动生成",
    },
}


def _norm_lang(lang: str) -> Literal["en", "zh"]:
    return "zh" if str(lang).lower().startswith("zh") else "en"


def _esc_html(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _esc_md_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    return text.replace("|", r"\|")


def _esc_md_code(value: Any) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    if "`" in text:
        return f"`` {text} ``"
    return f"`{text}`"


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", name.strip())
    return cleaned.strip("._") or "top_wrapper"


def _format_width(port: Any) -> str:
    if port is None:
        return "-"
    port_range = getattr(port, "range", "")
    if port_range:
        return port_range
    width = getattr(port, "width", None)
    if width is None:
        return "?"
    if width > 1:
        return f"[{width - 1}:0]"
    return "[0:0]"


def _format_language(raw: str) -> str:
    token = (raw or "").strip().lower()
    return "SystemVerilog" if token in {"sv", "systemverilog"} else "Verilog"


def _format_source_file(project: Project, source_file: str) -> str:
    if not source_file:
        return "-"
    src_path = Path(source_file)
    if project.path is not None:
        try:
            return src_path.resolve().relative_to(project.path.parent.resolve()).as_posix()
        except (OSError, ValueError):
            pass
    return src_path.name if src_path.is_absolute() else source_file


@dataclass(frozen=True)
class _TopPortRow:
    port_name: str
    direction: str
    width: str
    protocol: str
    connected_to: str
    clock_domain: str
    notes: str


@dataclass(frozen=True)
class _InstanceRow:
    instance_name: str
    module_name: str
    parameter_overrides: str
    clock_domain: str
    subsystem_region: str
    source_file: str
    status: str


@dataclass(frozen=True)
class _InterfaceRow:
    interface_type: str
    instance_name: str
    source: str
    destination: str
    modports: str


@dataclass(frozen=True)
class _TieRow:
    endpoint: str
    width: str
    tie_value: str


@dataclass(frozen=True)
class _NcRow:
    endpoint: str
    width: str
    status: str


@dataclass(frozen=True)
class _AuditRow:
    severity: str
    original_severity: str
    code: str
    message: str
    endpoints_domains: str
    waiver_status: str


@dataclass(frozen=True)
class _ChecklistItem:
    endpoint: str
    direction: str
    width: str
    reason: str


@dataclass
class _ReviewFacts:
    lang: Literal["en", "zh"]
    strings: dict[str, str]
    top_module: str
    safe_top_module: str
    title: str
    author: str
    revision: str
    generated_at: str
    language_label: str
    signoff_status: SignoffStatus
    include_drc: bool
    include_cdc: bool
    summary: dict[str, Any]
    top_port_rows: list[_TopPortRow]
    instance_rows: list[_InstanceRow]
    interface_rows: list[_InterfaceRow]
    tie_rows: list[_TieRow]
    nc_rows: list[_NcRow]
    audit_rows: list[_AuditRow]
    fsms: list[FsmInfo]
    checklist_items: list[_ChecklistItem]
    instance_domains: dict[str, list[str]]
    regions: list[dict[str, Any]]
    nc_endpoints: set[str]
    endpoint_protocols: dict[str, str]
    address_map_report: AddressMapReport
    power_report: PowerDomainReport
    intent: SdcUpfResult
    pad_ring: IoPadRingReport


def _extract_regions(project: Project) -> list[dict[str, Any]]:
    raw = getattr(project, "regions", None)
    if not raw and isinstance(project.settings.gui_state, dict):
        raw = project.settings.gui_state.get("regions")
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        rid = str(entry.get("id") or "").strip()
        label = str(entry.get("label") or rid).strip()
        nodes = entry.get("nodes") if "nodes" in entry else entry.get("nodeIds")
        if not label or not isinstance(nodes, list):
            continue
        clean_nodes = [str(n) for n in nodes if isinstance(n, str) and n.strip()]
        if clean_nodes:
            result.append({"id": rid or label, "label": label, "nodes": clean_nodes})
    return result



def _endpoint_protocol_map(project: Project, index: ConnectionIndex) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for group in recognize_interfaces_with_templates(index.ports, resolve_bus_templates(project)):
        proto_label = group.protocol.upper()
        prefix = group.prefix.rstrip("_")
        label = f"{proto_label} ({prefix})" if prefix else proto_label
        for member in group.members:
            mapping[member.endpoint] = label
    for ref, port in index.ports.items():
        if ref in mapping:
            continue
        iface = parse_interface_port(port)
        if iface is not None:
            iface_type, modport = iface
            mapping[ref] = f"SV:{iface_type}.{modport}" if modport else f"SV:{iface_type}"
            continue
        timing = classify_timing(port.port_name)
        if timing is not None:
            mapping[ref] = "Clock" if timing.kind == "clock" else "Reset"
    return mapping


def _collect_facts(project: Project, options: ReviewPackOptions) -> _ReviewFacts:
    lang = _norm_lang(options.lang)
    t = _I18N[lang]
    top_module = project.settings.top_module_name or project.project_name or "top_wrapper"
    safe_top = _safe_filename(top_module)
    title = options.title or f"{top_module} — Chip Composer {t['default_title_suffix']}"
    generated_at = (
        options.generated_at
        if options.generated_at is not None
        else datetime.now(timezone.utc).date().isoformat()
    )
    language_label = _format_language(project.settings.wrapper_language)

    all_domains = analyze_domains(project)
    all_findings = DrcChecker.run(project, domains=all_domains).findings
    crossing_rules = {"CDC_CROSSING", "CDC_PLANNED", "RDC_CROSSING"}
    findings = [
        finding for finding in all_findings
        if (options.include_cdc if finding.rule_id in crossing_rules else options.include_drc)
    ]
    domain_report = all_domains if options.include_cdc else DomainReport()
    cdc_crossings = domain_report.cdc_crossings
    instance_domains = domain_report.instance_clock_domains

    nc_endpoints = project.intentional_float_endpoints()
    regions = _extract_regions(project)
    node_to_region: dict[str, str] = {}
    for region in regions:
        for node_id in region["nodes"]:
            node_to_region.setdefault(node_id, region["label"])

    index = ConnectionIndex(project)
    endpoint_protocols = _endpoint_protocol_map(project, index)

    # Connectivity lookup for tables and unconnected port checklist
    destinations: set[str] = set(project.concats)
    conn_sources: set[str] = set()
    concat_sources: set[str] = {ref for binding in project.concats.values() for ref in binding.sources}
    iface_refs: set[str] = set()
    inout_connected: set[str] = set()
    driver_nets: dict[str, list[Any]] = defaultdict(list)
    endpoint_nets: dict[str, list[str]] = defaultdict(list)
    endpoint_peers: dict[str, list[str]] = defaultdict(list)

    for net in project.nets.values():
        if net.net_type == NetType.INOUT:
            members = list(dict.fromkeys(net.inout_members))
            if len(members) >= 2:
                inout_connected.update(members)
            for ref in members:
                endpoint_nets[ref].append(net.net_name)
                for other in members:
                    if other != ref:
                        endpoint_peers[ref].append(other)
        else:
            if net.driver:
                driver_nets[net.driver].append(net)
                endpoint_nets[net.driver].append(net.net_name)
            for sink in dict.fromkeys(net.sinks):
                endpoint_nets[sink].append(net.net_name)

    for conn in project.connections.values():
        destinations.add(conn.destination)
        conn_sources.add(conn.source)
        endpoint_peers[conn.source].append(conn.destination)
        endpoint_peers[conn.destination].append(conn.source)
        net = project.nets.get(conn.net_id)
        if net is not None and net.net_type == NetType.INOUT:
            inout_connected.update((conn.source, conn.destination))

    for binding in project.concats.values():
        for src in binding.sources:
            endpoint_peers[src].append(binding.target)
            endpoint_peers[binding.target].append(src)

    for ib in project.interface_bindings.values():
        iface_refs.update((ib.source, ib.destination))
        endpoint_nets[ib.source].append(ib.instance_name)
        endpoint_nets[ib.destination].append(ib.instance_name)
        endpoint_peers[ib.source].append(ib.destination)
        endpoint_peers[ib.destination].append(ib.source)

    # Top-level pinout rows
    top_ports_sorted = sorted(project.top_ports.values(), key=lambda p: (p.order, p.port_name))
    top_port_rows: list[_TopPortRow] = []
    for port in top_ports_sorted:
        ref = make_top_ref(port.port_name)
        nets = list(dict.fromkeys(endpoint_nets.get(ref, ())))
        peers = list(dict.fromkeys(endpoint_peers.get(ref, ())))
        if nets and peers:
            if port.direction == PortDirection.INPUT:
                conn_str = f"{', '.join(nets)} -> {', '.join(peers)}"
            elif port.direction == PortDirection.INOUT:
                conn_str = f"{', '.join(nets)} ↔ {', '.join(peers)}"
            else:
                conn_str = f"{', '.join(peers)} -> {', '.join(nets)}"
        elif peers:
            conn_str = ", ".join(peers)
        elif nets:
            conn_str = ", ".join(nets)
        else:
            conn_str = "-"

        # Infer top port clock domain
        clk_domains: list[str] = []
        timing = classify_timing(port.port_name)
        if timing is not None and timing.kind == "clock":
            clk_domains.append(port.port_name)
        else:
            for peer in peers:
                try:
                    is_top, owner, _ = parse_endpoint_ref(peer)
                except ValueError:
                    continue
                if not is_top:
                    for dom in instance_domains.get(owner, ()):
                        if dom not in clk_domains:
                            clk_domains.append(dom)
        top_port_rows.append(
            _TopPortRow(
                port_name=port.port_name,
                direction=str(port.direction),
                width=_format_width(port),
                protocol=endpoint_protocols.get(ref, "-"),
                connected_to=conn_str,
                clock_domain=", ".join(clk_domains) if clk_domains else "-",
                notes=port.description or "-",
            )
        )

    # Instance inventory rows
    instance_rows: list[_InstanceRow] = []
    for inst in project.instances.values():
        module = project.modules.get(inst.module_name)
        params_str = (
            ", ".join(f"{k}={v}" for k, v in inst.parameter_overrides.items())
            if inst.parameter_overrides
            else "-"
        )
        domains = instance_domains.get(inst.instance_name, [])
        src_file = _format_source_file(project, module.source_file if module else "")
        instance_rows.append(
            _InstanceRow(
                instance_name=inst.instance_name,
                module_name=inst.module_name,
                parameter_overrides=params_str,
                clock_domain=", ".join(domains) if domains else "-",
                subsystem_region=node_to_region.get(inst.instance_name, "-"),
                source_file=src_file,
                status=str(inst.status),
            )
        )

    # SV Interface bindings rows
    interface_rows: list[_InterfaceRow] = []
    for ib in project.interface_bindings.values():
        src_mp = ib.source_modport or "-"
        dst_mp = ib.destination_modport or "-"
        modports = f"{src_mp} ↔ {dst_mp}" if (ib.source_modport or ib.destination_modport) else "-"
        interface_rows.append(
            _InterfaceRow(
                interface_type=ib.interface_type,
                instance_name=ib.instance_name,
                source=ib.source,
                destination=ib.destination,
                modports=modports,
            )
        )

    # Tie values rows
    tie_rows: list[_TieRow] = [
        _TieRow(endpoint=ref, width=_format_width(project.get_endpoint(ref)), tie_value=val)
        for ref, val in sorted(project.tie_offs.items())
    ]

    # Intentional NC rows
    nc_rows: list[_NcRow] = [
        _NcRow(endpoint=ref, width=_format_width(project.get_endpoint(ref)), status=t["status_nc"])
        for ref in sorted(nc_endpoints)
    ]

    # DRC & CDC audit rows
    cdc_by_target: dict[tuple[str, str], list[CdcCrossing]] = defaultdict(list)
    for crossing in cdc_crossings:
        cdc_by_target[(crossing.target_endpoint, crossing.net_id)].append(crossing)

    audit_rows: list[_AuditRow] = []
    consumed_cdc: dict[tuple[str, str], int] = defaultdict(int)
    for finding in findings:
        ep_info = finding.endpoint or finding.instance or finding.net or "-"
        if finding.rule_id in ("CDC_CROSSING", "CDC_PLANNED"):
            key = (finding.endpoint, finding.net_id)
            matches = cdc_by_target.get(key, [])
            idx = consumed_cdc[key]
            if idx < len(matches):
                c = matches[idx]
                consumed_cdc[key] = idx + 1
                ep_info = f"{c.source_endpoint} → {c.target_endpoint} ({c.source_domain} → {c.target_domain})"
        elif finding.instance and finding.instance in instance_domains and instance_domains[finding.instance]:
            ep_info = f"{ep_info} ({', '.join(instance_domains[finding.instance])})"

        orig_sev = finding.original_severity.name if finding.original_severity is not None else ""
        if finding.rule_id == "CDC_PLANNED" or (
            finding.rule_id == "RDC_CROSSING" and finding.severity == DrcSeverity.INFO
        ):
            orig_sev = "Planned"
        if finding.severity == DrcSeverity.WAIVED:
            reason = finding.waiver_reason or INTENTIONAL_NC_REASON
            waiver_status = f"{t['waiver_waived']}: {reason}"
        elif finding.severity == DrcSeverity.INFO:
            waiver_status = "-"
        else:
            waiver_status = t["waiver_unwaived"]

        audit_rows.append(
            _AuditRow(
                severity=finding.severity.name,
                original_severity=orig_sev,
                code=finding.rule_id,
                message=finding.description,
                endpoints_domains=ep_info,
                waiver_status=waiver_status,
            )
        )

    # Section 7: Unconnected / Unmapped Port Checklist (non-tied, non-NC)
    checklist_items: list[_ChecklistItem] = []
    source_glue = project.source_glue_inputs.keys() | project.source_glue_outputs.keys()
    for inst in project.instances.values():
        for port in sorted(inst.resolved_ports, key=lambda p: (p.declaration_order, p.port_name)):
            ref = make_inst_ref(inst.instance_name, port.port_name)
            if ref in iface_refs or ref in source_glue:
                continue
            if port.direction == PortDirection.INPUT:
                if ref not in destinations and ref not in project.tie_offs:
                    checklist_items.append(
                        _ChecklistItem(ref, "INPUT", _format_width(port), t["checklist_inst_in"])
                    )
            elif port.direction == PortDirection.OUTPUT:
                has_driver_sink = any(net.sinks for net in driver_nets.get(ref, ()))
                connected_out = has_driver_sink or ref in conn_sources or ref in concat_sources
                if not connected_out and ref not in nc_endpoints:
                    checklist_items.append(
                        _ChecklistItem(ref, "OUTPUT", _format_width(port), t["checklist_inst_out"])
                    )
            elif port.direction == PortDirection.INOUT:
                if ref not in inout_connected:
                    checklist_items.append(
                        _ChecklistItem(ref, "INOUT", _format_width(port), t["checklist_inst_inout"])
                    )

    for port in top_ports_sorted:
        ref = make_top_ref(port.port_name)
        if ref in iface_refs or ref in source_glue:
            continue
        if port.direction == PortDirection.INPUT:
            used = ref in concat_sources or ref in conn_sources or any(net.sinks for net in driver_nets.get(ref, ()))
        elif port.direction == PortDirection.OUTPUT:
            used = ref in destinations
        else:
            used = ref in inout_connected
        if not used:
            checklist_items.append(
                _ChecklistItem(ref, f"TOP {port.direction}", _format_width(port), t["checklist_top_unused"])
            )

    # KPI summary & sign-off status
    drc_errors = sum(1 for f in findings if f.severity == DrcSeverity.ERROR)
    drc_warnings = sum(1 for f in findings if f.severity == DrcSeverity.WARNING)
    drc_infos = sum(1 for f in findings if f.severity == DrcSeverity.INFO)
    drc_waived = sum(1 for f in findings if f.severity == DrcSeverity.WAIVED)
    cdc_unwaived = 0
    for crossing in cdc_crossings:
        _, inst_name, port_name = parse_endpoint_ref(crossing.target_endpoint)
        if (crossing.classification == "unplanned"
                and project.find_waiver(crossing.rule_id, inst_name, port_name) is None):
            cdc_unwaived += 1
    rdc_unwaived = sum(crossing.classification == "unplanned" and not crossing.waived
                       for crossing in domain_report.rdc_crossings)

    top_in = sum(1 for p in top_ports_sorted if p.direction == PortDirection.INPUT)
    top_out = sum(1 for p in top_ports_sorted if p.direction == PortDirection.OUTPUT)
    top_inout = sum(1 for p in top_ports_sorted if p.direction == PortDirection.INOUT)

    address_map_report = build_address_map_and_matrix(project)
    power_report = analyze_power_domains(project)

    pad_ring = validate_pad_ring(project, project.io_pad_ring)
    timing_issues = build_clock_reset_trees(project).issues
    fsms = [fsm for module_fsms in extract_project_fsms(project).values() for fsm in module_fsms]
    partial_import = bool(getattr(project, "partial_import", False)) or not getattr(project, "lossless", True)
    for issue in timing_issues:
        audit_rows.append(_AuditRow(issue.severity, "", issue.code, issue.message, ", ".join(issue.endpoints), "-"))
    if partial_import:
        audit_rows.append(_AuditRow("WARNING", "", "PARTIAL_IMPORT", t["partial_import"], "-", "-"))

    severities = {finding.severity.name for finding in all_findings}
    severities.update(issue.severity for issue in [*address_map_report.issues, *pad_ring.issues, *timing_issues])
    severities.update(issue.severity for fsm in fsms for issue in fsm.issues)
    if power_report.summary["unprotected"] or partial_import:
        severities.add("WARNING")
    signoff_status: SignoffStatus = (
        "BLOCKED" if "ERROR" in severities else "WARNING" if "WARNING" in severities else "PASS"
    )

    summary: dict[str, Any] = {
        "top_module": top_module,
        "language": language_label,
        "revision": options.revision,
        "author": options.author,
        "generated_at": generated_at,
        "signoff_status": signoff_status,
        "partial_import": partial_import,
        "instance_count": len(project.instances),
        "top_port_count": len(top_ports_sorted),
        "top_inputs": top_in,
        "top_outputs": top_out,
        "top_inouts": top_inout,
        "net_count": len(project.nets),
        "connection_count": len(project.connections),
        "sv_interface_count": len(project.interface_bindings),
        "tie_off_count": len(project.tie_offs),
        "intentional_nc_count": len(nc_endpoints),
        "drc_errors": drc_errors,
        "drc_warnings": drc_warnings,
        "drc_infos": drc_infos,
        "drc_waived": drc_waived,
        "cdc_crossings": len(cdc_crossings),
        "cdc_unwaived": cdc_unwaived,
        "rdc_crossings": len(domain_report.rdc_crossings),
        "rdc_unwaived": rdc_unwaived,
        "unconnected_count": len(checklist_items),
        "address_region_count": len(address_map_report.regions),
        "bus_matrix_count": len(address_map_report.matrix),
        "power_domain_count": len(power_report.domains),
        "power_crossing_count": len(power_report.crossings),
        "power_unprotected_count": power_report.summary.get("unprotected", 0),
    }

    return _ReviewFacts(
        lang=lang,
        strings=t,
        top_module=top_module,
        safe_top_module=safe_top,
        title=title,
        author=options.author,
        revision=options.revision,
        generated_at=generated_at,
        language_label=language_label,
        signoff_status=signoff_status,
        include_drc=options.include_drc,
        include_cdc=options.include_cdc,
        summary=summary,
        top_port_rows=top_port_rows,
        instance_rows=instance_rows,
        interface_rows=interface_rows,
        tie_rows=tie_rows,
        nc_rows=nc_rows,
        audit_rows=audit_rows,
        fsms=fsms,
        checklist_items=checklist_items,
        instance_domains=instance_domains,
        regions=regions,
        nc_endpoints=nc_endpoints,
        endpoint_protocols=endpoint_protocols,
        address_map_report=address_map_report,
        power_report=power_report,
        intent=build_sdc_upf(project),
        pad_ring=pad_ring,
    )


def _classify_wire_category(
    project: Project,
    wire: SchematicWire,
    endpoint_protocols: dict[str, str],
) -> str:
    refs = (wire.source, wire.destination)
    for ref in refs:
        port = project.get_endpoint(ref)
        if port is not None and parse_interface_port(port) is not None:
            return "sv_interface"
    names = [wire.net_name, *wire.bundle_nets]
    for ref in refs:
        try:
            names.append(parse_endpoint_ref(ref)[2])
        except ValueError:
            pass
    for name in names:
        timing = classify_timing(name)
        if timing is not None and timing.kind == "clock":
            return "clock"
    for name in names:
        timing = classify_timing(name)
        if timing is not None and timing.kind == "reset":
            return "reset"
    if wire.is_bundle:
        return "bus_data"
    if any(_CONTROL_IRQ_RE.search(name) for name in names if name):
        return "control_irq"
    for ref in refs:
        proto = endpoint_protocols.get(ref, "")
        if proto and proto not in {"Clock", "Reset"}:
            return "bus_data"
    tokens = {tok for name in names for tok in name.lower().split("_") if tok}
    if not tokens.isdisjoint(_BUS_HINT_TOKENS):
        return "bus_data"
    for ref in refs:
        port = project.get_endpoint(ref)
        if port is not None and port.width is not None and port.width > 1:
            return "bus_data"
    return "general"


def _truncate(text: str, max_len: int) -> str:
    return text if len(text) <= max_len else f"{text[:max_len - 1]}…"


def _svg_polyline_path(points: list[tuple[float, float]]) -> str:
    if not points:
        return ""
    head = f"M {points[0][0]:.1f} {points[0][1]:.1f}"
    tail = " ".join(f"L {x:.1f} {y:.1f}" for x, y in points[1:])
    return f"{head} {tail}" if tail else head


def _orthogonal_points(src: SchematicPin, dst: SchematicPin, offset: float = 0.0) -> list[tuple[float, float]]:
    sx, sy = src.x, src.y
    dx, dy = dst.x, dst.y
    mid_x = (sx + dx) / 2.0 + offset
    if abs(sy - dy) < 1.0:
        return [(sx, sy), (dx, dy)]
    return [(sx, sy), (mid_x, sy), (mid_x, dy), (dx, dy)]


def _build_fallback_svg(project: Project, facts: _ReviewFacts) -> str:
    """Render a deterministic, solid-wire Light-mode SVG architecture block diagram."""
    t = facts.strings
    graph: SchematicGraph = build_schematic_graph(project, bundle_buses=True)
    header_h = 58.0
    legend_h = 56.0
    side_pad = 96.0
    top_pad = 24.0
    bottom_pad = 24.0

    if not graph.blocks:
        w, h = 760.0, 220.0
        parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w:.0f} {h:.0f}" '
            f'width="{w:.0f}" height="{h:.0f}" role="img" aria-label="{_esc_html(facts.top_module)}">',
            f'<rect x="0" y="0" width="{w:.0f}" height="{h:.0f}" fill="#ffffff" rx="10" stroke="#e2e8f0" stroke-width="1"/>',
            f'<rect x="0" y="0" width="{w:.0f}" height="{header_h:.0f}" fill="#f8fafc" rx="10"/>',
            f'<line x1="0" y1="{header_h:.0f}" x2="{w:.0f}" y2="{header_h:.0f}" stroke="#e2e8f0" stroke-width="1"/>',
            f'<text x="24" y="36" font-family="ui-sans-serif, system-ui, sans-serif" font-size="16" font-weight="700" fill="#0f172a">'
            f'{_esc_html(facts.top_module)} — {_esc_html(t["diagram_alt"])}</text>',
            f'<text x="{w / 2:.1f}" y="{header_h + 52:.1f}" text-anchor="middle" '
            f'font-family="ui-sans-serif, system-ui, sans-serif" font-size="14" fill="#64748b">'
            f'{_esc_html(t["svg_empty_msg"])}</text>',
        ]
        parts.extend(_render_svg_legend(w, h - legend_h, legend_h, t))
        parts.append("</svg>")
        return "\n".join(parts)

    min_x = min(b.x for b in graph.blocks)
    min_y = min(b.y for b in graph.blocks)
    max_x = max(b.x + b.width for b in graph.blocks)
    max_y = max(b.y + b.height for b in graph.blocks)
    for wire in graph.wires:
        for px, py in wire.points:
            min_x = min(min_x, px)
            min_y = min(min_y, py)
            max_x = max(max_x, px)
            max_y = max(max_y, py)

    shift_x = side_pad - min_x
    shift_y = header_h + top_pad - min_y
    canvas_w = max(860.0, (max_x - min_x) + 2.0 * side_pad)
    body_h = (max_y - min_y) + top_pad + bottom_pad
    canvas_h = header_h + body_h + legend_h

    blocks_by_id: dict[str, SchematicBlock] = {b.block_id: b for b in graph.blocks}

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {canvas_w:.0f} {canvas_h:.0f}" '
        f'width="{canvas_w:.0f}" height="{canvas_h:.0f}" role="img" aria-label="{_esc_html(facts.top_module)}">',
        '<defs>',
        '<style>'
        '.hdr-title{font-family:ui-sans-serif,system-ui,-apple-system,sans-serif;font-size:16px;font-weight:700;fill:#0f172a}'
        '.hdr-sub{font-family:ui-sans-serif,system-ui,-apple-system,sans-serif;font-size:12px;fill:#475569}'
        '.blk-title{font-family:ui-sans-serif,system-ui,-apple-system,sans-serif;font-size:13px;font-weight:700;fill:#0f172a}'
        '.blk-sub{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:10.5px;fill:#475569}'
        '.pin-lbl{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:10.5px;fill:#1e293b}'
        '.wire-lbl{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:9.5px;font-weight:600;fill:#334155}'
        '.badge-txt{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:9.5px;font-weight:700}'
        '.reg-lbl{font-family:ui-sans-serif,system-ui,-apple-system,sans-serif;font-size:11px;font-weight:600;fill:#475569}'
        '.leg-txt{font-family:ui-sans-serif,system-ui,-apple-system,sans-serif;font-size:11px;fill:#334155}'
        '</style>',
        '</defs>',
        f'<rect x="0" y="0" width="{canvas_w:.0f}" height="{canvas_h:.0f}" fill="#ffffff" rx="10" stroke="#e2e8f0" stroke-width="1"/>',
        f'<rect x="0" y="0" width="{canvas_w:.0f}" height="{header_h:.0f}" fill="#f8fafc" rx="10"/>',
        f'<line x1="0" y1="{header_h:.0f}" x2="{canvas_w:.0f}" y2="{header_h:.0f}" stroke="#e2e8f0" stroke-width="1"/>',
        f'<text x="24" y="28" class="hdr-title">{_esc_html(facts.top_module)} — {_esc_html(t["diagram_alt"])}</text>',
        f'<text x="24" y="46" class="hdr-sub">'
        f'{facts.summary["instance_count"]} {_esc_html(t["kpi_instances"])} · '
        f'{facts.summary["top_port_count"]} {_esc_html(t["kpi_top_ports"])} · '
        f'{facts.summary["net_count"]} {_esc_html(t["kpi_nets"])} · '
        f'{facts.summary["sv_interface_count"]} {_esc_html(t["kpi_sv_if"])}</text>',
    ]

    # Subsystem region frames (solid subtle borders, ZERO dashed lines)
    for region in facts.regions:
        member_blocks = [blocks_by_id[n] for n in region["nodes"] if n in blocks_by_id]
        if not member_blocks:
            continue
        rx0 = min(b.x for b in member_blocks) + shift_x - 14.0
        ry0 = min(b.y for b in member_blocks) + shift_y - 26.0
        rx1 = max(b.x + b.width for b in member_blocks) + shift_x + 14.0
        ry1 = max(b.y + b.height for b in member_blocks) + shift_y + 14.0
        parts.append(
            f'<rect x="{rx0:.1f}" y="{ry0:.1f}" width="{rx1 - rx0:.1f}" height="{ry1 - ry0:.1f}" '
            f'rx="10" fill="#f8fafc" stroke="#cbd5e1" stroke-width="1.2"/>'
        )
        parts.append(
            f'<text x="{rx0 + 10:.1f}" y="{ry0 + 16:.1f}" class="reg-lbl">{_esc_html(region["label"])}</text>'
        )

    # Layer 1: Signal wires (SOLID semantic colors only — NEVER stroke-dasharray!)
    parts.append('<g class="wires">')
    for wire in graph.wires:
        pts = [(x + shift_x, y + shift_y) for x, y in wire.points]
        if len(pts) < 2:
            src_pin = graph.pins_by_endpoint.get(wire.source)
            dst_pin = graph.pins_by_endpoint.get(wire.destination)
            if src_pin and dst_pin:
                raw_pts = _orthogonal_points(src_pin, dst_pin)
                pts = [(x + shift_x, y + shift_y) for x, y in raw_pts]
            else:
                continue
        cat = _classify_wire_category(project, wire, facts.endpoint_protocols)
        color = SEMANTIC_COLORS[cat]
        stroke_w = "2.6" if wire.is_bundle else ("2.2" if cat in {"clock", "reset", "bus_data", "sv_interface"} else "1.6")
        d = _svg_polyline_path(pts)
        parts.append(
            f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{stroke_w}" '
            f'stroke-linecap="round" stroke-linejoin="round" data-wire-kind="{cat}"/>'
        )
        if wire.is_bundle and wire.mapping_label and len(pts) >= 2:
            mid = pts[len(pts) // 2]
            lbl = _truncate(wire.mapping_label, 22)
            bw = max(44.0, len(lbl) * 6.0 + 10.0)
            parts.append(
                f'<rect x="{mid[0] - bw / 2:.1f}" y="{mid[1] - 9:.1f}" width="{bw:.1f}" height="16" '
                f'rx="4" fill="#ffffff" stroke="{color}" stroke-width="1"/>'
            )
            parts.append(
                f'<text x="{mid[0]:.1f}" y="{mid[1] + 2.5:.1f}" text-anchor="middle" '
                f'class="wire-lbl" fill="{color}">{_esc_html(lbl)}</text>'
            )

    # Explicit SV Interface bindings (solid #4f46e5)
    for idx, ib in enumerate(project.interface_bindings.values()):
        src_pin = graph.pins_by_endpoint.get(ib.source)
        dst_pin = graph.pins_by_endpoint.get(ib.destination)
        if not src_pin or not dst_pin:
            continue
        raw_pts = _orthogonal_points(src_pin, dst_pin, offset=(idx % 5 - 2) * 8.0)
        pts = [(x + shift_x, y + shift_y) for x, y in raw_pts]
        d = _svg_polyline_path(pts)
        color = SEMANTIC_COLORS["sv_interface"]
        parts.append(
            f'<path d="{d}" fill="none" stroke="{color}" stroke-width="2.8" '
            f'stroke-linecap="round" stroke-linejoin="round" data-wire-kind="sv_interface"/>'
        )
        mid = pts[len(pts) // 2]
        lbl = _truncate(f"{ib.interface_type} ({ib.instance_name})", 26)
        bw = max(56.0, len(lbl) * 6.0 + 12.0)
        parts.append(
            f'<rect x="{mid[0] - bw / 2:.1f}" y="{mid[1] - 9:.1f}" width="{bw:.1f}" height="16" '
            f'rx="4" fill="#eef2ff" stroke="{color}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{mid[0]:.1f}" y="{mid[1] + 2.5:.1f}" text-anchor="middle" '
            f'class="wire-lbl" fill="{color}">{_esc_html(lbl)}</text>'
        )

    # Concatenation wires (if not represented in graph.wires)
    existing_pairs = {(w.source, w.destination) for w in graph.wires}
    for binding in project.concats.values():
        dst_pin = graph.pins_by_endpoint.get(binding.target)
        if not dst_pin:
            continue
        for idx, src_ref in enumerate(binding.sources):
            if (src_ref, binding.target) in existing_pairs:
                continue
            src_pin = graph.pins_by_endpoint.get(src_ref)
            if not src_pin:
                continue
            raw_pts = _orthogonal_points(src_pin, dst_pin, offset=(idx % 4 - 1.5) * 6.0)
            pts = [(x + shift_x, y + shift_y) for x, y in raw_pts]
            color = SEMANTIC_COLORS["bus_data"]
            parts.append(
                f'<path d="{_svg_polyline_path(pts)}" fill="none" stroke="{color}" stroke-width="1.8" '
                f'stroke-linecap="round" stroke-linejoin="round" data-wire-kind="bus_data"/>'
            )
    parts.append('</g>')

    # Layer 2: Blocks (Top Inputs, IP Cards, Top Outputs) + Pins + Tie/NC badges
    parts.append('<g class="blocks">')
    for block in graph.blocks:
        bx = block.x + shift_x
        by = block.y + shift_y
        bw = block.width
        bh = block.height
        if block.kind in {"TOP_INPUT", "TOP_INOUT"}:
            hdr_fill, accent, border = "#eff6ff", "#0284c7", "#93c5fd"
            display_title = t["svg_top_inputs"] if block.kind == "TOP_INPUT" else t["svg_top_inouts"]
        elif block.kind == "TOP_OUTPUT":
            hdr_fill, accent, border = "#ecfdf5", "#059669", "#6ee7b7"
            display_title = t["svg_top_outputs"]
        else:
            hdr_fill = "#fef2f2" if block.is_error else "#f1f5f9"
            accent = "#dc2626" if block.is_error else "#2563eb"
            border = "#fca5a5" if block.is_error else "#cbd5e1"
            display_title = block.title

        subtitle = block.subtitle
        if block.kind == "INSTANCE":
            doms = facts.instance_domains.get(block.block_id, [])
            if doms:
                subtitle = f"{block.subtitle} · {', '.join(doms)}"

        parts.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bw:.1f}" height="{bh:.1f}" '
            f'rx="8" fill="#ffffff" stroke="{border}" stroke-width="1.4"/>'
        )
        parts.append(
            f'<rect x="{bx + 0.7:.1f}" y="{by + 0.7:.1f}" width="{bw - 1.4:.1f}" height="44" '
            f'rx="7" fill="{hdr_fill}"/>'
        )
        parts.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="4" height="44" rx="2" fill="{accent}"/>'
        )
        parts.append(
            f'<line x1="{bx:.1f}" y1="{by + 45:.1f}" x2="{bx + bw:.1f}" y2="{by + 45:.1f}" '
            f'stroke="{border}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{bx + 12:.1f}" y="{by + 20:.1f}" class="blk-title">{_esc_html(_truncate(display_title, 28))}</text>'
        )
        parts.append(
            f'<text x="{bx + 12:.1f}" y="{by + 36:.1f}" class="blk-sub">{_esc_html(_truncate(subtitle, 34))}</text>'
        )

        # Pins & Tie/NC flags
        for pin in block.pins:
            px = pin.x + shift_x
            py = pin.y + shift_y
            tie_val = project.tie_offs.get(pin.endpoint, "")
            is_nc = pin.endpoint in facts.nc_endpoints
            dot_color = "#f59e0b" if tie_val else ("#94a3b8" if is_nc else (accent if pin.connected else "#cbd5e1"))
            parts.append(
                f'<circle cx="{px:.1f}" cy="{py:.1f}" r="3.5" fill="{dot_color}" stroke="#ffffff" stroke-width="1"/>'
            )
            lbl = _truncate(pin.display_label, 22)
            if pin.side == "left":
                parts.append(
                    f'<text x="{px + 8:.1f}" y="{py + 3.5:.1f}" text-anchor="start" class="pin-lbl">{_esc_html(lbl)}</text>'
                )
            else:
                parts.append(
                    f'<text x="{px - 8:.1f}" y="{py + 3.5:.1f}" text-anchor="end" class="pin-lbl">{_esc_html(lbl)}</text>'
                )

            if tie_val:
                badge_text = _truncate(f"TIE:{tie_val}", 13)
                pill_w = max(44.0, len(badge_text) * 5.8 + 10.0)
                if pin.side == "left":
                    rx = px - 8.0 - pill_w
                    parts.append(
                        f'<line x1="{rx + pill_w:.1f}" y1="{py:.1f}" x2="{px - 3.5:.1f}" y2="{py:.1f}" '
                        f'stroke="#d97706" stroke-width="1.4"/>'
                    )
                else:
                    rx = px + 8.0
                    parts.append(
                        f'<line x1="{px + 3.5:.1f}" y1="{py:.1f}" x2="{rx:.1f}" y2="{py:.1f}" '
                        f'stroke="#d97706" stroke-width="1.4"/>'
                    )
                parts.append(
                    f'<rect x="{rx:.1f}" y="{py - 8:.1f}" width="{pill_w:.1f}" height="16" '
                    f'rx="4" fill="#fef3c7" stroke="#d97706" stroke-width="1"/>'
                )
                parts.append(
                    f'<text x="{rx + pill_w / 2:.1f}" y="{py + 3:.1f}" text-anchor="middle" '
                    f'class="badge-txt" fill="#92400e">{_esc_html(badge_text)}</text>'
                )
            elif is_nc:
                badge_text = "⊘ NC"
                pill_w = 40.0
                if pin.side == "right":
                    rx = px + 8.0
                    parts.append(
                        f'<line x1="{px + 3.5:.1f}" y1="{py:.1f}" x2="{rx:.1f}" y2="{py:.1f}" '
                        f'stroke="#64748b" stroke-width="1.4"/>'
                    )
                else:
                    rx = px - 8.0 - pill_w
                    parts.append(
                        f'<line x1="{rx + pill_w:.1f}" y1="{py:.1f}" x2="{px - 3.5:.1f}" y2="{py:.1f}" '
                        f'stroke="#64748b" stroke-width="1.4"/>'
                    )
                parts.append(
                    f'<rect x="{rx:.1f}" y="{py - 8:.1f}" width="{pill_w:.1f}" height="16" '
                    f'rx="4" fill="#f1f5f9" stroke="#64748b" stroke-width="1"/>'
                )
                parts.append(
                    f'<text x="{rx + pill_w / 2:.1f}" y="{py + 3:.1f}" text-anchor="middle" '
                    f'class="badge-txt" fill="#475569">{_esc_html(badge_text)}</text>'
                )
    parts.append('</g>')

    # Layer 3: Signal Legend (SOLID swatches, ZERO stroke-dasharray)
    parts.extend(_render_svg_legend(canvas_w, canvas_h - legend_h, legend_h, t))
    parts.append('</svg>')
    return "\n".join(parts)


def _render_svg_legend(canvas_w: float, y0: float, legend_h: float, t: dict[str, str]) -> list[str]:
    cy = y0 + legend_h / 2.0
    parts = [
        f'<g class="legend">',
        f'<rect x="0" y="{y0:.1f}" width="{canvas_w:.0f}" height="{legend_h:.1f}" fill="#f8fafc" rx="10"/>',
        f'<line x1="0" y1="{y0:.1f}" x2="{canvas_w:.0f}" y2="{y0:.1f}" stroke="#e2e8f0" stroke-width="1"/>',
    ]
    wire_items = [
        (SEMANTIC_COLORS["clock"], t["legend_clock"]),
        (SEMANTIC_COLORS["reset"], t["legend_reset"]),
        (SEMANTIC_COLORS["bus_data"], t["legend_bus"]),
        (SEMANTIC_COLORS["control_irq"], t["legend_ctrl"]),
        (SEMANTIC_COLORS["sv_interface"], t["legend_sv_if"]),
        (SEMANTIC_COLORS["general"], t["legend_general"]),
    ]
    cursor_x = 24.0
    for color, label in wire_items:
        parts.append(
            f'<line x1="{cursor_x:.1f}" y1="{cy:.1f}" x2="{cursor_x + 22:.1f}" y2="{cy:.1f}" '
            f'stroke="{color}" stroke-width="3" stroke-linecap="round"/>'
        )
        parts.append(
            f'<text x="{cursor_x + 28:.1f}" y="{cy + 4:.1f}" class="leg-txt">{_esc_html(label)}</text>'
        )
        cursor_x += 34.0 + max(56.0, len(label) * 7.5 + 16.0)

    # Tie badge legend item
    tie_label = t["legend_tie"]
    parts.append(
        f'<rect x="{cursor_x:.1f}" y="{cy - 8:.1f}" width="32" height="16" rx="4" fill="#fef3c7" stroke="#d97706" stroke-width="1"/>'
    )
    parts.append(
        f'<text x="{cursor_x + 16:.1f}" y="{cy + 3:.1f}" text-anchor="middle" class="badge-txt" fill="#92400e">TIE</text>'
    )
    parts.append(
        f'<text x="{cursor_x + 38:.1f}" y="{cy + 4:.1f}" class="leg-txt">{_esc_html(tie_label)}</text>'
    )
    cursor_x += 44.0 + max(50.0, len(tie_label) * 8.0 + 12.0)

    # NC badge legend item
    parts.append(
        f'<rect x="{cursor_x:.1f}" y="{cy - 8:.1f}" width="38" height="16" rx="4" fill="#f1f5f9" stroke="#64748b" stroke-width="1"/>'
    )
    parts.append(
        f'<text x="{cursor_x + 19:.1f}" y="{cy + 3:.1f}" text-anchor="middle" class="badge-txt" fill="#475569">⊘ NC</text>'
    )
    parts.append('</g>')
    return parts


def _md_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    lines = [
        "| " + " | ".join(_esc_md_cell(h) for h in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_esc_md_cell(cell) for cell in row) + " |")
    return lines


def _handoff_tables(facts: _ReviewFacts):
    t = facts.strings
    intent = facts.intent
    pads = facts.pad_ring
    intent_rows = [
        [t["intent_counts"], f"{intent.clock_count} / {intent.async_group_count} / {intent.cdc_exception_count}"],
        [t["power_intent_counts"], f"{intent.power_domain_count} / {intent.iso_rule_count} / {intent.ls_rule_count}"],
    ]
    intent_rows.extend(
        [f"{issue.target.upper()} {issue.severity} · {issue.code}", issue.message] for issue in intent.issues
    )
    if not intent.issues:
        intent_rows.append([t["validation"], t["validation_clean"]])
    pad_status = (
        f'{pads.summary["errors"]} ERROR / {pads.summary["warnings"]} WARNING / {pads.summary["infos"]} INFO'
        if pads.issues else t["validation_clean"]
    )
    pad_rows = [
        [t["pad_package"], pads.package_name],
        [t["pad_side_counts"], " · ".join(f"{side} {len(entries)}" for side, entries in pads.sides.items())],
        [t["validation"], pad_status],
    ]
    pad_rows.extend([f"{issue.severity} · {issue.code}", issue.message] for issue in pads.issues)
    return ((t["sdc_upf_title"], intent_rows), (t["pad_ring_title"], pad_rows))


def _power_status(strings, crossing):
    status = strings[f"pwr_{crossing.classification}"]
    return f"{status} ({crossing.protected_kind})" if crossing.protected_kind else status


def _fsm_table(facts: _ReviewFacts) -> tuple[list[str], list[list[str]]]:
    headings = ("col_module", "fsm_state_var", "fsm_reset_state", "fsm_states", "fsm_transitions", "fsm_findings")
    rows = [
        [fsm.module_name, fsm.state_var, fsm.reset_state or "—", str(len(fsm.states)), str(len(fsm.transitions)),
         " · ".join(f"{issue.code} ({issue.state})" if issue.state else issue.code for issue in fsm.issues) or "—"]
        for fsm in facts.fsms
    ]
    return [facts.strings[heading] for heading in headings], rows


def _mermaid_node_id(prefix: str, raw: str, index: int) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", raw)
    return f"{prefix}_{index}_{cleaned}" if cleaned else f"{prefix}_{index}"


def _build_mermaid_fallback(project: Project, facts: _ReviewFacts) -> list[str]:
    """Generate a compact Mermaid flowchart LR summarizing block-level connectivity."""
    t = facts.strings
    lines = ["```mermaid", "flowchart LR"]
    node_ids: dict[str, str] = {}

    if facts.summary["top_inputs"] or facts.summary["top_inouts"]:
        in_lbl = f'{t["svg_top_inputs"]} ({facts.summary["top_inputs"]} IN / {facts.summary["top_inouts"]} INOUT)'
        lines.append(f'    TOP_IN["{in_lbl.replace(chr(34), chr(39))}"]')
    for idx, inst in enumerate(project.instances.values()):
        nid = _mermaid_node_id("IP", inst.instance_name, idx)
        node_ids[inst.instance_name] = nid
        label = f"{inst.instance_name} ({inst.module_name})".replace('"', "'")
        lines.append(f'    {nid}["{label}"]')
    if facts.summary["top_outputs"]:
        out_lbl = f'{t["svg_top_outputs"]} ({facts.summary["top_outputs"]} OUT)'
        lines.append(f'    TOP_OUT["{out_lbl.replace(chr(34), chr(39))}"]')

    def _top_node(port_name: str, is_source: bool) -> str:
        tp = project.top_ports.get(port_name)
        if tp is not None:
            return "TOP_OUT" if tp.direction == PortDirection.OUTPUT else "TOP_IN"
        return "TOP_IN" if is_source else "TOP_OUT"

    edge_counts: dict[tuple[str, str], int] = defaultdict(int)
    for conn in project.connections.values():
        try:
            src_top, src_owner, src_port = parse_endpoint_ref(conn.source)
            dst_top, dst_owner, dst_port = parse_endpoint_ref(conn.destination)
        except ValueError:
            continue
        src_node = _top_node(src_port, True) if src_top else node_ids.get(src_owner)
        dst_node = _top_node(dst_port, False) if dst_top else node_ids.get(dst_owner)
        if src_node and dst_node and src_node != dst_node:
            edge_counts[(src_node, dst_node)] += 1

    for ib in project.interface_bindings.values():
        try:
            src_top, src_owner, src_port = parse_endpoint_ref(ib.source)
            dst_top, dst_owner, dst_port = parse_endpoint_ref(ib.destination)
        except ValueError:
            continue
        src_node = _top_node(src_port, True) if src_top else node_ids.get(src_owner)
        dst_node = _top_node(dst_port, False) if dst_top else node_ids.get(dst_owner)
        if src_node and dst_node and src_node != dst_node:
            label = f"SV:{ib.interface_type}".replace('"', "'")
            lines.append(f'    {src_node} -->|"{label}"| {dst_node}')

    for (src_node, dst_node), count in sorted(edge_counts.items()):
        unit = "sig" if count == 1 else "sigs"
        lines.append(f'    {src_node} -->|"{count} {unit}"| {dst_node}')

    lines.append("```")
    return lines


def _render_markdown(project: Project, facts: _ReviewFacts) -> str:
    t = facts.strings
    s = facts.summary
    lines: list[str] = [f"# {facts.title}", ""]

    # Section 1: Header & Executive Sign-Off KPIs
    lines.append(f"## {t['sec1_title']}")
    lines.append("")
    meta_rows = [
        [t["meta_top"], _esc_md_code(facts.top_module)],
        [t["meta_lang"], facts.language_label],
        [t["meta_rev"], facts.revision],
    ]
    if facts.author:
        meta_rows.append([t["meta_author"], facts.author])
    meta_rows.extend([
        [t["meta_generated"], _esc_md_code(facts.generated_at)],
        [t["meta_signoff"], f"**{facts.signoff_status}**"],
    ])
    lines.extend(_md_table([t["col_metric"], t["col_value"]], meta_rows))
    lines.append("")

    kpi_rows = [
        [t["kpi_instances"], str(s["instance_count"])],
        [
            t["kpi_top_ports"],
            f"{s['top_port_count']} ({s['top_inputs']} IN / {s['top_outputs']} OUT / {s['top_inouts']} INOUT)",
        ],
        [t["kpi_nets"], f"{s['net_count']} ({s['connection_count']} conn)"],
        [t["kpi_sv_if"], str(s["sv_interface_count"])],
        [t["kpi_ties"], str(s["tie_off_count"])],
        [t["kpi_nc"], str(s["intentional_nc_count"])],
        [
            t["kpi_drc"],
            f"{s['drc_errors']} ERROR / {s['drc_warnings']} WARNING / {s['drc_waived']} WAIVED",
        ],
        [
            t["kpi_cdc"],
            f"{s['cdc_crossings']} ({s['cdc_unwaived']} {t['waiver_unwaived']})",
        ],
        [
            t["kpi_rdc"],
            f"{s['rdc_crossings']} ({s['rdc_unwaived']} {t['waiver_unwaived']})",
        ],
    ]
    lines.extend(_md_table([t["col_metric"], t["col_value"]], kpi_rows))
    lines.append("")

    # Section 2: Architecture Block Diagram
    lines.append(f"## {t['sec2_title']}")
    lines.append("")
    lines.append(f"![{facts.top_module} {t['diagram_alt']}](./{facts.safe_top_module}_architecture.svg)")
    lines.append("")
    lines.append(
        f"**{t['diagram_summary']}**: {s['instance_count']} {t['kpi_instances']}, "
        f"{s['top_port_count']} {t['kpi_top_ports']}, {s['net_count']} {t['kpi_nets']}, "
        f"{s['sv_interface_count']} {t['kpi_sv_if']}, {s['tie_off_count']} {t['kpi_ties']}, "
        f"{s['intentional_nc_count']} {t['kpi_nc']}."
    )
    lines.append("")
    if project.instances or project.top_ports:
        lines.extend(_build_mermaid_fallback(project, facts))
        lines.append("")

    # Section 3: Top-Level Pinout Table
    lines.append(f"## {t['sec3_title']}")
    lines.append("")
    if facts.top_port_rows:
        lines.extend(
            _md_table(
                [
                    t["col_port"],
                    t["col_dir"],
                    t["col_width"],
                    t["col_proto"],
                    t["col_net_target"],
                    t["col_clk_domain"],
                    t["col_notes"],
                ],
                [
                    [
                        _esc_md_code(r.port_name),
                        r.direction,
                        _esc_md_code(r.width),
                        r.protocol,
                        r.connected_to,
                        r.clock_domain,
                        r.notes,
                    ]
                    for r in facts.top_port_rows
                ],
            )
        )
    else:
        lines.append(f"_{t['empty_top_ports']}_")
    lines.append("")

    # Section 4: IP Hierarchy & Instance Inventory
    lines.append(f"## {t['sec4_title']}")
    lines.append("")
    if facts.instance_rows:
        lines.extend(
            _md_table(
                [
                    t["col_inst"],
                    t["col_module"],
                    t["col_params"],
                    t["col_clk_domain"],
                    t["col_region"],
                    t["col_source_file"],
                ],
                [
                    [
                        _esc_md_code(r.instance_name),
                        _esc_md_code(r.module_name),
                        _esc_md_code(r.parameter_overrides) if r.parameter_overrides != "-" else "-",
                        r.clock_domain,
                        r.subsystem_region,
                        _esc_md_code(r.source_file) if r.source_file != "-" else "-",
                    ]
                    for r in facts.instance_rows
                ],
            )
        )
    else:
        lines.append(f"_{t['empty_instances']}_")
    lines.append("")

    # Section 5: Interconnect, SV Interfaces, Tie Values & Intentional Float (NC) Matrix
    lines.append(f"## {t['sec5_title']}")
    lines.append("")
    lines.append(f"### {t['sec5_1_title']}")
    lines.append("")
    if facts.interface_rows:
        lines.extend(
            _md_table(
                [t["col_if_type"], t["col_if_inst"], t["col_master"], t["col_slave"], t["col_modports"]],
                [
                    [
                        _esc_md_code(r.interface_type),
                        _esc_md_code(r.instance_name),
                        _esc_md_code(r.source),
                        _esc_md_code(r.destination),
                        r.modports,
                    ]
                    for r in facts.interface_rows
                ],
            )
        )
    else:
        lines.append(f"_{t['empty_sv_if']}_")
    lines.append("")

    lines.append(f"### {t['sec5_2_title']}")
    lines.append("")
    if facts.tie_rows:
        lines.extend(
            _md_table(
                [t["col_endpoint"], t["col_width"], t["col_tie_value"]],
                [[_esc_md_code(r.endpoint), _esc_md_code(r.width), _esc_md_code(r.tie_value)] for r in facts.tie_rows],
            )
        )
    else:
        lines.append(f"_{t['empty_ties']}_")
    lines.append("")

    lines.append(f"### {t['sec5_3_title']}")
    lines.append("")
    if facts.nc_rows:
        lines.extend(
            _md_table(
                [t["col_endpoint"], t["col_width"], t["col_status"]],
                [[_esc_md_code(r.endpoint), _esc_md_code(r.width), r.status] for r in facts.nc_rows],
            )
        )
    else:
        lines.append(f"_{t['empty_nc']}_")
    lines.append("")

    # Section 6: DRC & CDC Sign-Off Audit Table
    lines.append(f"## {t['sec6_title']}")
    lines.append("")
    if not facts.include_drc and not facts.include_cdc:
        lines.append(f"> {t['audit_disabled_note']}")
        lines.append("")
    elif not facts.include_drc:
        lines.append(f"> {t['drc_disabled_note']}")
        lines.append("")
    elif not facts.include_cdc:
        lines.append(f"> {t['cdc_disabled_note']}")
        lines.append("")

    if facts.audit_rows:
        lines.extend(
            _md_table(
                [
                    t["col_severity"],
                    t["col_code"],
                    t["col_message"],
                    t["col_endpoints_domains"],
                    t["col_waiver"],
                ],
                [
                    [
                        f"{r.severity} ({r.original_severity})" if r.original_severity else r.severity,
                        _esc_md_code(r.code),
                        r.message,
                        r.endpoints_domains,
                        r.waiver_status,
                    ]
                    for r in facts.audit_rows
                ],
            )
        )
    else:
        lines.append(f"_{t['empty_audit']}_")
    lines.append("")
    lines.extend([f"### {t['fsm_title']}", ""])
    if facts.fsms:
        lines.extend(_md_table(*_fsm_table(facts)))
    else:
        lines.append(f"_{t['fsm_empty']}_")
    lines.append("")

    # Optional P1-2: Address Space Map & Bus Interconnect Matrix
    addr = facts.address_map_report
    if addr.regions or addr.matrix:
        lines.extend([f"## {t['addr_title']}", ""])
        if addr.regions:
            lines.extend([f"### {t['addr_regions_title']}", ""])
            lines.extend(
                _md_table(
                    [
                        t["col_addr_space"],
                        t["col_inst"],
                        t["col_bus"],
                        t["col_base_addr"],
                        t["col_end_addr"],
                        t["col_size"],
                        t["col_access"],
                        t["col_notes"],
                    ],
                    [
                        [
                            _esc_md_code(r.addr_space),
                            _esc_md_code(r.instance_name),
                            _esc_md_code(r.bus_name),
                            _esc_md_code(r.base_hex),
                            _esc_md_code(r.end_hex),
                            _esc_md_code(r.size_hex),
                            r.access.upper(),
                            r.description or "-",
                        ]
                        for r in addr.regions
                    ],
                )
            )
            lines.append("")
        if addr.matrix:
            lines.extend([f"### {t['addr_matrix_title']}", ""])
            lines.extend(
                _md_table(
                    [t["col_master"], t["col_slave"], t["col_proto"], t["col_via_bridge"], t["col_base_addr"]],
                    [
                        [
                            _esc_md_code(f"{e.master_inst}.{e.master_bus}"),
                            _esc_md_code(f"{e.slave_inst}.{e.slave_bus}"),
                            e.protocol.upper(),
                            _esc_md_code(e.via_bridge) if e.via_bridge else "-",
                            _esc_md_code(f"0x{e.base_addr:08X}") if e.base_addr is not None else "-",
                        ]
                        for e in addr.matrix
                    ],
                )
            )
            lines.append("")
        if addr.issues:
            lines.extend([f"### {t['addr_issues_title']}", ""])
            lines.extend(
                _md_table(
                    [t["col_severity"], t["col_code"], t["col_message"], t["col_instances"]],
                    [
                        [i.severity, _esc_md_code(i.code), i.message, ", ".join(i.instances) or "-"]
                        for i in addr.issues
                    ],
                )
            )
            lines.append("")

    # Optional P1-3: Power Domain & Isolation/Level-Shifter Audit
    pwr = facts.power_report
    if pwr.domains or pwr.crossings:
        lines.extend([f"## {t['pwr_title']}", ""])
        if pwr.domains:
            lines.extend([f"### {t['pwr_domains_title']}", ""])
            lines.extend(
                _md_table(
                    [t["col_domain"], t["col_voltage"], t["col_always_on"], t["col_instances"], t["col_notes"]],
                    [
                        [
                            _esc_md_code(d.name),
                            f"{d.voltage:g} V",
                            t["yes"] if d.always_on else t["no"],
                            ", ".join(d.instances) or "-",
                            d.description or "-",
                        ]
                        for d in pwr.domains
                    ],
                )
            )
            lines.append("")
        if pwr.crossings:
            lines.extend([f"### {t['pwr_crossings_title']}", ""])
            lines.extend(
                _md_table(
                    [
                        t["col_net"],
                        t["col_src_dst"],
                        t["col_pwr_domains"],
                        t["col_iso"],
                        t["col_ls"],
                        t["col_status"],
                        t["col_notes"],
                    ],
                    [
                        [
                            _esc_md_code(c.net_name),
                            f"{_esc_md_code(c.src_endpoint)} → {_esc_md_code(c.dst_endpoint)}",
                            f"{c.src_domain} ({c.src_voltage:g}V) → {c.dst_domain} ({c.dst_voltage:g}V)",
                            t["yes"] if c.needs_iso else t["no"],
                            t["yes"] if c.needs_ls else t["no"],
                            _power_status(t, c),
                            c.reason or "-",
                        ]
                        for c in pwr.crossings
                    ],
                )
            )
            lines.append("")

    for title, rows in _handoff_tables(facts):
        lines.extend([f"## {title}", "", *_md_table([t["col_metric"], t["col_value"]], rows), ""])

    # Section 7: Unconnected / Unmapped Port Checklist
    lines.append(f"## {t['sec7_title']}")
    lines.append("")
    if facts.checklist_items:
        for item in facts.checklist_items:
            lines.append(
                f"- [ ] {_esc_md_code(item.endpoint)} ({item.direction}, {_esc_md_code(item.width)}) — {item.reason}"
            )
    else:
        lines.append(f"_{t['empty_checklist']}_")
    lines.append("")

    return "\n".join(lines)


_HTML_CSS = """
:root {
  --bg: #f8fafc;
  --surface: #ffffff;
  --border: #e2e8f0;
  --border-strong: #cbd5e1;
  --text: #0f172a;
  --muted: #475569;
  --subtle: #64748b;
  --accent: #2563eb;
  --pass-bg: #dcfce7;
  --pass-fg: #166534;
  --pass-bd: #86efac;
  --warn-bg: #fef3c7;
  --warn-fg: #92400e;
  --warn-bd: #fcd34d;
  --err-bg: #fee2e2;
  --err-fg: #991b1b;
  --err-bd: #fca5a5;
  --info-bg: #e0f2fe;
  --info-fg: #075985;
  --info-bd: #7dd3fc;
  --waived-bg: #f1f5f9;
  --waived-fg: #475569;
  --waived-bd: #cbd5e1;
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  font-size: 14px;
  line-height: 1.55;
}
code, .mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
  font-size: 12.5px;
}
code {
  background: #f1f5f9;
  color: #0f172a;
  padding: 1px 5px;
  border-radius: 4px;
}
.page {
  max-width: 1320px;
  margin: 0 auto;
  padding: 28px 32px 48px;
}
.report-header {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 22px 26px;
  margin-bottom: 22px;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
}
.report-header h1 {
  margin: 0 0 8px;
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.01em;
}
.meta-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 18px;
  color: var(--muted);
  font-size: 13px;
}
.meta-item strong { color: var(--text); font-weight: 600; }
.signoff-badge {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 8px 16px;
  border-radius: 999px;
  font-size: 13px;
  font-weight: 700;
  letter-spacing: 0.04em;
  border: 1.5px solid transparent;
  white-space: nowrap;
}
.signoff-PASS { background: var(--pass-bg); color: var(--pass-fg); border-color: var(--pass-bd); }
.signoff-WARNING { background: var(--warn-bg); color: var(--warn-fg); border-color: var(--warn-bd); }
.signoff-BLOCKED { background: var(--err-bg); color: var(--err-fg); border-color: var(--err-bd); }
.section {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 20px 24px;
  margin-bottom: 20px;
}
.section h2 {
  margin: 0 0 14px;
  font-size: 16px;
  font-weight: 700;
  color: var(--text);
  padding-bottom: 8px;
  border-bottom: 1px solid var(--border);
}
.section h3 {
  margin: 16px 0 10px;
  font-size: 14px;
  font-weight: 600;
  color: #1e293b;
}
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 12px;
}
.review-overview > * { min-width: 0; }
.audit-details { margin-top: 14px; }
.audit-details summary {
  color: var(--muted);
  cursor: pointer;
  font-weight: 600;
  margin-bottom: 8px;
}
.audit-table td { overflow-wrap: anywhere; }
.audit-table td:nth-child(2) code { white-space: nowrap; }
@media screen and (min-width: 1360px) {
  .page { max-width: 1680px; }
  .kpi-grid { grid-template-columns: repeat(9, minmax(0, 1fr)); }
  .review-overview {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1.35fr);
    gap: 20px;
    align-items: start;
  }
  .audit-table tbody td { padding: 5px 8px; }
}
.kpi-card {
  background: #f8fafc;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 14px;
}
.kpi-label {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--subtle);
  letter-spacing: 0.03em;
  margin-bottom: 4px;
}
.kpi-value {
  font-size: 20px;
  font-weight: 700;
  color: var(--text);
}
.kpi-sub {
  font-size: 11.5px;
  color: var(--muted);
  margin-top: 2px;
}
.diagram-frame {
  overflow-x: auto;
  background: #ffffff;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 14px;
}
.diagram-frame svg {
  max-width: 100%;
  height: auto;
  display: block;
  margin: 0 auto;
}
.table-wrap {
  overflow-x: auto;
}
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
thead th {
  text-align: left;
  background: #f1f5f9;
  color: #334155;
  font-weight: 600;
  padding: 8px 10px;
  border-bottom: 1.5px solid var(--border-strong);
  white-space: nowrap;
}
tbody td {
  padding: 7px 10px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}
tbody tr:nth-child(even) { background: #f8fafc; }
.pill {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  border: 1px solid transparent;
  white-space: nowrap;
}
.dir-INPUT { background: #eff6ff; color: #1d4ed8; border-color: #bfdbfe; }
.dir-OUTPUT { background: #ecfdf5; color: #047857; border-color: #a7f3d0; }
.dir-INOUT { background: #f5f3ff; color: #6d28d9; border-color: #ddd6fe; }
.sev-ERROR { background: var(--err-bg); color: var(--err-fg); border-color: var(--err-bd); }
.sev-WARNING { background: var(--warn-bg); color: var(--warn-fg); border-color: var(--warn-bd); }
.sev-INFO { background: var(--info-bg); color: var(--info-fg); border-color: var(--info-bd); }
.sev-WAIVED { background: var(--waived-bg); color: var(--waived-fg); border-color: var(--waived-bd); }
.tie-chip {
  background: var(--warn-bg);
  color: var(--warn-fg);
  border: 1px solid var(--warn-bd);
  border-radius: 4px;
  padding: 1px 6px;
  font-weight: 600;
}
.nc-chip {
  background: #f1f5f9;
  color: #475569;
  border: 1px solid #cbd5e1;
  border-radius: 4px;
  padding: 1px 6px;
  font-weight: 600;
}
.note-banner {
  background: #f8fafc;
  border-left: 3px solid var(--accent);
  padding: 8px 12px;
  margin-bottom: 12px;
  color: var(--muted);
  font-size: 13px;
}
.empty-msg {
  color: var(--subtle);
  font-style: italic;
  margin: 4px 0 0;
}
.checklist {
  list-style: none;
  padding: 0;
  margin: 0;
}
.checklist li {
  display: flex;
  align-items: baseline;
  gap: 10px;
  padding: 7px 4px;
  border-bottom: 1px solid var(--border);
}
.checklist li:last-child { border-bottom: none; }
.check-box {
  display: inline-block;
  width: 14px;
  height: 14px;
  border: 1.5px solid #64748b;
  border-radius: 3px;
  flex-shrink: 0;
  transform: translateY(2px);
}
.footer {
  text-align: center;
  color: var(--subtle);
  font-size: 12px;
  margin-top: 24px;
}
@media print {
  @page { margin: 12mm; size: A4 landscape; }
  html, body { background: #ffffff; }
  .page { max-width: none; padding: 0; }
  .report-header, .section {
    box-shadow: none;
    border-color: #cbd5e1;
    break-inside: avoid;
    page-break-inside: avoid;
  }
  .section { break-before: auto; }
  h2, h3 { break-after: avoid; page-break-after: avoid; }
  .diagram-frame, tr, .kpi-card, .checklist li {
    break-inside: avoid;
    page-break-inside: avoid;
  }
  thead { display: table-header-group; }
  * { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
}
""".strip()


def _prepare_inline_svg(svg: str) -> str:
    cleaned = _XML_DECL_RE.sub("", svg.strip())
    cleaned = _SVG_XMLNS_RE.sub("", cleaned, count=1)
    return cleaned


def _html_table(headers: list[str], rows_html: list[list[str]], *, css_class: str = "") -> str:
    head = "".join(f"<th>{_esc_html(h)}</th>" for h in headers)
    body_rows = [
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>"
        for row in rows_html
    ]
    return (
        f'<div class="table-wrap {css_class}"><table>'
        f"<thead><tr>{head}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table></div>"
    )


def _render_html(facts: _ReviewFacts, svg: str) -> str:
    t = facts.strings
    s = facts.summary

    meta_items = [
        f'<span class="meta-item"><strong>{_esc_html(t["meta_top"])}:</strong> <code>{_esc_html(facts.top_module)}</code></span>',
        f'<span class="meta-item"><strong>{_esc_html(t["meta_lang"])}:</strong> {_esc_html(facts.language_label)}</span>',
        f'<span class="meta-item"><strong>{_esc_html(t["meta_rev"])}:</strong> {_esc_html(facts.revision)}</span>',
    ]
    if facts.author:
        meta_items.append(
            f'<span class="meta-item"><strong>{_esc_html(t["meta_author"])}:</strong> {_esc_html(facts.author)}</span>'
        )
    meta_items.append(
        f'<span class="meta-item"><strong>{_esc_html(t["meta_generated"])}:</strong> <code>{_esc_html(facts.generated_at)}</code></span>'
    )

    kpis = [
        (t["kpi_instances"], str(s["instance_count"]), ""),
        (
            t["kpi_top_ports"],
            str(s["top_port_count"]),
            f"{s['top_inputs']} IN · {s['top_outputs']} OUT · {s['top_inouts']} INOUT",
        ),
        (t["kpi_nets"], str(s["net_count"]), f"{s['connection_count']} conn"),
        (t["kpi_sv_if"], str(s["sv_interface_count"]), ""),
        (t["kpi_ties"], str(s["tie_off_count"]), ""),
        (t["kpi_nc"], str(s["intentional_nc_count"]), "⊘ NC"),
        (
            t["kpi_drc"],
            f"{s['drc_errors']} / {s['drc_warnings']}",
            f"{s['drc_waived']} WAIVED",
        ),
        (
            t["kpi_cdc"],
            str(s["cdc_crossings"]),
            f"{s['cdc_unwaived']} {t['waiver_unwaived']}",
        ),
        (t["kpi_rdc"], str(s["rdc_crossings"]), f"{s['rdc_unwaived']} {t['waiver_unwaived']}"),
    ]
    kpi_html = "".join(
        '<div class="kpi-card">'
        f'<div class="kpi-label">{_esc_html(lbl)}</div>'
        f'<div class="kpi-value">{_esc_html(val)}</div>'
        + (f'<div class="kpi-sub">{_esc_html(sub)}</div>' if sub else "")
        + "</div>"
        for lbl, val, sub in kpis
    )

    # Section 3 table
    if facts.top_port_rows:
        sec3_body = _html_table(
            [
                t["col_port"],
                t["col_dir"],
                t["col_width"],
                t["col_proto"],
                t["col_net_target"],
                t["col_clk_domain"],
                t["col_notes"],
            ],
            [
                [
                    f"<code>{_esc_html(r.port_name)}</code>",
                    f'<span class="pill dir-{_esc_html(r.direction)}">{_esc_html(r.direction)}</span>',
                    f"<code>{_esc_html(r.width)}</code>",
                    _esc_html(r.protocol),
                    f'<span class="mono">{_esc_html(r.connected_to)}</span>',
                    _esc_html(r.clock_domain),
                    _esc_html(r.notes),
                ]
                for r in facts.top_port_rows
            ],
        )
    else:
        sec3_body = f'<p class="empty-msg">{_esc_html(t["empty_top_ports"])}</p>'

    # Section 4 table
    if facts.instance_rows:
        sec4_body = _html_table(
            [
                t["col_inst"],
                t["col_module"],
                t["col_params"],
                t["col_clk_domain"],
                t["col_region"],
                t["col_source_file"],
            ],
            [
                [
                    f"<code>{_esc_html(r.instance_name)}</code>",
                    f"<code>{_esc_html(r.module_name)}</code>",
                    f"<code>{_esc_html(r.parameter_overrides)}</code>" if r.parameter_overrides != "-" else "-",
                    _esc_html(r.clock_domain),
                    _esc_html(r.subsystem_region),
                    f"<code>{_esc_html(r.source_file)}</code>" if r.source_file != "-" else "-",
                ]
                for r in facts.instance_rows
            ],
        )
    else:
        sec4_body = f'<p class="empty-msg">{_esc_html(t["empty_instances"])}</p>'

    # Section 5 tables
    if facts.interface_rows:
        sec5_1 = _html_table(
            [t["col_if_type"], t["col_if_inst"], t["col_master"], t["col_slave"], t["col_modports"]],
            [
                [
                    f"<code>{_esc_html(r.interface_type)}</code>",
                    f"<code>{_esc_html(r.instance_name)}</code>",
                    f"<code>{_esc_html(r.source)}</code>",
                    f"<code>{_esc_html(r.destination)}</code>",
                    _esc_html(r.modports),
                ]
                for r in facts.interface_rows
            ],
        )
    else:
        sec5_1 = f'<p class="empty-msg">{_esc_html(t["empty_sv_if"])}</p>'

    if facts.tie_rows:
        sec5_2 = _html_table(
            [t["col_endpoint"], t["col_width"], t["col_tie_value"]],
            [
                [
                    f"<code>{_esc_html(r.endpoint)}</code>",
                    f"<code>{_esc_html(r.width)}</code>",
                    f'<span class="tie-chip mono">{_esc_html(r.tie_value)}</span>',
                ]
                for r in facts.tie_rows
            ],
        )
    else:
        sec5_2 = f'<p class="empty-msg">{_esc_html(t["empty_ties"])}</p>'

    if facts.nc_rows:
        sec5_3 = _html_table(
            [t["col_endpoint"], t["col_width"], t["col_status"]],
            [
                [
                    f"<code>{_esc_html(r.endpoint)}</code>",
                    f"<code>{_esc_html(r.width)}</code>",
                    f'<span class="nc-chip">{_esc_html(r.status)}</span>',
                ]
                for r in facts.nc_rows
            ],
        )
    else:
        sec5_3 = f'<p class="empty-msg">{_esc_html(t["empty_nc"])}</p>'

    # Section 6 audit table
    sec6_note = ""
    if not facts.include_drc and not facts.include_cdc:
        sec6_note = f'<div class="note-banner">{_esc_html(t["audit_disabled_note"])}</div>'
    elif not facts.include_drc:
        sec6_note = f'<div class="note-banner">{_esc_html(t["drc_disabled_note"])}</div>'
    elif not facts.include_cdc:
        sec6_note = f'<div class="note-banner">{_esc_html(t["cdc_disabled_note"])}</div>'

    def audit_table(rows):
        return _html_table(
            [
                t["col_severity"],
                t["col_code"],
                t["col_message"],
                t["col_endpoints_domains"],
                t["col_waiver"],
            ],
            [
                [
                    f'<span class="pill sev-{_esc_html(r.severity)}">{_esc_html(r.severity)}</span>'
                    + (f' <span class="mono">({_esc_html(r.original_severity)})</span>' if r.original_severity else ""),
                    f"<code>{_esc_html(r.code)}</code>",
                    _esc_html(r.message),
                    f'<span class="mono">{_esc_html(r.endpoints_domains)}</span>',
                    _esc_html(r.waiver_status),
                ]
                for r in rows
            ],
            css_class="audit-table",
        )

    open_rows = [row for row in facts.audit_rows if row.severity != "WAIVED"]
    waived_rows = [row for row in facts.audit_rows if row.severity == "WAIVED"]
    sec6_body = audit_table(open_rows) if open_rows else ""
    if waived_rows:
        sec6_body += (
            f'<details class="audit-details"><summary>{_esc_html(t["waived_findings"])} ({len(waived_rows)})</summary>'
            f'{audit_table(waived_rows)}</details>'
        )
    if not facts.audit_rows:
        sec6_body = f'<p class="empty-msg">{_esc_html(t["empty_audit"])}</p>'
    fsm_headers, fsm_rows = _fsm_table(facts)
    fsm_body = (
        _html_table(fsm_headers, [[_esc_html(cell) for cell in row] for row in fsm_rows])
        if fsm_rows else f'<p class="empty-msg">{_esc_html(t["fsm_empty"])}</p>'
    )

    # Optional P1-2: Address Space Map & Bus Interconnect Matrix (HTML)
    addr = facts.address_map_report
    addr_section_html = ""
    if addr.regions or addr.matrix:
        addr_parts = [f'<section class="section"><h2>{_esc_html(t["addr_title"])}</h2>']
        if addr.regions:
            addr_parts.append(f'<h3>{_esc_html(t["addr_regions_title"])}</h3>')
            addr_parts.append(
                _html_table(
                    [
                        t["col_addr_space"],
                        t["col_inst"],
                        t["col_bus"],
                        t["col_base_addr"],
                        t["col_end_addr"],
                        t["col_size"],
                        t["col_access"],
                        t["col_notes"],
                    ],
                    [
                        [
                            f"<code>{_esc_html(r.addr_space)}</code>",
                            f"<code>{_esc_html(r.instance_name)}</code>",
                            f"<code>{_esc_html(r.bus_name)}</code>",
                            f"<code>{_esc_html(r.base_hex)}</code>",
                            f"<code>{_esc_html(r.end_hex)}</code>",
                            f"<code>{_esc_html(r.size_hex)}</code>",
                            f'<span class="pill">{_esc_html(r.access.upper())}</span>',
                            _esc_html(r.description or "-"),
                        ]
                        for r in addr.regions
                    ],
                )
            )
        if addr.matrix:
            addr_parts.append(f'<h3>{_esc_html(t["addr_matrix_title"])}</h3>')
            addr_parts.append(
                _html_table(
                    [t["col_master"], t["col_slave"], t["col_proto"], t["col_via_bridge"], t["col_base_addr"]],
                    [
                        [
                            f"<code>{_esc_html(f'{e.master_inst}.{e.master_bus}')}</code>",
                            f"<code>{_esc_html(f'{e.slave_inst}.{e.slave_bus}')}</code>",
                            f'<span class="pill">{_esc_html(e.protocol.upper())}</span>',
                            f"<code>{_esc_html(e.via_bridge)}</code>" if e.via_bridge else "-",
                            f"<code>0x{e.base_addr:08X}</code>" if e.base_addr is not None else "-",
                        ]
                        for e in addr.matrix
                    ],
                )
            )
        if addr.issues:
            addr_parts.append(f'<h3>{_esc_html(t["addr_issues_title"])}</h3>')
            addr_parts.append(
                _html_table(
                    [t["col_severity"], t["col_code"], t["col_message"], t["col_instances"]],
                    [
                        [
                            f'<span class="pill sev-{_esc_html(i.severity)}">{_esc_html(i.severity)}</span>',
                            f"<code>{_esc_html(i.code)}</code>",
                            _esc_html(i.message),
                            _esc_html(", ".join(i.instances) or "-"),
                        ]
                        for i in addr.issues
                    ],
                )
            )
        addr_parts.append("</section>")
        addr_section_html = "".join(addr_parts)

    # Optional P1-3: Power Domain & Isolation/Level-Shifter Audit (HTML)
    pwr = facts.power_report
    pwr_section_html = ""
    if pwr.domains or pwr.crossings:
        pwr_parts = [f'<section class="section"><h2>{_esc_html(t["pwr_title"])}</h2>']
        if pwr.domains:
            pwr_parts.append(f'<h3>{_esc_html(t["pwr_domains_title"])}</h3>')
            pwr_parts.append(
                _html_table(
                    [t["col_domain"], t["col_voltage"], t["col_always_on"], t["col_instances"], t["col_notes"]],
                    [
                        [
                            f"<code>{_esc_html(d.name)}</code>",
                            f"<code>{_esc_html(f'{d.voltage:g} V')}</code>",
                            _esc_html(t["yes"] if d.always_on else t["no"]),
                            _esc_html(", ".join(d.instances) or "-"),
                            _esc_html(d.description or "-"),
                        ]
                        for d in pwr.domains
                    ],
                )
            )
        if pwr.crossings:
            pwr_parts.append(f'<h3>{_esc_html(t["pwr_crossings_title"])}</h3>')
            pwr_parts.append(
                _html_table(
                    [
                        t["col_net"],
                        t["col_src_dst"],
                        t["col_pwr_domains"],
                        t["col_iso"],
                        t["col_ls"],
                        t["col_status"],
                        t["col_notes"],
                    ],
                    [
                        [
                            f"<code>{_esc_html(c.net_name)}</code>",
                            f"<code>{_esc_html(c.src_endpoint)}</code> → <code>{_esc_html(c.dst_endpoint)}</code>",
                            _esc_html(f"{c.src_domain} ({c.src_voltage:g}V) → {c.dst_domain} ({c.dst_voltage:g}V)"),
                            _esc_html(t["yes"] if c.needs_iso else t["no"]),
                            _esc_html(t["yes"] if c.needs_ls else t["no"]),
                            f'<span class="pill sev-{"WARNING" if c.classification == "unprotected" else "INFO"}">'
                            f"{_esc_html(_power_status(t, c))}</span>",
                            _esc_html(c.reason or "-"),
                        ]
                        for c in pwr.crossings
                    ],
                )
            )
        pwr_parts.append("</section>")
        pwr_section_html = "".join(pwr_parts)

    # Section 7 checklist
    if facts.checklist_items:
        items_html = "".join(
            '<li><span class="check-box" aria-hidden="true"></span>'
            f'<div><code>{_esc_html(item.endpoint)}</code> '
            f'<span class="pill dir-{_esc_html(item.direction.split()[-1])}">{_esc_html(item.direction)}</span> '
            f'<code>{_esc_html(item.width)}</code> — {_esc_html(item.reason)}</div></li>'
            for item in facts.checklist_items
        )
        sec7_body = f'<ul class="checklist">{items_html}</ul>'
    else:
        sec7_body = f'<p class="empty-msg">{_esc_html(t["empty_checklist"])}</p>'

    inline_svg = _prepare_inline_svg(svg)

    return "\n".join([
        "<!DOCTYPE html>",
        f'<html lang="{_esc_html(t["html_lang"])}">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{_esc_html(facts.title)}</title>",
        f"<style>\n{_HTML_CSS}\n</style>",
        "</head>",
        "<body>",
        '<main class="page">',
        '<header class="report-header">',
        "<div>",
        f"<h1>{_esc_html(facts.title)}</h1>",
        f'<div class="meta-bar">{"".join(meta_items)}</div>',
        "</div>",
        f'<div class="signoff-badge signoff-{_esc_html(facts.signoff_status)}">'
        f'{_esc_html(t["meta_signoff"])}: {_esc_html(facts.signoff_status)}</div>',
        "</header>",
        f'<section class="section"><h2>{_esc_html(t["sec1_title"])}</h2>'
        f'<div class="kpi-grid">{kpi_html}</div></section>',
        '<div class="review-overview"><div>',
        f'<section class="section"><h2>{_esc_html(t["sec2_title"])}</h2>'
        f'<div class="diagram-frame">{inline_svg}</div></section>',
        f'<section class="section"><h2>{_esc_html(t["fsm_title"])}</h2>{fsm_body}</section>',
        '</div>',
        f'<section class="section"><h2>{_esc_html(t["sec6_title"])}</h2>{sec6_note}{sec6_body}</section>',
        '</div>',
        f'<section class="section"><h2>{_esc_html(t["sec3_title"])}</h2>{sec3_body}</section>',
        f'<section class="section"><h2>{_esc_html(t["sec4_title"])}</h2>{sec4_body}</section>',
        f'<section class="section"><h2>{_esc_html(t["sec5_title"])}</h2>'
        f'<h3>{_esc_html(t["sec5_1_title"])}</h3>{sec5_1}'
        f'<h3>{_esc_html(t["sec5_2_title"])}</h3>{sec5_2}'
        f'<h3>{_esc_html(t["sec5_3_title"])}</h3>{sec5_3}</section>',
        *(s for s in (addr_section_html, pwr_section_html) if s),
        *(
            f'<section class="section"><h2>{_esc_html(title)}</h2>'
            + _html_table([t["col_metric"], t["col_value"]], [[_esc_html(cell) for cell in row] for row in rows])
            + "</section>"
            for title, rows in _handoff_tables(facts)
        ),
        f'<section class="section"><h2>{_esc_html(t["sec7_title"])}</h2>{sec7_body}</section>',
        f'<footer class="footer">{_esc_html(t["footer_note"])} · {_esc_html(facts.generated_at)}</footer>',
        "</main>",
        "</body>",
        "</html>",
    ])


def build_review_pack(
    project: Project,
    options: ReviewPackOptions | None = None,
) -> ReviewPackResult:
    """Build a complete Design Review Pack (Markdown, standalone HTML, SVG, and KPI summary)."""
    opts = options if options is not None else ReviewPackOptions()
    facts = _collect_facts(project, opts)
    svg = opts.canvas_svg.strip() if opts.canvas_svg and opts.canvas_svg.strip() else _build_fallback_svg(project, facts)
    markdown = _render_markdown(project, facts)
    html_doc = _render_html(facts, svg)
    return ReviewPackResult(
        summary=facts.summary,
        markdown=markdown,
        html=html_doc,
        svg=svg,
    )


def _publish_review_files(directory: Path, state: Path, contents: dict[str, str]) -> None:
    """Stage a complete revision before switching the pointer shared by all three files."""
    current = state / "current"
    with TemporaryDirectory(dir=state) as temp:
        staging = Path(temp)
        replacement = staging / "current"
        if not current.is_symlink():
            # Adopt any existing regular files without changing the visible contents.
            previous = Path(mkdtemp(prefix="revision-", dir=state))
            for name in contents:
                if (path := directory / name).is_file():
                    shutil.copyfile(path, previous / name)
            replacement.symlink_to(previous.name, target_is_directory=True)
            os.replace(replacement, current)
        previous = current.readlink().name

        revision = Path(mkdtemp(prefix="revision-", dir=state))
        try:
            for name, content in contents.items():
                (revision / name).write_text(content, encoding="utf-8")
            for name in contents:
                path = directory / name
                target = Path(state.name, current.name, name)
                if path.is_symlink() and path.readlink() == target:
                    continue
                alias = staging / name
                alias.symlink_to(target)
                os.replace(alias, path)
            replacement.symlink_to(revision.name, target_is_directory=True)
            os.replace(replacement, current)
        finally:
            if current.readlink().name != revision.name:
                shutil.rmtree(revision)
        for old in state.glob("revision-*"):
            if old.name not in (revision.name, previous):
                shutil.rmtree(old, ignore_errors=True)


def write_review_pack(
    project: Project,
    output_dir: str | Path,
    options: ReviewPackOptions | None = None,
) -> dict[str, Path]:
    """Publish the Markdown, standalone HTML and SVG as one review-pack revision."""
    result = build_review_pack(project, options)
    out_dir = Path(output_dir)
    safe_top = _safe_filename(result.summary["top_module"])
    paths = {
        "markdown": out_dir / f"{safe_top}_review_pack.md",
        "html": out_dir / f"{safe_top}_review_pack.html",
        "svg": out_dir / f"{safe_top}_architecture.svg",
    }
    state = out_dir / f".{safe_top}_review_pack"
    state.mkdir(parents=True, exist_ok=True)
    contents = {path.name: getattr(result, key) for key, path in paths.items()}
    with (state / "lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        _publish_review_files(out_dir, state, contents)
    return paths
