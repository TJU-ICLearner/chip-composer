import { createPreviewHost, type PreviewHost } from './preview/host';
import type { CanvasMessage, CrossHierarchyHop, CrossHierarchyTrace, HostMessage } from './types';

type Receiver = (message: CanvasMessage) => void;
type VSCodeApi = { postMessage(message: HostMessage): void };
type HostWindow = Window & { acquireVsCodeApi?: () => VSCodeApi };

const inboundTypes = new Set<CanvasMessage['type']>(['state', 'cursorChanged', 'widthMismatch', 'smartConnectResult',
  'verilatorResult', 'languageChanged', 'themeChanged', 'requestExportDiagram', 'requestExportReviewPack', 'openSearch',
  'openProgress', 'stitchPlan', 'instancePreview', 'operationResult', 'syncDiffResult', 'crossHierarchyTraceResult', 'bubbleUpResult']);

type HostTraceHop = {
  level_path: string[]; instance_name?: string | null; port_name: string; net_name?: string;
  clock_domain?: string | null; source_file?: string | null; line?: number | null;
};
type HostTrace = { origin?: HostTraceHop; fanin_hops: HostTraceHop[]; fanout_hops: HostTraceHop[]; truncated?: boolean };

function traceHop(hop: HostTraceHop): CrossHierarchyHop {
  const path = hop.source_file;
  return { endpoint: hop.instance_name ? `${hop.instance_name}.${hop.port_name}` : `TOP:${hop.port_name}`,
    levelPath: hop.level_path, netName: hop.net_name, clockDomain: hop.clock_domain ?? undefined,
    source: path && hop.line ? { file: /\.s?v$/i.test(path) ? 'rtl' : 'yaml', path, line: hop.line } : undefined };
}

function normalizeTrace(payload: CrossHierarchyTrace | HostTrace): CrossHierarchyTrace {
  if ('fanin' in payload) return payload;
  const origin = payload.origin && traceHop(payload.origin);
  return { origin, levelPath: origin?.levelPath ?? [], fanin: payload.fanin_hops.map(traceHop),
    fanout: payload.fanout_hops.map(traceHop), truncated: payload.truncated };
}

export class HostBridge {
  readonly preview?: PreviewHost;
  private readonly api?: VSCodeApi;
  private readonly subscribers = new Set<Receiver>();

  constructor(private readonly hostWindow: HostWindow = window) {
    this.api = hostWindow.acquireVsCodeApi?.();
    if (!this.api) this.preview = createPreviewHost((message) => this.emit(message));
  }

  post(message: HostMessage) {
    if (this.api) this.api.postMessage(message);
    else this.preview?.receive(message);
  }

  subscribe(receiver: Receiver) {
    if (!this.subscribers.size && this.api) this.hostWindow.addEventListener('message', this.onMessage);
    this.subscribers.add(receiver);
    return () => {
      this.subscribers.delete(receiver);
      if (!this.subscribers.size && this.api) this.hostWindow.removeEventListener('message', this.onMessage);
    };
  }

  private readonly onMessage = (event: MessageEvent) => {
    const message = event.data;
    if (!message || typeof message !== 'object' || !inboundTypes.has(message.type)) return;
    if (message.type === 'crossHierarchyTraceResult' && message.payload) {
      this.emit({ ...message, payload: normalizeTrace(message.payload) });
    } else if (message.type === 'bubbleUpResult' && typeof message.payload?.applied === 'boolean') {
      const { applied, top_port_name, conflicts } = message.payload;
      this.emit({ ...message, payload: { ok: applied, topPortName: top_port_name, error: conflicts?.join(' · ') || undefined } });
    } else {
      this.emit(message);
    }
  };

  private emit(message: CanvasMessage) {
    this.subscribers.forEach((receiver) => receiver(message));
  }
}
