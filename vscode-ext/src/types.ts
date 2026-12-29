export type Language = 'en' | 'zh';
export type FileKind = 'yaml' | 'verilog';
export type CanvasTheme = 'light' | 'dark';
export type ThemeSetting = 'auto' | CanvasTheme;
export type SignalKind = 'clock' | 'reset' | 'bus_ctrl' | 'bus_data' | 'irq' | 'inout' | 'sv_interface' | 'signal';
export type TableFormat = 'csv' | 'yaml' | 'json';
export type DiagramFormat = 'svg' | 'png';
type LayoutPositions = Record<string, { x: number; y: number }>;
type LayoutPortOrder = Record<string, string[]>;
type LayoutEdgeWaypoints = Record<string, Array<{ x: number; y: number }>>;

export interface CanvasRegion {
  id: string;
  label: string;
  nodeIds: string[];
  color?: string;
}

export interface BusMemberTemplate {
  role: string;
  aliases: string[];
  direction_from_master: 'out' | 'in' | 'inout';
  required: boolean;
  width_hint: number | null;
}

export interface BusProtocolTemplate {
  name: string;
  display_name: string;
  signal_class: string;
  color_hex: string | null;
  master_prefixes: string[];
  slave_prefixes: string[];
  members: BusMemberTemplate[];
  min_match_members: number;
}

export interface NamingConvention {
  net_template: string;
  header_template: string;
  author: string;
  company: string;
  indent_spaces: number;
  port_align: boolean;
  signal_prefix: string;
}

export interface TeamConventions {
  busTemplates: BusProtocolTemplate[];
  naming: NamingConvention | null;
}

export interface IpxactExportResult {
  xmlPath: string;
  vlnv: string;
  schemaVersion: '1685-2014' | '1685-2009';
  portCount: number;
  busInterfaceCount: number;
}

export interface IpxactImportResult extends ProjectResult {
  vlnv: string;
  moduleName: string;
  portCount: number;
  busInterfaceCount: number;
  warnings: string[];
  canvasState: CanvasState;
}

export interface ReviewPackExportResult {
  outputDir: string;
  markdownPath: string;
  htmlPath: string;
  svgPath: string;
  summary: Record<string, unknown>;
}

export interface SyncPort {
  portName: string;
  direction: 'INPUT' | 'OUTPUT' | 'INOUT';
  width: number | null;
  range: string;
}

export interface SyncRename {
  oldPort: string;
  newPort: string;
  confidence?: number;
}

export interface IpSyncDiffPayload {
  hasChanges: boolean;
  modules: {
    module: string;
    addedPorts: SyncPort[];
    removedPorts: SyncPort[];
    widthChangedPorts: { portName: string; oldWidth: number | null; newWidth: number | null; oldRange?: string; newRange?: string }[];
    directionChangedPorts?: { portName: string; oldDirection: string; newDirection: string }[];
  }[];
  affectedConnections: { source: string; destination: string; connId?: string; netName?: string; reason?: string }[];
  suggestedRenames: (SyncRename | [string, string])[];
  diagnostics?: string[];
}

export interface InterfaceBindingInfo {
  bindingId: string;
  interfaceType: string;
  instanceName: string;
  source: string;
  destination: string;
  sourceModport: string;
  destinationModport: string;
  params: Record<string, string>;
}

export interface SurgicalPatchHunk {
  startLine: number;
  endLine: number;
  before: string;
  after: string;
  description: string;
}

export interface SurgicalPatchResult {
  ok: boolean;
  patchedText: string;
  unifiedDiff: string;
  hunks: SurgicalPatchHunk[];
  unpatchableReasons: string[];
  preservedCommentCount: number;
}

export interface PinPort {
  clockDomain?: string;
  resetDomain?: string;
  endpoint: string;
  portName: string;
  direction: 'INPUT' | 'OUTPUT' | 'INOUT';
  width: number | null;
  range: string;
  connected: boolean;
  tieOff: string;
  isFloating?: boolean;
  stale: boolean;
  hasError: boolean;
  hasWarning: boolean;
  yamlLine: number | null;
  verilogLine: number | null;
  signalKind?: SignalKind;
}

export interface BusGroup {
  interfaceId?: string;
  id: string;
  label: string;
  protocol: string;
  side: 'left' | 'right';
  count: number;
  pins: PinPort[];
}

export interface CanvasFsmInfo {
  module_name: string;
  fsm_name: string;
  state_var: string;
  next_state_var: string | null;
  reset_state: string | null;
  source_file: string | null;
  commonGuard?: string;
  line: number | null;
  states: { name: string; is_reset: boolean; is_reachable: boolean; is_deadlock: boolean; line: number | null }[];
  transitions: { src: string; dst: string; condition: string; fullCondition?: string; line: number | null }[];
  issues: { code: string; severity: 'ERROR' | 'WARNING'; message: string; state: string | null; line: number | null }[];
}

