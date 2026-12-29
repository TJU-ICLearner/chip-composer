export type Language = 'en' | 'zh';
export type Theme = 'light' | 'dark';
export type FileKind = 'yaml' | 'verilog';
export type DiagramFormat = 'svg' | 'png';
export type SignalKind = 'clock' | 'reset' | 'bus_ctrl' | 'bus_data' | 'irq' | 'inout' | 'sv_interface' | 'signal';
export type ColorMode = 'semantic' | 'clock' | 'reset' | 'power';
export type SessionMode = 'existing' | 'draft' | 'inspect';
export type CanvasContext = { sessionId: string; revision: number; instancePath: string[] };
export type EditMode = 'readonly' | 'surgical' | 'full';
export type Issue = { code: string; severity: 'info' | 'warning' | 'error'; message: string;
  path?: string; line?: number; expression?: string; rtlFile?: string; rtlLine?: number };
export type ParameterMeta = { name: string; defaultExpr: string; effective: string; overridable: boolean; sourceLine?: number };
export type ConcatEdge = { target: string; sources: string[]; verilogLine?: number };
export type StitchScope = { mode: 'auto' | 'exact' | 'clk-rst' | 'bus'; owners: string[];
  groups?: [string, string]; domains?: Record<string, string> };
export type StitchRow = { id: string; source: string; target: string; rule: string; reason: string;
  status: 'ready' | 'review' | 'blocked' | 'width' | 'already'; confidence: 'high' | 'medium' | 'low';
  checked: boolean; sourceWidth: number | null; targetWidth: number | null; allowedMappings: string[] };
export type StitchChoice = { id: string; widthMapping?: string; msb?: number; lsb?: number; customPad?: string };
export type StitchPlan = { planId: string; fingerprint: string; rows: StitchRow[]; unmatched: string[];
  planned: number; skipped: number; issues: Issue[] };
export type ScanPhase = 'walk' | 'parse' | 'elaborate';
export type OpenProgress = { type: 'openProgress'; scanId: string; phase: ScanPhase; done: number; total?: number };
export type RequestContext = { ctx: CanvasContext; requestId: string };
export type InstancePreview = RequestContext & { type: 'instancePreview'; parameters: ParameterMeta[];
  affectedConnIds: string[]; issues: Issue[] };
export type OperationResult = RequestContext & { type: 'operationResult'; ok: boolean; issues: Issue[]; applied?: number };

export type CanvasRegion = { id: string; label: string; nodeIds: string[]; color?: string };
export type BusMemberTemplate = {
  role: string;
  aliases: string[];
  direction_from_master: 'out' | 'in' | 'inout';
  required: boolean;
  width_hint: number | null;
};
export type BusProtocolTemplate = {
  name: string;
  display_name: string;
  signal_class: string;
  color_hex: string | null;
  master_prefixes: string[];
  slave_prefixes: string[];
  members: BusMemberTemplate[];
  min_match_members: number;
};
export type NamingConvention = {
  net_template: string;
  header_template: string;
  author: string;
  company: string;
  indent_spaces: number;
  port_align: boolean;
  signal_prefix: string;
};
export type TeamConventions = {
  busTemplates: BusProtocolTemplate[];
  naming: NamingConvention | null;
};
type SyncPort = Pick<PinPort, 'portName' | 'direction' | 'width' | 'range'>;
export type SyncRename = { oldPort: string; newPort: string; confidence?: number };
export type IpSyncDiffPayload = {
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
};

