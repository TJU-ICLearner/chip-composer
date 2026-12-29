import type { PreviewHost } from './preview/host';
import type { ArchCrossingDiff, ArchDiffSummary, ArchInstanceDiff, ArchitectureDiffReport, ArchNetDiff, ArchTieOffDiff,
  ArchTopPortDiff, CanvasMessage, CrossHierarchyHop, CrossHierarchyTrace, DiffStatus, GitRefOption, HostMessage,
  SmokeSimResult } from './types';

type Receiver = (message: CanvasMessage) => void;
type VSCodeApi = { postMessage(message: HostMessage): void };
type HostWindow = Window & { acquireVsCodeApi?: () => VSCodeApi };

const inboundTypes = new Set<CanvasMessage['type']>(['state', 'cursorChanged', 'viewSymbol', 'widthMismatch', 'smartConnectResult',
  'verilatorResult', 'languageChanged', 'themeChanged', 'requestExportDiagram', 'requestExportReviewPack', 'openSearch',
  'openProgress', 'stitchPlan', 'instancePreview', 'operationResult', 'syncDiffResult', 'crossHierarchyTraceResult',
  'bubbleUpResult', 'archDiffResult', 'smokeSimResult', 'sdcUpfResult', 'gitRefs']);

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

type HostSmokeSimResult = Pick<SmokeSimResult, 'passed' | 'summary' | 'stdout' | 'stderr'> & {
  exit_code: number; top_module: string; cycles_run: number; clocks_driven: string[]; resets_driven: string[];
  outputs_checked: number; duration_ms: number;
};

function normalizeSmokeResult(payload: SmokeSimResult | HostSmokeSimResult): SmokeSimResult {
  if ('topModule' in payload) return payload;
  return { passed: payload.passed, exitCode: payload.exit_code, topModule: payload.top_module, cyclesRun: payload.cycles_run,
    clocksDriven: payload.clocks_driven, resetsDriven: payload.resets_driven, outputsChecked: payload.outputs_checked,
    summary: payload.summary, stdout: payload.stdout, stderr: payload.stderr, durationMs: payload.duration_ms };
}