export interface CanvasNode {
  parameters?: Parameter[];
  id: string;
  kind: 'top_input' | 'top_inout' | 'top_output' | 'ip';
  title: string;
  subtitle: string;
  params: Record<string, string>;
  yamlLine: number | null;
  verilogLine: number | null;
  sourceFile: string;
  sourceLine: number | null;
  hasError: boolean;
  hasWarning: boolean;
  busGroups: BusGroup[];
  hasChildren?: boolean;
  childCount?: number;
  subSpecPath?: string;
  clockDomains?: string[];
  resetDomains?: string[];
  powerDomain?: string;
  cdcSyncKind?: string | null;
  fsms?: CanvasFsmInfo[];
  regionId?: string;
}

export interface PowerCrossing {
  srcDomain: string;
  dstDomain: string;
  needsIso: boolean;
  needsLs: boolean;
  classification: 'protected' | 'unprotected';
  protectedKind?: string;
}

export type ResetPolarity = 'active_low' | 'active_high';

export interface ClockResetTreeNode {
  label: string;
  nodeId?: string;
  endpoint?: string;
  polarity?: ResetPolarity;
  children?: ClockResetTreeNode[];
}

export interface ClockResetTreeReport {
  clockTrees: ClockResetTreeNode[];
  resetTrees: ClockResetTreeNode[];
  issues?: { code: string; severity?: string; message: string; netName?: string; endpoints?: string[] }[];
  summary?: Record<string, number>;
}

export type AddressValue = number | string;

export interface AddressRegion {
  id: string;
  slave: string;
  start: AddressValue;
  end: AddressValue;
  protocol?: string;
  busName?: string;
  addrSpace?: string;
  sizeBytes?: number;
  access?: string;
  description?: string;
}

export interface AddressMapReport {
  regions: AddressRegion[];
  issues?: { code: string; severity?: string; message: string; regionIds?: string[]; instances?: string[]; addrSpace?: string }[];
  matrix?: {
    masters: string[];
    slaves: string[];
    links: { master: string; slave: string; protocol: string; masterBus?: string; slaveBus?: string; viaBridge?: string }[];
  };
  summary?: Record<string, number>;
}

export interface PowerDomainSummary {
  domains: { name: string; voltage: number; alwaysOn: boolean }[];
  unprotectedCount: number;
}

export interface DftPinMatch {
  signalKind: string;
  endpoint: string;
  connected?: boolean;
  tieOff?: string | null;
  instanceName?: string;
  moduleName?: string;
  portName?: string;
  direction?: string;
  width?: number;
  status?: 'unconnected' | 'tied' | 'connected';
}

export interface DftBroadcast {
  signalKind: string;
  topPortName?: string;
  targets?: string[];
  replaceTieOffs?: boolean;
  dryRun?: boolean;
}

export interface DftBroadcastResult {
  applied: boolean;
  signal_kind: string;
  top_port_name: string;
  net_name: string;
  connected_pins: string[];
  cleared_tie_offs: string[];
  skipped_pins: string[];
}

export interface SignoffViewsResult {
  clockResetTrees: ClockResetTreeReport;
  addressMap: AddressMapReport;
  powerReport: Record<string, unknown>;
  dftPins: DftPinMatch[];
}

export type DiffStatus = 'added' | 'removed' | 'modified' | 'unchanged';

export interface GitRefOption {
  ref: string;
  label: string;
  kind?: string;
  hash?: string;
  shortHash?: string;
  subject?: string;
  date?: string;
  author?: string;
}

export interface ArchInstanceDiff {
  name: string;
  status: DiffStatus;
  module?: string;
  oldModule?: string;
  newModule?: string;
  paramChanges?: Record<string, { old?: string | null; new?: string | null } | [string | null, string | null]>;
  detail?: string;
}

export interface ArchNetDiff {
  netName: string;
  edgeId?: string;
  status: DiffStatus;
  source?: string;
  target?: string;
  oldTarget?: string;
  newTarget?: string;
  oldWidth?: number | null;
  newWidth?: number | null;
  detail?: string;
}

export interface ArchTopPortDiff {
  name: string;
  status: DiffStatus;
  direction?: string;
  oldDirection?: string;
  newDirection?: string;
  oldWidth?: number | null;
  newWidth?: number | null;
  detail?: string;
}

export interface ArchTieOffDiff {
  endpoint: string;
  status: DiffStatus;
  oldValue?: string | null;
  newValue?: string | null;
  detail?: string;
}

export interface ArchCrossingDiff {
  kind: 'cdc' | 'rdc' | 'power' | string;
  netName: string;
  edgeId?: string;
  status: 'added' | 'removed' | 'resolved' | 'new' | 'modified' | string;
  sourceDomain?: string;
  targetDomain?: string;
  detail?: string;
}

export interface ArchDiffSummary {
  addedInstances: number;
  removedInstances: number;
  modifiedInstances: number;
  addedNets: number;
  removedNets: number;
  modifiedNets: number;
  addedTopPorts?: number;
  removedTopPorts?: number;
  modifiedTopPorts?: number;
  tieOffChanges?: number;
  resolvedCrossings?: number;
  newCrossings?: number;
  introducedCrossings?: number;
  totalChanges?: number;
}

