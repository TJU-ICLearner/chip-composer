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
export const unassignedPower = '';
const fallback = { clock: 'comb', reset: 'none', power: unassignedPower };
const domainField = { clock: 'clockDomain', reset: 'resetDomain', power: 'powerDomain' } as const;
const nodeField = { clock: 'clockDomains', reset: 'resetDomains' } as const;

export type DomainLegendEntry = { domain: string; color: string; count: number; voltage?: number; alwaysOn?: boolean };

export const crossingColors = {
  planned: { light: '#087852', dark: '#4ade80' },
  unplanned: { light: '#bc2547', dark: '#fb617c' },
  cdcHalo: { light: '#be750e', dark: '#fbbf24' },
  rdc: { light: '#aa246e', dark: '#f460a8' },
};

export function cdcStatus(wire: CanvasEdge) {
  return wire.cdcClassification ?? (wire.cdcCrossing ? 'unplanned' : undefined);
}

type WireDomains = { source: string; target: string; primary: string };
type DomainMember = Pick<CanvasEdge, 'sourceEndpoint' | 'targetEndpoint' | 'clockDomain' | 'resetDomain' | 'cdcCrossing' |
  'rdcCrossing' | 'powerDomain' | 'powerCrossing'>;

export function buildDomainView(mode: DomainMode, theme: Theme, state: CanvasState | undefined,
  nodes: CanvasNode[], wires: CanvasEdge[]) {
  const byNode = new Map(nodes.map((node) => [node.id, mode === 'power' ? [node.powerDomain ?? unassignedPower] : node[nodeField[mode]] ?? []]));
  const nodesById = new Map(nodes.map((node) => [node.id, node]));
  const pinDomain = mode === 'power' ? () => undefined : (pin: CanvasNode['busGroups'][number]['pins'][number]) => pin[domainField[mode]];
  const pins = new Map(nodes.flatMap((node) => node.busGroups.flatMap((group) => group.pins.map((pin) =>
    [pin.endpoint, { domain: pinDomain(pin), nodeId: node.id }] as const))));
  const singleDomain = (id: string) => byNode.get(id)?.length === 1 ? byNode.get(id)?.[0] || undefined : undefined;
  const counts = new Map<string, number>();
  const powerDomains = new Map(state?.powerSummary?.domains.map((domain) => [domain.name, domain]));
  const declared = mode === 'power' ? [...powerDomains.keys()] : state?.domainSummary?.[nodeField[mode]] ?? [];
  const allDomains = new Set(declared);
  const byWire = new Map<string, { primary: string; domains: Set<string> }>();
  const sockets = new Map<string, Map<string, Set<string>>>();

  function resolve(wire: CanvasEdge, member: DomainMember = wire): WireDomains {
    const a = pins.get(member.sourceEndpoint);
    const b = pins.get(member.targetEndpoint);
    const explicit = member[domainField[mode]] ?? wire[domainField[mode]];
    if (mode === 'power') {
      const crossing = member.powerCrossing ?? wire.powerCrossing;
      const source = crossing?.srcDomain ?? singleDomain(a?.nodeId ?? wire.sourceNode);
      const target = crossing?.dstDomain ?? singleDomain(b?.nodeId ?? wire.targetNode);
      const primary = explicit ?? source ?? target ?? unassignedPower;
      return { source: source ?? primary, target: target ?? primary, primary };
    }
    const cdc = member.cdcCrossing ?? wire.cdcCrossing;
    const rdc = member.rdcCrossing ?? wire.rdcCrossing;
    const from = mode === 'clock' ? cdc?.sourceDomain : rdc?.srcResetDomain;
    const to = mode === 'clock' ? cdc?.targetDomain : rdc?.dstResetDomain;
    const source = a?.domain ?? from ?? explicit ?? singleDomain(a?.nodeId ?? wire.sourceNode);
    const target = b?.domain ?? to ?? explicit ?? singleDomain(b?.nodeId ?? wire.targetNode);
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

  const isNeutral = (domain: string) => domain === fallback[mode] || (mode === 'clock' && domain === 'static');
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
        if (!result.has(pin.endpoint)) result.set(pin.endpoint, color(pinDomain(pin) ?? singleDomain(id) ?? fallback[mode]));
      }
      const groupColors = new Set(group.pins.map((pin) => result.get(pin.endpoint)));
      if (!result.has(group.id)) result.set(group.id, groupColors.size === 1 ? [...groupColors][0]! : neutral[theme]);
    }
    return [id, result];
  }));
  const legendDomains = new Set([...counts.keys(), ...declared]);
  if (mode === 'power') for (const node of nodes) if (node.powerDomain) legendDomains.add(node.powerDomain);
  const legend: DomainLegendEntry[] = [...legendDomains].sort((a, b) => (a ? b ? a.localeCompare(b) : -1 : 1))
    .map((domain) => ({ domain, color: color(domain), count: counts.get(domain) ?? 0,
      voltage: powerDomains.get(domain)?.voltage, alwaysOn: powerDomains.get(domain)?.alwaysOn }));
  return { byWire, color, legend, socketColors, palette: [neutral[theme], ...colors.values()] };
}
