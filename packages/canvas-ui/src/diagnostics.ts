import { structuredMembers } from './graph';
import { strings } from './i18n';
import type { CanvasEdge, CanvasState, Issue, Language } from './types';

export const diagnosticCategories = ['DRC', 'CDC', 'RDC', 'PWR', 'FSM', 'PAD'] as const;
export type DiagnosticCategory = typeof diagnosticCategories[number];
export type DiagnosticTarget = { nodeId: string; endpoint?: string } | { edgeId: string; connId?: string } | { padRing: true };
export type Diagnostic = {
  category: DiagnosticCategory;
  code: string;
  message: string;
  severity: Issue['severity'];
  target?: DiagnosticTarget;
};

export function topPortEndpoint(name: string) {
  return `TOP:${name.replace(/^TOP:/, '').replace(/\[[+-]?\d+\]$/, '')}`;
}

type WireCrossings = Pick<CanvasEdge, 'cdcCrossing' | 'cdcClassification' | 'rdcCrossing' | 'powerCrossing'>;

function crossingIssues(wire: WireCrossings, label: string, target: DiagnosticTarget, copy: ReturnType<typeof strings>): Diagnostic[] {
  const issues: Diagnostic[] = [];
  const { cdcCrossing: cdc, rdcCrossing: rdc, powerCrossing: power } = wire;
  if (wire.cdcClassification === 'unplanned' || (cdc && !wire.cdcClassification)) {
    issues.push({ category: 'CDC', code: copy.unplannedCdc, severity: 'warning', target,
      message: cdc ? `${label} · ${cdc.sourceDomain} → ${cdc.targetDomain}` : label });
  }
  if (rdc && !rdc.waived && rdc.classification !== 'planned') {
    issues.push({ category: 'RDC', code: 'RDC', severity: 'warning', target,
      message: `${label} · ${rdc.srcResetDomain} → ${rdc.dstResetDomain}` });
  }
  if (power?.classification === 'unprotected') {
    issues.push({ category: 'PWR', code: copy.unprotectedCrossing, severity: 'warning', target,
      message: `${label} · ${power.srcDomain} → ${power.dstDomain}` });
  }
  return issues;
}

export function collectDiagnostics(state: CanvasState, language: Language): Diagnostic[] {
  const copy = strings(language);
  const nodes = new Set(state.nodes.map(({ id }) => id));
  const endpoints = new Map(state.nodes.flatMap(({ id, busGroups }) => busGroups.flatMap(({ pins }) =>
    pins.map(({ endpoint }) => [endpoint, id] as const))));
  const nodeTarget = (endpoint?: string | null, nodeId?: string): DiagnosticTarget | undefined => {
    const owner = endpoint ? endpoints.get(endpoint) : undefined;
    if (owner && endpoint) return { nodeId: owner, endpoint };
    if (nodeId && nodes.has(nodeId)) return { nodeId };
  };

  const wireTargets = state.edges.flatMap((edge) => {
    const members = structuredMembers(edge);
    return (members.length ? members : [edge]).map((wire) => ({ ...wire, edgeId: edge.id,
      connId: 'connId' in wire ? wire.connId : edge.connIds[0] }));
  });
  const findings = state.drcIssues ?? (state.drcFindings ?? []).map((finding) => ({
    code: finding.ruleId, message: finding.description, severity: finding.severity.toLowerCase() as Issue['severity'],
    endpoint: finding.endpoint, instance: finding.instance, net: finding.net, waived: finding.waived,
    line: finding.yamlLine, edgeId: undefined, connId: undefined, nodeId: undefined, path: undefined,
  }));
  const drc = findings.filter((issue) => !issue.waived).map<Diagnostic>((issue) => {
    const endpoint = issue.endpoint || (issue.path && endpoints.has(issue.path) ? issue.path : undefined);
    const candidates = wireTargets.filter((wire) => (issue.connId && wire.connId === issue.connId) ||
      (issue.edgeId && issue.edgeId === wire.edgeId) || (issue.net && (wire.netId === issue.net || wire.netName === issue.net)));
    const exact = candidates.filter((wire) => wire.sourceEndpoint === endpoint || wire.targetEndpoint === endpoint);
    const wire = exact.length === 1 ? exact[0] : candidates.length === 1 ? candidates[0] : undefined;
    const lineTargets = issue.line ? state.lineIndex?.yaml[issue.line] ?? [] : [];
    const lineTarget = lineTargets.length === 1 ? lineTargets[0] : undefined;
    const lineWire = state.edges.find(({ id }) => id === lineTarget);
    const target = wire ? { edgeId: wire.edgeId, connId: wire.connId } :
      nodeTarget(endpoint, issue.nodeId ?? issue.instance ?? issue.path) ?? nodeTarget(lineTarget, lineTarget) ??
      (issue.edgeId || lineWire ? { edgeId: issue.edgeId ?? lineWire!.id } : undefined);
    return { category: 'DRC', code: issue.code, message: issue.message, severity: issue.severity, target };
  });

  const crossings = state.edges.flatMap((edge) => {
    const label = edge.netName || `${edge.sourceEndpoint} → ${edge.targetEndpoint}`;
    const members = edge.isBus ? structuredMembers(edge) : [];
    const detailed = members.flatMap((member) => crossingIssues(member, member.netName || member.targetEndpoint,
      { edgeId: edge.id, connId: member.connId }, copy));
    const aggregate = crossingIssues(edge, label, { edgeId: edge.id }, copy);
    return [...detailed, ...aggregate.filter(({ category }) => !detailed.some((issue) => issue.category === category))];
  });

  const fsms = state.nodes.flatMap((node) => node.fsms?.flatMap((fsm) => fsm.issues.map<Diagnostic>((issue) => ({
    category: 'FSM', code: issue.code, severity: (issue.severity?.toLowerCase() as Issue['severity']) ?? 'warning',
    message: [node.title, fsm.fsmName, issue.message ?? issue.state].filter(Boolean).join(' · '), target: { nodeId: node.id },
  }))) ?? []);

  const padRing = state.ioPadRing;
  const pads = padRing?.issues.map<Diagnostic>((issue) => {
    const entry = padRing.entries.find((pad) => issue.padName ? pad.padName === issue.padName : pad.pinNumber === issue.pinNumber);
    const unmapped = issue.code === 'PAD_UNMAPPED_PORT' ? /^No pad assigned to ([^,]+)[.,]/.exec(issue.message)?.[1] : undefined;
    const port = issue.portName ?? entry?.portName ?? unmapped;
    const target = (port ? nodeTarget(topPortEndpoint(port)) : undefined) ?? { padRing: true as const };
    return { category: 'PAD', code: issue.code, message: issue.message,
      severity: (issue.severity?.toLowerCase() as Issue['severity']) ?? 'warning', target };
  }) ?? [];
  return [...drc, ...crossings, ...fsms, ...pads];
}