export interface ArchitectureDiffReport {
  baseLabel: string;
  headLabel: string;
  instanceDiffs: ArchInstanceDiff[];
  netDiffs: ArchNetDiff[];
  topPortDiffs: ArchTopPortDiff[];
  tieOffDiffs: ArchTieOffDiff[];
  crossingDiffs: ArchCrossingDiff[];
  nodeStatuses: Record<string, DiffStatus>;
  edgeStatuses: Record<string, DiffStatus>;
  summary: ArchDiffSummary;
  error?: string;
}

export interface ArchDiffResult {
  diff: ArchitectureDiffReport;
  gitRefs?: GitRefOption[];
}

interface EdgeDomains {
  clockDomain?: string;
  resetDomain?: string;
  powerDomain?: string;
  powerCrossing?: PowerCrossing;
  cdcCrossing?: { sourceDomain: string; targetDomain: string; suggestion?: string };
  cdcClassification?: 'planned' | 'unplanned';
  cdcKind?: string;
  rdcCrossing?: { srcResetDomain: string; dstResetDomain: string; classification: 'planned' | 'unplanned'; waived: boolean };
}

export interface EdgeMember extends EdgeDomains {
  connId?: string;
  netId?: string;
  netName?: string;
  sourceEndpoint?: string;
  targetEndpoint?: string;
  signalKind?: SignalKind;
  sourceWidth?: number | null;
  targetWidth?: number | null;
  invert?: boolean;
  yamlLine: number | null;
  verilogLine: number | null;
  widthMapping: string;
  mappingLabel: string;
}

export interface CanvasEdge extends EdgeDomains {
  id: string;
  netId: string;
  netName: string;
  sourceNode: string;
  sourceHandle: string;
  targetNode: string;
  targetHandle: string;
  sourceEndpoint: string;
  targetEndpoint: string;
  isBus: boolean;
  busCount: number;
  label: string;
  signals: string[];
  connIds: string[];
  members?: EdgeMember[];
  widthMapping: string;
  mappingLabel: string;
  sourceWidth?: number | null;
  targetWidth?: number | null;
  mappingMsb?: number | null;
  mappingLsb?: number | null;
  mappingCustom?: string;
  srcSlice?: string;
  dstSlice?: string;
  allowedMappings?: string[];
  invert?: boolean;
  isInout: boolean;
  signalKind?: SignalKind;
  interfaceType?: string;
  isStale: boolean;
  hasError: boolean;
  hasWarning: boolean;
  yamlLine: number | null;
  verilogLine: number | null;
}

export interface BreadcrumbEntry {
  instance: string;
  module: string;
  sourceFile?: string;
  specPath?: string;
}

export interface HierarchyContext {
  mode: 'editable' | 'readonly_rtl';
  canPromoteEditable: boolean;
  rtlFile?: string;
  specPath?: string;
  breadcrumb: BreadcrumbEntry[];
}

export type PadSide = 'NORTH' | 'SOUTH' | 'EAST' | 'WEST';
export interface IoPadEntry {
  pinNumber: number;
  side: PadSide;
  padName: string;
  portName: string | null;
  padCell: string;
  ioType: 'IN' | 'OUT' | 'INOUT' | 'PWR' | 'GND' | 'ANALOG';
  driveMa: number;
  pull: 'none' | 'up' | 'down';
  powerDomain: string;
  altFuncs: string[];
}
export interface IoPadRingReport {
  packageName: string;
  entries: IoPadEntry[];
  sides: Record<PadSide, IoPadEntry[]>;
  issues: { code: string; severity: string; message: string; pinNumber: number | null; padName: string | null }[];
  summary: Record<string, number>;
}

export type RtlRenderMode = 'original_exact' | 'surgical_patch' | 'clean_wrapper';
export type RtlPreviewMode = 'auto' | Exclude<RtlRenderMode, 'original_exact'>;

export interface PreviewRtlChangesResult {
  originalRtlPath?: string | null;
  originalText: string;
  proposedText: string;
  wrapperPath: string;
  renderMode: RtlRenderMode;
  hasChanges: boolean;
  hunkCount: number;
  unifiedDiff: string;
  canApplyPatch: boolean;
  reason?: string | null;
  partialImport?: boolean;
  lossSummary?: string[];
}

export interface CanvasState {
  editMode?: EditMode;
  originalRtlPath?: string | null;
  sourceLineMap?: Record<string, number>;
  rtlRenderMode?: RtlRenderMode;
  sourceHasChanges?: boolean;
  patchHunkCount?: number;
  patchUnifiedDiff?: string;
  patchFallbackReason?: string | null;
  partialImport?: boolean;
  domainSummary?: { clockDomains: string[]; resetDomains: string[]; filteredPrimitiveCount: number };
  clockResetTrees?: ClockResetTreeReport;
  addressMap?: AddressMapReport;
  powerSummary?: PowerDomainSummary;
  dftPins?: DftPinMatch[];
  ioPadRing?: IoPadRingReport;
  issues?: Issue[];
  concats?: { target: string; sources: string[]; verilogLine?: number }[];
  protocolVersion: 2;
  topModule: string;
  language: string;
  yamlPath: string;
  wrapperPath: string;
  wrapperCode: string;
  stats: {
    ips: number;
    modules: number;
    connections: number;
    topPorts: number;
    drcErrors: number;
    drcWarnings: number;
  };
  ipTree: IpTreeEntry[];
  designHierarchy?: DesignHierarchy;
  hierarchyContext?: HierarchyContext;
  nodes: CanvasNode[];
  edges: CanvasEdge[];
  savedPositions?: LayoutPositions;
  portOrder?: LayoutPortOrder;
  edgeWaypoints?: LayoutEdgeWaypoints;
  gitRefs?: GitRefOption[];
  regions?: CanvasRegion[];
  teamConventions?: TeamConventions;
  drcFindings: DrcFinding[];
  lineIndex: { yaml: Record<string, string[]>; verilog: Record<string, string[]> };
}