export interface PinPort {
  signalKind?: SignalKind;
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

export interface CanvasFsmState {
  name: string;
  isReset?: boolean;
  isReachable?: boolean;
  isDeadlock?: boolean;
  is_reset?: boolean;
  is_reachable?: boolean;
  is_deadlock?: boolean;
  line?: number | null;
}

export type CanvasFsmTransition = ({ src: string; dst: string } | { fromState: string; toState: string }) & {
  condition?: string | null;
  fullCondition?: string | null;
  line?: number | null;
};

export interface CanvasFsmInfo {
  moduleName?: string;
  fsmName: string;
  stateVar: string;
  nextStateVar?: string | null;
  resetState?: string | null;
  sourceFile?: string | null;
  commonGuard?: string;
  line?: number | null;
  states: (string | CanvasFsmState)[];
  transitions: CanvasFsmTransition[];
  issues: { code: string; severity?: Issue['severity'] | Uppercase<Issue['severity']>; message?: string;
    state?: string | null; line?: number | null }[];
}

type HostFsmInfo = Omit<CanvasFsmInfo, 'moduleName' | 'fsmName' | 'stateVar' | 'nextStateVar' | 'resetState' | 'sourceFile'> & {
  module_name?: string;
  fsm_name: string;
  state_var: string;
  next_state_var?: string | null;
  reset_state?: string | null;
  source_file?: string | null;
};

export interface CanvasNode {
  clockDomains?: string[];
  resetDomains?: string[];
  powerDomain?: string;
  cdcSyncKind?: string | null;
  fsms?: CanvasFsmInfo[];
  regionId?: string;
  hasChildren?: boolean;
  childCount?: number;
  subSpecPath?: string;
  id: string;
  kind: 'top_inputs' | 'top_inouts' | 'top_outputs' | 'ip' | 'concat';
  title: string;
  subtitle: string;
  params: Record<string, string>;
  parameters?: ParameterMeta[];
  yamlLine: number | null;
  verilogLine: number | null;
  sourceFile: string;
  sourceLine: number | null;
  hasError: boolean;
  hasWarning: boolean;
  busGroups: BusGroup[];
  pinFilter?: PinFilterState;
  spotlightPins?: ReadonlySet<string>;
  concatTarget?: string;
}

export type PinFilterState = { mode: 'all' | 'unconnected' | 'issues' | 'input' | 'output'; query: string; page: number };

export type SourceLines = Pick<PinPort, 'yamlLine' | 'verilogLine'> & { id?: string; endpoint?: string };

export interface CanvasNodeData extends Record<string, unknown> {
  card: CanvasNode;
  open: ReadonlySet<string>;
  synced: ReadonlySet<string>;
  language: Language;
  readOnly?: boolean;
  highlighted?: ReadonlySet<string>;
  socketColors?: ReadonlyMap<string, string>;
  onTracePin?: (endpoint: string) => void;
  onConcat?: (pin: PinPort) => void;
  onPinFilter?: (filter: PinFilterState) => void;
  onToggle: (key: string, nodeId: string) => void;
  onReveal: (source: SourceLines) => void;
}

export interface CanvasEdge {
  srcSlice?: string;
  dstSlice?: string;
  signalKind?: SignalKind;
  cdcCrossing?: { sourceDomain: string; targetDomain: string; suggestion?: string };
  cdcClassification?: 'planned' | 'unplanned';
  cdcKind?: string;
  rdcCrossing?: { srcResetDomain: string; dstResetDomain: string; classification?: 'planned' | 'unplanned'; waived?: boolean };
  clockDomain?: string;
  resetDomain?: string;
  powerDomain?: string;
  powerCrossing?: PowerCrossing;
  interfaceType?: string;
  concatTarget?: string;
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
  members?: (CanvasEdgeMember | LegacyCanvasEdgeMember)[];
  widthMapping: string;
  mappingLabel: string;
  sourceWidth?: number | null;
  targetWidth?: number | null;
  mappingMsb?: number | null;
  mappingLsb?: number | null;
  mappingCustom?: string;
  allowedMappings?: string[];
  invert?: boolean;
  isInout: boolean;
  isStale: boolean;
  hasError: boolean;
  hasWarning: boolean;
  yamlLine: number | null;
  verilogLine: number | null;
}

type LegacyCanvasEdgeMember = Pick<CanvasEdge, 'yamlLine' | 'verilogLine' | 'widthMapping' | 'mappingLabel' |
  'sourceWidth' | 'targetWidth' | 'mappingMsb' | 'mappingLsb' | 'mappingCustom' | 'allowedMappings' | 'invert' | 'srcSlice' | 'dstSlice'> &
  Partial<Pick<CanvasEdge, 'netId' | 'netName'>>;

export type CanvasEdgeMember = LegacyCanvasEdgeMember & {
  connId: string; netId: string; netName: string; sourceEndpoint: string; targetEndpoint: string;
  signalKind: SignalKind; sourceWidth: number | null; targetWidth: number | null; invert: boolean;
} & Pick<CanvasEdge, 'clockDomain' | 'resetDomain' | 'cdcCrossing' | 'cdcClassification' | 'cdcKind' | 'rdcCrossing' |
  'powerDomain' | 'powerCrossing'>;

export type PowerCrossing = { srcDomain: string; dstDomain: string; needsIso: boolean; needsLs: boolean;
  classification: 'protected' | 'unprotected'; protectedKind?: string };

export type ResetPolarity = 'active_low' | 'active_high';
export interface ClockResetTreeNode {
  label: string;
  nodeId?: string;
  endpoint?: string;
  polarity?: ResetPolarity;
  children?: ClockResetTreeNode[];
}
type IssueWithOptionalSeverity = Omit<Issue, 'severity'> & { severity?: Issue['severity'] | Uppercase<Issue['severity']>; endpoint?: string };
export interface ClockResetTreeReport {
  clockTrees: ClockResetTreeNode[];
  resetTrees: ClockResetTreeNode[];
  issues?: IssueWithOptionalSeverity[];
}

export type AddressValue = number | string;
export interface AddressRegion {
  id: string;
  slave: string;
  start: AddressValue;
  end: AddressValue;
  protocol?: string;
}
export interface AddressMapReport {
  regions: AddressRegion[];
  issues?: (IssueWithOptionalSeverity & { regionIds?: string[] })[];
  matrix?: { masters: string[]; slaves: string[]; links: { master: string; slave: string; protocol: string }[] };
}

export interface DftPinMatch {
  signalKind: string;
  endpoint: string;
  connected?: boolean;
  tieOff?: string | null;
}
export type DftBroadcast = { signalKind: string; topPortName?: string; targets?: string[] };

export type PadSide = 'NORTH' | 'SOUTH' | 'EAST' | 'WEST';
export type PadIoType = 'IN' | 'OUT' | 'INOUT' | 'PWR' | 'GND' | 'ANALOG';
export interface IoPadEntry {
  pinNumber: number;
  side: PadSide;
  padName: string;
  portName: string | null;
  padCell?: string | null;
  ioType: PadIoType;
  driveMa?: number | null;
  pull?: 'none' | 'up' | 'down';
  powerDomain?: string;
  altFuncs?: string[];
}
export interface IoPadIssue {
  code: string;
  message: string;
  severity?: Issue['severity'] | Uppercase<Issue['severity']>;
  pinNumber?: number | null;
  padName?: string | null;
  portName?: string | null;
}
export interface IoPadRingReport {
  packageName: string;
  entries: IoPadEntry[];
  sides: Partial<Record<PadSide, IoPadEntry[]>>;
  issues: IoPadIssue[];
  summary: Record<string, number>;
}

type HostIoPadEntry = Omit<IoPadEntry, 'pinNumber' | 'padName' | 'portName' | 'padCell' | 'ioType' | 'driveMa' | 'powerDomain' | 'altFuncs'> & {
  pin_number: number; pad_name: string; port_name: string | null; pad_cell?: string; io_type: PadIoType;
  drive_ma?: number; power_domain?: string; alt_funcs?: string[];
};
export interface HostIoPadRingReport {
  package_name: string;
  entries: HostIoPadEntry[];
  sides: Partial<Record<PadSide, HostIoPadEntry[]>>;
  issues: (Pick<IoPadIssue, 'code' | 'severity' | 'message'> & {
    pad_name?: string | null; pin_number?: number | null; port_name?: string | null;
  })[];
  summary: Record<string, number>;
}

export type DiffStatus = 'added' | 'removed' | 'modified' | 'unchanged';

export interface GitRefOption {
  ref: string;
  label: string;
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

export interface CanvasState {
  editMode?: EditMode;
  originalRtlPath?: string | null;
  sourceLineMap?: Record<string, number>;
  rtlRenderMode?: 'original_exact' | 'surgical_patch' | 'clean_wrapper';
  sourceHasChanges?: boolean;
  patchHunkCount?: number;
  patchUnifiedDiff?: string;
  patchFallbackReason?: string | null;
  partialImport?: boolean;
  protocolVersion: 2;
  domainSummary?: { clockDomains: string[]; resetDomains: string[]; filteredPrimitiveCount?: number };
  clockResetTrees?: ClockResetTreeReport;
  addressMap?: AddressMapReport;
  powerSummary?: { domains: { name: string; voltage: number; alwaysOn: boolean }[]; unprotectedCount: number };
  dftPins?: DftPinMatch[];
  ioPadRing?: IoPadRingReport;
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
  issues?: Issue[];
  concats?: ConcatEdge[];
  fingerprint?: string;
  savedPositions?: Record<string, { x: number; y: number }>;
  portOrder?: Record<string, string[]>;
  edgeWaypoints?: Record<string, Array<{ x: number; y: number }>>;
  gitRefs?: GitRefOption[];
  regions?: CanvasRegion[];
  teamConventions?: TeamConventions;
  syncDiff?: IpSyncDiffPayload;
  drcFindings: DrcFinding[];
  drcIssues?: (Issue & { endpoint?: string; instance?: string; nodeId?: string; edgeId?: string;
    connId?: string; net?: string; waived?: boolean })[];
  lineIndex: { yaml: Record<string, string[]>; verilog: Record<string, string[]> };
}

export type HostCanvasState = Omit<CanvasState, 'nodes' | 'ioPadRing'> & {
  ioPadRing?: IoPadRingReport | HostIoPadRingReport;
  nodes: (Omit<CanvasNode, 'kind' | 'fsms'> & {
    kind: CanvasNode['kind'] | 'top_input' | 'top_inout' | 'top_output';
    fsms?: (CanvasFsmInfo | HostFsmInfo)[];
  })[];
};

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

export interface DesignHierarchy {
  topModule: string;
  wrapperFile: string;
  wrapperLine: number | null;
  topPorts: (Pick<PinPort, 'endpoint' | 'direction' | 'range' | 'width' | 'verilogLine' | 'yamlLine'> & {
    name: string;
  })[];
  instances: (Omit<HierarchyNode, 'isBlackbox'> & {
    isBlackbox?: boolean;
    ipPackage: string;
    wrapperLine: number | null;
    yamlLine: number | null;
  })[];
}

export interface DrcFinding {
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
  initialMapping?: string;
  initialMsb?: number | null;
  initialLsb?: number | null;
  initialPad?: string;
  replaceExisting?: boolean;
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

type LegacyHostMessage =
  | { type: 'ready'; api?: 1 }
  | { type: 'revealSource'; file: FileKind | 'rtl'; path?: string; line: number; key?: string; preserveFocus?: boolean }
  | { type: 'openOriginalRtl' | 'applySurgicalPatch' | 'reloadRtl' | 'listGitRefs' }
  | { type: 'previewRtlChanges' }
  | ConnectMessage
  | { type: 'disconnect'; connIds?: string[]; endpoint?: string }
  | { type: 'setTieOff'; endpoint: string; value: string }
  | { type: 'setFloating'; endpoint: string; floating: boolean }
  | { type: 'smartConnect' }
  | { type: 'toggleBundle'; bundleBuses: boolean }
  | { type: 'runVerilator' }
  | { type: 'applyQuickFix'; action: string; endpoint: string; ruleId?: string }
  | { type: 'toggleLanguage'; language: Language }
  | { type: 'toggleTheme'; theme: Theme }
  | { type: 'openYaml' }
  | { type: 'drillDown'; instance: string; module: string }
  | { type: 'navigateBreadcrumb'; depth: number }
  | { type: 'promoteSubProject' }
  | { type: 'promoteToTop'; endpoint: string; portName?: string }
  | { type: 'renameTopPort'; oldName: string; newName: string }
  | { type: 'removeTopPort'; portName: string }
  | { type: 'updateInstance'; instanceName: string; newName?: string; params?: Record<string, string> }
  | { type: 'removeInstance'; instanceName: string }
  | { type: 'duplicateInstance'; instanceName: string; newName?: string }
  | { type: 'renameNet'; netId: string; newName: string }
  | {
      type: 'saveLayout';
      positions: NonNullable<CanvasState['savedPositions']>;
      portOrder?: Record<string, string[]>;
      edgeWaypoints?: Record<string, Array<{ x: number; y: number }>>;
    }
  | { type: 'clearLayout' }
  | { type: 'connectBus'; sourceGroup: string; targetGroup: string; replaceExisting?: boolean }
  | { type: 'toggleInvert'; connId: string; invert: boolean }
  | { type: 'setConcat'; target: string; sources: string[] }
  | { type: 'exportDiagram'; format: DiagramFormat; content: string; suggestedName?: string }
  | { type: 'exportReviewPack'; payload: { canvasSvg: string; lang: Language } }
  | { type: 'undo' }
  | { type: 'redo' };

export type SyncKind = '2ff_sync' | 'async_fifo' | 'reset_sync' | 'handshake';
export type TraceDirection = 'both' | 'fanin' | 'fanout';
export type BitSliceUpdate = {
  netName?: string; srcEndpoint: string; dstEndpoint: string; srcSlice?: string; dstSlice?: string;
  originalConnId?: string; replaceExisting?: boolean;
};
export type CrossHierarchyHop = {
  endpoint: string;
  levelPath: string[];
  netName?: string;
  clockDomain?: string;
  source?: { file: FileKind | 'rtl'; path?: string; line: number };
};
export type CrossHierarchyTrace = {
  endpointOrNet?: string;
  levelPath: string[];
  origin?: CrossHierarchyHop;
  fanin: CrossHierarchyHop[];
  fanout: CrossHierarchyHop[];
  truncated?: boolean;
  error?: string;
};
export type BubbleUpResult = { ok: boolean; topPortName?: string; error?: string };

export type EditMessage = Extract<LegacyHostMessage, { type: 'connect' | 'disconnect' | 'setTieOff' |
  'setFloating' | 'applyQuickFix' | 'promoteSubProject' | 'promoteToTop' | 'renameTopPort' | 'removeTopPort' |
  'updateInstance' | 'removeInstance' | 'duplicateInstance' | 'renameNet' | 'saveLayout' | 'clearLayout' |
  'connectBus' | 'toggleInvert' | 'setConcat' | 'undo' | 'redo' }>
  | { type: 'insertSynchronizer'; payload: { netName: string; dstEndpoint?: string; syncKind: SyncKind } }
  | { type: 'updateBitSlice'; payload: BitSliceUpdate }
  | { type: 'broadcastDft'; payload: DftBroadcast };

export type HostMessage =
  | Exclude<LegacyHostMessage, EditMessage>
  | { type: 'exportSdcUpf' }
  | { type: 'exportPadWrapper' }
  | { type: 'runSmokeSim' }
  | (EditMessage & Partial<RequestContext>)
  | ({ type: 'traceCrossHierarchy'; payload: { endpointOrNet: string; levelPath: string[]; direction?: TraceDirection } } & Partial<RequestContext>)
  | ({ type: 'bubbleUpToTop'; payload: { instancePath: string[]; portName: string; topPortName?: string } } & Partial<RequestContext>)
  | ({ type: 'computeArchDiff'; payload: { gitRef: string } } & Partial<RequestContext>)
  | { type: 'cancelOpen'; scanId: string }
  | ({ type: 'requestSyncDiff' } & Partial<RequestContext>)
  | ({ type: 'applySyncDiff'; acceptRenames?: [string, string][] } & Partial<RequestContext>)
  | ({ type: 'saveRegions'; regions: Pick<CanvasRegion, 'id' | 'label' | 'nodeIds'>[] } & Partial<RequestContext>)
  | (RequestContext & (
    { type: 'saveDraft' } |
    { type: 'quickAdd'; packageId: string; position: { x: number; y: number } } |
    { type: 'planStitch'; scope: StitchScope } |
    { type: 'applyStitch'; planId: string; selected: StitchChoice[] } |
    { type: 'previewInstance'; instanceName: string; newName?: string; params: Record<string, string> }
  ));

export type VerilatorResult = { type: 'verilatorResult'; passed: boolean; walltimeMs?: number; message: string;
  ctx?: CanvasContext; fingerprint?: string };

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

export type SdcUpfResult = { sdcPath?: string; upfPath?: string; summary: string; issueCount: number };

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
  | { type: 'state'; state: HostCanvasState; language?: Language; bundleBuses?: boolean; theme?: Theme;
    ctx?: CanvasContext; mode?: SessionMode; dirty?: boolean; lossless?: boolean; canUndo?: boolean; canRedo?: boolean;
    fingerprint?: string; editMode?: EditMode; canSaveDraft?: boolean; rtlChanged?: boolean }
  | { type: 'gitRefs'; gitRefs: GitRefOption[] }
  | OpenProgress
  | ({ type: 'syncDiffResult'; diff: IpSyncDiffPayload } & Partial<RequestContext>)
  | (RequestContext & { type: 'stitchPlan'; plan: StitchPlan })
  | InstancePreview
  | OperationResult
  | ({ type: 'crossHierarchyTraceResult'; payload: CrossHierarchyTrace } & Partial<RequestContext>)
  | ({ type: 'bubbleUpResult'; payload: BubbleUpResult } & Partial<RequestContext>)
  | ({ type: 'archDiffResult'; payload: { diff: ArchitectureDiffReport; gitRefs?: GitRefOption[] } } & Partial<RequestContext>)
  | { type: 'cursorChanged'; fileKind: FileKind; line: number }
  | { type: 'viewSymbol'; payload: SymbolTarget }
  | { type: 'widthMismatch'; prompt: WidthMismatchPrompt }
  | { type: 'smartConnectResult'; applied: number; skipped: number; widthMismatches: SmartConnectMismatch[] }
  | VerilatorResult
  | { type: 'smokeSimResult'; payload: SmokeSimResult }
  | { type: 'sdcUpfResult'; payload: SdcUpfResult }
  | { type: 'languageChanged'; language: Language }
  | { type: 'themeChanged'; theme: Theme }
  | { type: 'requestExportDiagram'; format: DiagramFormat }
  | { type: 'requestExportReviewPack'; lang?: Language }
  | { type: 'openSearch' };
