import { lazy, useCallback, useEffect, useId, useMemo, useRef, useState, type MouseEvent as ReactMouseEvent } from 'react';
import { Background, ConnectionMode, getViewportForBounds, MiniMap, ReactFlow, ReactFlowProvider, useReactFlow, useStore, useStoreApi,
  type Connection, type OnConnectEnd, type OnConnectStart, type OnNodesChange, type Viewport } from '@xyflow/react';
import type { HostBridge } from './bridge';
import { pinBitRange, pinCanDrive, pinCanReceive, type SliceConnection } from './bitSlices';
import { AlignBar, computeAlignedPositions, type AlignAction, type AlignBox } from './components/AlignBar';
import type { BitSlicePrompt } from './components/BitSliceModal';
import { BreadcrumbBar } from './components/BreadcrumbBar';
import { BoundaryPortNode, type BoundaryFlowNode } from './components/BoundaryPortNode';
import { BusEdge, SignalMarkers, type BusFlowEdge } from './components/BusEdge';
import { CanvasSearch } from './components/CanvasSearch';
import { CanvasMenu } from './components/CanvasMenu';
import { ConcatNode, type ConcatFlowNode } from './components/ConcatNode';
import { CrossTraceDrawer } from './components/CrossTraceDrawer';
import { DiagnosticsDrawer, DiagnosticsPill } from './components/DiagnosticsDrawer';
import { EdgeActionMenu } from './components/EdgeActionMenu';
import { GlueConcatDialog } from './components/GlueConcatDialog';
import { InstanceEditPopover } from './components/InstanceEditPopover';
import { IpNode, type IpFlowNode } from './components/IpNode';
import { LazyBoundary } from './components/LazyBoundary';
import { RegionNode, type RegionFlowNode } from './components/RegionNode';
import { SignalLegend } from './components/SignalLegend';
import { SmartConnectBanner } from './components/SmartConnectBanner';
import { SmartOpenBar } from './components/SmartOpenBar';
import { SmokeSimModal } from './components/SmokeSimModal';
import { StitchReview } from './components/StitchReview';
import { SyncInsertPopover, type Crossing } from './components/SyncInsertPopover';
import { TieOffPopover, type TieOffPrompt } from './components/TieOffPopover';
import { TopToolbar, type SignoffView, type ToolbarHandle } from './components/TopToolbar';
import { WidthMappingPopover } from './components/WidthMappingPopover';
import { collectDiagnostics, topPortEndpoint, type DiagnosticTarget } from './diagnostics';
import { buildDomainView, cdcStatus, unassignedPower } from './domains';
import { allGroups, applyPortOrder, classifyEdges, concatGraph, connectionEndpoints, expandBundles, presentationState,
  reorderNodePorts, structuredMembers, syncIds, type DisplayEdge } from './graph';
import { strings } from './i18n';
import { layoutCanvas, rerouteMovedNodes, type CanvasLayout } from './layout/elkLayout';
import { defaultPinFilter, groupKey, hasPinFilter, ipSummaryGeometry, isIndividualGroup, layoutGroups, LOD_ZOOM, nodeGeometry, PIN_PAGE_SIZE,
  pinWindow, visibleEdges, type Point } from './layout/geometry';
import { canvasRegions, projectRegions, regionBounds, regionNodeId } from './layout/regions';
import { matchesFocusedWire, resolveSymbolFocus, type SymbolFocus } from './symbolFocus';
import { traceFromEdge, traceFromEndpoint, traceFromNode } from './trace/traceNet';
import type { ArchitectureDiffReport, BubbleUpResult, CanvasContext, CanvasEdge, CanvasMessage, CanvasNode, CanvasNodeData, CanvasRegion, CanvasState,
  ColorMode, ConnectMessage, CrossHierarchyHop, CrossHierarchyTrace, DiagramFormat,
  EditMessage, EditMode, FileKind, GitRefOption, HostMessage, InstancePreview, IpSyncDiffPayload, Language, OpenProgress, OperationResult, PinFilterState, PinPort,
  RequestContext, SdcUpfResult, SessionMode, SignalKind, SmokeSimResult, SourceLines, StitchPlan, StitchScope, SymbolTarget, Theme, VerilatorResult,
  WidthMismatchPrompt } from './types';

const AddressMapDrawer = lazy(() => import('./components/AddressMapDrawer').then((module) => ({ default: module.AddressMapDrawer })));
const ArchDiffDrawer = lazy(() => import('./components/ArchDiffDrawer').then((module) => ({ default: module.ArchDiffDrawer })));
const BitSliceModal = lazy(() => import('./components/BitSliceModal').then((module) => ({ default: module.BitSliceModal })));
const ClockResetTreeDrawer = lazy(() => import('./components/ClockResetTreeDrawer').then((module) => ({ default: module.ClockResetTreeDrawer })));
const DftBroadcastModal = lazy(() => import('./components/DftBroadcastModal').then((module) => ({ default: module.DftBroadcastModal })));
const FsmDrawer = lazy(() => import('./components/FsmDrawer').then((module) => ({ default: module.FsmDrawer })));
const IoPadRingDrawer = lazy(() => import('./components/IoPadRingDrawer').then((module) => ({ default: module.IoPadRingDrawer })));
const SyncDiffPanel = lazy(() => import('./components/SyncDiffPanel').then((module) => ({ default: module.SyncDiffPanel })));
const CodePreview = lazy(() => import('./preview/CodePreview').then((module) => ({ default: module.CodePreview })));
const nodeTypes = { ipNode: IpNode, boundaryPort: BoundaryPortNode, concat: ConcatNode, region: RegionNode };
const edgeTypes = { bus: BusEdge };
const emptyLayout: CanvasLayout = { positions: {}, routes: {} };
const minZoom = 0.05;
const textEntry = 'input, textarea, select, [contenteditable]:not([contenteditable="false"])';
const shortcutColorModes: Record<string, ColorMode> = { '1': 'semantic', '2': 'clock', '3': 'reset', '4': 'power' };

type Cursor = { fileKind: FileKind; line: number };
type FlowNode = IpFlowNode | BoundaryFlowNode | ConcatFlowNode | RegionFlowNode;
type PromotionDrag = { start: Point; source: Element; direction: 'INPUT' | 'OUTPUT'; endpoint: string };
type SmartConnectResult = Extract<CanvasMessage, { type: 'smartConnectResult' }>;
type PinHit = { nodeId: string; endpoint?: string };
type SearchHit = PinHit | { edgeId: string } | { pins: PinHit[] };
type PulseTarget = Exclude<SearchHit, { pins: PinHit[] }>;
type Surface = 'open' | 'edge' | 'instance' | 'concat' | 'mapping' | 'tie' | 'review' | 'context' | 'layout' | 'canvas' | 'regions' |
  'syncDiff' | 'syncInsert' | 'bitSlice' | 'crossTrace' | 'bubbleUp' | 'dft' | 'archDiff';
type Command = EditMessage | Extract<HostMessage, { type: 'requestSyncDiff' | 'applySyncDiff' | 'saveRegions' |
  'traceCrossHierarchy' | 'bubbleUpToTop' | 'computeArchDiff' }> |
  { [K in Extract<HostMessage, RequestContext>['type']]:
  Omit<Extract<HostMessage, { type: K }>, keyof RequestContext> }[Extract<HostMessage, RequestContext>['type']];
type RequestFeedback = Partial<Record<Surface, { pending?: boolean; error?: string }>>;
type PendingRequest = { ctx: CanvasContext; surface: Surface; type: Command['type'];
  onSuccess?: () => void; onFailure?: (error: string) => void };

const scopeKey = (ctx: CanvasContext) => JSON.stringify([ctx.sessionId, ctx.instancePath]);
const sameScope = (left: CanvasContext | undefined, right: CanvasContext) => left && scopeKey(left) === scopeKey(right);

function eventPoint(event: MouseEvent | TouchEvent): Point | undefined {
  const contact = 'changedTouches' in event ? event.changedTouches[0] : event;
  return contact && { x: contact.clientX, y: contact.clientY };
}

function projectKey(state: CanvasState) {
  return JSON.stringify([state.yamlPath, state.hierarchyContext?.breadcrumb.map(({ instance, module }) => [instance, module])]);
}

function viewportScope(state: CanvasState, context?: CanvasContext) {
  const breadcrumb = state.hierarchyContext?.breadcrumb;
  const root = breadcrumb?.[0];
  const names = context?.instancePath ?? breadcrumb?.slice(1).map(({ instance, module }) => instance || module) ?? [];
  const family = context ? `session:${context.sessionId}` : `project:${root?.specPath || root?.module || state.yamlPath}`;
  return { family, path: names.length ? JSON.stringify(names) : 'root' };
}

function canvasAnchor(container: HTMLElement | null, point?: Point) {
  const bounds = container?.getBoundingClientRect();
  return point ? { screenX: point.x - (bounds?.left ?? 0), screenY: point.y - (bounds?.top ?? 0) } :
    { screenX: (bounds?.width ?? 0) / 2, screenY: (bounds?.height ?? 0) / 2 };
}

function busConnection({ sourceHandle, targetHandle }: Partial<Pick<Connection, 'sourceHandle' | 'targetHandle'>>) {
  if (sourceHandle?.includes('::bus:') && targetHandle?.includes('::bus:') &&
    sourceHandle.replace(/(?:::opposite|:out)$/, '') !== targetHandle.replace(/(?:::opposite|:out)$/, '')) {
    return { sourceGroup: sourceHandle, targetGroup: targetHandle };
  }
}

function nodePosition(id: string, layout: CanvasLayout, moved?: Record<string, Point>) {
  if (moved && Object.hasOwn(moved, id)) return moved[id];
  return Object.hasOwn(layout.positions, id) ? layout.positions[id] : undefined;
}

function canUseLayoutRoute(edge: CanvasEdge, moved: Record<string, Point>, lod: boolean) {
  return !lod && [edge.sourceNode, edge.targetNode].every((id) => !id.startsWith('::region:') && !Object.hasOwn(moved, id));
}

export function App({ bridge }: { bridge: HostBridge }) {
  return <ReactFlowProvider><Canvas bridge={bridge} /></ReactFlowProvider>;
}