export interface IpTreeEntry {
  kind: 'ip_package';
  id: string;
  label: string;
  sourcePath: string;
  topModule: string;
  inCanvas: boolean;
  instanceNames: string[];
  hierarchy: HierarchyNode[];
}

export interface HierarchyNode {
  instance: string;
  module: string;
  ports: number;
  params: Record<string, string>;
  sourceFile: string;
  sourceLine: number;
  isBlackbox: boolean;
  children: HierarchyNode[];
}

export interface TopPortTreeEntry {
  endpoint: string;
  name: string;
  direction: 'INPUT' | 'OUTPUT' | 'INOUT';
  width: number | null;
  range: string;
  verilogLine: number;
  yamlLine: number;
}

export interface InstanceHierarchyEntry {
  instance: string;
  module: string;
  ipPackage: string;
  ports: number;
  params: Record<string, string>;
  wrapperLine: number;
  yamlLine: number;
  sourceFile: string;
  sourceLine: number;
  children: HierarchyNode[];
}

export interface DesignHierarchy {
  topModule: string;
  wrapperFile: string;
  wrapperLine: number;
  topPorts: TopPortTreeEntry[];
  instances: InstanceHierarchyEntry[];
}

export interface DrcFinding {
  id?: string;
  ruleId: string;
  severity: 'ERROR' | 'WARNING' | 'INFO';
  instance: string;
  port: string;
  endpoint: string;
  net: string;
  description: string;
  rtlFile: string;
  rtlLine: number;
  yamlLine: number;
  verilogLine: number;
  waived: boolean;
  quickFixes: QuickFix[];
}

export interface QuickFix {
  id: string;
  action: 'export_to_top' | 'import_from_top' | 'tie_off_0' | 'waive';
  title: string;
  endpoint: string;
  ruleId?: string;
}

export interface WidthMismatchPrompt {
  source: string;
  target: string;
  sourceWidth: number;
  targetWidth: number;
  allowedMappings: string[];
  screenX: number;
  screenY: number;
}

export interface SmartConnectMismatch {
  source: string;
  target: string;
  sourceWidth: number;
  targetWidth: number;
  allowedMappings: string[];
  rule: string;
  reason: string;
}

export type ConnectMessage = {
  type: 'connect';
  source: string;
  target: string;
  isBus?: boolean;
  widthMapping?: string;
  msb?: number | null;
  lsb?: number | null;
  customPad?: string;
  replaceExisting?: boolean;
};

export type Target = { path: string; kind: 'file' | 'folder'; explicit: boolean };
export type Issue = {
  code: string; severity: 'info' | 'warning' | 'error'; message: string;
  path?: string; line?: number; expression?: string;
};
export type Intent = 'project' | 'wrapper' | 'composition' | 'leaf' | 'header';
export type ScanIntent = Intent | 'choose' | 'empty';
export type EditMode = 'readonly' | 'surgical' | 'full';
export type SessionMode = 'existing' | 'draft' | 'inspect';
export type Candidate = {
  id: string; kind: Intent; path: string; top?: string; line?: number;
  unitId: string; children: number; unresolved: number; reasons: string[];
};
export type Doc = { filePath: string; text: string; bundleBuses: boolean };
export type Snapshot = ProjectResult & {
  fingerprint: string; inputPaths: string[]; issues: Issue[]; lossless: boolean;
};
export type SmartSession = Snapshot & { mode: SessionMode; originalRtl?: string };
export type ScanProgress = { scanId: string; phase: 'walk' | 'parse' | 'elaborate'; done: number; total?: number };
export type ScanResult = {
  scanId: string; fingerprint: string; intent: ScanIntent; candidates: Candidate[];
  selectedIds: string[]; issues: Issue[]; truncated: boolean;
};
export type Scope = {
  mode: 'auto' | 'exact' | 'clk-rst' | 'bus'; owners: string[];
  groups?: [string, string]; domains?: Record<string, string>;
};
export type StitchRow = {
  id: string; source: string; target: string; rule: string; reason: string;
  status: 'ready' | 'review' | 'blocked' | 'width' | 'already';
  confidence: 'high' | 'medium' | 'low'; checked: boolean;
  sourceWidth: number | null; targetWidth: number | null; allowedMappings: string[];
};
export type Choice = { id: string; widthMapping?: string; msb?: number; lsb?: number; customPad?: string };
export type Plan = {
  planId: string; fingerprint: string; rows: StitchRow[]; unmatched: string[];
  planned: number; skipped: number; issues: Issue[];
};
export type Parameter = {
  name: string; defaultExpr: string; effective: string; overridable: boolean; sourceLine?: number;
};
export type SessionContext = { sessionId: string; revision: number; instancePath: string[] };
export type RequestContext = { ctx: SessionContext; requestId: string };

