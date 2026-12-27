import { structuredMembers } from './graph';
import type { CanvasEdge, CanvasNode, CanvasState, ColorMode, Theme } from './types';

export type DomainMode = Exclude<ColorMode, 'semantic'>;

const palette = [
  { light: '#007f86', dark: '#36d6cb' }, { light: '#4f46e5', dark: '#929aff' },
  { light: '#087852', dark: '#4ade80' }, { light: '#b45309', dark: '#fb923c' },
  { light: '#7e22ce', dark: '#c084fc' }, { light: '#175db3', dark: '#60a5fa' },
  { light: '#80620a', dark: '#facc15' }, { light: '#a62e69', dark: '#f472b6' },
];
const neutral = { light: '#52647d', dark: '#94a3b8' };
const fallback = { clock: 'comb', reset: 'none' };
const domainField = { clock: 'clockDomain', reset: 'resetDomain' } as const;
const nodeField = { clock: 'clockDomains', reset: 'resetDomains' } as const;

export const crossingColors = {
  planned: { light: '#087e9b', dark: '#35b8ca' },
  unplanned: { light: '#bc2547', dark: '#fb617c' },
  cdcHalo: { light: '#be750e', dark: '#fbbf24' },
  rdc: { light: '#aa246e', dark: '#f460a8' },
};

export function cdcStatus(wire: CanvasEdge) {
  return wire.cdcClassification ?? (wire.cdcCrossing ? 'unplanned' : undefined);
}

type WireDomains = { source: string; target: string; primary: string };
type DomainMember = Pick<CanvasEdge, 'sourceEndpoint' | 'targetEndpoint' | 'clockDomain' | 'resetDomain' | 'cdcCrossing' | 'rdcCrossing'>;

export function buildDomainView(mode: DomainMode, theme: Theme, state: CanvasState | undefined,
  nodes: CanvasNode[], wires: CanvasEdge[]) {
  const byNode = new Map(nodes.map((node) => [node.id, node[nodeField[mode]] ?? []]));
  const nodesById = new Map(nodes.map((node) => [node.id, node]));
  const pins = new Map(nodes.flatMap((node) => node.busGroups.flatMap((group) => group.pins.map((pin) =>
    [pin.endpoint, { domain: pin[domainField[mode]], nodeId: node.id }] as const))));
  const singleDomain = (id: string) => byNode.get(id)?.length === 1 ? byNode.get(id)?.[0] : undefined;
  const counts = new Map<string, number>();
  const allDomains = new Set(state?.domainSummary?.[nodeField[mode]]);
  const byWire = new Map<string, { primary: string; domains: Set<string> }>();
  const sockets = new Map<string, Map<string, Set<string>>>();

  function resolve(wire: CanvasEdge, member: DomainMember = wire): WireDomains {
    const a = pins.get(member.sourceEndpoint);
    const b = pins.get(member.targetEndpoint);
    const explicit = member[domainField[mode]] ?? wire[domainField[mode]];
    const cdc = member.cdcCrossing ?? wire.cdcCrossing;
    const rdc = member.rdcCrossing ?? wire.rdcCrossing;
    const from = mode === 'clock' ? cdc?.sourceDomain : rdc?.srcResetDomain;
    const to = mode === 'clock' ? cdc?.targetDomain : rdc?.dstResetDomain;
    const source = from ?? a?.domain ?? explicit ?? singleDomain(a?.nodeId ?? wire.sourceNode);
    const target = to ?? b?.domain ?? explicit ?? singleDomain(b?.nodeId ?? wire.targetNode);
    const primary = explicit ?? source ?? target ?? fallback[mode];
    return { source: source ?? primary, target: target ?? primary, primary };
  }

  function addSocket(nodeId: string, handle: string, domain: string) {
    allDomains.add(domain);
    if (!sockets.has(nodeId)) sockets.set(nodeId, new Map());
    const nodeSockets = sockets.get(nodeId)!;
    if (!nodeSockets.has(handle)) nodeSockets.set(handle, new Set());
    nodeSockets.get(handle)!.add(domain);
  }

  for (const [id, domains] of byNode) {
    for (const domain of domains) allDomains.add(domain);
    sockets.set(id, new Map());
  }
  for (const { domain } of pins.values()) if (domain) allDomains.add(domain);
  for (const wire of state?.edges ?? []) {
    const members = wire.signalKind === 'sv_interface' || wire.interfaceType ? [] : structuredMembers(wire);
    for (const member of members.length ? members : [wire]) {
      const { source, target } = resolve(wire, member);
      const left = pins.get(member.sourceEndpoint)?.nodeId ?? wire.sourceNode;
      const right = pins.get(member.targetEndpoint)?.nodeId ?? wire.targetNode;
      addSocket(left, member.sourceEndpoint, source);
      addSocket(right, member.targetEndpoint, target);
    }
  }

  for (const wire of wires) {
    const members = wire.isBus && wire.signalKind !== 'sv_interface' ? structuredMembers(wire) : [];
    const parts = members.length ? members.map((member) => resolve(wire, member)) : [resolve(wire)];
    const domains = new Set<string>();
    for (const { source, target, primary } of parts) {
      addSocket(wire.sourceNode, wire.sourceHandle, source);
      addSocket(wire.targetNode, wire.targetHandle, target);
      for (const domain of new Set([source, target, primary])) {
        domains.add(domain);
        if (!wire.concatTarget || wire.targetEndpoint === wire.concatTarget) {
          counts.set(domain, (counts.get(domain) ?? 0) + (members.length ? 1 : Math.max(1, wire.busCount)));
        }
      }
    }
    const primaryDomains = new Set(parts.map(({ primary }) => primary));
    byWire.set(wire.id, { domains, primary: primaryDomains.size === 1 ? parts[0].primary : fallback[mode] });
  }

  const isNeutral = (domain: string) => mode === 'clock' ? domain === 'static' || domain === 'comb' : domain === 'none';
  const colors = new Map([...allDomains].filter((domain) => !isNeutral(domain)).sort().map((domain, index) => [domain,
    palette[index]?.[theme] ?? `hsl(${Math.round((index * 137.508) % 360)}, 73%, ${theme === 'light' ? 34 : 67}%)`,
  ]));
  const color = (domain: string) => colors.get(domain) ?? neutral[theme];
  const socketColors = new Map([...sockets].map(([id, handles]) => {
    const result = new Map([...handles].map(([handle, domains]) => [handle,
      color(pins.get(handle)?.domain ?? (domains.size === 1 ? [...domains][0] : fallback[mode])),
    ]));
    for (const group of nodesById.get(id)?.busGroups ?? []) {
      for (const pin of group.pins) {
        if (!result.has(pin.endpoint)) result.set(pin.endpoint, color(pin[domainField[mode]] ?? singleDomain(id) ?? fallback[mode]));
      }
      const groupColors = new Set(group.pins.map((pin) => result.get(pin.endpoint)));
      if (!result.has(group.id)) result.set(group.id, groupColors.size === 1 ? [...groupColors][0]! : neutral[theme]);
    }
    return [id, result];
  }));
  const legend = [...new Set([...counts.keys(), ...state?.domainSummary?.[nodeField[mode]] ?? []])].sort()
    .map((domain) => ({ domain, color: color(domain), count: counts.get(domain) ?? 0 }));
  return { byWire, color, legend, socketColors, palette: [neutral[theme], ...colors.values()] };
}
