import { bundleMembers, syncIds } from './graph';
import type { CanvasEdge, CanvasState, SymbolTarget } from './types';

type PinHit = { nodeId: string; endpoint: string };
type WireHit = { edgeId: string; connId?: string };
type Signal = {
  wire: WireHit;
  source: string;
  target: string;
  aliases: (string | undefined)[];
  netName?: string;
  line?: number | null;
};

export type SymbolFocus = {
  label: string;
  pins: Map<string, PinHit>;
  nodeIds: Set<string>;
  wires: WireHit[];
  primary?: PinHit;
};

export function matchesFocusedWire(focus: SymbolFocus, edge: CanvasEdge & { originId?: string }) {
  return focus.wires.some(({ edgeId, connId }) => edge.id === edgeId ||
    (edge.originId === edgeId && (connId === undefined || edge.connIds.includes(connId))));
}

export function resolveSymbolFocus(state: CanvasState, target: SymbolTarget): SymbolFocus | undefined {
  const symbol = target.symbol.trim();
  if (!symbol) return;
  const ips = state.nodes.filter(({ kind }) => kind === 'ip');
  const boundary = new Set(state.nodes.filter(({ kind }) => kind === 'top_inputs' || kind === 'top_outputs' || kind === 'top_inouts'));
  const pins = state.nodes.flatMap((node) => node.busGroups.flatMap((group) =>
    group.pins.map((pin) => ({ node, group, pin }))));
  const byEndpoint = new Map(pins.map((entry) => [entry.pin.endpoint, entry]));
  const edgesById = new Map(state.edges.map((edge) => [edge.id, edge]));
  const signals = state.edges.flatMap<Signal>((edge) => {
    const members = edge.isBus && edge.signalKind !== 'sv_interface' && !edge.interfaceType ? bundleMembers(edge) : [];
    if (!members.length) {
      return [{ wire: { edgeId: edge.id }, source: edge.sourceEndpoint, target: edge.targetEndpoint,
        aliases: [edge.id, edge.netId, edge.netName, ...edge.connIds], netName: edge.netName }];
    }
    // The bundle inherits net fields from its first member. Keep other members individually addressable.
    return members.map((member, index) => ({
      wire: { edgeId: edge.id, connId: member.connId }, source: member.sourceEndpoint, target: member.targetEndpoint,
      aliases: [edge.id, member.connId, member.netId ?? (index === 0 ? edge.netId : undefined),
        member.netName ?? (index === 0 ? edge.netName : undefined)],
      netName: member.netName ?? (index === 0 ? edge.netName : undefined),
      line: target.fileKind === 'yaml' ? member.yamlLine : member.verilogLine,
    }));
  });
  const netNames = [target.netName, symbol];
  const instanceNames = [target.instanceName, symbol];

  function result(selected: Signal[], endpoints: string[] = [], nodes: string[] = [], primaryEndpoint = endpoints[0]): SymbolFocus {
    const nodeIds = new Set(nodes);
    const matchedPins = new Map<string, PinHit>();
    for (const endpoint of [...endpoints, ...selected.flatMap(({ source, target }) => [source, target])]) {
      const owner = byEndpoint.get(endpoint)?.node;
      if (!owner) continue;
      nodeIds.add(owner.id);
      matchedPins.set(endpoint, { nodeId: owner.id, endpoint });
    }
    for (const { wire } of selected) {
      const edge = edgesById.get(wire.edgeId)!;
      nodeIds.add(edge.sourceNode);
      nodeIds.add(edge.targetNode);
    }
    const primary = matchedPins.get(primaryEndpoint);
    const pinLabel = primary && (primary.endpoint.startsWith('TOP:') ? primary.endpoint.slice(4) : primary.endpoint);
    const netLabel = target.netName && (target.netName !== symbol || !pinLabel) ? target.netName
      : selected.find((signal) => signal.netName)?.netName;
    const label = pinLabel ? [...new Set([pinLabel, netLabel].filter(Boolean))].join(' · ') : symbol;
    return { label, pins: matchedPins, nodeIds, wires: selected.map(({ wire }) => wire), primary };
  }

  function attached(endpoints: string[]) {
    const matches = new Set(endpoints);
    return signals.filter(({ source, target }) => matches.has(source) || matches.has(target));
  }

  function match(partial: boolean) {
    const named = (values: (string | undefined)[], names: (string | undefined)[]) => values.some((value) => value &&
      names.some((name) => name && (partial ? value.toLowerCase().includes(name.toLowerCase()) : value === name)));
    const exactPin = target.instanceName && target.portName && pins.find(({ node, pin }) => node.kind === 'ip' &&
      named([node.id, node.title, node.subtitle], [target.instanceName]) &&
      named([pin.portName, pin.endpoint], [target.portName]));
    if (exactPin) {
      const endpoint = exactPin.pin.endpoint;
      const connected = attached([endpoint]);
      if (target.kind === 'net') {
        const names = [target.netName ?? symbol];
        const branches = signals.filter(({ aliases }) => named(aliases, names));
        return result([...new Set([...connected, ...branches])], [endpoint]);
      }
      return result(connected, [endpoint]);
    }
    const nets = signals.filter(({ aliases }) => named(aliases, netNames));
    if (nets.length) return result(nets);
    const top = pins.filter(({ node, group, pin }) => boundary.has(node) &&
      named([pin.portName, pin.endpoint, group.id, group.label], [symbol])).map(({ pin }) => pin.endpoint);
    if (top.length) return result(attached(top), top);
    const instances = ips.filter((node) => named([node.id, node.title, node.subtitle], instanceNames));
    if (instances.length) return result([], [], instances.map(({ id }) => id));
  }

  const pathKey = (path?: string) => {
    if (!path) return undefined;
    const normalized = path.replace(/\\/g, '/');
    const root = state.yamlPath.replace(/\\/g, '/').replace(/[^/]+$/, '');
    const absolute = /^(?:[a-z]:)?\//i.test(normalized) ? normalized : root + normalized;
    const parts: string[] = [];
    for (const part of absolute.split('/')) {
      if (part === '..') parts.pop();
      else if (part !== '.') parts.push(part);
    }
    return parts.join('/');
  };
  const targetPath = pathKey(target.filePath);
  const activePath = pathKey(target.fileKind === 'yaml' ? state.yamlPath :
    state.hierarchyContext?.rtlFile || state.originalRtlPath || state.wrapperPath);
  if (targetPath && targetPath !== activePath) {
    const child = ips.filter((node) => pathKey(node.sourceFile) === targetPath);
    if (child.length === 1) return result([], [], [child[0].id]);
  }

  const exact = match(false);
  if (exact) return exact;
  if (target.line && targetPath && targetPath === activePath) {
    const fileKind = target.fileKind ?? 'verilog';
    const mapped = fileKind === 'verilog' && Boolean(state.originalRtlPath && state.sourceLineMap);
    const ids = mapped ? new Set(Object.entries(state.sourceLineMap ?? {}).filter(([, line]) => line === target.line)
      .map(([key]) => key.replace(/^(ip|pin|port|conn):/, ''))) : syncIds(state, { fileKind, line: target.line });
    const endpoints = pins.filter(({ pin }) => ids.has(pin.endpoint)).map(({ pin }) => pin.endpoint);
    const nodes = state.nodes.filter(({ id }) => ids.has(id)).map(({ id }) => id);
    const matchingSignals = mapped ? [] : signals.filter(({ line }) => line === target.line);
    const lineEdges = new Set(matchingSignals.map(({ wire }) => wire.edgeId));
    const wires = signals.filter(({ wire }) => ids.has(wire.connId ?? '') ||
      ids.has(wire.edgeId) && !lineEdges.has(wire.edgeId));
    if (nodes.length || endpoints.length || wires.length || matchingSignals.length) {
      return result([...new Set([...matchingSignals, ...wires, ...attached(endpoints)])], endpoints, nodes);
    }
  }
  // An unqualified RTL declaration can still identify a single IP pin on this level.
  if (target.kind === 'auto' || target.kind === 'port' || !target.kind) {
    const candidates = pins.filter(({ node, pin }) => node.kind === 'ip' && [pin.endpoint, pin.portName].includes(symbol));
    if (candidates.length === 1) {
      const endpoint = candidates[0].pin.endpoint;
      return result(attached([endpoint]), [endpoint]);
    }
  }
  return match(true);
}