type SyncInsert = {
  netName: string; dstEndpoint?: string; syncKind?: '2ff_sync' | 'async_fifo' | 'reset_sync' | 'handshake';
  customModule?: string; instanceName?: string;
};
type BitSliceUpdate = {
  netName?: string; srcEndpoint: string; dstEndpoint: string; srcSlice?: string; dstSlice?: string;
  originalConnId?: string; replaceExisting?: boolean;
};
type TraceRequest = { endpointOrNet: string; levelPath?: string[]; direction?: 'both' | 'fanin' | 'fanout'; maxDepth?: number };
type BubbleUp = { instancePath: string[]; portName: string; topPortName?: string; dryRun?: boolean };
type CrossHierarchyHop = {
  endpoint: string; levelPath: string[]; netName?: string; clockDomain?: string;
  source?: { file: FileKind | 'rtl'; path?: string; line: number };
};
type CrossHierarchyTrace = {
  endpointOrNet?: string; levelPath: string[]; origin?: CrossHierarchyHop; fanin: CrossHierarchyHop[];
  fanout: CrossHierarchyHop[]; truncated?: boolean; error?: string;
};
type BubbleUpResult = { ok: boolean; topPortName?: string; error?: string };

type LegacyHostMessage =
  | { type: 'ready'; api?: number }
  | { type: 'revealSource'; file: FileKind | 'rtl'; path?: string; line: number; key?: string; preserveFocus?: boolean }
  | { type: 'openOriginalRtl' }
  | { type: 'previewRtlChanges' }
  | { type: 'drillDown'; instance: string; module: string }
  | { type: 'navigateBreadcrumb'; depth: number }
  | { type: 'promoteSubProject' }
  | { type: 'insertSynchronizer'; payload: SyncInsert }
  | { type: 'updateBitSlice'; payload: BitSliceUpdate }
  | { type: 'traceCrossHierarchy'; payload: TraceRequest }
  | { type: 'bubbleUpToTop'; payload: BubbleUp }
  | { type: 'broadcastDft'; payload: DftBroadcast }
  | ConnectMessage
  | { type: 'disconnect'; connIds?: string[]; endpoint?: string }
  | { type: 'setTieOff'; endpoint: string; value: string }
  | { type: 'setFloating'; endpoint: string; floating: boolean }
  | { type: 'smartConnect' }
  | { type: 'promoteToTop'; endpoint: string; portName?: string }
  | { type: 'renameTopPort'; oldName: string; newName: string }
  | { type: 'removeTopPort'; portName: string }
  | { type: 'updateInstance'; instanceName: string; newName?: string; params?: Record<string, string> }
  | { type: 'removeInstance'; instanceName: string }
  | { type: 'duplicateInstance'; instanceName: string; newName?: string }
  | { type: 'renameNet'; netId: string; newName: string }
  | { type: 'saveLayout'; positions: LayoutPositions; portOrder?: LayoutPortOrder; edgeWaypoints?: LayoutEdgeWaypoints }
  | { type: 'clearLayout' }
  | { type: 'connectBus'; sourceGroup: string; targetGroup: string; replaceExisting?: boolean }
  | { type: 'toggleInvert'; connId: string; invert: boolean }
  | { type: 'setConcat'; target: string; sources: string[] }
  | { type: 'exportDiagram'; format: DiagramFormat; content: string; suggestedName?: string }
  | { type: 'exportReviewPack'; payload: { canvasSvg: string; lang: Language } }
  | { type: 'undo' }
  | { type: 'redo' }
  | { type: 'toggleTheme'; theme: CanvasTheme }
  | { type: 'openYaml' }
  | { type: 'toggleBundle'; bundleBuses: boolean }
  | { type: 'runVerilator' }
  | { type: 'exportSdcUpf' }
  | { type: 'exportPadWrapper' }
  | { type: 'runSmokeSim' }
  | { type: 'applyQuickFix'; action: string; endpoint: string; ruleId?: string }
  | { type: 'toggleLanguage'; language: Language };

export type HostMessage = (LegacyHostMessage & Partial<RequestContext>)
  | { type: 'applySurgicalPatch' | 'reloadRtl' | 'listGitRefs' }
  | { type: 'cancelOpen'; scanId: string }
  | ({ type: 'requestSyncDiff' } & Partial<RequestContext>)
  | ({ type: 'applySyncDiff'; acceptRenames?: [string, string][] } & Partial<RequestContext>)
  | ({ type: 'saveRegions'; regions: Pick<CanvasRegion, 'id' | 'label' | 'nodeIds'>[] } & Partial<RequestContext>)
  | ({ type: 'computeArchDiff'; payload: { gitRef: string } } & Partial<RequestContext>)
  | (RequestContext & (
    | { type: 'saveDraft' }
    | { type: 'quickAdd'; packageId: string; position: { x: number; y: number } }
    | { type: 'planStitch'; scope: Scope }
    | { type: 'applyStitch'; planId: string; selected: Choice[] }
    | { type: 'previewInstance'; instanceName: string; newName?: string; params: Record<string, string> }
  ));