function asStatus(value: unknown): DiffStatus {
  const s = typeof value === 'string' ? value.toLowerCase() : '';
  if (s === 'added' || s === 'removed' || s === 'modified') return s;
  return 'unchanged';
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function normalizeArchDiff(raw: any): ArchitectureDiffReport {
  const instanceDiffs: ArchInstanceDiff[] = (raw.instanceDiffs ?? raw.instance_diffs ?? []).map((item: any) => ({
    name: item.name ?? item.instance ?? item.instance_name ?? '',
    status: asStatus(item.status),
    module: item.module ?? item.newModule ?? item.new_module ?? item.oldModule ?? item.old_module,
    oldModule: item.oldModule ?? item.old_module,
    newModule: item.newModule ?? item.new_module,
    paramChanges: item.paramChanges ?? item.param_changes,
    detail: item.detail,
  }));
  const netDiffs: ArchNetDiff[] = (raw.netDiffs ?? raw.net_diffs ?? []).map((item: any) => ({
    netName: item.netName ?? item.net_name ?? item.name ?? '',
    edgeId: item.edgeId ?? item.edge_id,
    status: asStatus(item.status),
    source: item.source ?? item.source_endpoint,
    target: item.target ?? item.target_endpoint,
    oldTarget: item.oldTarget ?? item.old_target,
    newTarget: item.newTarget ?? item.new_target,
    oldWidth: item.oldWidth ?? item.old_width,
    newWidth: item.newWidth ?? item.new_width,
    detail: item.detail,
  }));
  const topPortDiffs: ArchTopPortDiff[] = (raw.topPortDiffs ?? raw.top_port_diffs ?? []).map((item: any) => ({
    name: item.name ?? item.port_name ?? '',
    status: asStatus(item.status),
    direction: item.direction ?? item.newDirection ?? item.new_direction,
    oldDirection: item.oldDirection ?? item.old_direction,
    newDirection: item.newDirection ?? item.new_direction,
    oldWidth: item.oldWidth ?? item.old_width,
    newWidth: item.newWidth ?? item.new_width,
    detail: item.detail,
  }));
  const tieOffDiffs: ArchTieOffDiff[] = (raw.tieOffDiffs ?? raw.tie_off_diffs ?? []).map((item: any) => ({
    endpoint: item.endpoint ?? item.port ?? '',
    status: asStatus(item.status),
    oldValue: item.oldValue ?? item.old_value,
    newValue: item.newValue ?? item.new_value,
    detail: item.detail,
  }));
  const crossingDiffs: ArchCrossingDiff[] = (raw.crossingDiffs ?? raw.crossing_diffs ?? []).map((item: any) => ({
    kind: item.kind ?? item.crossing_kind ?? 'cdc',
    netName: item.netName ?? item.net_name ?? '',
    edgeId: item.edgeId ?? item.edge_id,
    status: item.status ?? 'modified',
    sourceDomain: item.sourceDomain ?? item.source_domain,
    targetDomain: item.targetDomain ?? item.target_domain,
    detail: item.detail,
  }));
  const rawSummary = raw.summary ?? {};
  const summary: ArchDiffSummary = {
    addedInstances: rawSummary.addedInstances ?? rawSummary.added_instances ?? instanceDiffs.filter((d) => d.status === 'added').length,
    removedInstances: rawSummary.removedInstances ?? rawSummary.removed_instances ?? instanceDiffs.filter((d) => d.status === 'removed').length,
    modifiedInstances: rawSummary.modifiedInstances ?? rawSummary.modified_instances ?? instanceDiffs.filter((d) => d.status === 'modified').length,
    addedNets: rawSummary.addedNets ?? rawSummary.added_nets ?? netDiffs.filter((d) => d.status === 'added').length,
    removedNets: rawSummary.removedNets ?? rawSummary.removed_nets ?? netDiffs.filter((d) => d.status === 'removed').length,
    modifiedNets: rawSummary.modifiedNets ?? rawSummary.modified_nets ?? netDiffs.filter((d) => d.status === 'modified').length,
    addedTopPorts: rawSummary.addedTopPorts ?? rawSummary.added_top_ports,
    removedTopPorts: rawSummary.removedTopPorts ?? rawSummary.removed_top_ports,
    modifiedTopPorts: rawSummary.modifiedTopPorts ?? rawSummary.modified_top_ports,
    tieOffChanges: rawSummary.tieOffChanges ?? rawSummary.tie_off_changes ?? tieOffDiffs.length,
    resolvedCrossings: rawSummary.resolvedCrossings ?? rawSummary.resolved_crossings ??
      crossingDiffs.filter((d) => d.status === 'resolved' || d.status === 'removed').length,
    newCrossings: rawSummary.newCrossings ?? rawSummary.new_crossings ??
      crossingDiffs.filter((d) => d.status === 'new' || d.status === 'added').length,
  };
  const rawNodeStatuses = raw.nodeStatuses ?? raw.node_statuses ?? {};
  const nodeStatuses: Record<string, DiffStatus> = Object.fromEntries(
    Object.entries(rawNodeStatuses).map(([key, value]) => [key, asStatus(value)]),
  );
  const rawEdgeStatuses = raw.edgeStatuses ?? raw.edge_statuses ?? {};
  const edgeStatuses: Record<string, DiffStatus> = Object.fromEntries(
    Object.entries(rawEdgeStatuses).map(([key, value]) => [key, asStatus(value)]),
  );
  return {
    baseLabel: raw.baseLabel ?? raw.base_label ?? 'HEAD',
    headLabel: raw.headLabel ?? raw.head_label ?? 'Working Tree',
    instanceDiffs, netDiffs, topPortDiffs, tieOffDiffs, crossingDiffs,
    nodeStatuses, edgeStatuses, summary,
    ...(raw.error ? { error: String(raw.error) } : {}),
  };
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function normalizeGitRefs(raw: any): GitRefOption[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  return raw.map((item) => typeof item === 'string'
    ? { ref: item, label: item }
    : { ref: String(item.ref ?? item.name ?? ''), label: String(item.label ?? item.ref ?? item.name ?? '') });
}

export class HostBridge {
  preview?: PreviewHost;
  readonly previewReady?: Promise<PreviewHost>;
  private readonly api?: VSCodeApi;
  private readonly subscribers = new Set<Receiver>();

  constructor(private readonly hostWindow: HostWindow = window) {
    this.api = hostWindow.acquireVsCodeApi?.();
    if (!this.api) {
      this.previewReady = import('./preview/host').then(({ createPreviewHost }) =>
        this.preview = createPreviewHost((message) => this.emit(message)));
    }
  }

  post(message: HostMessage) {
    if (this.api) this.api.postMessage(message);
    else if (this.preview) this.preview.receive(message);
    else void this.previewReady?.then((preview) => preview.receive(message));
  }

  openOriginalRtl() {
    this.post({ type: 'openOriginalRtl' });
  }

  previewRtlChanges() {
    this.post({ type: 'previewRtlChanges' });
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
    } else if (message.type === 'archDiffResult' && message.payload) {
      const diff = normalizeArchDiff(message.payload.diff ?? message.payload);
      const gitRefs = normalizeGitRefs(message.payload.gitRefs ?? message.payload.git_refs);
      this.emit({ ...message, payload: { diff, ...(gitRefs ? { gitRefs } : {}) } });
    } else if (message.type === 'smokeSimResult' && message.payload) {
      this.emit({ ...message, payload: normalizeSmokeResult(message.payload) });
    } else {
      this.emit(message);
    }
  };

  private emit(message: CanvasMessage) {
    this.subscribers.forEach((receiver) => receiver(message));
  }
}
