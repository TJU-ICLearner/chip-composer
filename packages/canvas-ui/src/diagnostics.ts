import { structuredMembers } from './graph';
import { strings } from './i18n';
import type { CanvasEdge, CanvasState, Issue, Language } from './types';

export const diagnosticCategories = ['DRC', 'CDC', 'RDC', 'PWR', 'FSM', 'PAD', 'CLK/RST', 'ADDR'] as const;
export type DiagnosticCategory = typeof diagnosticCategories[number];
export type DiagnosticTarget = { nodeId: string; endpoint?: string } | { edgeId: string; connId?: string } | { padRing: true };
export type Diagnostic = {
  category: DiagnosticCategory;
  code: string;
  message: string;
  severity: Issue['severity'];
  target?: DiagnosticTarget;
  rtlFile?: string;
  rtlLine?: number;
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

const normalized = (value?: string | null) => value?.trim().replace(/\s+/g, '').replace(/^top[:.]/i, 'TOP:').replace(/\[.*?\]$/, '') ?? '';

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
  const rawFindings = state.drcFindings ?? [];
  const findings = state.drcIssues?.length ? state.drcIssues : rawFindings.map((finding) => ({
    code: finding.ruleId, message: finding.description, severity: finding.severity.toLowerCase() as Issue['severity'],
    endpoint: finding.endpoint, instance: finding.instance, net: finding.net, waived: finding.waived,
    rtlFile: finding.rtlFile, rtlLine: finding.rtlLine, line: finding.yamlLine, edgeId: undefined, connId: undefined, nodeId: undefined, path: undefined,
  }));
  const represented = new Set<string>();
  const seen = new Set<string>();
  const crossingKey = (category: string, wire: typeof wireTargets[number]) =>
    JSON.stringify([category, normalized(wire.sourceEndpoint), normalized(wire.targetEndpoint), normalized(wire.netName ?? wire.netId)]);
  const drc = findings.filter((issue) => !issue.waived).flatMap<Diagnostic>((issue) => {
    const endpoint = issue.endpoint || (issue.path && endpoints.has(issue.path) ? issue.path : undefined);
    const sameNet = (wire: typeof wireTargets[number]) => Boolean(issue.net) &&
      [wire.netId, wire.netName].some((name) => normalized(name) === normalized(issue.net));
    const hasEndpoint = (wire: typeof wireTargets[number]) => Boolean(endpoint) &&
      [wire.sourceEndpoint, wire.targetEndpoint].some((name) => normalized(name) === normalized(endpoint));
    const candidates = wireTargets.filter((wire) => (issue.connId && wire.connId === issue.connId) ||
      (issue.edgeId && issue.edgeId === wire.edgeId) || sameNet(wire) || (!issue.net && hasEndpoint(wire)));
    const exact = candidates.filter(hasEndpoint);
    const wire = exact.length === 1 ? exact[0] : candidates.length === 1 ? candidates[0] : undefined;
    const lineTargets = issue.line ? state.lineIndex?.yaml[issue.line] ?? [] : [];
    const lineTarget = lineTargets.length === 1 ? lineTargets[0] : undefined;
    const lineWire = state.edges.find(({ id }) => id === lineTarget);
    const target = wire ? { edgeId: wire.edgeId, connId: wire.connId } :
      nodeTarget(endpoint, issue.nodeId ?? issue.instance ?? issue.path) ?? nodeTarget(lineTarget, lineTarget) ??
      (issue.edgeId || lineWire ? { edgeId: issue.edgeId ?? lineWire!.id } : undefined);
    const category = issue.code === 'CDC_CROSSING' ? 'CDC' : issue.code === 'RDC_CROSSING' ? 'RDC' : 'DRC';
    if (category !== 'DRC') {
      const key = wire ? crossingKey(category, wire) : JSON.stringify([category, normalized(endpoint), normalized(issue.net)]);
      if (seen.has(key)) return [];
      seen.add(key);
      if (wire) represented.add(key);
    }
    const source = rawFindings.find((finding) => finding.ruleId === issue.code &&
      normalized(finding.endpoint) === normalized(endpoint) && (!issue.net || normalized(finding.net) === normalized(issue.net)));
    return { category, code: issue.code, message: issue.message, severity: issue.severity, target,
      rtlFile: issue.rtlFile || source?.rtlFile, rtlLine: issue.rtlLine || source?.rtlLine };
  });

  const crossingLocation = (wire: Pick<CanvasEdge, 'targetEndpoint' | 'verilogLine'> & { connId?: string }) => ({
    rtlFile: state.originalRtlPath || state.hierarchyContext?.rtlFile || state.wrapperPath,
    rtlLine: (wire.connId ? state.sourceLineMap?.[`conn:${wire.connId}`] : undefined)
      ?? state.sourceLineMap?.[`pin:${wire.targetEndpoint}`] ?? wire.verilogLine ?? undefined,
  });
  const crossings = state.edges.flatMap((edge) => {
    const label = edge.netName || `${edge.sourceEndpoint} → ${edge.targetEndpoint}`;
    const members = edge.isBus ? structuredMembers(edge) : [];
    const detailed = members.flatMap((member) => crossingIssues(member, member.netName || member.targetEndpoint,
      { edgeId: edge.id, connId: member.connId }, copy).map((issue) => ({ ...issue, ...crossingLocation(member) })));
    const aggregate = crossingIssues(edge, label, { edgeId: edge.id }, copy).map((issue) => ({ ...issue, ...crossingLocation(edge) }));
    return [...detailed, ...aggregate.filter(({ category }) => !detailed.some((issue) => issue.category === category))];
  }).filter((issue) => {
    if (issue.category !== 'CDC' && issue.category !== 'RDC') return true;
    const target = issue.target;
    if (!target || !('edgeId' in target)) return true;
    const wires = wireTargets.filter((wire) => wire.edgeId === target.edgeId && (!target.connId || wire.connId === target.connId)
      && crossingIssues(wire, '', target, copy).some(({ category }) => category === issue.category));
    return !wires.length || wires.some((wire) => !represented.has(crossingKey(issue.category, wire)));
  });

  const fsms = state.nodes.flatMap((node) => node.fsms?.flatMap((fsm) => fsm.issues.map<Diagnostic>((issue) => ({
    category: 'FSM', code: issue.code, severity: (issue.severity?.toLowerCase() as Issue['severity']) ?? 'warning',
    rtlFile: fsm.sourceFile ?? node.sourceFile, rtlLine: issue.line ?? fsm.line ?? undefined,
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
  const signoff = (category: 'CLK/RST' | 'ADDR', issues: NonNullable<NonNullable<CanvasState['clockResetTrees']>['issues']>): Diagnostic[] => issues.map((issue) => ({
    category, code: issue.code, message: issue.message, severity: (issue.severity?.toLowerCase() as Issue['severity']) ?? 'warning',
    rtlFile: issue.rtlFile, rtlLine: issue.rtlLine, target: nodeTarget(issue.endpoint),
  }));
  return [...drc, ...crossings, ...fsms, ...pads,
    ...signoff('CLK/RST', state.clockResetTrees?.issues ?? []), ...signoff('ADDR', state.addressMap?.issues ?? [])];
}