function Canvas({ bridge }: { bridge: HostBridge }) {
  const [state, setState] = useState<CanvasState>();
  const [mode, setMode] = useState<SessionMode>();
  const [editMode, setEditMode] = useState<EditMode>('full');
  const [canSaveDraft, setCanSaveDraft] = useState<boolean>();
  const [rtlChanged, setRtlChanged] = useState(false);
  const [context, setContext] = useState<CanvasContext>();
  const [openProgress, setOpenProgress] = useState<OpenProgress>();
  const [feedback, setFeedback] = useState<RequestFeedback>({});
  const [instancePreview, setInstancePreview] = useState<InstancePreview>();
  const [review, setReview] = useState<{ scope: StitchScope; plan?: StitchPlan }>();
  const [canvasMenu, setCanvasMenu] = useState<{ anchor: Point; position?: Point; nodeId?: string; regionId?: string; endpoint?: string }>();
  const [syncInsert, setSyncInsert] = useState<{ wire: CanvasEdge; crossing: Crossing; anchor: Point }>();
  const [bitSlice, setBitSlice] = useState<BitSlicePrompt>();
  const [crossTrace, setCrossTrace] = useState<{ endpointOrNet: string; levelPath: string[]; result?: CrossHierarchyTrace }>();
  const [bubbleResult, setBubbleResult] = useState<BubbleUpResult>();
  const [traceJump, setTraceJump] = useState<{ hop: CrossHierarchyHop; visited?: CanvasState }>();
  const jumpingTrace = useRef(false);
  const [batchDelete, setBatchDelete] = useState<{ wires: CanvasEdge[]; ips: string[] }>();
  const [pinFilters, setPinFilters] = useState<Record<string, PinFilterState>>({});
  const [language, setLanguage] = useState<Language>('en');
  const [theme, setTheme] = useState<Theme>(() => document.body.matches('.vscode-light, .vscode-high-contrast-light') ? 'light' : 'dark');
  const [folded, setFolded] = useState(true);
  const [open, setOpen] = useState<Set<string>>(new Set());
  const [forcedMembers, setForcedMembers] = useState<Set<string>>(new Set());
  const [cursor, setCursor] = useState<Cursor>();
  const [prompt, setPrompt] = useState<WidthMismatchPrompt>();
  const [tiePrompt, setTiePrompt] = useState<TieOffPrompt>();
  const [smartConnectResult, setSmartConnectResult] = useState<SmartConnectResult>();
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState<VerilatorResult>();
  const [smokeRunning, setSmokeRunning] = useState(false);
  const [smokeResult, setSmokeResult] = useState<SmokeSimResult>();
  const [sdcResult, setSdcResult] = useState<SdcUpfResult>();
  const [layout, setLayout] = useState(emptyLayout);
  const [routedLayoutInput, setRoutedLayoutInput] = useState('');
  const [moved, setMoved] = useState<Record<string, Point>>({});
  const [measured, setMeasured] = useState<Record<string, { width: number; height: number }>>({});
  const [layoutRequest, setLayoutRequest] = useState(0);
  const layoutRevision = useRef(0);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [selectedIps, setSelectedIps] = useState<ReadonlySet<string>>(new Set());
  const [collapsedRegions, setCollapsedRegions] = useState<ReadonlySet<string>>(new Set());
  const [syncDiff, setSyncDiff] = useState<IpSyncDiffPayload>();
  const [syncDiffOpen, setSyncDiffOpen] = useState(false);
  const [menu, setMenu] = useState<{ edgeId: string; anchor: Point }>();
  const [instanceEditor, setInstanceEditor] = useState<{ nodeId: string; anchor: Point }>();
  const [concatEndpoint, setConcatEndpoint] = useState<string>();
  const [traceStart, setTraceStart] = useState<{ endpoint: string; edgeId?: string } | { nodeId: string }>();
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchHit, setSearchHit] = useState<SearchHit>();
  const [minimapOpen, setMinimapOpen] = useState(false);
  const [exportRequest, setExportRequest] = useState<{ format: DiagramFormat } | { format: 'reviewPack'; lang?: Language }>();
  const [exportFailed, setExportFailed] = useState(false);
  const focusRequest = useRef<{ hit: SearchHit; waitFor?: CanvasLayout; pulse?: PulseTarget } | undefined>(undefined);
  const [focusSequence, setFocusSequence] = useState(0);
  const [focusedTarget, setFocusedTarget] = useState<PulseTarget>();
  const [symbolRequest, setSymbolRequest] = useState<SymbolTarget>();
  const [spotlight, setSpotlight] = useState<SymbolFocus>();
  const [missingSymbol, setMissingSymbol] = useState<SymbolTarget>();
  const frameSpotlight = useRef(false);
  const [diagnosticsOpen, setDiagnosticsOpen] = useState(false);
  const [activeSignalFilter, setActiveSignalFilter] = useState<SignalKind | null>(null);
  const [colorMode, setColorMode] = useState<ColorMode>('semantic');
  const [domainFilter, setDomainFilter] = useState<string | null>(null);
  const [fsmNodeId, setFsmNodeId] = useState<string>();
  const [signoffView, setSignoffView] = useState<SignoffView>();
  const [portOrder, setPortOrder] = useState<Record<string, string[]>>({});
  const [edgeWaypoints, setEdgeWaypoints] = useState<Record<string, Point[]>>({});
  const [archDiff, setArchDiff] = useState<ArchitectureDiffReport>();
  const [gitRefs, setGitRefs] = useState<GitRefOption[]>([]);
  const [selectedGitRef, setSelectedGitRef] = useState('HEAD~1');
  const root = useRef<HTMLElement>(null);
  const overlays = useRef<HTMLDivElement>(null);
  const toolbar = useRef<ToolbarHandle>(null);
  const project = useRef('');
  const currentContext = useRef<CanvasContext | undefined>(undefined);
  const stateVersion = useRef('');
  const stateFingerprint = useRef<string | undefined>(undefined);
  const lintVersion = useRef<string | undefined>(undefined);
  const smokeVersion = useRef<string | undefined>(undefined);
  const sdcVersion = useRef<string | undefined>(undefined);
  const cancelledScan = useRef<string | undefined>(undefined);
  const pendingRequests = useRef(new Map<string, PendingRequest>());
  const savedSnapshot = useRef<CanvasState['savedPositions']>(undefined);
  const requestSequence = useRef(0);
  const readOnlySnapshot = useRef(false);
  const requestedFit = useRef(true);
  const viewportLevel = useRef<{ family: string; path: string } | undefined>(undefined);
  const viewports = useRef(new Map<string, Viewport>());
  const requestedViewport = useRef<Viewport | undefined>(undefined);
  const viewportReady = useRef(false);
  const autoFrame = useRef(true);
  const requestedAnchor = useRef<{ id: string; point: Point } | undefined>(undefined);
  const pointer = useRef<Point | undefined>(undefined);
  const promotionDrag = useRef<PromotionDrag | undefined>(undefined);
  const drops = useRef(new Map<string, Point>());
  const flow = useReactFlow<FlowNode, BusFlowEdge>();
  const flowStore = useStoreApi<FlowNode, BusFlowEdge>();
  const minimapWidth = useStore((store) => Math.max(1, Math.min(164, Math.floor(store.width * 0.36))));
  const lod = useStore((store) => store.transform[2] < LOD_ZOOM);
  const copy = strings(language);
  const markerPrefix = useId();
  const hierarchy = state?.hierarchyContext;
  const levelPath = context?.instancePath ?? hierarchy?.breadcrumb.slice(1).map(({ instance }) => instance) ?? [];
  const readOnly = editMode === 'readonly';
  const parentDepth = (hierarchy?.breadcrumb.length ?? 0) - 2;
  const hasSmartConnectBanner = !readOnly && Boolean(smartConnectResult?.widthMismatches.length);
  const diagnostics = useMemo(() => state ? collectDiagnostics(state, language) : [], [state, language]);
  const focusedTargetId = focusedTarget && ('nodeId' in focusedTarget ? focusedTarget.nodeId : focusedTarget.edgeId);
  useEffect(() => {
    if (!focusedTarget) return;
    const timeout = window.setTimeout(() => setFocusedTarget(undefined), 2000);
    return () => window.clearTimeout(timeout);
  }, [focusedTarget]);

  const rememberViewport = useCallback(() => {
    const level = viewportLevel.current;
    const { panZoom, transform: [x, y, zoom] } = flowStore.getState();
    if (level && viewportReady.current && panZoom) viewports.current.set(level.path, { x, y, zoom });
  }, [flowStore]);

  const sendRequest = useCallback((surface: Surface, command: Command, onSuccess?: () => void,
    onFailure?: (error: string) => void) => {
    const ctx = currentContext.current;
    if (!ctx) {
      if (command.type === 'planStitch' || command.type === 'applyStitch' || command.type === 'previewInstance' ||
        command.type === 'quickAdd' || command.type === 'saveDraft') {
        setFeedback((previous) => ({ ...previous, [surface]: { error: language === 'zh'
          ? '此操作需要 v2.1 宿主。' : 'This action requires a v2.1 host.' } }));
        return false;
      }
      bridge.post(command);
      onSuccess?.();
      return true;
    }
    if ([...pendingRequests.current.values()].some((request) => request.surface === surface)) return false;
    const requestId = crypto.randomUUID?.() ?? `${markerPrefix}-${++requestSequence.current}`;
    pendingRequests.current.set(requestId, { ctx, surface, type: command.type, onSuccess, onFailure });
    setFeedback((previous) => ({ ...previous, [surface]: { pending: true } }));
    bridge.post({ ...command, ctx, requestId });
    return true;
  }, [bridge, language, markerPrefix]);

  const closePopovers = useCallback((keep?: 'ioPadRing' | 'diagnostics') => {
    setMenu(undefined);
    setSyncInsert(undefined);
    setBitSlice(undefined);
    if (!jumpingTrace.current) setCrossTrace(undefined);
    setTiePrompt(undefined);
    setPrompt(undefined);
    setInstanceEditor(undefined);
    setConcatEndpoint(undefined);
    setFsmNodeId(undefined);
    setSignoffView((view) => keep === 'ioPadRing' && view === 'ioPadRing' ? view : undefined);
    if (keep !== 'diagnostics') setDiagnosticsOpen(false);
    setSearchOpen(false);
    setSyncDiffOpen(false);
    setCanvasMenu(undefined);
    setBatchDelete(undefined);
    setReview(undefined);
    setInstancePreview(undefined);
    setFeedback((previous) => Object.fromEntries(Object.entries(previous).filter(([surface, value]) =>
      value.pending || ['open', 'review', 'layout', 'canvas', 'syncDiff'].includes(surface))));
  }, []);

  const openSearch = useCallback(() => {
    closePopovers();
    setSearchOpen(true);
  }, [closePopovers]);

  const openMapping = useCallback((details: Omit<WidthMismatchPrompt, 'screenX' | 'screenY'>, point?: Point) => {
    closePopovers();
    setPrompt({ ...details, ...canvasAnchor(root.current, point) });
  }, [closePopovers]);

  useEffect(() => {
    const receive = (message: CanvasMessage) => {
      switch (message.type) {
        case 'state': {
          const snapshot = presentationState(message.state);
          const nextProject = message.ctx ? scopeKey(message.ctx) : projectKey(snapshot);
          const changedProject = project.current !== nextProject;
          const version = JSON.stringify([nextProject, message.ctx?.revision,
            message.fingerprint ?? snapshot.fingerprint ?? (message.ctx ? '' : [snapshot.wrapperCode, snapshot.savedPositions])]);
          const revisionChanged = stateVersion.current !== version;
          if (revisionChanged || snapshot.syncDiff) setSyncDiff(snapshot.syncDiff);
          stateVersion.current = version;
          stateFingerprint.current = message.fingerprint ?? snapshot.fingerprint;
          currentContext.current = message.ctx;
          setContext(message.ctx);
          setMode(message.mode);
          setOpenProgress(undefined);
          const access = message.editMode ?? snapshot.editMode ?? (message.mode === 'inspect' || snapshot.hierarchyContext?.mode === 'readonly_rtl'
            ? 'readonly' : snapshot.originalRtlPath && snapshot.partialImport ? 'surgical' : message.lossless === false ? 'readonly' : 'full');
          setEditMode(access);
          setCanSaveDraft(message.canSaveDraft);
          setRtlChanged(Boolean(message.rtlChanged));
          readOnlySnapshot.current = access === 'readonly';
          if (revisionChanged) {
            setSpotlight(undefined);
            frameSpotlight.current = false;
            setResult(undefined);
            setRunning(false);
            setSmokeResult(undefined);
            setSmokeRunning(false);
            setSdcResult(undefined);
            setInstancePreview(undefined);
            setSmartConnectResult(undefined);
            drops.current.clear();
            promotionDrag.current = undefined;
            for (const [id, request] of pendingRequests.current) {
              if (request.type !== 'requestSyncDiff' || request.ctx.revision === message.ctx?.revision) continue;
              pendingRequests.current.delete(id);
              setFeedback((previous) => ({ ...previous, syncDiff: {} }));
              setSyncDiffOpen(false);
            }
          }
          if (changedProject) {
            const level = viewportScope(snapshot, message.ctx);
            if (viewportLevel.current?.family !== level.family) {
              jumpingTrace.current = false;
              setTraceJump(undefined);
              setBubbleResult(undefined);
            }
            if (viewportLevel.current?.family === level.family) rememberViewport();
            else viewports.current.clear();
            viewportLevel.current = level;
            requestedViewport.current = viewports.current.get(level.path);
            viewportReady.current = false;
            autoFrame.current = false;
            project.current = nextProject;
            pendingRequests.current.clear();
            setFeedback({});
            setPinFilters({});
            setForcedMembers(new Set());
            setReview(undefined);
            setOpen(message.bundleBuses === false ? allGroups(snapshot.nodes) : new Set());
            setCursor(undefined);
            setResult(undefined);
            setRunning(false);
            setSelected(new Set());
            setSelectedIps(new Set());
            setCollapsedRegions(new Set());
            savedSnapshot.current = snapshot.savedPositions;
            setPortOrder(snapshot.portOrder ?? {});
            setEdgeWaypoints(snapshot.edgeWaypoints ?? {});
            setArchDiff(undefined);
            if (snapshot.gitRefs?.length) {
              setGitRefs(snapshot.gitRefs);
              setSelectedGitRef(snapshot.gitRefs[0].ref);
            }
            setLayout(emptyLayout);
            setMoved({});
            setMeasured({});
            setActiveSignalFilter(null);
            setDomainFilter(null);
            setTraceStart(undefined);
            setSearchHit(undefined);
            setFocusedTarget(undefined);
            setMissingSymbol(undefined);
            focusRequest.current = undefined;
            requestedAnchor.current = undefined;
            requestedFit.current = true;
          } else {
            if (snapshot.portOrder !== undefined) setPortOrder(snapshot.portOrder);
            if (snapshot.edgeWaypoints !== undefined) setEdgeWaypoints(snapshot.edgeWaypoints);
            if (snapshot.gitRefs?.length) setGitRefs(snapshot.gitRefs);
          }
          if (changedProject || readOnlySnapshot.current && revisionChanged) {
            closePopovers();
            setSmartConnectResult(undefined);
            drops.current.clear();
            promotionDrag.current = undefined;
          }
          setState(snapshot);
          if (message.language) setLanguage(message.language);
          if (message.theme) setTheme(message.theme);
          if (message.bundleBuses !== undefined) setFolded(message.bundleBuses);
          break;
        }
        case 'cursorChanged': setCursor({ fileKind: message.fileKind, line: message.line }); break;
        case 'viewSymbol':
          if (typeof message.payload?.symbol === 'string' && message.payload.symbol.trim()) setSymbolRequest({ ...message.payload });
          break;
        case 'crossHierarchyTraceResult': {
          if (message.ctx && !sameScope(currentContext.current, message.ctx)) break;
          const requestId = message.requestId ?? [...pendingRequests.current].find(([, request]) => request.type === 'traceCrossHierarchy')?.[0];
          if (requestId && pendingRequests.current.get(requestId)?.type !== 'traceCrossHierarchy') break;
          if (requestId) pendingRequests.current.delete(requestId);
          setFeedback((previous) => ({ ...previous, crossTrace: {} }));
          setCrossTrace((previous) => previous && (!message.payload.endpointOrNet || previous.endpointOrNet === message.payload.endpointOrNet) &&
            JSON.stringify(previous.levelPath) === JSON.stringify(message.payload.levelPath)
            ? { ...previous, result: message.payload } : previous);
          break;
        }
        case 'bubbleUpResult': {
          const requestId = message.requestId ?? [...pendingRequests.current].find(([, request]) => request.type === 'bubbleUpToTop')?.[0];
          if (requestId && pendingRequests.current.get(requestId)?.type === 'bubbleUpToTop') pendingRequests.current.delete(requestId);
          setFeedback((previous) => ({ ...previous, bubbleUp: {} }));
          setBubbleResult(message.payload);
          break;
        }
        case 'gitRefs':
          setGitRefs(message.gitRefs);
          setSelectedGitRef((current) => message.gitRefs.some(({ ref }) => ref === current)
            ? current : message.gitRefs[0]?.ref ?? current);
          break;
        case 'archDiffResult': {
          if (message.ctx && !sameScope(currentContext.current, message.ctx)) break;
          const requestId = message.requestId ?? [...pendingRequests.current].find(([, request]) => request.type === 'computeArchDiff')?.[0];
          if (requestId && pendingRequests.current.get(requestId)?.type === 'computeArchDiff') pendingRequests.current.delete(requestId);
          setFeedback((previous) => ({ ...previous, archDiff: {} }));
          setArchDiff(message.payload.diff);
          if (message.payload.gitRefs?.length) setGitRefs(message.payload.gitRefs);
          break;
        }
        case 'languageChanged': setLanguage(message.language); break;
        case 'themeChanged': setTheme(message.theme); break;
        case 'openSearch': openSearch(); break;
        case 'requestExportDiagram': setExportRequest({ format: message.format }); break;
        case 'requestExportReviewPack': setExportRequest({ format: 'reviewPack', lang: message.lang }); break;
        case 'openProgress':
          if (message.scanId !== cancelledScan.current) setOpenProgress(message);
          break;
        case 'syncDiffResult': {
          const current = currentContext.current;
          const requestId = message.requestId ?? [...pendingRequests.current].find(([, request]) => request.type === 'requestSyncDiff')?.[0];
          const request = requestId ? pendingRequests.current.get(requestId) : undefined;
          if (message.ctx && (!sameScope(current, message.ctx) || message.ctx.revision !== current?.revision)) break;
          if (requestId) {
            if (request?.type !== 'requestSyncDiff' || !current || !sameScope(request.ctx, current) ||
              request.ctx.revision !== current.revision) break;
            pendingRequests.current.delete(requestId);
            setFeedback((previous) => ({ ...previous, syncDiff: {} }));
          } else if (current && !message.ctx) break;
          setSyncDiff(message.diff);
          if (!requestId) {
            closePopovers();
            setSyncDiffOpen(true);
          }
          break;
        }
        case 'stitchPlan':
        case 'instancePreview':
        case 'operationResult': {
          const request = pendingRequests.current.get(message.requestId);
          if (!request || !sameScope(currentContext.current, message.ctx) || !sameScope(request.ctx, message.ctx)) break;
          const expected = request.type === 'planStitch' ? 'stitchPlan' : request.type === 'previewInstance' ?
            'instancePreview' : request.type === 'requestSyncDiff' ? 'syncDiffResult' : 'operationResult';
          if (message.type !== expected && !(message.type === 'operationResult' && !message.ok)) break;
          pendingRequests.current.delete(message.requestId);
          const outdated = message.type !== 'operationResult' && message.ctx.revision !== currentContext.current?.revision;
          const error = outdated ? 'The canvas changed. Run the preview again.' :
            message.type === 'operationResult' && !message.ok
              ? message.issues.map((issue) => issue.message).join(' · ') || 'The host rejected the operation.' : undefined;
          setFeedback((previous) => ({ ...previous, [request.surface]: { error } }));
          if (error) request.onFailure?.(error);
          else if (message.type === 'operationResult') request.onSuccess?.();
          else if (message.type === 'stitchPlan') setReview((previous) => previous && { ...previous, plan: message.plan });
          else setInstancePreview(message);
          break;
        }
        case 'verilatorResult':
          if (lintVersion.current && lintVersion.current !== stateVersion.current) break;
          if (message.fingerprint && stateFingerprint.current && message.fingerprint !== stateFingerprint.current) break;
          if (message.ctx && (!sameScope(currentContext.current, message.ctx) ||
            message.ctx.revision !== currentContext.current?.revision)) break;
          setRunning(false);
          setResult(message);
          break;
        case 'smokeSimResult':
          if (smokeVersion.current && smokeVersion.current !== stateVersion.current) break;
          smokeVersion.current = undefined;
          setSmokeRunning(false);
          setSmokeResult(message.payload);
          break;
        case 'sdcUpfResult':
          if (sdcVersion.current && sdcVersion.current !== stateVersion.current) break;
          sdcVersion.current = undefined;
          setSdcResult(message.payload);
          break;
        case 'smartConnectResult':
          if (!readOnlySnapshot.current) setSmartConnectResult(message);
          break;
        case 'widthMismatch': {
          if (readOnlySnapshot.current) break;
          const { screenX, screenY, ...details } = message.prompt;
          const key = JSON.stringify([details.source, details.target]);
          const drop = drops.current.get(key);
          drops.current.delete(key);
          openMapping(details, screenX || screenY ? { x: screenX, y: screenY } : drop);
          break;
        }
      }
    };
    const unsubscribe = bridge.subscribe(receive);
    bridge.post({ type: 'ready', api: 1 });
    return unsubscribe;
  }, [bridge, closePopovers, openMapping, openSearch, rememberViewport]);

  useEffect(() => { document.documentElement.lang = language === 'zh' ? 'zh-Hans' : 'en'; }, [language]);
  useEffect(() => {
    if (!missingSymbol) return;
    const timeout = setTimeout(() => setMissingSymbol(undefined), 4500);
    return () => clearTimeout(timeout);
  }, [missingSymbol]);

  const concats = useMemo(() => state ? concatGraph(state) : { nodes: [], edges: [] }, [state]);
  const graphNodes = useMemo(() => {
    const spotlightByNode = new Map<string, Set<string>>();
    for (const { nodeId, endpoint } of spotlight?.pins.values() ?? []) {
      const endpoints = spotlightByNode.get(nodeId) ?? new Set<string>();
      endpoints.add(endpoint);
      spotlightByNode.set(nodeId, endpoints);
    }
    const baseNodes = (state?.nodes ?? []).map((node) => {
      const ordered = node.kind === 'ip' && portOrder[node.id]?.length ? applyPortOrder(node, portOrder[node.id]) : node;
      const spotlightPins = spotlightByNode.get(ordered.id);
      const filter = pinFilters[ordered.id];
      return filter || spotlightPins ? { ...ordered, pinFilter: filter, spotlightPins } : ordered;
    });
    const existingIds = new Set(baseNodes.map((node) => node.id));
    const removedNodes: CanvasNode[] = archDiff
      ? archDiff.instanceDiffs
          .filter((item) => item.status === 'removed' && !existingIds.has(item.name))
          .map((item) => ({
            id: item.name, kind: 'ip', title: item.name, subtitle: item.module ?? item.oldModule ?? 'removed',
            params: {}, yamlLine: null, verilogLine: null, sourceFile: '', sourceLine: null,
            hasError: false, hasWarning: false, busGroups: [],
          }))
      : [];
    return [...baseNodes, ...removedNodes, ...concats.nodes];
  }, [state, pinFilters, portOrder, archDiff, concats.nodes, spotlight]);
  const displayedEdges = useMemo(() => {
    if (!state) return [];
    const members = spotlight ? new Set([...forcedMembers, ...spotlight.wires.flatMap(({ connId }) => connId ?? [])]) : forcedMembers;
    return classifyEdges(graphNodes, visibleEdges<DisplayEdge>(graphNodes,
      [...expandBundles(state, state.edges, open, members), ...concats.edges], open));
  }, [state, graphNodes, open, forcedMembers, concats.edges, spotlight]);
  const regions = useMemo(() => canvasRegions(state?.regions, state?.nodes ?? []), [state?.regions, state?.nodes]);
  const regionView = useMemo(() => projectRegions(regions, collapsedRegions, displayedEdges), [regions, collapsedRegions, displayedEdges]);
  const domainView = useMemo(() => colorMode === 'semantic' ? undefined : buildDomainView(colorMode, theme, state, graphNodes, regionView.wires),
    [colorMode, theme, state, graphNodes, regionView.wires]);
  const clockInfo = useMemo(() => {
    const domains = new Set<string>();
    const byNode = new Map<string, { domains: Set<string>; crossings: number }>();
    for (const node of state?.nodes ?? []) {
      byNode.set(node.id, { domains: new Set(node.clockDomains), crossings: 0 });
      for (const domain of node.clockDomains ?? []) domains.add(domain);
    }
    for (const wire of state?.edges ?? []) {
      const { cdcCrossing, sourceNode, targetNode } = wire;
      if (cdcCrossing) {
        const { sourceDomain, targetDomain } = cdcCrossing;
        for (const [id, domain] of [[sourceNode, sourceDomain], [targetNode, targetDomain]]) {
          domains.add(domain);
          byNode.get(id)?.domains.add(domain);
        }
      }
      if (cdcStatus(wire) !== 'unplanned') continue;
      for (const id of new Set([sourceNode, targetNode])) {
        const info = byNode.get(id);
        if (info) info.crossings++;
      }
    }
    return { byNode, multiDomain: domains.size > 1 };
  }, [state?.nodes, state?.edges]);
  const trace = useMemo(() => {
    if (!state || !traceStart) return;
    if ('nodeId' in traceStart) return traceFromNode(graphNodes, displayedEdges, traceStart.nodeId);
    if (traceStart.edgeId && displayedEdges.some((edge) => edge.id === traceStart.edgeId)) {
      return traceFromEdge(graphNodes, displayedEdges, traceStart.edgeId);
    }
    const result = traceFromEndpoint(graphNodes, displayedEdges, traceStart.endpoint);
    return result.nodeIds.size ? result : undefined;
  }, [state, graphNodes, displayedEdges, traceStart]);
  const highlighted = useMemo(() => new Set([
    ...(trace?.nodeIds ?? []), ...(trace?.endpoints ?? []),
    ...(spotlight?.nodeIds ?? []), ...(spotlight?.pins.keys() ?? []),
    ...(focusedTarget && 'nodeId' in focusedTarget && focusedTarget.endpoint ? [focusedTarget.endpoint] : []),
    ...(searchHit && 'nodeId' in searchHit ? [searchHit.nodeId, ...(searchHit.endpoint ? [searchHit.endpoint] : [])] : []),
    ...(searchHit && 'pins' in searchHit ? searchHit.pins.flatMap(({ nodeId, endpoint }) => endpoint ? [nodeId, endpoint] : [nodeId]) : []),
  ]), [trace, searchHit, focusedTarget, spotlight]);
  const menuWire = displayedEdges.find((edge) => edge.id === menu?.edgeId);
  const editedInstance = state?.nodes.find((node) => node.kind === 'ip' && node.id === instanceEditor?.nodeId);
  const fsmCard = state?.nodes.find((node) => node.id === fsmNodeId && node.fsms?.length);
  const contextNode = state?.nodes.find((node) => node.kind === 'ip' && node.id === canvasMenu?.nodeId);
  const slicePins = useMemo(() => (state?.nodes ?? []).flatMap((node) => node.busGroups.flatMap((group) =>
    group.pins.map((pin) => ({ node, pin })))), [state?.nodes]);
  const pinsByEndpoint = useMemo(() => new Map(slicePins.map((entry) => [entry.pin.endpoint, entry])), [slicePins]);
  const contextPin = canvasMenu?.endpoint ? pinsByEndpoint.get(canvasMenu.endpoint)?.pin : undefined;
  const sliceWires = useMemo(() => (state?.edges ?? []).flatMap<SliceConnection>((wire) => wire.isBus
    ? structuredMembers(wire) : [wire]), [state?.edges]);
  const contextRegion = regions.find((region) => region.id === canvasMenu?.regionId);
  const ungroupRegion = contextRegion ?? (contextNode && regions.find(({ nodeIds }) => nodeIds.includes(contextNode.id)));
  const groupCandidates = canvasMenu && !contextRegion ? graphNodes.filter(({ kind, id }) => kind === 'ip' &&
    (contextNode && !selectedIps.has(contextNode.id) ? id === contextNode.id : selectedIps.has(id))).map(({ id }) => id) : [];
  const existingConcat = state?.concats?.find(({ target }) => target === concatEndpoint);
  const concatTarget = state?.nodes.flatMap((node) => node.busGroups.flatMap((group) => group.pins))
    .find((pin) => pin.endpoint === concatEndpoint && (existingConcat || !pin.connected) && (pin.width ?? 0) > 1);
  const concatDrivers = useMemo(() => {
    if (!concatEndpoint || !state) return [];
    return state.nodes.flatMap((node) => node.busGroups.flatMap((group) => group.pins.flatMap((pin) =>
      pin.width && (node.kind === 'top_inputs' || (node.kind === 'ip' && pin.direction === 'OUTPUT'))
        ? [{ endpoint: pin.endpoint, label: pin.endpoint, width: pin.width }] : [],
    )));
  }, [state, concatEndpoint]);
  const signalCounts = useMemo(() => {
    const counts = new Map<SignalKind, number>();
    for (const edge of regionView.wires) {
      if (edge.concatTarget && edge.targetEndpoint !== edge.concatTarget) continue;
      const members = edge.isBus && edge.signalKind !== 'sv_interface' ? structuredMembers(edge) : [];
      for (const kind of members.length ? members.map(({ signalKind }) => signalKind) : [edge.signalKind]) {
        counts.set(kind, (counts.get(kind) ?? 0) + 1);
      }
    }
    return counts;
  }, [regionView.wires]);
  const hasLegend = !diagnosticsOpen && !signoffView && !fsmNodeId && !crossTrace &&
    (domainView ? domainView.legend.length > 0 : signalCounts.size > 0);
  useEffect(() => {
    if (activeSignalFilter && !signalCounts.has(activeSignalFilter)) setActiveSignalFilter(null);
  }, [activeSignalFilter, signalCounts]);
  useEffect(() => {
    if (domainFilter !== null && !domainView?.legend.some(({ domain }) => domain === domainFilter)) setDomainFilter(null);
  }, [domainFilter, domainView]);

  const layoutInput = useMemo(() => JSON.stringify([
    state && projectKey(state),
    graphNodes.map((node) => [node.id, node.kind, nodeGeometry(node, open)]),
    displayedEdges.map((edge) => [edge.id, edge.sourceNode, edge.sourceHandle, edge.targetNode, edge.targetHandle]),
  ]), [state, graphNodes, displayedEdges, open]);
  const summaries = useMemo(() => {
    const byId = new Map(graphNodes.map((node) => [node.id, node]));
    return regions.flatMap((region) => {
      const collapsed = collapsedRegions.has(region.id);
      const cards = region.nodeIds.flatMap((id) => byId.get(id) ?? []);
      const bounds = regionBounds(cards, (id) => nodePosition(id, layout, moved), open, lod, collapsed);
      return bounds ? [{ region, collapsed, bounds }] : [];
    });
  }, [regions, graphNodes, layout, moved, open, lod, collapsedRegions]);
  const layoutSources = useRef({ state, graphNodes, displayedEdges, open, layout, moved, lod, summaries, regionView });
  layoutSources.current = { state, graphNodes, displayedEdges, open, layout, moved, lod, summaries, regionView };

  useEffect(() => {
    const input = layoutSources.current;
    if (!input.state?.nodes.length) return;
    const revision = ++layoutRevision.current;
    const current = () => layoutRevision.current === revision;
    void layoutCanvas(input.graphNodes, input.displayedEdges, input.open, undefined, input.state.savedPositions, current).then((result) => {
      if (!result || !current()) return;
      let next = result;
      const saved = layoutSources.current.state?.savedPositions ?? {};
      const positions = Object.fromEntries(Object.entries(saved).filter(([id]) => Object.hasOwn(next.positions, id)));
      next = rerouteMovedNodes(next, input.graphNodes, input.displayedEdges, input.open, positions);
      const anchor = requestedAnchor.current;
      const position = anchor && nodePosition(anchor.id, next);
      if (position && anchor && !Object.keys(input.state?.savedPositions ?? {}).length) {
        const dx = anchor.point.x - position.x;
        const dy = anchor.point.y - position.y;
        const translate = (point: Point) => ({ x: point.x + dx, y: point.y + dy });
        next.positions = Object.fromEntries(Object.entries(next.positions).map(([id, point]) => [id, translate(point)]));
        next.routes = Object.fromEntries(Object.entries(next.routes).map(([id, path]) => [id, path.map(translate)]));
      }
      requestedAnchor.current = undefined;
      setLayout(next);
      setRoutedLayoutInput(layoutInput);
    });
    return () => { layoutRevision.current++; };
  }, [layoutInput, layoutRequest]);

  useEffect(() => {
    const previous = savedSnapshot.current;
    const saved = state?.savedPositions;
    savedSnapshot.current = saved;
    if (previous === saved) return;
    if (Object.keys(previous ?? {}).some((id) => !Object.hasOwn(saved ?? {}, id))) {
      setLayoutRequest((value) => value + 1);
      return;
    }
    const { graphNodes, displayedEdges, open } = layoutSources.current;
    const changed = Object.entries(saved ?? {}).filter(([id, point]) => previous?.[id]?.x !== point.x || previous?.[id]?.y !== point.y);
    if (!changed.length) return;
    setLayout((current) => rerouteMovedNodes(current, graphNodes, displayedEdges, open,
      Object.fromEntries(changed.filter(([id]) => Object.hasOwn(current.positions, id)))));
  }, [state?.savedPositions]);

  const fitBounds = useCallback(() => {
    const container = root.current;
    if (!container?.clientWidth || !container.clientHeight) return false;
    const { graphNodes, open, layout, moved, lod, summaries, regionView } = layoutSources.current;
    const rectangles = graphNodes.flatMap((node) => {
      const point = nodePosition(node.id, layout, moved);
      if (!point || regionView.hidden.has(node.id)) return [];
      const { width, height, stubClearance } = lod && node.kind === 'ip' ? ipSummaryGeometry(node, open) : nodeGeometry(node, open);
      return [{ x: point.x - stubClearance.left, y: point.y, width: width + stubClearance.left + stubClearance.right, height }];
    });
    rectangles.push(...summaries.map(({ bounds }) => bounds));
    if (!rectangles.length) return false;
    const routePoints = regionView.wires.flatMap((edge) => canUseLayoutRoute(edge, moved, lod) ? layout.routes[edge.id] ?? [] : []);
    const x = Math.min(...rectangles.map((box) => box.x), ...routePoints.map((pt) => pt.x - 28));
    const y = Math.min(...rectangles.map((box) => box.y), ...routePoints.map((pt) => pt.y - 16));
    const right = Math.max(...rectangles.map((box) => box.x + box.width), ...routePoints.map((pt) => pt.x + 28));
    const bottom = Math.max(...rectangles.map((box) => box.y + box.height), ...routePoints.map((pt) => pt.y + 16));

    const frame = container.getBoundingClientRect();
    const toolbar = overlays.current?.querySelector('.toolbar-area')?.getBoundingClientRect();
    const legend = overlays.current?.querySelector('.signal-legend')?.getBoundingClientRect();
    const banner = container.querySelector('.smart-connect-banner')?.getBoundingClientRect();
    const margin = 18;
    const toolbarBottom = (toolbar?.bottom ?? frame.top) - frame.top + margin;
    const belowLegend = (legend?.bottom ?? frame.top) - frame.top + margin;
    const regions = [{ top: Math.max(toolbarBottom, belowLegend), right: container.clientWidth - margin }];
    if (legend) regions.push({ top: toolbarBottom, right: legend.left - frame.left - margin });
    const candidates = regions.flatMap((area) => {
      const width = area.right - margin;
      const height = (banner ? banner.top - frame.top : container.clientHeight) - area.top - margin;
      if (width <= 0 || height <= 0) return [];
      const viewport = getViewportForBounds({ x, y, width: right - x, height: bottom - y }, width, height, minZoom, 1, 0);
      return [{ ...viewport, x: viewport.x + margin, y: viewport.y + area.top }];
    });
    const viewport = candidates.sort((a, b) => b.zoom - a.zoom)[0];
    if (!viewport) return false;
    void flow.setViewport(viewport);
    return true;
  }, [flow]);

  useEffect(() => {
    if (!requestedFit.current || !flow.viewportInitialized || !Object.keys(layout.positions).length) return;
    const level = viewportLevel.current;
    const frame = requestAnimationFrame(() => {
      if (viewportLevel.current !== level || !requestedFit.current) return;
      const saved = requestedViewport.current;
      if (saved) {
        requestedViewport.current = undefined;
        requestedFit.current = false;
        void flow.setViewport(saved, { duration: 200 }).then(() => {
          if (viewportLevel.current === level) viewportReady.current = true;
        });
      } else if (fitBounds()) {
        requestedFit.current = false;
        autoFrame.current = true;
        viewportReady.current = true;
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [layout, fitBounds, flow]);

  useEffect(() => {
    if (!root.current || !overlays.current) return;
    const observer = new ResizeObserver(() => {
      if (autoFrame.current && fitBounds()) requestedFit.current = false;
    });
    observer.observe(root.current);
    overlays.current.querySelectorAll('.toolbar-area, .signal-legend').forEach((element) => observer.observe(element));
    const banner = root.current.querySelector('.smart-connect-banner');
    if (banner) observer.observe(banner);
    return () => observer.disconnect();
  }, [hasLegend, hasSmartConnectBanner, fitBounds]);

  const navigateBreadcrumb = useCallback((depth: number) => {
    rememberViewport();
    bridge.post({ type: 'navigateBreadcrumb', depth });
  }, [bridge, rememberViewport]);

  const enterModule = (instance: string, module: string) => {
    rememberViewport();
    closePopovers();
    setSelected(new Set());
    setSelectedIps(new Set());
    bridge.post({ type: 'drillDown', instance, module });
  };

  const reveal = useCallback((source: SourceLines, preserveFocus = false) => {
    const key = state?.originalRtlPath ? source.endpoint ?? source.id : undefined;
    if (source.verilogLine || key) {
      bridge.post({ type: 'revealSource', file: 'verilog', line: source.verilogLine || 1, ...(key && { key }), ...(preserveFocus && { preserveFocus }) });
    } else if (source.yamlLine) {
      bridge.post({ type: 'revealSource', file: 'yaml', line: source.yamlLine, ...(preserveFocus && { preserveFocus }) });
    }
  }, [bridge, state?.originalRtlPath]);

  const promote = (endpoint: string) => sendRequest('canvas', { type: 'promoteToTop', endpoint });

  function editInstance(node: CanvasNode, anchor: Point) {
    closePopovers();
    setInstanceEditor({ nodeId: node.id, anchor });
  }

  function editConcat(endpoint: string) {
    closePopovers();
    setConcatEndpoint(endpoint);
  }

  function planStitch(scope: StitchScope) {
    closePopovers();
    setReview((previous) => ({ scope, plan: previous?.scope.mode === scope.mode ? previous.plan : undefined }));
    sendRequest('review', { type: 'planStitch', scope });
  }

  function editTieOff(pin: PinPort, x: number, y: number) {
    if (readOnly) return;
    const { endpoint, portName, width, tieOff } = pin;
    closePopovers('ioPadRing');
    setTiePrompt({ endpoint, portName, width, tieOff, ...canvasAnchor(root.current, { x, y }) });
  }

  function editMapping(wire: CanvasEdge, x: number, y: number) {
    const { sourceEndpoint, targetEndpoint, sourceWidth, targetWidth, allowedMappings } = wire;
    if (readOnly || sourceWidth == null || targetWidth == null || !allowedMappings?.length) return;
    openMapping({ source: sourceEndpoint, target: targetEndpoint, sourceWidth, targetWidth, allowedMappings,
      initialMapping: wire.widthMapping, initialMsb: wire.mappingMsb, initialLsb: wire.mappingLsb,
      initialPad: wire.mappingCustom, replaceExisting: true }, x || y ? { x, y } : undefined);
  }

  function showSyncInsert(wire: CanvasEdge, crossing: Crossing, anchor: Point) {
    if (readOnly) return;
    closePopovers();
    setSyncInsert({ wire, crossing, anchor });
  }

  function canEditSlice(wire: CanvasEdge) {
    if (readOnly || wire.isBus || wire.interfaceType || wire.concatTarget) return false;
    const source = pinsByEndpoint.get(wire.sourceEndpoint)?.pin;
    const destination = pinsByEndpoint.get(wire.targetEndpoint)?.pin;
    return Boolean(!wire.isInout && source && destination && pinBitRange(source) && pinBitRange(destination) &&
      (source.width! > 1 || destination.width! > 1));
  }

  function editSlice(wire: CanvasEdge) {
    if (!canEditSlice(wire)) return;
    closePopovers();
    setBitSlice({ source: wire.sourceEndpoint, destination: wire.targetEndpoint, wire });
  }

  function connectSlice(node: CanvasNode, pin: PinPort) {
    closePopovers();
    setBitSlice(pinCanDrive(node.kind, pin) ? { source: pin.endpoint } : { destination: pin.endpoint });
  }

  function showCrossTrace(endpointOrNet: string) {
    if (feedback.crossTrace?.pending) return;
    closePopovers();
    setCrossTrace({ endpointOrNet, levelPath });
    sendRequest('crossTrace', { type: 'traceCrossHierarchy', payload: { endpointOrNet, levelPath, direction: 'both' } }, undefined,
      (error) => setCrossTrace((previous) => previous && { ...previous,
        result: { endpointOrNet, levelPath, fanin: [], fanout: [], error } }));
  }

  function bubbleUp(node: CanvasNode, pin: PinPort) {
    if (feedback.bubbleUp?.pending) return;
    closePopovers();
    setBubbleResult(undefined);
    sendRequest('bubbleUp', { type: 'bubbleUpToTop', payload: { instancePath: [...levelPath, node.id], portName: pin.portName } }, undefined,
      (error) => setBubbleResult({ ok: false, error }));
  }

  function tracePin(endpoint: string) {
    closePopovers();
    setTraceStart({ endpoint });
  }

  const lookupWaypoints = useCallback((wire: Pick<CanvasEdge, 'id' | 'netName'>) => {
    const byId = edgeWaypoints[wire.id];
    if (byId && byId.length > 0) return { key: wire.id, points: byId };
    if (wire.netName) {
      const byNet = edgeWaypoints[wire.netName];
      if (byNet && byNet.length > 0) return { key: wire.netName, points: byNet };
    }
    return undefined;
  }, [edgeWaypoints]);

  const updateEdgeWaypoints = useCallback((wire: CanvasEdge, points: Point[]) => {
    if (readOnly) return;
    const existing = lookupWaypoints(wire);
    const key = existing?.key ?? wire.id;
    const nextWaypoints: Record<string, Point[]> = { ...edgeWaypoints };
    if (points.length > 0) {
      nextWaypoints[key] = points;
    } else {
      delete nextWaypoints[wire.id];
      if (wire.netName) delete nextWaypoints[wire.netName];
    }
    setEdgeWaypoints(nextWaypoints);
    const positions = state?.savedPositions ?? {};
    sendRequest('layout', { type: 'saveLayout', positions, edgeWaypoints: nextWaypoints }, () => {
      if (!context) setState((current) => current && { ...current, edgeWaypoints: nextWaypoints });
    });
  }, [context, edgeWaypoints, lookupWaypoints, readOnly, sendRequest, state?.savedPositions]);

  const reorderPort = useCallback((nodeId: string, key: string, direction: 'up' | 'down', parentGroupId?: string) => {
    if (readOnly) return;
    const card = state?.nodes.find((node) => node.id === nodeId && node.kind === 'ip');
    if (!card) return;
    const nextOrder = reorderNodePorts(card, portOrder[nodeId], key, direction, parentGroupId);
    const nextPortOrder = { ...portOrder, [nodeId]: nextOrder };
    setPortOrder(nextPortOrder);
    const pos = nodePosition(nodeId, layout, moved);
    if (pos) requestedAnchor.current = { id: nodeId, point: pos };
    const positions = state?.savedPositions ?? {};
    sendRequest('layout', { type: 'saveLayout', positions, portOrder: nextPortOrder }, () => {
      if (!context) setState((current) => current && { ...current, portOrder: nextPortOrder });
    });
  }, [context, layout, moved, portOrder, readOnly, sendRequest, state?.nodes, state?.savedPositions]);

  const screenToFlow = useCallback((point: Point) => flow.screenToFlowPosition(point, { snapToGrid: false }), [flow]);

  const selectedIpList = useMemo(
    () => graphNodes.filter((node) => node.kind === 'ip' && selectedIps.has(node.id) && !regionView.hidden.has(node.id)),
    [graphNodes, regionView.hidden, selectedIps],
  );

  function alignSelectedIps(action: AlignAction) {
    if (readOnly || selectedIpList.length < 2) return;
    const boxes: AlignBox[] = selectedIpList.flatMap((card) => {
      const pos = nodePosition(card.id, layout, moved);
      if (!pos) return [];
      const dim = measured[card.id] ?? (lod ? ipSummaryGeometry(card, open) : nodeGeometry(card, open));
      return [{ id: card.id, x: pos.x, y: pos.y, width: dim.width, height: dim.height }];
    });
    const updated = computeAlignedPositions(boxes, action);
    if (!Object.keys(updated).length) return;
    autoFrame.current = false;
    const { graphNodes: currentNodes, displayedEdges: currentEdges, open: currentOpen } = layoutSources.current;
    setLayout((current) => rerouteMovedNodes(current, currentNodes, currentEdges, currentOpen, updated));
    setMoved((previous) => Object.fromEntries(Object.entries(previous).filter(([id]) => !Object.hasOwn(updated, id))));
    sendRequest('layout', { type: 'saveLayout', positions: updated }, () => {
      if (!context) setState((current) => current && { ...current, savedPositions: { ...current.savedPositions, ...updated } });
    });
  }

  const activeIds = useMemo(() => syncIds(state, cursor), [state, cursor]);
  const nodes = graphNodes.flatMap<FlowNode>((card) => {
    const position = nodePosition(card.id, layout, moved);
    if (!position || regionView.hidden.has(card.id)) return [];
    const node = { id: card.id, position, selectable: false, style: { pointerEvents: 'all' as const },
      className: focusedTarget && 'nodeId' in focusedTarget && focusedTargetId === card.id ? 'canvas-node-focus' : undefined,
      measured: Object.hasOwn(measured, card.id) ? measured[card.id] : undefined };
    const data: CanvasNodeData = {
      card, open, synced: activeIds, language, readOnly, onReveal: reveal, highlighted, onTracePin: tracePin,
      socketColors: domainView?.socketColors.get(card.id),
      onConcat: (pin) => editConcat(pin.endpoint),
      onToggle: (key, id) => {
        requestedAnchor.current = { id, point: position };
        setOpen((previous) => {
          const next = new Set(previous);
          if (next.has(key)) next.delete(key);
          else next.add(key);
          return next;
        });
      },
    };
    if (card.kind === 'concat') return [{
      ...node, type: 'concat', draggable: false, data: {
        ...data,
        onActivate: (trace) => trace || readOnly ? tracePin(card.concatTarget!) : editConcat(card.concatTarget!),
      },
    }];
    if (card.kind === 'ip') {
      const powerKey = card.powerDomain ?? unassignedPower;
      const diffStatus = archDiff?.nodeStatuses[card.id];
      const isGhostRemoved = diffStatus === 'removed' && !(state?.nodes ?? []).some((n) => n.id === card.id);
      return [{
        ...node, selectable: !readOnly && !isGhostRemoved, selected: selectedIps.has(card.id), type: 'ipNode', dragHandle: '.ip-header', data: {
          ...data,
          readOnly: readOnly || isGhostRemoved,
          diffStatus,
          onReorderPort: readOnly || isGhostRemoved ? undefined : reorderPort,
          card: !card.clockDomains?.length && clockInfo.byNode.get(card.id)?.domains.size
            ? { ...card, clockDomains: Array.from(clockInfo.byNode.get(card.id)!.domains) } : card,
          showClockDomains: clockInfo.multiDomain, cdcCount: clockInfo.byNode.get(card.id)?.crossings,
          domainMode: colorMode === 'semantic' ? undefined : colorMode,
          powerColor: colorMode === 'power' && domainView ? domainView.color(powerKey) : undefined,
          powerMatch: colorMode === 'power' && domainFilter !== null ? powerKey === domainFilter : undefined,
          onOpenFsm: () => { closePopovers(); setFsmNodeId(card.id); },
          onPromote: promote, onEditTieOff: editTieOff,
          onEditInstance: (node, x, y) => editInstance(node, { x, y }),
          onPinFilter: (filter) => {
            requestedAnchor.current = { id: card.id, point: position };
            setPinFilters((previous) => ({ ...previous, [card.id]: filter }));
          },
          onSetFloating: (endpoint, floating) => sendRequest('canvas', { type: 'setFloating', endpoint, floating }),
          onDrillDown: enterModule,
          onRevealRtl: (path, line) => bridge.post({ type: 'revealSource', file: 'rtl', path, line }),
        },
      }];
    }
    return [{
      ...node, type: 'boundaryPort', dragHandle: '.boundary-header', data: {
        ...data, card: { ...card, kind: card.kind },
        awaitResult: Boolean(context),
        onRename: (oldName, newName, onResult) => sendRequest('canvas', { type: 'renameTopPort', oldName, newName },
          () => onResult?.(), onResult),
        onRemove: (portName, onResult) => sendRequest('canvas', { type: 'removeTopPort', portName }, () => onResult?.(), onResult),
      },
    }];
  });
  for (const { region, collapsed, bounds: { x, y, width, height } } of summaries) {
    const id = regionNodeId(region.id);
    nodes.push({ id, type: 'region', position: { x, y }, width, height, measured: measured[id],
      draggable: false, selectable: false, connectable: false, zIndex: collapsed ? 1 : -1,
      style: { pointerEvents: collapsed ? 'auto' : 'none' },
      data: { region, collapsed, sockets: Array.from(regionView.sockets.get(region.id)?.values() ?? []), language,
        socketColors: domainView?.socketColors.get(id),
        onToggle: () => {
          setCollapsedRegions((previous) => {
            const next = new Set(previous);
            if (next.has(region.id)) next.delete(region.id);
            else next.add(region.id);
            return next;
          });
          setSelectedIps((previous) => new Set([...previous].filter((id) => !region.nodeIds.includes(id))));
        } } });
  }
  const positioned = new Set(nodes.map((node) => node.id));
  const linkedLine = cursor?.fileKind === 'verilog' ? 'verilogLine' : 'yamlLine';
  const matchingOrigins = new Set(displayedEdges.filter((edge) =>
    activeIds.has(edge.id) || edge[linkedLine] === cursor?.line).map((edge) => edge.originId));
  // While ELK reroutes, draw from React Flow's updated handles instead of the previous port geometry.
  const routesCurrent = routedLayoutInput === layoutInput;
  const slicedWires = new Map<string, string[]>();
  for (const wire of regionView.wires) {
    if (!wire.srcSlice && !wire.dstSlice) continue;
    const peers = slicedWires.get(wire.sourceEndpoint) ?? [];
    peers.push(wire.id);
    slicedWires.set(wire.sourceEndpoint, peers);
  }
  const labeledWire = spotlight && regionView.wires.find((edge) => edge.netName && matchesFocusedWire(spotlight, edge));
  const edges: BusFlowEdge[] = regionView.wires.filter((edge) => positioned.has(edge.sourceNode) && positioned.has(edge.targetNode))
    .map((edge) => {
      const spotlightMatch = spotlight && matchesFocusedWire(spotlight, edge);
      const slicePeers = slicedWires.get(edge.sourceEndpoint);
      const sliceLabelFraction = slicePeers && (edge.srcSlice || edge.dstSlice)
        ? 0.2 + 0.6 * (slicePeers.indexOf(edge.id) + 1) / (slicePeers.length + 1) : undefined;
      const domains = domainView?.byWire.get(edge.id);
      const domain = domainView && domains && colorMode !== 'semantic' ? {
        mode: colorMode, color: domainView.color(domains.primary),
        matches: domainFilter !== null ? domains.domains.has(domainFilter) : undefined,
      } : undefined;
      const waypoints = lookupWaypoints(edge)?.points;
      const diffStatus = archDiff
        ? (archDiff.edgeStatuses[edge.id] ?? (edge.originId ? archDiff.edgeStatuses[edge.originId] : undefined) ??
          (edge.netName ? archDiff.edgeStatuses[edge.netName] : undefined))
        : undefined;
      return {
        id: edge.id, source: edge.sourceNode, sourceHandle: edge.sourceHandle, target: edge.targetNode, targetHandle: edge.targetHandle,
        type: 'bus', selected: selected.has(edge.id), zIndex: spotlightMatch ? 1 : undefined,
        ariaLabel: `${edge.sourceEndpoint} → ${edge.targetEndpoint}`,
        data: {
          wire: edge, activeSignalFilter, domain, markerPrefix, language, theme, readOnly, sliceLabelFraction, onEditMapping: editMapping,
          focused: Boolean(focusedTarget && 'edgeId' in focusedTarget && focusedTargetId === edge.id),
          spotlight: spotlightMatch,
          spotlightLabel: labeledWire?.id === edge.id ? edge.netName : undefined,
          waypoints, onUpdateWaypoints: readOnly ? undefined : updateEdgeWaypoints, screenToFlow,
          diffStatus, diffActive: Boolean(archDiff),
          onInsertSync: showSyncInsert, onEditSlice: canEditSlice(edge) ? editSlice : undefined,
          onWireContext: (wire, anchor) => showEdgeMenu(wire, anchor),
          clockEndpoints: edge.cdcClassification === 'unplanned' && !edge.cdcCrossing ? [
            clockInfo.byNode.get(edge.sourceNode)?.domains.values().next().value ?? edge.clockDomain ?? '?',
            clockInfo.byNode.get(edge.targetNode)?.domains.values().next().value ?? '?',
          ] : undefined,
          protocol: edge.protocol, traced: trace?.edgeIds.has(edge.id),
          active: Boolean(searchHit && 'edgeId' in searchHit && searchHit.edgeId === edge.id) ||
            activeIds.has(edge.id) || edge[linkedLine] === cursor?.line ||
            Boolean(edge.originId && activeIds.has(edge.originId) && !matchingOrigins.has(edge.originId)),
          route: routesCurrent && canUseLayoutRoute(edge, moved, lod) ? layout.routes[edge.id] : undefined,
        },
      };
    });

  const onNodesChange: OnNodesChange<FlowNode> = (changes) => {
    const selections = changes.filter((change) => change.type === 'select');
    if (selections.length) setSelectedIps((previous) => {
      const next = new Set(previous);
      for (const { id, selected } of selections) {
        if (selected) next.add(id);
        else next.delete(id);
      }
      return next;
    });
    const dimensions = changes.flatMap((change) => change.type === 'dimensions' && change.dimensions
      ? [[change.id, change.dimensions] as const] : []);
    if (dimensions.length) setMeasured((previous) => ({ ...previous, ...Object.fromEntries(dimensions) }));
    const positions = changes.flatMap((change) => change.type === 'position' && change.position
      ? [[change.id, change.position] as const] : []);
    if (positions.length) {
      autoFrame.current = false;
      setMoved((previous) => ({ ...previous, ...Object.fromEntries(positions) }));
    }
  };

  const onConnectStart: OnConnectStart = (event, { nodeId, handleId }) => {
    promotionDrag.current = undefined;
    const card = state?.nodes.find((node) => node.id === nodeId && node.kind === 'ip');
    const pin = card?.busGroups.flatMap((group) => group.pins).find((item) => item.endpoint === handleId);
    if (!pin || pin.connected || pin.direction === 'INOUT') return;
    const start = eventPoint(event);
    const source = event.target instanceof Element ? event.target.closest('.react-flow__node') : null;
    if (start && source) promotionDrag.current = { start, source, endpoint: pin.endpoint, direction: pin.direction };
  };

  const onConnectEnd: OnConnectEnd = (event, connection) => {
    const drag = promotionDrag.current;
    promotionDrag.current = undefined;
    const container = root.current;
    if (!drag || !container || connection.isValid || connection.toHandle || !drag.source.isConnected) return;
    const end = eventPoint(event);
    if (!end || !container.ownerDocument.elementFromPoint(end.x, end.y)?.classList.contains('react-flow__pane')) return;
    const bounds = container.getBoundingClientRect();
    const source = drag.source.getBoundingClientRect();
    const edgeZone = Math.min(72, bounds.width * 0.12);
    if (end.x < bounds.left || end.x > bounds.right || end.y < bounds.top || end.y > bounds.bottom) return;
    const towardInput = drag.direction === 'INPUT' && end.x <= bounds.left + edgeZone &&
      drag.start.x - end.x >= 36 && end.x <= source.left - 18;
    const towardOutput = drag.direction === 'OUTPUT' && end.x >= bounds.right - edgeZone &&
      end.x - drag.start.x >= 36 && end.x >= source.right + 18;
    if (towardInput || towardOutput) promote(drag.endpoint);
  };

  function connect(connection: Connection) {
    if (!state || readOnly) return;
    const groups = busConnection(connection);
    if (groups) {
      if (context) planStitch({ mode: 'bus', owners: [...new Set([connection.source, connection.target])],
        groups: [groups.sourceGroup, groups.targetGroup] });
      else sendRequest('canvas', { type: 'connectBus', ...groups });
      return;
    }
    const endpoints = connectionEndpoints(state.nodes, connection);
    if (!endpoints) return;
    const key = JSON.stringify([endpoints.source, endpoints.target]);
    if (pointer.current) {
      if (drops.current.size >= 16) drops.current.clear();
      drops.current.set(key, pointer.current);
    }
    sendRequest('canvas', { type: 'connect', ...endpoints });
  }

  function applyMapping(fields: Pick<ConnectMessage, 'widthMapping' | 'msb' | 'lsb' | 'customPad' | 'replaceExisting'>) {
    if (!prompt || readOnly) return;
    sendRequest('mapping', { type: 'connect', source: prompt.source, target: prompt.target, ...fields }, () => {
      setPrompt(undefined);
      setSmartConnectResult((previous) => previous && { ...previous, widthMismatches: previous.widthMismatches.filter(
        ({ source, target }) => source !== prompt.source || target !== prompt.target,
      ) });
    });
  }

  const disconnect = useCallback((wires: CanvasEdge[], onSuccess?: () => void) => {
    if (readOnly || !wires.length) return;
    const connIds = [...new Set(wires.flatMap((wire) => wire.connIds))];
    const finish = () => { setMenu(undefined); setSelected(new Set()); setBatchDelete(undefined); onSuccess?.(); };
    if (connIds.length) sendRequest('edge', { type: 'disconnect', connIds }, finish);
    else if (wires.length === 1 && !wires[0].concatTarget) {
      sendRequest('edge', { type: 'disconnect', endpoint: wires[0].targetEndpoint }, finish);
    }
  }, [readOnly, sendRequest]);

  const removeIps = useCallback((ids: string[]) => {
    const removeNext = (index: number) => {
      const instanceName = ids[index];
      if (!instanceName || readOnlySnapshot.current) return;
      sendRequest('canvas', { type: 'removeInstance', instanceName }, () => {
        setSelectedIps((previous) => new Set([...previous].filter((id) => id !== instanceName)));
        removeNext(index + 1);
      });
    };
    removeNext(0);
  }, [sendRequest]);

  const changeColorMode = useCallback((next: ColorMode) => {
    if (next === colorMode) return;
    setColorMode(next);
    setActiveSignalFilter(null);
    setDomainFilter(null);
  }, [colorMode]);

  const showEdgeMenu = useCallback((wire: CanvasEdge, anchor: Point, extend = false) => {
    closePopovers();
    setSelected((previous) => new Set([...(extend ? previous : []), wire.id]));
    setMenu({ edgeId: wire.id, anchor });
  }, [closePopovers]);

  function clickEdge(event: ReactMouseEvent, edge: BusFlowEdge) {
    const wire = edge.data?.wire;
    if (!wire) return;
    if (event.altKey) {
      closePopovers();
      setTraceStart({ edgeId: wire.id, endpoint: wire.sourceEndpoint });
      return;
    }
    if (wire.concatTarget) {
      if (readOnly) reveal(wire);
      else editConcat(wire.concatTarget);
      return;
    }
    showEdgeMenu(wire, { x: event.clientX, y: event.clientY }, event.metaKey || event.ctrlKey || event.shiftKey);
    if (event.type === 'click') reveal(wire, !readOnly);
  }

  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if (event.defaultPrevented || event.isComposing || event.repeat) return;
      const target = event.target instanceof Element ? event.target : null;
      const focused = root.current?.ownerDocument.activeElement;
      const typing = target?.closest(textEntry) || focused?.closest(textEntry);
      const key = event.key.toLowerCase();
      if (typing && !(spotlight && key === 'escape')) return;
      const command = event.metaKey || event.ctrlKey;
      const modalOpen = Boolean(smokeResult || fsmCard || bitSlice || signoffView === 'dftBroadcast');
      const hasOverlay = Boolean(modalOpen || menuWire || prompt || tiePrompt || editedInstance || concatTarget || searchOpen ||
        canvasMenu || batchDelete || syncDiffOpen || crossTrace || syncInsert || signoffView || diagnosticsOpen);
      const hasPopover = hasOverlay || Boolean(review);
      if (key === 'escape') {
        if (smokeResult) setSmokeResult(undefined);
        else if (modalOpen) closePopovers();
        else if (toolbar.current?.dismissMenu()) { /* The toolbar restores focus to its trigger. */ }
        else if (hasOverlay) closePopovers();
        else if (review) setReview(undefined);
        else if (spotlight) {
          frameSpotlight.current = false;
          setSpotlight(undefined);
        } else if (trace || selected.size || selectedIps.size || searchHit || focusedTarget || activeSignalFilter || domainFilter) {
          setSelected(new Set());
          setSelectedIps(new Set());
          setTraceStart(undefined);
          setSearchHit(undefined);
          setFocusedTarget(undefined);
          setActiveSignalFilter(null);
          setDomainFilter(null);
        } else if (archDiff) setArchDiff(undefined);
        else if (parentDepth >= 0) navigateBreadcrumb(parentDepth);
        else return;
        event.preventDefault();
        return;
      }
      if (modalOpen) return;
      if (command && key === 'f') {
        event.preventDefault();
        openSearch();
        return;
      }
      if (!hasPopover && parentDepth >= 0 && event.altKey && event.key === 'ArrowLeft') {
        event.preventDefault();
        navigateBreadcrumb(parentDepth);
        return;
      }
      if (!command && !event.altKey) {
        if (Object.hasOwn(shortcutColorModes, key)) {
          event.preventDefault();
          changeColorMode(shortcutColorModes[key]);
          return;
        }
        if (key === 'f') {
          event.preventDefault();
          focusRequest.current = undefined;
          if (!fitBounds()) void flow.fitView({ padding: 0.16, maxZoom: 1, duration: 250 });
          return;
        }
      }
      const edgeElement = target?.closest('.react-flow__edge');
      if (edgeElement && (event.key === 'Enter' || event.key === ' ')) {
        const wire = displayedEdges.find((edge) => edge.id === edgeElement.getAttribute('data-id'));
        if (wire && !wire.concatTarget) {
          event.preventDefault();
          const bounds = edgeElement.getBoundingClientRect();
          showEdgeMenu(wire, { x: bounds.left + bounds.width / 2, y: bounds.top + bounds.height / 2 }, command);
        }
      }
      if (readOnly) return;
      if ((!hasPopover || menuWire) && !command && !event.altKey && (key === 'delete' || key === 'backspace')) {
        const wires = displayedEdges.filter((edge) => selected.has(edge.id) && !edge.concatTarget);
        const ips = (state?.nodes ?? []).filter(({ id, kind }) => kind === 'ip' && selectedIps.has(id)).map(({ id }) => id);
        if (wires.length || ips.length) {
          event.preventDefault();
          if (wires.some((edge) => edge.isBus && edge.connIds.length > 1)) {
            setMenu(undefined);
            setBatchDelete({ wires, ips });
          } else if (wires.length) disconnect(wires, () => removeIps(ips));
          else removeIps(ips);
        }
        return;
      }
      if (!hasPopover && command && (key === 'z' || (event.ctrlKey && key === 'y'))) {
        event.preventDefault();
        sendRequest('canvas', { type: key === 'y' || event.shiftKey ? 'redo' : 'undo' });
      }
    }
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [activeSignalFilter, domainFilter, archDiff, batchDelete, bitSlice, canvasMenu, changeColorMode, closePopovers, concatTarget, crossTrace, disconnect, diagnosticsOpen,
    displayedEdges, editedInstance, fitBounds, flow, focusedTarget, fsmCard, menuWire, navigateBreadcrumb, openSearch, parentDepth,
    prompt, readOnly, removeIps, review, searchHit, searchOpen, selected, selectedIps, sendRequest, showEdgeMenu, signoffView,
    smokeResult, spotlight, state?.nodes, syncDiffOpen, syncInsert, tiePrompt, trace]);

  function savePositions(dragged: FlowNode[]) {
    const ids = new Set(dragged.map(({ id }) => id));
    const positions = Object.fromEntries(dragged.flatMap(({ id, position }) => {
      const original = nodePosition(id, layout);
      return original && (original.x !== position.x || original.y !== position.y) ? [[id, position]] : [];
    }));
    const clearMoved = () => setMoved((previous) => Object.fromEntries(Object.entries(previous).filter(([id]) => !ids.has(id))));
    if (readOnly || !Object.keys(positions).length || !sendRequest('layout', { type: 'saveLayout', positions }, () => {
      const { graphNodes, displayedEdges, open } = layoutSources.current;
      setLayout((current) => rerouteMovedNodes(current, graphNodes, displayedEdges, open, positions));
      if (!context) setState((current) => current && { ...current, savedPositions: { ...current.savedPositions, ...positions } });
      clearMoved();
    }, clearMoved)) clearMoved();
  }

  function autoLayout() {
    const reset = () => {
      requestedAnchor.current = undefined;
      requestedFit.current = true;
      setMoved({});
      setPortOrder({});
      setEdgeWaypoints({});
      if (readOnly || !context) {
        setState((current) => current && { ...current, savedPositions: undefined, portOrder: undefined, edgeWaypoints: undefined });
      }
      setLayoutRequest((value) => value + 1);
    };
    if (readOnly) reset();
    else sendRequest('layout', { type: 'clearLayout' }, reset);
  }

  function persistRegions(next: CanvasRegion[]) {
    sendRequest('regions', { type: 'saveRegions', regions: next.map(({ id, label, nodeIds }) => ({ id, label, nodeIds })) }, () => {
      setState((current) => current && { ...current, regions: next.map((region) => ({ ...region,
        color: current.regions?.find(({ id }) => id === region.id)?.color ?? region.color,
      })) });
      setSelectedIps(new Set());
      setCanvasMenu(undefined);
    });
  }

  function groupIntoRegion(label: string) {
    const selectedNodes = new Set(groupCandidates);
    if (!selectedNodes.size) return;
    const remaining = regions.map((region) => ({ ...region, nodeIds: region.nodeIds.filter((id) => !selectedNodes.has(id)) }));
    const next = { id: crypto.randomUUID?.() ?? `${markerPrefix}-region-${++requestSequence.current}`, label, nodeIds: groupCandidates };
    persistRegions([...remaining.filter(({ nodeIds }) => nodeIds.length), next]);
  }

  function toggleSyncDiff() {
    closePopovers();
    if (syncDiffOpen) return;
    setSyncDiffOpen(true);
    if (!syncDiff?.hasChanges && context && !readOnly) sendRequest('syncDiff', { type: 'requestSyncDiff' });
  }

  function expandRegionsFor(hits: PinHit[]) {
    const hidden = hits.flatMap(({ nodeId }) => regionView.hidden.get(nodeId) ?? []);
    if (hidden.length) setCollapsedRegions((previous) => {
      const next = new Set(previous);
      for (const id of hidden) next.delete(id);
      return next;
    });
  }

  function revealPins(pins: PinHit[], adjustPinFilter = true) {
    expandRegionsFor(pins);
    const opened = new Set(open);
    const filters: typeof pinFilters = {};
    for (const { nodeId, endpoint } of pins) {
      const card = graphNodes.find((node) => node.id === nodeId);
      if (!card || !endpoint) continue;
      const group = layoutGroups(card).find((item) => item.pins.some((pin) => pin.endpoint === endpoint));
      if (group && !isIndividualGroup(group)) opened.add(groupKey(card, group));
      if (adjustPinFilter && hasPinFilter(card) && !pinWindow({ ...card, spotlightPins: undefined }, opened).visible.has(endpoint)) {
        const index = pinWindow({ ...card, pinFilter: defaultPinFilter }, opened).pins.findIndex((pin) => pin.endpoint === endpoint);
        if (index >= 0) filters[card.id] = { ...defaultPinFilter, page: Math.floor(index / PIN_PAGE_SIZE) };
      }
    }
    if (opened.size !== open.size) setOpen(opened);
    if (Object.keys(filters).length) setPinFilters((previous) => ({ ...previous, ...filters }));
    return opened.size !== open.size || Object.keys(filters).length > 0;
  }

  useEffect(() => {
    if (!state || !symbolRequest) return;
    setSymbolRequest(undefined);
    const match = resolveSymbolFocus(state, symbolRequest);
    setSpotlight(match);
    setMissingSymbol(match ? undefined : symbolRequest);
    if (!match) return;
    closePopovers();
    setReview(undefined);
    setFocusedTarget(undefined);
    setSearchHit(undefined);
    setSelected(new Set());
    setSelectedIps(new Set());
    setTraceStart(undefined);
    focusRequest.current = undefined;
    revealPins([...match.pins.values(), ...[...match.nodeIds].map((nodeId) => ({ nodeId }))], false);
    requestedFit.current = false;
    requestedViewport.current = undefined;
    autoFrame.current = false;
    frameSpotlight.current = true;
  }, [state, symbolRequest, closePopovers, revealPins]);

  useEffect(() => {
    if (!frameSpotlight.current || !spotlight || !routesCurrent || !flow.viewportInitialized) return;
    const canvas = root.current;
    if (!canvas) return;
    const anchors = [...spotlight.nodeIds].flatMap((id) => {
      const position = nodePosition(id, layout, moved);
      const node = graphNodes.find((node) => node.id === id);
      if (!position || !node) return [];
      const geometry = nodeGeometry(node, open);
      const pins = geometry.ports.filter(({ id: endpoint }) => spotlight.pins.get(endpoint)?.nodeId === id);
      return pins.length ? pins.map((pin) => ({
        x: position.x + (pin.side === 'right' ? geometry.width : 0), y: position.y + pin.y,
        width: 0, height: 0, primary: spotlight.primary?.endpoint === pin.id,
      })) : [{ ...position, width: geometry.width, height: geometry.height, primary: false }];
    });
    if (!anchors.length) return;
    const x = Math.min(...anchors.map((box) => box.x));
    const y = Math.min(...anchors.map((box) => box.y));
    const width = Math.max(...anchors.map((box) => box.x + box.width)) - x;
    const height = Math.max(...anchors.map((box) => box.y + box.height)) - y;
    const viewport = canvas.getBoundingClientRect();
    const toolbarBottom = overlays.current?.querySelector('.toolbar-area')?.getBoundingClientRect().bottom ?? viewport.top;
    const top = Math.max(0, toolbarBottom - viewport.top) + 64;
    const bottom = 55;
    const fit = Math.min(1.35, (canvas.clientWidth - 120) / Math.max(width, 1),
      (canvas.clientHeight - top - bottom) / Math.max(height, 1));
    const zoom = fit > 0 ? Math.max(0.28, fit) : 1;
    const anchor = fit < 0.28 && anchors.find(({ primary }) => primary);
    const verticalOffset = (top - bottom) / (2 * zoom);
    frameSpotlight.current = false;
    viewportReady.current = true;
    root.current?.focus({ preventScroll: true });
    void flow.setCenter(anchor ? anchor.x : x + width / 2, (anchor ? anchor.y : y + height / 2) - verticalOffset,
      { zoom, duration: 300 });
  }, [spotlight, routesCurrent, layout, moved, graphNodes, open, flow]);

  function traceSpotlight() {
    if (!spotlight) return;
    frameSpotlight.current = false;
    if (spotlight.primary) {
      revealPins([spotlight.primary]);
      setTraceStart({ endpoint: spotlight.primary.endpoint });
    } else {
      const wire = displayedEdges.find((edge) => matchesFocusedWire(spotlight, edge));
      const nodeId = spotlight.nodeIds.values().next().value;
      if (wire) setTraceStart({ endpoint: wire.sourceEndpoint, edgeId: wire.id });
      else if (nodeId) setTraceStart({ nodeId });
    }
    setSpotlight(undefined);
  }

  function selectSearchNode(nodeId: string, endpoint?: string) {
    const hit = { nodeId, endpoint };
    focusRequest.current = { hit, waitFor: revealPins([hit]) ? layout : undefined };
    setSelected(new Set());
    setSearchHit(hit);
  }

  useEffect(() => {
    if (!traceJump || !state || traceJump.visited === state) return;
    const { hop } = traceJump;
    const common = levelPath.findIndex((segment, index) => segment !== hop.levelPath[index]);
    const depth = common < 0 ? levelPath.length : common;
    if (depth < levelPath.length) {
      setTraceJump({ hop, visited: state });
      navigateBreadcrumb(depth);
      return;
    }
    const next = hop.levelPath[depth];
    const child = next && state.nodes.find((node) => node.id === next && node.hasChildren);
    if (child) {
      setTraceJump({ hop, visited: state });
      enterModule(child.id, child.subtitle);
      return;
    }
    jumpingTrace.current = false;
    setTraceJump(undefined);
    const pin = !next && pinsByEndpoint.get(hop.endpoint);
    if (pin) selectSearchNode(pin.node.id, pin.pin.endpoint);
    if (hop.source) bridge.post({ type: 'revealSource', ...hop.source });
    else if (pin) reveal(pin.pin);
  }, [bridge, enterModule, levelPath, navigateBreadcrumb, pinsByEndpoint, reveal, selectSearchNode, state, traceJump]);

  function closeCrossTrace() {
    jumpingTrace.current = false;
    setTraceJump(undefined);
    setCrossTrace(undefined);
  }

  function prepareEdgeFocus(wire: CanvasEdge, connId?: string) {
    expandRegionsFor([{ nodeId: wire.sourceNode }, { nodeId: wire.targetNode }]);
    const member = wire.isBus && wire.signalKind !== 'sv_interface' && !wire.interfaceType &&
      structuredMembers(wire).find((member) => member.connId === connId);
    if (!member || !pinsByEndpoint.has(member.sourceEndpoint) || !pinsByEndpoint.has(member.targetEndpoint)) {
      return { hit: { edgeId: wire.id } };
    }
    revealPins([{ nodeId: wire.sourceNode, endpoint: member.sourceEndpoint },
      { nodeId: wire.targetNode, endpoint: member.targetEndpoint }]);
    setForcedMembers((previous) => new Set([...previous, member.connId]));
    return { hit: { edgeId: `${wire.id}/${member.connId}` }, waitFor: layout };
  }

  function selectSearchEdge(edgeId: string, connId?: string, anchor?: Point) {
    const wire = displayedEdges.find((edge) => edge.id === edgeId);
    const request = wire ? prepareEdgeFocus(wire, connId) : { hit: { edgeId } };
    const { hit } = request;
    focusRequest.current = request;
    setSearchHit(hit);
    setSelected(new Set([hit.edgeId]));
    if (anchor) setMenu({ edgeId: hit.edgeId, anchor });
  }

  function focusDiagnostic(target: DiagnosticTarget, keep?: 'diagnostics' | 'ioPadRing') {
    closePopovers(keep);
    if ('padRing' in target) {
      setSignoffView('ioPadRing');
      return;
    }
    let hit: PulseTarget;
    let waitFor: CanvasLayout | undefined;
    if ('nodeId' in target) {
      hit = target;
      if (revealPins([target])) waitFor = layout;
    } else {
      const wire = displayedEdges.find((edge) => (edge.id === target.edgeId || edge.originId === target.edgeId) &&
        (!target.connId || edge.connIds.includes(target.connId)));
      if (!wire) return;
      ({ hit, waitFor } = prepareEdgeFocus(wire, target.connId));
    }
    setSearchHit(undefined);
    setSelected(new Set());
    setSelectedIps(new Set());
    setActiveSignalFilter(null);
    setDomainFilter(null);
    setTraceStart(undefined);
    focusRequest.current = { hit, waitFor, pulse: hit };
    setFocusSequence((sequence) => sequence + 1);
  }

  function highlightStitch(source: string, target: string) {
    const pins = [source, target].flatMap((endpoint) => {
      const owner = graphNodes.find((node) => node.busGroups.some((group) => group.pins.some((pin) => pin.endpoint === endpoint)));
      return owner ? [{ nodeId: owner.id, endpoint }] : [];
    });
    if (!pins.length) return;
    const hit = { pins };
    focusRequest.current = { hit, waitFor: revealPins(pins) ? layout : undefined };
    setSearchHit(hit);
    setSelected(new Set());
  }

  useEffect(() => {
    const request = focusRequest.current;
    if (!request || request.waitFor === layout) return;
    const { hit } = request;
    const pointFor = (id: string, endpoint?: string) => {
      const position = nodePosition(id, layout, moved);
      const node = graphNodes.find((node) => node.id === id);
      if (!position || !node) return;
      const geometry = nodeGeometry(node, open);
      const port = geometry.ports.find((port) => port.id === endpoint);
      return { x: position.x + (port ? port.side === 'right' ? geometry.width : 0 : geometry.width / 2),
        y: position.y + (port?.y ?? geometry.height / 2) };
    };
    let point: Point | undefined;
    if ('nodeId' in hit) point = pointFor(hit.nodeId, hit.endpoint);
    else if ('pins' in hit) {
      const points = hit.pins.flatMap(({ nodeId, endpoint }) => pointFor(nodeId, endpoint) ?? []);
      if (points.length) point = { x: (points[0].x + points.at(-1)!.x) / 2, y: (points[0].y + points.at(-1)!.y) / 2 };
    }
    else {
      const wire = displayedEdges.find((edge) => edge.id === hit.edgeId);
      if (wire) {
        const element = root.current?.ownerDocument.getElementById(wire.id) as SVGPathElement | null;
        if (element?.getPointAtLength && root.current?.contains(element)) {
          const { x, y } = element.getPointAtLength(element.getTotalLength() / 2);
          point = { x, y };
        } else {
          const path = layout.routes[wire.id];
          const start = path?.[Math.floor((path.length - 1) / 2)] ?? pointFor(wire.sourceNode, wire.sourceHandle);
          const end = path?.[Math.ceil((path.length - 1) / 2)] ?? pointFor(wire.targetNode, wire.targetHandle);
          if (start && end) point = { x: (start.x + end.x) / 2, y: (start.y + end.y) / 2 };
        }
      }
    }
    if (!point) return;
    focusRequest.current = undefined;
    requestedFit.current = false;
    autoFrame.current = false;
    if (request.pulse) setFocusedTarget(request.pulse);
    if (!('pins' in hit)) root.current?.focus({ preventScroll: true });
    void flow.setCenter(point.x, point.y, { zoom: Math.max(flow.getZoom(), 0.8), duration: 300 });
  }, [displayedEdges, flow, focusSequence, graphNodes, layout, moved, open, searchHit]);

  const readyToExport = Boolean(state && graphNodes.every((node) => regionView.hidden.has(node.id) || positioned.has(node.id)));
  useEffect(() => {
    if (!exportRequest || !readyToExport || !state) return;
    let current = true;
    const frame = requestAnimationFrame(async () => {
      if (!root.current) return;
      const { format } = exportRequest;
      try {
        const { exportCanvasToSvg, svgToPngDataUrl } = await import('./export/exportDiagram');
        if (!current || !root.current) return;
        const svg = exportCanvasToSvg(root.current, { theme, title: state.topModule });
        if (format === 'reviewPack') {
          if (!current) return;
          const packLang = exportRequest.lang ?? language;
          bridge.post({ type: 'exportReviewPack', payload: { canvasSvg: svg, lang: packLang } });
          setExportFailed(false);
          return;
        }
        const content = format === 'svg' ? svg : await svgToPngDataUrl(svg, 2);
        if (!current) return;
        const suggestedName = `${state.topModule || 'schematic'}.${format}`;
        if (bridge.preview) {
          const link = document.createElement('a');
          link.download = suggestedName;
          link.href = format === 'svg' ? `data:image/svg+xml;charset=utf-8,${encodeURIComponent(content)}` : content;
          root.current.append(link);
          link.click();
          link.remove();
        } else bridge.post({ type: 'exportDiagram', format, content, suggestedName });
        setExportFailed(false);
      } catch {
        if (current) setExportFailed(true);
      } finally {
        if (current) setExportRequest(undefined);
      }
    });
    return () => { current = false; cancelAnimationFrame(frame); };
  }, [bridge, exportRequest, language, readyToExport, state, theme]);

  const closeReview = () => {
    setReview(undefined);
    setSearchHit((previous) => previous && 'pins' in previous ? undefined : previous);
  };
  const batchCount = new Set(batchDelete?.wires.flatMap((edge) => edge.connIds)).size;
  const batchLabel = batchDelete?.wires.length === 1 && batchDelete.wires[0].isBus ? batchDelete.wires[0].label.split(' · ')[0] : undefined;
  const batchQuestion = language === 'zh'
    ? `删除${batchLabel ? ` ${batchLabel} 中的` : ''} ${batchCount} 条信号？`
    : `Delete ${batchCount} signals${batchLabel ? ` in ${batchLabel}` : ''}?`;

  return (
    <div className="stitch-workbench" data-theme={theme} data-preview={Boolean(bridge.preview)}>
      <main className="canvas-area" aria-label={copy.canvas} ref={root} tabIndex={-1}
        onPointerDownCapture={(event) => {
          if (event.target instanceof Element) {
            if (menu && !feedback.edge?.pending && !event.target.closest('.edge-action-menu')) setMenu(undefined);
            if (canvasMenu && !feedback.context?.pending && !feedback.regions?.pending && !event.target.closest('.canvas-menu')) setCanvasMenu(undefined);
            if (syncInsert && !feedback.syncInsert?.pending && !event.target.closest('.sync-insert-popover')) setSyncInsert(undefined);
          }
        }}
        onPointerUpCapture={(event) => { pointer.current = { x: event.clientX, y: event.clientY }; }}>
        <ReactFlow nodes={nodes} edges={edges} nodeTypes={nodeTypes} edgeTypes={edgeTypes} colorMode={theme}
          onNodesChange={onNodesChange} onConnect={readOnly ? undefined : connect}
          onNodeDragStop={(_, node, dragged) => savePositions(dragged.length ? dragged : [node])}
          onConnectStart={readOnly ? undefined : onConnectStart} onConnectEnd={readOnly ? undefined : onConnectEnd}
          onMoveStart={(event) => {
            if (event) {
              autoFrame.current = false;
              viewportReady.current = true;
            }
          }}
          nodesConnectable={!readOnly} nodesDraggable={!readOnly} nodesFocusable={false} deleteKeyCode={null}
          onNodeClick={() => {}}
          multiSelectionKeyCode={['Meta', 'Control', 'Shift']}
          connectionMode={ConnectionMode.Loose} minZoom={minZoom} maxZoom={2.25}
          isValidConnection={(connection) => Boolean(!readOnly && state &&
            (busConnection(connection) || connectionEndpoints(state.nodes, connection)))}
          onPaneClick={() => { closePopovers(); setSelected(new Set()); setSelectedIps(new Set()); setSearchHit(undefined); }}
          onPaneContextMenu={(context || selectedIps.size) && !readOnly ? (event) => {
            event.preventDefault();
            const anchor = { x: event.clientX, y: event.clientY };
            closePopovers();
            setCanvasMenu({ anchor, position: flow.screenToFlowPosition(anchor, { snapToGrid: false }) });
          } : undefined}
          onNodeContextMenu={(event, node) => {
            const element = event.target instanceof Element ? event.target : null;
            const handle = element?.closest('.react-flow__handle')?.getAttribute('data-handleid');
            const endpoint = element?.closest<HTMLElement>('[data-pin-endpoint]')?.dataset.pinEndpoint ??
              (handle && pinsByEndpoint.has(handle) ? handle : undefined);
            if (endpoint) {
              event.preventDefault();
              closePopovers();
              setCanvasMenu({ nodeId: node.id, endpoint, anchor: { x: event.clientX, y: event.clientY } });
              return;
            }
            if (node.type !== 'ipNode' && (node.type !== 'region' || readOnly)) return;
            event.preventDefault();
            closePopovers();
            setCanvasMenu({ ...(node.type === 'region' ? { regionId: node.data.region.id } : { nodeId: node.id }),
              anchor: { x: event.clientX, y: event.clientY } });
          }}
          onEdgeClick={clickEdge}
          onEdgeDoubleClick={(_, edge) => { if (edge.data) reveal(edge.data.wire); }}
          onEdgeContextMenu={(event, edge) => {
            event.preventDefault();
            if (edge.data) showEdgeMenu(edge.data.wire, { x: event.clientX, y: event.clientY });
          }}>
          <Background gap={22} size={1.25} color="var(--grid)" bgColor="var(--canvas-bg)" />
          <SignalMarkers prefix={markerPrefix} theme={theme} domainColors={domainView?.palette} />
          {minimapOpen && <MiniMap position="bottom-left" ariaLabel={copy.minimap} pannable zoomable
            style={{ width: minimapWidth, height: 104 }}
            nodeColor={(node) => trace?.nodeIds.has(node.id) ? 'var(--cyan)' : 'var(--minimap-node)'} />}
        </ReactFlow>
        <div className="canvas-overlays" ref={overlays} data-has-legend={hasLegend}>
          <TopToolbar ref={toolbar} language={language} theme={theme} folded={folded} cursor={cursor} running={running} result={result}
            colorMode={colorMode} onColorMode={changeColorMode}
            onOpenView={(view) => {
              closePopovers();
              setSignoffView(view);
              if (view === 'archDiff') bridge.post({ type: 'listGitRefs' });
            }}
            onExportSdcUpf={state ? () => {
              sdcVersion.current = stateVersion.current;
              setSdcResult(undefined);
              bridge.post({ type: 'exportSdcUpf' });
            } : undefined}
            onRunSmokeSim={state ? () => {
              smokeVersion.current = stateVersion.current;
              setSmokeResult(undefined);
              setSmokeRunning(true);
              bridge.post({ type: 'runSmokeSim' });
            } : undefined} smokeRunning={smokeRunning}
            searchOpen={searchOpen} minimapOpen={minimapOpen} canExport={readyToExport && !exportRequest}
            onSearch={() => searchOpen ? setSearchOpen(false) : openSearch()}
            onSyncDiff={syncDiff || (context && !readOnly) ? toggleSyncDiff : undefined} syncDiffOpen={syncDiffOpen}
            onMinimap={() => setMinimapOpen((value) => !value)}
            onExport={(format) => setExportRequest({ format })}
            onExportReviewPack={() => setExportRequest({ format: 'reviewPack' })}
            onSmartConnect={readOnly ? undefined : () => context
              ? planStitch({ mode: 'auto', owners: [] })
              : bridge.post({ type: 'smartConnect' })}
            onFold={() => {
              if (!state) return;
              setFolded(!folded);
              setOpen(folded ? allGroups(state.nodes) : new Set());
              setForcedMembers(new Set());
              requestedFit.current = true;
              setLayoutRequest((value) => value + 1);
              bridge.post({ type: 'toggleBundle', bundleBuses: !folded });
            }}
            onLayout={autoLayout}
            onVerilator={readOnly ? undefined : () => {
              lintVersion.current = stateVersion.current;
              setRunning(true);
              setResult(undefined);
              bridge.post({ type: 'runVerilator' });
            }}
            onTheme={(next) => { setTheme(next); bridge.post({ type: 'toggleTheme', theme: next }); }}
            onOpenYaml={readOnly ? undefined : () => bridge.post({ type: 'openYaml' })}
            onLanguage={(next) => { setLanguage(next); bridge.post({ type: 'toggleLanguage', language: next }); }}>
            <SmartOpenBar progress={openProgress} mode={hierarchy && hierarchy.breadcrumb.length > 1 ? undefined : mode} issues={state?.issues} language={language}
              pending={feedback.open?.pending} error={feedback.open?.error} editMode={editMode}
              canSaveDraft={canSaveDraft} rtlChanged={rtlChanged}
              onReload={() => bridge.post({ type: 'reloadRtl' })}
              onReveal={(path, line) => bridge.post({ type: 'revealSource', file: 'rtl', path, line })}
              rtlSource={state?.originalRtlPath ? {
                path: state.originalRtlPath, hunkCount: state.patchHunkCount, partialImport: state.partialImport,
                onApplyPatch: editMode === 'surgical' || editMode === 'full' && state.sourceHasChanges
                  ? () => bridge.post({ type: 'applySurgicalPatch' }) : undefined,
                patchDisabled: !state.sourceHasChanges,
                onOpen: () => bridge.openOriginalRtl(), onPreviewDiff: () => bridge.previewRtlChanges(),
              } : undefined}
              onCancel={(scanId) => {
                cancelledScan.current = scanId;
                setOpenProgress(undefined);
                bridge.post({ type: 'cancelOpen', scanId });
              }}
              onSave={context ? () => sendRequest('open', { type: 'saveDraft' }) : undefined} />
            {hierarchy && <BreadcrumbBar context={hierarchy} language={language} onNavigate={navigateBreadcrumb}
              onPromote={() => sendRequest('canvas', { type: 'promoteSubProject' })} />}
            {spotlight && <div className="symbol-focus">
              <span role="status" title={spotlight.label}>{copy.viewingSymbol(spotlight.label)}</span>
              <button type="button" onClick={traceSpotlight} disabled={!spotlight.primary && !displayedEdges.some((edge) =>
                spotlight.nodeIds.has(edge.sourceNode) || spotlight.nodeIds.has(edge.targetNode))}>{copy.traceSymbol}</button>
              <button type="button" aria-label={copy.dismissSymbol} title={copy.dismissSymbol} onClick={() => {
                frameSpotlight.current = false;
                setSpotlight(undefined);
              }}>✕</button>
            </div>}
            {missingSymbol && <p className="symbol-missing" role="status">{copy.symbolNotFound(missingSymbol.symbol)}</p>}
            {trace && <button type="button" className="trace-chip" onClick={() => setTraceStart(undefined)}>
              <span aria-hidden="true">× </span>{copy.clearTrace}
            </button>}
            {archDiff && <div className="diff-chip" role="status">
              <span>{copy.diffOverlayActive(archDiff.baseLabel, archDiff.headLabel)}</span>
              <button type="button" onClick={() => { setArchDiff(undefined); setSignoffView((view) => view === 'archDiff' ? undefined : view); }}>
                {copy.diffExit}
              </button>
            </div>}
            {exportFailed && <p className="sync-pill" role="status">{copy.exportFailed}</p>}
            {(feedback.canvas?.error || feedback.layout?.error) && <p className="sync-pill mapping-error" role="alert">
              {feedback.canvas?.error ?? feedback.layout?.error}
            </p>}
            <CanvasSearch open={searchOpen} language={language} nodes={state?.nodes ?? []} edges={displayedEdges}
              onSelectNode={selectSearchNode} onSelectEdge={selectSearchEdge} onReveal={(match) => {
                if (match.category === 'NET') {
                  const edge = displayedEdges.find(({ id }) => id === match.edgeId);
                  const member = edge && structuredMembers(edge).find(({ connId }) => connId === match.connId);
                  if (edge) reveal(member ? { ...edge, id: `${edge.id}/${member.connId}`, verilogLine: member.verilogLine ?? edge.verilogLine } : edge);
                } else {
                  const source = 'endpoint' in match ? pinsByEndpoint.get(match.endpoint)?.pin
                    : state?.nodes.find(({ id }) => id === match.nodeId);
                  if (source) reveal(source);
                }
              }} onClose={() => setSearchOpen(false)} />
          </TopToolbar>
          {hasLegend && (domainView && colorMode !== 'semantic' ?
            <SignalLegend mode={colorMode} domains={domainView.legend} language={language} activeFilter={domainFilter}
              unprotectedCount={colorMode === 'power' ? state?.powerSummary?.unprotectedCount : undefined}
              onFilter={setDomainFilter} markerPrefix={markerPrefix} /> :
            <SignalLegend counts={signalCounts} language={language} activeFilter={activeSignalFilter}
              onFilter={setActiveSignalFilter} markerPrefix={markerPrefix} />)}
        </div>
        {state && <DiagnosticsPill issues={diagnostics} language={language} open={diagnosticsOpen} aboveMinimap={minimapOpen}
          onClick={() => { closePopovers(); setDiagnosticsOpen(!diagnosticsOpen); }} />}
        {diagnosticsOpen && <DiagnosticsDrawer issues={diagnostics} language={language}
          onFocus={(target) => focusDiagnostic(target, 'diagnostics')}
          onReveal={(path, line) => bridge.post({ type: 'revealSource', file: 'rtl', path, line })}
          onClose={() => setDiagnosticsOpen(false)} />}
        {signoffView === 'ioPadRing' && <LazyBoundary language={language} resetKey="ioPadRing" onClose={() => setSignoffView(undefined)}><IoPadRingDrawer report={state?.ioPadRing} topModule={state?.topModule ?? ''} language={language}
          onClose={() => setSignoffView(undefined)} onExport={() => bridge.post({ type: 'exportPadWrapper' })}
          onFocusFor={(port) => {
            const endpoint = topPortEndpoint(port);
            const target = pinsByEndpoint.get(endpoint);
            return target ? () => focusDiagnostic({ nodeId: target.node.id, endpoint }, 'ioPadRing') : undefined;
          }} /></LazyBoundary>}
        {(smokeRunning || sdcResult) && <div className="tapeout-toasts">
          {smokeRunning && <p className="tapeout-toast" role="status">{copy.smokeRunning}</p>}
          {sdcResult && <aside className="tapeout-toast tapeout-result" role="status">
            <div><strong>{copy.exportSdcUpf}</strong><p>{sdcResult.summary} · {copy.diagnosticCount(sdcResult.issueCount)}</p>
              {sdcResult.sdcPath && <code>{sdcResult.sdcPath}</code>}
              {sdcResult.upfPath && <code>{sdcResult.upfPath}</code>}
            </div>
            <button className="popover-close" type="button" aria-label={copy.close} onClick={() => setSdcResult(undefined)}>×</button>
          </aside>}
        </div>}
        {smokeResult && <SmokeSimModal result={smokeResult} language={language} onClose={() => setSmokeResult(undefined)} />}
        {fsmCard && <LazyBoundary language={language} resetKey={fsmCard.id} onClose={() => setFsmNodeId(undefined)}><FsmDrawer key={fsmCard.id} card={fsmCard} language={language} onClose={() => setFsmNodeId(undefined)}
          onRevealSource={(path, line) => bridge.post({ type: 'revealSource', file: 'rtl', path, line })} /></LazyBoundary>}
        {signoffView === 'clockResetTrees' && <LazyBoundary language={language} resetKey="clockResetTrees" onClose={() => setSignoffView(undefined)}><ClockResetTreeDrawer report={state?.clockResetTrees} language={language}
          onFocusIp={(nodeId, endpoint) => {
            selectSearchNode(nodeId, endpoint);
            if (!readOnly && state?.nodes.some((node) => node.id === nodeId && node.kind === 'ip')) setSelectedIps(new Set([nodeId]));
          }}
          onClose={() => setSignoffView(undefined)} /></LazyBoundary>}
        {signoffView === 'addressMapMatrix' && <LazyBoundary language={language} resetKey="addressMapMatrix" onClose={() => setSignoffView(undefined)}><AddressMapDrawer report={state?.addressMap} language={language}
          onClose={() => setSignoffView(undefined)} /></LazyBoundary>}
        {signoffView === 'dftBroadcast' && <LazyBoundary language={language} resetKey="dftBroadcast" onClose={() => setSignoffView(undefined)}><DftBroadcastModal pins={state?.dftPins} language={language} readOnly={readOnly}
          {...feedback.dft}
          onClose={() => setSignoffView(undefined)}
          onBroadcast={(payload) => sendRequest('dft', { type: 'broadcastDft', payload }, () => setSignoffView(undefined))} /></LazyBoundary>}
        {signoffView === 'archDiff' && <LazyBoundary language={language} resetKey="archDiff" onClose={() => setSignoffView(undefined)}><ArchDiffDrawer language={language} diff={archDiff} gitRefs={gitRefs}
          selectedRef={selectedGitRef} {...feedback.archDiff}
          onSelectRef={setSelectedGitRef}
          onCompare={(gitRef) => sendRequest('archDiff', { type: 'computeArchDiff', payload: { gitRef } })}
          onExitDiff={() => { setArchDiff(undefined); setSignoffView(undefined); }}
          onFocusNode={(nodeId, endpoint) => {
            const targetId = nodeId || (endpoint ? pinsByEndpoint.get(endpoint)?.node.id : undefined);
            if (targetId) selectSearchNode(targetId, endpoint);
          }}
          onFocusEdge={(edgeId, netName) => {
            const wire = displayedEdges.find((edge) => (edgeId && (edge.id === edgeId || edge.originId === edgeId)) ||
              (netName && edge.netName === netName));
            if (wire) selectSearchEdge(wire.id);
          }}
          onClose={() => setSignoffView(undefined)} /></LazyBoundary>}
        {!readOnly && selectedIpList.length >= 2 && <AlignBar count={selectedIpList.length} language={language}
          pending={feedback.layout?.pending} raised={hasSmartConnectBanner} onAction={alignSelectedIps} />}
        {syncInsert && !readOnly && <SyncInsertPopover wire={syncInsert.wire} crossing={syncInsert.crossing} language={language}
          x={canvasAnchor(root.current, syncInsert.anchor).screenX} y={canvasAnchor(root.current, syncInsert.anchor).screenY}
          {...feedback.syncInsert} onClose={() => setSyncInsert(undefined)} onInsert={(syncKind, target) =>
            sendRequest('syncInsert', { type: 'insertSynchronizer', payload: { ...(target ?? { netName: syncInsert.wire.netName,
              dstEndpoint: syncInsert.wire.targetEndpoint }), syncKind } }, () => setSyncInsert(undefined))} />}
        {bitSlice && !readOnly && <LazyBoundary language={language} resetKey="bitSlice" onClose={() => setBitSlice(undefined)}><BitSliceModal prompt={bitSlice} language={language} wires={sliceWires}
          sources={slicePins.filter(({ node, pin }) => pinBitRange(pin) && pinCanDrive(node.kind, pin)).map(({ pin }) => pin)}
          destinations={slicePins.filter(({ node, pin }) => pinBitRange(pin) && pinCanReceive(node.kind, pin)).map(({ pin }) => pin)}
          {...feedback.bitSlice} onClose={() => setBitSlice(undefined)} onApply={(payload) =>
            sendRequest('bitSlice', { type: 'updateBitSlice', payload }, () => setBitSlice(undefined))} /></LazyBoundary>}
        {crossTrace && <CrossTraceDrawer endpointOrNet={crossTrace.endpointOrNet} trace={crossTrace.result}
          language={language} onClose={closeCrossTrace} onJump={(hop) => { jumpingTrace.current = true; setTraceJump({ hop }); }} />}
        {bubbleResult && <div className="bubble-up-result" role={bubbleResult.ok ? 'status' : 'alert'}>
          <span>{bubbleResult.ok && bubbleResult.topPortName ? copy.bubbleComplete(bubbleResult.topPortName) :
            bubbleResult.error ?? copy.bubbleFailed}</span>
          <button type="button" className="popover-close" aria-label={copy.close} onClick={() => setBubbleResult(undefined)}>×</button>
        </div>}
        {(!state || !state.nodes.length) && <p className="canvas-empty">{state ? copy.empty : copy.waiting}</p>}
        {menu && menuWire && <EdgeActionMenu wire={menuWire} language={language} readOnly={readOnly || Boolean(menuWire.concatTarget)}
          x={canvasAnchor(root.current, menu.anchor).screenX} y={canvasAnchor(root.current, menu.anchor).screenY}
          tracing={trace?.edgeIds.has(menuWire.id) ?? false}
          {...feedback.edge} awaitResult={Boolean(context)}
          onRenameNet={(netId, newName) => sendRequest('edge', { type: 'renameNet', netId, newName },
            context ? () => setMenu(undefined) : undefined)}
          onDelete={() => disconnect([menuWire])}
          onCrossTrace={() => showCrossTrace(menuWire.netName || menuWire.concatTarget || menuWire.sourceEndpoint)}
          onEditConcat={!readOnly && menuWire.concatTarget ? () => editConcat(menuWire.concatTarget!) : undefined}
          onEditSlice={canEditSlice(menuWire) ? () => editSlice(menuWire) : undefined}
          onExpandMember={(connId) => selectSearchEdge(menuWire.id, connId, menu.anchor)}
          onEditMapping={menuWire.allowedMappings?.length && menuWire.sourceWidth != null && menuWire.targetWidth != null &&
            menuWire.sourceWidth !== menuWire.targetWidth && !menuWire.isBus
            ? () => editMapping(menuWire, menu.anchor.x, menu.anchor.y) : undefined}
          onToggleInvert={(connId, invert) => sendRequest('edge', { type: 'toggleInvert', connId, invert })}
          hasWaypoints={Boolean(lookupWaypoints(menuWire))}
          onResetRoute={() => { updateEdgeWaypoints(menuWire, []); setMenu(undefined); }}
          onToggleTrace={() => {
            setTraceStart(trace?.edgeIds.has(menuWire.id) ? undefined : { edgeId: menuWire.id, endpoint: menuWire.sourceEndpoint });
            setMenu(undefined);
          }}
          onClose={() => setMenu(undefined)} />}
        {batchDelete && <section role="dialog" aria-label={batchQuestion} className="mapping-popover batch-delete">
          <header><h2>{batchQuestion}</h2>
            <button type="button" className="popover-close" aria-label={copy.close} onClick={() => setBatchDelete(undefined)}>×</button>
          </header>
          {feedback.edge?.error && <p role="alert" className="mapping-error">{feedback.edge.error}</p>}
          <button type="button" className="mapping-apply" disabled={feedback.edge?.pending}
            onClick={() => disconnect(batchDelete.wires, () => removeIps(batchDelete.ips))}>{copy.disconnect}</button>
        </section>}
        {canvasMenu && (contextPin || contextNode || contextRegion || canvasMenu.position) &&
          <CanvasMenu key={contextPin?.endpoint ?? contextNode?.id ?? contextRegion?.id ?? 'library'}
          language={language} x={canvasAnchor(root.current, canvasMenu.anchor).screenX}
          y={canvasAnchor(root.current, canvasMenu.anchor).screenY} packages={state?.ipTree ?? []}
          node={contextNode} region={contextRegion} readOnly={readOnly} pin={contextPin?.endpoint}
          onCrossTrace={contextPin && (() => showCrossTrace(contextPin.endpoint))}
          onConnectSlice={!readOnly && contextNode && contextPin && contextPin.direction !== 'INOUT' && (contextPin.width ?? 0) > 1
            ? () => connectSlice(contextNode, contextPin) : undefined}
          onBubbleUp={contextNode && contextPin && (!readOnly || levelPath.length > 0) ? () => bubbleUp(contextNode, contextPin) : undefined}
          pending={feedback.context?.pending || feedback.regions?.pending} error={feedback.context?.error ?? feedback.regions?.error}
          onGroup={groupCandidates.length ? groupIntoRegion : undefined}
          onUngroup={ungroupRegion ? () => persistRegions(regions.filter(({ id }) => id !== ungroupRegion.id)) : undefined}
          onAdd={(packageId) => canvasMenu.position && sendRequest('context',
            { type: 'quickAdd', packageId, position: canvasMenu.position }, () => setCanvasMenu(undefined))}
          onEdit={() => { if (contextNode) editInstance(contextNode, canvasMenu.anchor); }}
          onDuplicate={() => contextNode && sendRequest('context', { type: 'duplicateInstance', instanceName: contextNode.id },
            () => setCanvasMenu(undefined))}
          onDelete={() => contextNode && sendRequest('context', { type: 'removeInstance', instanceName: contextNode.id },
            () => setCanvasMenu(undefined))}
          onEnter={() => { if (contextNode) enterModule(contextNode.id, contextNode.subtitle); }}
          onOpenFsm={contextNode?.fsms?.length ? () => { closePopovers(); setFsmNodeId(contextNode.id); } : undefined}
          onOpenRtl={() => {
            if (contextNode?.sourceFile) bridge.post({ type: 'revealSource', file: 'rtl',
              path: contextNode.sourceFile, line: contextNode.sourceLine ?? 1 });
          }}
          onClose={() => setCanvasMenu(undefined)} />}
        {syncDiffOpen && <LazyBoundary language={language} resetKey={context?.revision ?? 'syncDiff'} onClose={() => setSyncDiffOpen(false)}><SyncDiffPanel key={context?.revision} diff={syncDiff} language={language} {...feedback.syncDiff}
          onClose={() => setSyncDiffOpen(false)} onApply={readOnly ? undefined : (acceptRenames) => {
            sendRequest('syncDiff', { type: 'applySyncDiff', acceptRenames }, () => {
              setSyncDiff(undefined);
              setSyncDiffOpen(false);
            });
          }} /></LazyBoundary>}
        {instanceEditor && editedInstance && !readOnly && <InstanceEditPopover node={editedInstance} language={language}
          x={canvasAnchor(root.current, instanceEditor.anchor).screenX} y={canvasAnchor(root.current, instanceEditor.anchor).screenY}
          existingNames={state?.nodes.filter((node) => node.kind === 'ip').map((node) => node.id) ?? []}
          {...feedback.instance} preview={instancePreview}
          onPreview={context ? (payload) => {
            setInstancePreview(undefined);
            sendRequest('instance', { type: 'previewInstance', ...payload });
          } : undefined}
          onSave={(payload) => sendRequest('instance', { type: 'updateInstance', ...payload }, () => setInstanceEditor(undefined))}
          onDuplicate={(instanceName) => sendRequest('instance', { type: 'duplicateInstance', instanceName }, () => setInstanceEditor(undefined))}
          onDelete={(instanceName) => sendRequest('instance', { type: 'removeInstance', instanceName }, () => setInstanceEditor(undefined))}
          onClose={() => setInstanceEditor(undefined)} />}
        {concatTarget?.width && !readOnly && <GlueConcatDialog open language={language} targetEndpoint={concatTarget.endpoint}
          targetWidth={concatTarget.width} candidateDrivers={concatDrivers} initialSources={existingConcat?.sources} {...feedback.concat}
          onClose={() => setConcatEndpoint(undefined)}
          onApply={(target, sources) => sendRequest('concat', { type: 'setConcat', target, sources }, () => setConcatEndpoint(undefined))} />}
        {review && !readOnly && <StitchReview plan={review.plan} language={language} {...feedback.review}
          owners={state?.nodes.filter((node) => node.kind === 'ip').map(({ id }) => id)}
          onReplan={review.scope.mode === 'auto' ? (owners, domains) => planStitch({ mode: 'auto', owners, domains }) : undefined}
          onHighlight={highlightStitch} onClose={closeReview}
          onApply={(selected) => {
            if (review.plan) sendRequest('review', { type: 'applyStitch', planId: review.plan.planId, selected }, closeReview);
          }} />}
        {!readOnly && smartConnectResult && <SmartConnectBanner {...smartConnectResult} language={language}
          onClose={() => setSmartConnectResult(undefined)} onMapWidth={(mismatch, x, y) => openMapping(mismatch, { x, y })} />}
        {!readOnly && prompt && <WidthMappingPopover key={JSON.stringify([prompt.source, prompt.target, prompt.replaceExisting])}
          prompt={prompt} language={language}
          pending={feedback.mapping?.pending} failure={feedback.mapping?.error}
          onClose={() => setPrompt(undefined)} onApply={applyMapping} />}
        {!readOnly && tiePrompt && <TieOffPopover key={tiePrompt.endpoint} prompt={tiePrompt} language={language}
          pending={feedback.tie?.pending} failure={feedback.tie?.error}
          onClose={() => setTiePrompt(undefined)}
          onApply={(message) => sendRequest('tie', message, () => setTiePrompt(undefined))} />}
      </main>
      {bridge.preview && state && <LazyBoundary language={language} resetKey="codePreview"><CodePreview host={bridge.preview} state={state} language={language}
        cursor={cursor} onCursor={(fileKind, line) => setCursor({ fileKind, line })} /></LazyBoundary>}
    </div>
  );
}
