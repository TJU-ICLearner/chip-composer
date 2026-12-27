import type { CanvasEdge, CanvasNode, CrossHierarchyHop, CrossHierarchyTrace, TraceDirection } from '../types';
import { endpoints } from '../preview/fixture';

type Level = { nodes: CanvasNode[]; connections: CanvasEdge[] };
type TracePoint = { levelPath: string[]; endpoint: string; netName?: string; clockDomain?: string };

export function tracePreviewLevels(payload: { endpointOrNet: string; levelPath: string[]; direction?: TraceDirection },
  getLevel: (path: string[]) => Level | undefined): CrossHierarchyTrace {
  const { endpointOrNet, levelPath, direction } = payload;
  const result: CrossHierarchyTrace = { endpointOrNet, levelPath, fanin: [], fanout: [] };
  const start = getLevel(levelPath);
  if (!start) return result;
  const wire = start.connections.find((item) => item.netName === endpointOrNet || item.netId === endpointOrNet);
  const endpoint = endpoints(start.nodes).has(endpointOrNet) ? endpointOrNet : wire?.sourceEndpoint;
  if (!endpoint) return result;
  const origin = { endpoint, levelPath, netName: wire?.netName, clockDomain: wire?.clockDomain };

  function describe(point: TracePoint, level: Level): CrossHierarchyHop {
    const entry = endpoints(level.nodes).get(point.endpoint);
    const local = level.connections.find((wire) => wire.sourceEndpoint === point.endpoint || wire.targetEndpoint === point.endpoint);
    return { ...point, netName: point.netName ?? local?.netName,
      clockDomain: entry?.pin.clockDomain ?? point.clockDomain ?? local?.clockDomain ?? entry?.node.clockDomains?.[0] };
  }

  function walk(outgoing: boolean) {
    const queue = [origin as TracePoint];
    const visited = new Set<string>();
    const hops: CrossHierarchyHop[] = [];
    for (let index = 0; index < queue.length; index++) {
      const point = queue[index];
      const key = JSON.stringify([point.levelPath, point.endpoint]);
      if (visited.has(key)) continue;
      visited.add(key);
      const level = getLevel(point.levelPath);
      if (!level) continue;
      const entry = endpoints(level.nodes).get(point.endpoint);
      if (!entry) continue;
      if (index) hops.push(describe(point, level));
      for (const wire of level.connections) {
        const next = outgoing && wire.sourceEndpoint === point.endpoint ? wire.targetEndpoint :
          !outgoing && wire.targetEndpoint === point.endpoint ? wire.sourceEndpoint : undefined;
        if (next) queue.push({ endpoint: next, levelPath: point.levelPath, netName: wire.netName, clockDomain: wire.clockDomain });
      }
      const { node, pin } = entry;
      if (node.kind === 'ip' && node.hasChildren && ((pin.direction === 'INPUT') === outgoing)) {
        queue.push({ levelPath: [...point.levelPath, node.id], endpoint: `TOP:${pin.portName}` });
      }
      if (node.kind.startsWith('top_') && point.levelPath.length && ((pin.direction === 'OUTPUT') === outgoing)) {
        queue.push({ levelPath: point.levelPath.slice(0, -1), endpoint: `${point.levelPath.at(-1)}.${pin.portName}` });
      }
    }
    return hops;
  }

  return { ...result, origin: describe(origin, start), fanin: direction === 'fanout' ? [] : walk(false),
    fanout: direction === 'fanin' ? [] : walk(true) };
}