export type VerilatorResult = {
  type: 'verilatorResult'; passed: boolean; walltimeMs?: number; message: string;
  ctx?: SessionContext; fingerprint?: string;
};
export interface SdcUpfExportResult {
  outputDir: string;
  sdcPath: string;
  upfPath: string;
  clockCount: number;
  asyncGroupCount: number;
  cdcExceptionCount: number;
  powerDomainCount: number;
  isoRuleCount: number;
  lsRuleCount: number;
  issues: { target: 'sdc' | 'upf'; code: string; severity: string; message: string }[];
  summary: string;
}
export interface PadWrapperExportResult {
  outputDir: string;
  padWrapperPath: string;
  padCellsPath: string;
  pinoutCsvPath: string;
  pinoutMdPath: string;
  report: IoPadRingReport;
}
export interface SmokeSimOptions {
  cycles?: number;
  resetCycles?: number;
  checkUnknowns?: boolean;
  traceVcd?: boolean;
}
export interface SmokeSimResult {
  passed: boolean;
  exitCode: number | null;
  topModule: string;
  cyclesRun: number;
  clocksDriven: string[];
  resetsDriven: string[];
  outputsChecked: number;
  summary: string;
  stdout: string;
  stderr: string;
  durationMs: number;
  vcdPath?: string;
}
export type SmartConnectResult = {
  type: 'smartConnectResult';
  applied: number;
  skipped: number;
  widthMismatches: SmartConnectMismatch[];
};

export type SymbolTarget = {
  symbol: string;
  kind?: 'port' | 'net' | 'instance' | 'topPort' | 'auto';
  instanceName?: string;
  portName?: string;
  netName?: string;
  line?: number;
  fileKind?: FileKind;
  filePath?: string;
};

export type CanvasMessage =
  | { type: 'state'; state: CanvasState; language?: Language; bundleBuses?: boolean; theme: CanvasTheme;
      ctx: SessionContext; mode: SessionMode; dirty: boolean; lossless: boolean; canUndo: boolean; canRedo: boolean;
      fingerprint?: string; editMode?: EditMode; canSaveDraft?: boolean; rtlChanged?: boolean }
  | { type: 'gitRefs'; gitRefs: GitRefOption[] }
  | ({ type: 'openProgress' } & ScanProgress)
  | ({ type: 'syncDiffResult'; diff: IpSyncDiffPayload } & Partial<RequestContext>)
  | ({ type: 'crossHierarchyTraceResult'; payload: CrossHierarchyTrace } & Partial<RequestContext>)
  | ({ type: 'bubbleUpResult'; payload: BubbleUpResult } & Partial<RequestContext>)
  | ({ type: 'archDiffResult'; payload: ArchDiffResult } & Partial<RequestContext>)
  | ({ type: 'stitchPlan'; plan: Plan } & RequestContext)
  | ({ type: 'instancePreview'; parameters: Parameter[]; affectedConnIds: string[]; issues: Issue[] } & RequestContext)
  | ({ type: 'operationResult'; ok: boolean; issues: Issue[]; applied?: number } & RequestContext)
  | { type: 'cursorChanged'; fileKind: FileKind; line: number }
  | { type: 'viewSymbol'; payload: SymbolTarget }
  | { type: 'themeChanged'; theme: CanvasTheme }
  | { type: 'widthMismatch'; prompt: WidthMismatchPrompt }
  | { type: 'requestExportDiagram'; format: DiagramFormat }
  | { type: 'requestExportReviewPack'; lang?: Language }
  | { type: 'openSearch' }
  | SmartConnectResult
  | VerilatorResult
  | { type: 'sdcUpfResult'; payload: { sdcPath: string; upfPath: string; summary: string; issueCount: number } }
  | { type: 'smokeSimResult'; payload: SmokeSimResult }
  | { type: 'languageChanged'; language: Language };

export interface ProjectResult {
  state: CanvasState;
  yamlText: string;
  fingerprint?: string;
  inputPaths?: string[];
  issues?: Issue[];
  lossless?: boolean;
  editMode?: EditMode;
}

export interface MutationResponse extends ProjectResult {
  applied?: number;
  skipped?: number;
  widthMismatches?: SmartConnectMismatch[];
}

export interface InspectHierarchyResponse {
  state: CanvasState;
  breadcrumb: BreadcrumbEntry[];
  mode: HierarchyContext['mode'];
  rtlFile: string;
  subSpecPath?: string;
  yamlText?: string;
  inputPaths?: string[];
  fingerprint?: string;
  issues?: Issue[];
  lossless?: boolean;
}

export type WidthMismatchResult = Omit<WidthMismatchPrompt, 'screenX' | 'screenY'> & { needsWidthMapping: true };

export interface WorkspaceScanResult {
  projects: string[];
  filelists: string[];
}

interface ProjectSource {
  filePath: string;
  text?: string;
}

interface ProjectParams extends ProjectSource {
  bundleBuses?: boolean;
}

type ProjectMessageParams<T extends HostMessage['type']> = ProjectParams & Omit<Extract<LegacyHostMessage, { type: T }>, 'type'>;

export interface RpcMethods {
  'backend.capabilities': {
    params: Record<string, never>;
    result: { api: 1; canvas: 2; methods: string[]; pyslang: string; backendVersion: string };
  };
  'workspace.inspectTargets': {
    params: { scanId: string; targets: Target[]; limits: { files: number; bytes: number; depth: number } };
    result: ScanResult;
  };
  'project.openSmart': {
    params: {
      scanId: string; fingerprint: string; intent: Intent; candidateIds: string[]; draftPath: string;
      bundleBuses: boolean; addTo?: Doc;
    };
    result: SmartSession;
  };
  'project.prepareSaveAs': {
    params: Doc & { destination: string; originalRtl?: string };
    result: Snapshot & { outputPath: string };
  };
  'project.planStitch': { params: Doc & { scope: Scope }; result: Plan };
  'project.applyStitch': {
    params: Doc & { scope: Scope; planId: string; fingerprint: string; selected: Choice[] };
    result: Snapshot & { applied: number };
  };
  'project.previewInstance': {
    params: Doc & { instanceName: string; newName?: string; params: Record<string, string> };
    result: Snapshot & { affectedConnIds: string[] };
  };
  ping: { params: undefined; result: { ok: boolean; version: string; pyslang: string; verilator: string; methods?: string[] } };
  'workspace.scan': { params: { workspaceRoot: string }; result: WorkspaceScanResult };
  'project.load': { params: ProjectParams; result: ProjectResult };
  'project.inspectHierarchy': { params: ProjectParams & { instancePath: string[] }; result: InspectHierarchyResponse };
  'project.insertSynchronizer': {
    params: ProjectParams & SyncInsert & { saveToDisk?: boolean };
    result: ProjectResult & { canvasState: CanvasState; result: { rtl_path: string; instance_name: string } };
  };
  'project.updateBitSlice': {
    params: ProjectParams & BitSliceUpdate & { saveToDisk?: boolean };
    result: ProjectResult & { canvasState: CanvasState; netName: string };
  };
  'project.traceCrossHierarchy': { params: ProjectParams & TraceRequest; result: { trace: CrossHierarchyTrace } };
  'project.bubbleUpToTop': {
    params: ProjectParams & BubbleUp & { saveToDisk?: boolean };
    result: ProjectResult & { canvasState: CanvasState;
      result: { applied: boolean; topPortName: string; modifiedFiles: string[]; conflicts: string[] } };
  };
  'project.broadcastDft': {
    params: ProjectParams & DftBroadcast & { saveToDisk?: boolean };
    result: ProjectResult & { canvasState: CanvasState; result: DftBroadcastResult };
  };
  'project.getSignoffViews': {
    params: ProjectSource;
    result: SignoffViewsResult;
  };
  'project.promoteSubProject': { params: ProjectParams & { instancePath: string[] }; result: InspectHierarchyResponse };
  'project.updateText': { params: ProjectParams & { text: string }; result: ProjectResult };
  'project.syncFromWrapper': {
    params: ProjectParams & { wrapperText: string; text: string };
    result: ProjectResult;
  };
  'project.promoteToTop': { params: ProjectParams & { endpoint: string; portName?: string }; result: ProjectResult };
  'project.renameTopPort': { params: ProjectParams & { oldName: string; newName: string }; result: ProjectResult };
  'project.removeTopPort': { params: ProjectParams & { portName: string }; result: ProjectResult };
  'project.updateInstance': { params: ProjectMessageParams<'updateInstance'>; result: ProjectResult };
  'project.removeInstance': { params: ProjectMessageParams<'removeInstance'>; result: ProjectResult };
  'project.duplicateInstance': { params: ProjectMessageParams<'duplicateInstance'>; result: ProjectResult };
  'project.renameNet': { params: ProjectMessageParams<'renameNet'>; result: ProjectResult };
  'project.saveLayout': { params: ProjectMessageParams<'saveLayout'>; result: ProjectResult };
  'project.clearLayout': { params: ProjectParams; result: ProjectResult };
  'project.saveRegions': {
    params: ProjectParams & { regions: Pick<CanvasRegion, 'id' | 'label' | 'nodeIds'>[] };
    result: ProjectResult;
  };
  'project.connectBus': { params: ProjectMessageParams<'connectBus'>; result: MutationResponse };
  'project.connectInterface': {
    params: ProjectParams & { source: string; destination: string; instanceName?: string; replaceExisting?: boolean };
    result: ProjectResult & { binding: InterfaceBindingInfo };
  };
  'project.syncDiff': {
    params: ProjectParams & { fileOverrides?: Record<string, string> };
    result: IpSyncDiffPayload;
  };
  'project.applySyncDiff': {
    params: ProjectParams & { acceptRenames?: [string, string][]; fileOverrides?: Record<string, string> };
    result: ProjectResult & { summary: Record<string, number> };
  };
  'project.surgicalPatch': {
    params: ProjectParams & { originalRtl: string; oldText?: string };
    result: SurgicalPatchResult;
  };
  'project.toggleInvert': { params: ProjectMessageParams<'toggleInvert'>; result: ProjectResult };
  'project.setConcat': { params: ProjectMessageParams<'setConcat'>; result: ProjectResult };
  'project.importTable': { params: ProjectParams & { tablePath: string }; result: ProjectResult };
  'project.exportTable': {
    params: ProjectSource & { outputPath: string; format: TableFormat };
    result: { outputPath: string };
  };
  'project.addIp': {
    params: ProjectParams & { sourcePath?: string; sourcePaths?: string[]; ipName?: string; autoInstantiate?: boolean };
    result: ProjectResult;
  };
  'project.instantiateIp': {
    params: ProjectParams & { moduleName: string; instanceName?: string; params?: Record<string, string>; packageId?: string; position?: { x: number; y: number } };
    result: ProjectResult;
  };
  'project.connect': {
    params: ProjectParams & Omit<ConnectMessage, 'type'>;
    result: (ProjectResult & { needsWidthMapping: false }) | WidthMismatchResult;
  };
  'project.disconnect': {
    params: ProjectParams & { connIds?: string[]; endpoint?: string };
    result: ProjectResult;
  };
  'project.setTieOff': {
    params: ProjectParams & { endpoint: string; value: string };
    result: ProjectResult;
  };
  'project.setFloating': {
    params: ProjectParams & { endpoint: string; floating: boolean };
    result: ProjectResult;
  };
  'project.applyQuickFix': {
    params: ProjectParams & { action: QuickFix['action']; endpoint: string; ruleId?: string; reason?: string };
    result: ProjectResult;
  };
  'project.smartConnect': {
    params: ProjectParams & { mode?: 'auto' | 'clk-rst' | 'exact' | 'bus'; dryRun?: boolean };
    result: MutationResponse & { connectedCount: number; planSummary: string };
  };
  'project.previewRtlChanges': {
    params: Omit<Doc, 'bundleBuses'> & { mode?: RtlPreviewMode; bundleBuses?: boolean };
    result: PreviewRtlChangesResult;
  };
  'project.generateWrapper': {
    params: ProjectSource & { mode?: RtlPreviewMode; outputPath?: string; language?: string; ansiStyle?: boolean; force?: boolean };
    result: { outputPath: string; wrapperCode: string };
  };
  'project.runVerilator': {
    params: ProjectSource & { language?: string };
    result: { available: boolean; passed: boolean; exitCode: number | null; walltimeMs: number; version: string; message: string; stderr: string };
  };
  'project.reverseImport': {
    params: { sources: string[]; topModule: string; outputYamlPath: string; bundleBuses?: boolean };
    result: ProjectResult & { report: Record<string, unknown> };
  };
  'project.getTeamConventions': {
    params: ProjectSource;
    result: TeamConventions;
  };
  'project.saveTeamConventions': {
    params: ProjectParams & {
      busTemplates?: BusProtocolTemplate[];
      naming?: NamingConvention | null;
      teamConventions?: Partial<TeamConventions>;
      saveToDisk?: boolean;
    };
    result: ProjectResult & { canvasState: CanvasState; teamConventions: TeamConventions };
  };
  'project.importIpxact': {
    params: ProjectParams & { xmlPath: string; place?: boolean; saveToDisk?: boolean };
    result: IpxactImportResult;
  };
  'project.exportIpxact': {
    params: ProjectSource & {
      outputPath?: string;
      vendor?: string;
      library?: string;
      version?: string;
      schemaVersion?: '1685-2014' | '1685-2009';
    };
    result: IpxactExportResult;
  };
  'project.exportReviewPack': {
    params: ProjectSource & {
      outputDir?: string;
      lang?: Language;
      canvasSvg?: string;
      title?: string;
      author?: string;
      revision?: string;
      includeDrc?: boolean;
      includeCdc?: boolean;
    };
    result: ReviewPackExportResult;
  };
  'project.computeArchDiff': {
    params: ProjectParams & { gitRef?: string; limit?: number };
    result: ArchDiffResult;
  };
  'project.exportSdcUpf': {
    params: ProjectSource & { outputDir?: string; clockPeriodsNs?: Record<string, number>; defaultPeriodNs?: number };
    result: SdcUpfExportResult;
  };
  'project.exportPadWrapper': {
    params: ProjectSource & { outputDir?: string; packageName?: string };
    result: PadWrapperExportResult;
  };
  'project.runSmokeSim': {
    params: ProjectSource & SmokeSimOptions;
    result: SmokeSimResult;
  };
  'project.applySurgicalPatch': {
    params: Doc & { expectedOriginalSha256: string };
    result: {
      ok: boolean; appliedPath?: string | null; originalSha256?: string | null; newSha256?: string | null;
      hunkCount: number; unifiedDiff?: string; reason?: string | null;
    };
  };
  'project.listGitRefs': {
    params: { filePath: string; limit?: number };
    result: { gitRefs: GitRefOption[] };
  };
}

export interface RpcRequest<M extends keyof RpcMethods> {
  jsonrpc: '2.0';
  id: number;
  method: M;
  params?: RpcMethods[M]['params'];
}
