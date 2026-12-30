import { randomUUID } from "node:crypto";
import { basename, dirname, extname, isAbsolute, join, resolve } from "node:path";
import { lstat, mkdtemp, readFile, realpath, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import * as vscode from "vscode";
import { CanvasView } from "./canvasView";
import { DrcDiagnosticsManager, quickFixesFor, type QuickFixRequest } from "./diagnostics";
import { contentDigest, InputWatcher } from "./inputWatcher";
import { IpTreeProvider } from "./ipTreeProvider";
import { isMissing, isProjectUri, workspaceRoot, writeTextAtomically } from "./projectPaths";
import { RpcClient, RpcError } from "./rpcClient";
import {
  assertManagedOutput, nextAvailableProjectPath, normalizeSaveAsUri, originalRtlLine, PREVIEW_SCHEME, PreviewStore,
  readOutput, rejectExisting, sameContext, saveDraftAs, savedOriginalRtl, topPortSourceKeys,
  type ManagedOutput,
} from "./sessionStore";
import type { LaunchCommand } from "./backendResolver";
import { refreshSmart, type AddTarget, type SmartOpenRecipe } from "./smartOpen";
import type {
  BusProtocolTemplate, CanvasState, CanvasTheme, DiagramFormat, EditMode, FileKind, HierarchyContext, HierarchyNode,
  HostMessage, InspectHierarchyResponse, Choice, Doc, Issue, Language, MutationResponse, NamingConvention, Plan,
  PreviewRtlChangesResult, ProjectResult, RequestContext, RpcMethods, RtlPreviewMode, ScanProgress, Scope, SessionContext, SessionMode, SmartSession, Snapshot,
  SmokeSimResult, SymbolTarget, ThemeSetting, VerilatorResult, WidthMismatchResult, WorkspaceScanResult,
} from "./types";

interface ProjectSnapshot {
  yamlText: string;
  wrapperCode: string;
  originalWrapperText?: string;
}

interface HistoryEntry extends ProjectSnapshot {
  layoutOnly: boolean;
}

interface ActiveProject {
  uri: vscode.Uri;
  rpc: RpcClient;
  backendPath: string;
  yamlText?: string;
  state?: CanvasState;
  undo: HistoryEntry[];
  redo: HistoryEntry[];
  id: string;
  mode: SessionMode;
  lossless: boolean;
  editMode?: EditMode;
  smartRecipe?: SmartOpenRecipe;
  rtlChanged?: boolean;
  originalRtl?: string;
  originalWrapperText?: string;
  revision: number;
  fingerprint?: string;
  inputPaths?: string[];
  previewUri?: vscode.Uri;
  yamlPreview?: vscode.Uri;
  managed?: ManagedOutput;
  pendingWrapperSave?: { path: string; text: string };
  wrapperSyncStatus?: "pending" | "conflict" | "failed";
  overlay?: CanvasState;
  hasOverlayError?: boolean;
  children?: Map<string, ActiveProject>;

}

type MutationMethod =
  | "project.addIp" | "project.instantiateIp" | "project.connect" | "project.connectInterface"
  | "project.disconnect" | "project.smartConnect" | "project.applyQuickFix"
  | "project.setTieOff" | "project.setFloating"
  | "project.promoteToTop" | "project.renameTopPort" | "project.removeTopPort"
  | "project.updateInstance" | "project.removeInstance" | "project.duplicateInstance" | "project.renameNet"
  | "project.saveLayout" | "project.clearLayout" | "project.saveRegions"
  | "project.connectBus" | "project.toggleInvert" | "project.setConcat"
  | "project.applySyncDiff" | "project.importTable"
  | "project.importIpxact" | "project.saveTeamConventions";
type CursorMessage = { type: "cursorChanged"; fileKind: FileKind; line: number };

const originalPath = (state?: CanvasState, project?: ActiveProject) => state?.originalRtlPath || project?.originalRtl;

function sourceKeys(state: CanvasState, key: string): string[] {
  if (key.startsWith("TOP:")) return topPortSourceKeys(key);
  const separator = key.lastIndexOf("/");
  const edgeId = separator < 0 ? key : key.slice(0, separator);
  const edge = state.edges.find((edge) => edge.id === edgeId);
  if (edge) {
    const member = separator < 0 ? undefined : edge.members?.find((member) => member.connId === key.slice(separator + 1));
    const netName = member?.netName ?? edge.netName;
    const sourceEndpoint = member?.sourceEndpoint ?? edge.sourceEndpoint;
    const targetEndpoint = member?.targetEndpoint ?? edge.targetEndpoint;
    const connIds = member ? [member.connId] : edge.connIds;
    return [key, ...connIds.map((id) => `conn:${id}`), `conn:${sourceEndpoint}->${targetEndpoint}`,
      ...(edge.signalKind === "sv_interface" ? [`interface:${netName}`] : []),
      ...(targetEndpoint.startsWith("TOP:") ? [`assignment:${targetEndpoint.slice(4)}`] : []),
      `pin:${targetEndpoint}`, `port:${targetEndpoint}`, `net:${netName}`, `pin:${sourceEndpoint}`, `port:${sourceEndpoint}`];
  }
  const node = state.nodes.find((node) => node.id === key);
  if (node) return node.kind === "ip" ? [key, `ip:${key}`] : [key, "top"];
  return [key, `pin:${key}`, `port:${key}`];
}

const historyLimit = 100;
const blocked = (state: CanvasState) => (state.stats?.drcErrors ?? 0) > 0
  || state.drcFindings.some((finding) => finding.severity === "ERROR" && !finding.waived)
  || state.issues?.some((issue) => issue.severity === "error");

function issueFor(error: unknown): Issue[] {
  if (error instanceof RpcError && error.data && typeof error.data === "object" && "issues" in error.data
    && Array.isArray(error.data.issues) && error.data.issues.length) return error.data.issues as Issue[];
  return [{ code: error instanceof RpcError ? String(error.code) : "HOST_ERROR", severity: "error", message: errorMessage(error) }];
}

const rpcProjectTimeout = 120_000;
const tableFilters = { CSV: ["csv"], YAML: ["yaml", "yml"], JSON: ["json"] };
const sameUri = (a: vscode.Uri, b: vscode.Uri) => a.toString() === b.toString();
const openDocument = (uri: vscode.Uri) => vscode.workspace.textDocuments.find((document) => sameUri(document.uri, uri));
const isMethodNotFound = (error: unknown): boolean =>
  (error instanceof RpcError && (error.code === -32601 || /method not found/i.test(error.message)))
  || (error instanceof Error && /method not found/i.test(error.message));

export class CanvasPanel implements vscode.Disposable {
  private readonly primaryView: CanvasView;
  private view: CanvasView;
  private primaryProject?: ActiveProject;
  private readonly smartViews = new Map<ActiveProject, CanvasView>();
  private readonly viewVersions = new WeakMap<CanvasView, number>();
  private readonly decoration = vscode.window.createTextEditorDecorationType({
    isWholeLine: true,
    backgroundColor: "rgba(34, 211, 238, 0.20)",
    borderColor: "rgba(34, 211, 238, 0.72)",
    borderStyle: "solid",
    borderWidth: "0 0 0 2px",
  });
  private readonly listeners: vscode.Disposable[];
  private readonly inputWatcher = new InputWatcher((id, revision) => this.inputsChanged(id, revision));
  private readonly clients = new Map<string, RpcClient>();
  private readonly previews = new PreviewStore();
  private readonly sessions = new Map<string, ActiveProject>();
  private readonly plans = new Map<string, { ctx: SessionContext; scope: Scope; plan: Plan }>();
  private instancePreview?: {
    ctx: SessionContext;
    params: Omit<RpcMethods["project.updateInstance"]["params"], "filePath" | "text" | "bundleBuses">;
    result: Snapshot;
    baseFingerprint?: string;
  };
  private cancelOpen?: (scanId: string) => void;

  private readonly highlightTimers = new Map<vscode.TextEditor, NodeJS.Timeout>();
  private project?: ActiveProject;
  private subProjects = new Map<string, ActiveProject>();
  private hierarchyPath: string[] = [];
  private activeViewMode: HierarchyContext["mode"] = "editable";
  private activeSubSpecPath?: string;
  private activeRtlPath?: string;
  private inspectedInputPaths?: string[];
  private inspectedYamlText?: string;
  private inspectedState?: CanvasState;
  private pendingOperation: Promise<unknown> = Promise.resolve();
  private readonly textTimers = new Map<ActiveProject, NodeJS.Timeout>();
  private cursorTimer?: NodeJS.Timeout;
  private bundleBuses = true;
  private cursor?: CursorMessage;
  private lintResult?: VerilatorResult;
  private disposed = false;

  constructor(
    private readonly extensionUri: vscode.Uri,
    private readonly tree: IpTreeProvider,
    private readonly diagnostics: DrcDiagnosticsManager,
    private readonly output: vscode.OutputChannel,
    private readonly onLanguage: (language: Language) => void,
  ) {
    this.view = this.primaryView = this.createView();
    this.listeners = [
      this.inputWatcher,
      vscode.workspace.registerTextDocumentContentProvider(PREVIEW_SCHEME, this.previews),
      vscode.window.onDidChangeActiveTextEditor((editor) => {
        if (editor && !this.view.isOpen && isProjectUri(editor.document.uri) && this.projectPath !== editor.document.uri.fsPath) {
          this.watchProject(editor.document.uri);
        } else if (editor) {
          this.selectionChanged(editor);
        }
      }),
      vscode.window.onDidChangeTextEditorSelection(({ textEditor }) => this.selectionChanged(textEditor)),
      vscode.window.onDidChangeActiveColorTheme(() => {
        if (this.themeSetting === "auto") this.publishTheme();
      }),
      vscode.workspace.onDidChangeTextDocument((event) => this.documentChanged(event)),
      vscode.workspace.onDidSaveTextDocument((document) => this.documentSaved(document)),
      vscode.workspace.onDidOpenTextDocument((document) => this.updateDocumentDiagnostics(document)),
      vscode.workspace.onDidCloseTextDocument((document) => {
        this.updateDocumentDiagnostics(document);
        if (sameUri(document.uri, this.activeProject?.uri ?? document.uri) && this.activeProject?.overlay) {
          this.runInBackground(this.refresh());
        }
        this.updateCanAdd();
      }),
      vscode.workspace.onDidChangeConfiguration((event) => {
        if (event.affectsConfiguration("socComposer.language", this.project?.uri)) {
          this.publishLanguage();
        }
        if (event.affectsConfiguration("socComposer.theme", this.project?.uri)) {
          this.publishTheme();
        }
        if (event.affectsConfiguration("socComposer.bundleBuses", this.project?.uri)) {
          this.bundleBuses = this.configuration().get<boolean>("bundleBuses", true);
          this.runInBackground(this.refresh());
        }
        if (event.affectsConfiguration("socComposer.pythonPath")) {
          this.runInBackground(this.enqueue(() => this.resetClients()));
        }
      }),
    ];
    this.bundleBuses = this.configuration().get<boolean>("bundleBuses", true);
    this.publishLanguage();
    this.updateCanAdd();
  }

  get projectPath(): string | undefined {
    return this.project?.uri.fsPath;
  }

  private get activeProject(): ActiveProject | undefined {
    if (this.activeViewMode === "readonly_rtl") return undefined;
    return this.activeSubSpecPath ? this.subProjects.get(this.activeSubSpecPath) : this.project;
  }

  private get activeState(): CanvasState | undefined {
    return this.activeProject?.overlay ?? this.activeProject?.state ?? this.inspectedState;
  }

  private get language(): Language {
    return this.configuration().get<Language>("language", "en");
  }

  private get themeSetting(): ThemeSetting {
    return this.configuration().get<ThemeSetting>("theme", "auto");
  }

  private get theme(): CanvasTheme {
    const setting = this.themeSetting;
    if (setting !== "auto") return setting;
    const kind = vscode.window.activeColorTheme.kind;
    return kind === vscode.ColorThemeKind.Light || kind === vscode.ColorThemeKind.HighContrastLight ? "light" : "dark";
  }

  private configuration(uri = this.project?.uri): vscode.WorkspaceConfiguration {
    return vscode.workspace.getConfiguration("socComposer", uri);
  }

  private publishLanguage(): void {
    this.tree.setLanguage(this.language);
    this.onLanguage(this.language);
    this.view.post({ type: "languageChanged", language: this.language });
  }

  private publishTheme(): void {
    this.view.post({ type: "themeChanged", theme: this.theme });
  }

  private updateDocumentDiagnostics(document: vscode.TextDocument): void {
    const state = this.activeState;
    if (state && (document.uri.fsPath === state.yamlPath || document.uri.fsPath === this.activeRtlPath)) {
      this.updateDiagnostics(state);
    }
  }

  private backendOptions(resource: vscode.Uri, configuredPathBase: string) {
    return {
      cwd: this.extensionUri.fsPath,
      configuredPathBase,
      pythonPath: this.configuration(resource).get<string>("pythonPath"),
      timeoutMs: rpcProjectTimeout,
      log: (message: string) => this.output.append(message),
      allowFallback: async (_executable: string, error: string) => {
        const choice = await vscode.window.showWarningMessage(`Chip Composer Python could not start. ${error}`,
          "Try Auto-Discovery", "Open Settings");
        if (choice === "Open Settings") await vscode.commands.executeCommand("workbench.action.openSettings", "socComposer.pythonPath");
        return choice === "Try Auto-Discovery";
      },
    };
  }

  private client(root: string, uri = vscode.Uri.file(root), launch?: LaunchCommand): RpcClient {
    const options = this.backendOptions(uri, root);
    const python = options.pythonPath?.trim() ?? "";
    const key = JSON.stringify([launch, python, /[\\/]/.test(python) && !isAbsolute(python) ? root : ""]);
    let rpc = this.clients.get(key);
    if (!rpc) {
      rpc = new RpcClient({ ...options, preferredLaunch: launch,
        ...(launch && { requireMethods: ["project.openSmart", "project.prepareSaveAs"] }) });
      this.clients.set(key, rpc);
    }
    return rpc;
  }

  createScanClient(resource: vscode.Uri, onScanProgress: (progress: ScanProgress) => void): RpcClient {
    return new RpcClient({
      ...this.backendOptions(resource, workspaceRoot(resource) ?? dirname(resource.fsPath)),
      requireMethods: ["workspace.inspectTargets", "project.openSmart"],
      readOnlyScan: true,
      onScanProgress,
    });
  }

  setOpenCanceller(cancel: (scanId: string) => void): void {
    this.cancelOpen = cancel;
  }

  publishOpenProgress(progress: ScanProgress): void {
    this.view.post({ type: "openProgress", ...progress });
  }

  finishOpenProgress(scanId: string): void {
    for (const view of [this.primaryView, ...this.smartViews.values()]) view.clearOpenProgress(scanId);
    this.postState();
  }

  get context(): SessionContext | undefined {
    const root = this.project;
    return root ? { sessionId: root.id, revision: root.revision, instancePath: [...this.hierarchyPath] } : undefined;
  }

  private editMode(project = this.activeProject): EditMode {
    if (!project || !project.yamlText || project.mode === "inspect") return "readonly";
    return project.editMode ?? project.state?.editMode ?? (project.mode === "existing" && originalPath(project.state, project) && project.state?.partialImport
      ? "surgical" : project.lossless ? "full" : "readonly");
  }

  private editable(project = this.activeProject): boolean {
    return Boolean(project?.state && this.editMode(project) !== "readonly" && project.yamlText && !project.overlay && !project.hasOverlayError
      && !project.pendingWrapperSave && (project.mode !== "existing" || !openDocument(project.uri)?.isDirty));
  }

  private updateCanAdd(): void {
    const project = this.activeProject;
    const rtlDirty = project?.mode === "existing" && project.state && openDocument(vscode.Uri.file(project.state.wrapperPath))?.isDirty;
    void vscode.commands.executeCommand("setContext", "socComposer.canAdd", this.view.isOpen && this.editable(project) && !rtlDirty);
  }

  getAddTarget(): AddTarget | undefined {
    const project = this.activeProject;
    const ctx = this.context;
    if (!this.view.isOpen || !this.editable(project) || !ctx || !project) return;
    const state = this.requireState(project);
    if (project.managed && openDocument(vscode.Uri.file(project.managed.path))?.isDirty) return;
    return { ctx, doc: this.doc(project), title: state.topModule,
      instanceCount: state.nodes.filter((node) => node.kind === "ip").length };
  }

  async acceptSmart(
    result: SmartSession, draftPath: string, add?: AddTarget, token?: vscode.CancellationToken, launch?: LaunchCommand,
    symbol?: SymbolTarget, recipe?: SmartOpenRecipe,
  ): Promise<void> {
    await this.enqueue(async () => {
      if (token?.isCancellationRequested) return;
      if (add) {
        this.assertContext(add.ctx);
        const project = this.requireActiveProject(add.doc.filePath);
        if (!this.getAddTarget()) throw new Error("The receiving canvas is no longer editable.");
        if (result.issues.some((issue) => issue.severity === "error")) throw new Error("Resolve target conflicts before adding IP.");
        await this.syncProject(project);
        this.assertContext(add.ctx);
        this.checkEditable(project, this.requireState(project));
        if (project.mode === "inspect" && result.lossless === false) {
          throw new Error("The merge could not preserve the inspected RTL model.");
        }
        await this.commitEdit(project, this.snapshot(project), result);
        return;
      }
      if (result.mode === "existing") {
        if (!isProjectUri(vscode.Uri.file(result.state.yamlPath))) throw new Error("The backend did not return a project file.");
        const uri = vscode.Uri.file(result.state.yamlPath);
        const loaded = await this.loadProject(uri, result, token, launch);
        if (!loaded || token?.isCancellationRequested) return;
        loaded.smartRecipe = recipe;
      } else {
        if ((result.mode !== "draft" && result.mode !== "inspect") || result.state.yamlPath !== draftPath) {
          throw new Error("The backend returned an invalid Smart Open session.");
        }
        const uri = vscode.Uri.file(draftPath);
        const rpc = this.client(workspaceRoot(uri) ?? dirname(draftPath), uri, launch);
        const project = this.newProject(uri, draftPath, result.mode, rpc);
        project.smartRecipe = recipe;
        project.originalRtl = result.originalRtl;
        project.lossless = result.lossless;
        const state = this.validateState(project, result.state, result.state.hierarchyContext);
        this.activateProject(project, true);
        this.publish(project, state, result.yamlText, result);
      }
      if (symbol) {
        await this.view.open(false, vscode.ViewColumn.Beside);
        this.view.post({ type: "viewSymbol", payload: symbol });
      } else {
        await this.showActiveRtl(false);
        await this.view.open(true);
      }
      this.updateCanAdd();
    });
  }

  scan(root: string): Promise<WorkspaceScanResult> {
    const client = this.client(root);
    return client.request("workspace.scan", { workspaceRoot: root });
  }

  private createView(): CanvasView {
    const view = new CanvasView(this.extensionUri, (message) => {
      if (view === this.view) this.receive(message);
    }, () => {
      if (view === this.view) this.postSnapshot();
    }, () => {
      const owner = view === this.primaryView ? this.primaryProject
        : [...this.smartViews].find(([, candidate]) => candidate === view)?.[0];
      if (owner && view.isActive && view !== this.view) {
        this.runInBackground(this.enqueue(async () => {
          if (!view.isActive || this.view === view) return;
          this.activateProject(owner);
          this.publish(owner, this.requireState(owner), this.snapshot(owner).yamlText);
          await this.showActiveRtl(true);
        }));
      }
      this.updateCanAdd();
    }, () => this.canvasClosed(view));
    return view;
  }

  private canvasClosed(view: CanvasView): void {
    this.viewVersions.delete(view);
    this.updateCanAdd();
    const project = [...this.smartViews].find(([, item]) => item === view)?.[0]
      ?? (view === this.primaryView ? this.primaryProject : undefined);
    if (this.disposed || !project || project.mode === "existing" || !project.yamlText) return;
    void Promise.resolve(vscode.window.showInformationMessage("This canvas has an unsaved draft.", "Save As", "Keep Draft", "Discard"))
      .then(async (choice) => {
        if (choice === "Save As") {
          await this.open(project.uri);
          await this.saveDraft();
        } else if (choice === "Discard" && !view.isOpen) {
          this.sessions.delete(project.uri.fsPath);
          this.smartViews.delete(project);
          this.inputWatcher.untrack(project.id);
          if (project === this.project) {
            this.project = undefined;
            this.resetHierarchy();
            this.tree.setProject();
            this.diagnostics.clear();
          }
        }
      }).catch((error) => this.output.appendLine(errorMessage(error)));
  }

  storedDrafts(): { uri: vscode.Uri; name: string }[] {
    return [...this.sessions.values()].filter((project) => project.mode !== "existing" && project.yamlText)
      .map((project) => ({ uri: project.uri, name: project.state?.topModule ?? "Draft" }));
  }

  watchProject(uri: vscode.Uri): void {
    this.runInBackground(this.enqueue(async () => {
      if (vscode.window.activeTextEditor?.document.uri.fsPath !== uri.fsPath) {
        return;
      }
      await this.sync(uri);
      const active = vscode.window.activeTextEditor;
      if (active) {
        this.selectionChanged(active);
      }
    }));
  }

  async open(uri: vscode.Uri, preserveFocus = true): Promise<void> {
    await this.enqueue(async () => {
      if (uri.fsPath === this.activeSubSpecPath && this.activeProject) {
        await this.syncProject(this.activeProject);
      } else {
        await this.sync(uri);
      }
      await this.showActiveRtl(preserveFocus && this.hierarchyPath.length > 0);
      await this.view.open(preserveFocus);
      this.updateCanAdd();
    });
  }

  async viewSymbol(uri: vscode.Uri, target: SymbolTarget): Promise<boolean> {
    return this.enqueue(async () => {
      const matchesSource = (project: ActiveProject | undefined) => project && (
        sameUri(uri, project.uri) || [project.previewUri, project.yamlPreview].some((preview) => preview && sameUri(uri, preview))
        || uri.scheme === "file" && [originalPath(project.state, project), project.state?.wrapperPath, ...(project.inputPaths ?? [])].includes(uri.fsPath)
      );
      const panels = [...this.smartViews, ...(this.primaryProject ? [[this.primaryProject, this.primaryView] as const] : [])]
        .filter(([, view]) => view.hasPanel);
      let owner = this.view.hasPanel && (matchesSource(this.activeProject) || uri.fsPath === this.activeRtlPath)
        ? this.project : panels.find(([project]) => matchesSource(project))?.[0];
      if (!owner && uri.scheme === "file" && !isProjectUri(uri)) {
        const root = workspaceRoot(uri);
        const candidates = root ? panels.filter(([project]) => workspaceRoot(project.uri) === root) : [];
        if (candidates.length === 1) owner = candidates[0][0];
      }
      if (!owner?.state) return false;
      if (owner !== this.project) {
        this.activateProject(owner);
        this.publishCanvas(owner.state);
      }
      await this.view.open(false);
      this.postState();
      const filePath = uri.scheme === "file" ? await realpath(uri.fsPath).catch(() => uri.fsPath)
        : sameUri(uri, this.activeProject?.yamlPreview ?? this.project!.uri) ? this.activeState?.yamlPath
          : this.activeRtlPath;
      this.view.post({ type: "viewSymbol", payload: { ...target, filePath } });
      return true;
    });
  }

  async refresh(bundleBuses?: boolean, expectedContext?: SessionContext): Promise<void> {
    await this.enqueue(async () => {
      this.assertContext(expectedContext);
      if (bundleBuses !== undefined) this.bundleBuses = bundleBuses;
      const root = this.project;
      if (!root) return;
      if (bundleBuses === undefined) {
        await this.refreshInputs(root, this.inputWatcher.revision(root.id), true);
        return;
      }
      await this.syncProject(root, true);
      const project = this.activeProject;
      if (!project) await this.drillInto(this.hierarchyPath);
      else if (project !== root) await this.syncProject(project, true);
    });
  }

  private watchedPaths(project: ActiveProject): string[] {
    const state = project.state;
    const root = project === this.project;
    const active = root && this.activeState;
    return [originalPath(state, project), state?.wrapperPath, ...(project.inputPaths ?? []),
      ...(project.smartRecipe?.targets.filter(({ kind }) => kind === "file").map(({ path }) => path) ?? []),
      ...(root ? [this.activeRtlPath, ...(this.inspectedInputPaths ?? []), ...(this.activeProject?.inputPaths ?? []),
        ...((active && active.nodes.map(({ sourceFile }) => sourceFile)) || [])] : []),
    ].filter((path): path is string => Boolean(path)).map((path) => resolve(dirname(project.uri.fsPath), path))
      .filter((path) => !isProjectUri(vscode.Uri.file(path)));
  }

  private hasDirtyInputs(root: ActiveProject): boolean {
    const paths = new Set([...this.watchedPaths(root), root.uri.fsPath, this.activeProject?.uri.fsPath]);
    return vscode.workspace.textDocuments.some(({ uri, isDirty }) => isDirty && uri.scheme === "file" && paths.has(uri.fsPath));
  }

  private inputsChanged(id: string, revision: number): void {
    const root = [...this.sessions.values()].find((project) => project.id === id);
    if (!root) return;
    root.rtlChanged = true;
    if (root !== this.project) return;
    this.advanceRevision();
    this.postState();
    if (!(root.mode === "inspect" || this.activeViewMode === "readonly_rtl") || root.undo.length || root.state?.sourceHasChanges ||
      this.hasDirtyInputs(root) || !this.configuration(root.uri).get("autoRefreshOnRtlSave", true)) return;
    this.runInBackground(this.enqueue(() => this.refreshInputs(root, revision)));
  }

  private async refreshInputs(root: ActiveProject, revision: number, manual = false): Promise<void> {
    if (manual && this.hasDirtyInputs(root)) {
      void vscode.window.showInformationMessage(this.language === "zh"
        ? "请先保存或撤销未保存的更改，再重新加载 RTL。" : "Save or revert unsaved changes before reloading RTL.");
      return;
    }
    const context = this.context;
    const current = async () => await this.inputWatcher.isCurrent(root.id, revision)
      && this.project === root && sameContext(context, this.context) && !this.hasDirtyInputs(root);
    if (!await current()) return;
    if (root.smartRecipe && (root.mode === "inspect" || root.mode === "draft" && !root.undo.length)) {
      const result = await refreshSmart(root.rpc, root.smartRecipe, root.uri.fsPath, this.bundleBuses);
      if (!await current()) return;
      this.publish(root, this.validateState(root, result.state), result.yamlText, result);
    } else {
      await this.syncProject(root, true, current);
      if (!await this.inputWatcher.isCurrent(root.id, revision) || this.project !== root) return;
    }
    const active = this.activeProject;
    if (!active && this.hierarchyPath.length) {
      await this.drillInto(this.hierarchyPath);
    } else if (active && active !== root) {
      await this.syncProject(active, true, async () => this.project === root && await this.inputWatcher.isCurrent(root.id, revision));
    }
    if (!await this.inputWatcher.isCurrent(root.id, revision) || this.project !== root) return;
    root.rtlChanged = false;
    this.postState();
  }

  async drillToPath(instancePath: string[], expectedContext?: SessionContext): Promise<void> {
    await this.enqueue(async () => {
      this.assertContext(expectedContext);
      if (instancePath.length) {
        await this.drillInto(instancePath);
      } else {
        await this.navigateBreadcrumb(0);
      }
      await this.view.open();
    });
  }

  async popHierarchy(): Promise<void> {
    await this.enqueue(async () => {
      if (this.hierarchyPath.length) await this.navigateBreadcrumb(this.hierarchyPath.length - 1);
    });
  }

  private async drillInto(instancePath: string[]): Promise<void> {
    const root = this.requireProject();
    const text = await this.readSpec(root);
    const revision = this.inputWatcher.revision(root.id);
    const response = await root.rpc.request("project.inspectHierarchy", {
      filePath: root.uri.fsPath, text, instancePath, bundleBuses: this.bundleBuses,
    });
    if (await this.readSpec(root) !== text) {
      throw new Error("The project changed while inspecting the hierarchy. Try again.");
    }
    if (!await this.inputWatcher.isCurrent(root.id, revision)) return;
    await this.showHierarchy(root, instancePath, response);
  }

  private async showHierarchy(root: ActiveProject, instancePath: string[], response: InspectHierarchyResponse): Promise<void> {
    const { breadcrumb } = response;
    const mode = root.mode !== "existing" ? "readonly_rtl" : response.mode;
    const base = dirname(root.uri.fsPath);
    const subSpecPath = response.subSpecPath ? resolve(base, response.subSpecPath) : undefined;
    const rtlBase = subSpecPath ? dirname(subSpecPath) : base;
    const rtlFile = resolve(rtlBase, response.state.originalRtlPath || response.state.hierarchyContext?.rtlFile ||
      response.rtlFile || response.state.wrapperPath);
    const hierarchyContext = {
      ...response.state.hierarchyContext, mode, breadcrumb, rtlFile, specPath: subSpecPath,
      canPromoteEditable: mode === "readonly_rtl" && root.mode === "existing",
    };
    let state: CanvasState = { ...response.state, hierarchyContext };
    let subProject: ActiveProject | undefined;
    let yamlText: string | undefined;
    if (mode === "editable" && root.mode === "existing") {
      if (!subSpecPath) throw new Error("The editable sub-canvas spec is missing.");
      const uri = vscode.Uri.file(subSpecPath);
      const backendPath = await realpath(subSpecPath);
      if (backendPath === root.backendPath) throw new Error("The sub-canvas resolves to the root spec.");
      subProject = this.subProjects.get(subSpecPath) ?? this.newProject(uri, backendPath, "existing", root.rpc);
      state = this.validateState(subProject, state, hierarchyContext);
      yamlText = response.yamlText ?? await readFile(backendPath, "utf8");
    } else if (state.protocolVersion !== 2) {
      throw new Error("The Chip Composer backend must support canvas protocol version 2.");
    }
    if (subProject && !subProject.state) await this.captureOutput(subProject, state, response.inputPaths);
    const editor = await this.showRtl(rtlFile, true, subProject, state);
    this.hierarchyPath = [...instancePath];
    this.activeViewMode = mode;
    this.activeSubSpecPath = subSpecPath;
    this.activeRtlPath = rtlFile;
    this.inspectedState = mode === "readonly_rtl" ? state : undefined;
    this.inspectedInputPaths = mode === "readonly_rtl" ? response.inputPaths : undefined;
    this.inspectedYamlText = mode === "readonly_rtl" ? response.yamlText : undefined;
    this.resetCanvasCursor();
    if (subProject && yamlText !== undefined) {

      this.subProjects.set(subProject.uri.fsPath, subProject);
      this.publish(subProject, state, yamlText, response);
    } else {
      this.advanceRevision();
      this.publishCanvas(state);
    }
    this.publishRtlCursor(editor);
  }

  private async navigateBreadcrumb(depth: number): Promise<void> {
    if (!Number.isInteger(depth)) return;
    if (depth > 0) {
      const instancePath = this.hierarchyPath.slice(0, depth);
      if (instancePath.length) await this.drillInto(instancePath);
      return;
    }
    const root = await this.syncProject(this.requireProject());
    const state = this.requireState(root);
    const original = originalPath(state, root);
    const path = original ?? state.wrapperPath;
    this.resetHierarchy();
    this.activeRtlPath = path;
    this.advanceRevision();
    this.publishCanvas(state);
    if (original) {
      await this.reveal(vscode.Uri.file(original), originalRtlLine(state.sourceLineMap, ["top"], state.designHierarchy?.wrapperLine || 1), true);
    } else {
      await this.showActiveRtl(true);
    }
  }

  private async promoteSubProject(): Promise<void> {
    if (!this.hierarchyPath.length && this.activeProject?.mode === "inspect") {
      const project = this.activeProject;
      this.checkSpecEditable(project);
      const result = await project.rpc.request("project.load", this.doc(project));
      const state = this.validateState(project, result.state, result.state.hierarchyContext);
      if (result.lossless === false) throw new Error("This RTL model cannot be edited losslessly.");
      project.mode = "draft";
      this.publish(project, state, result.yamlText, result);
      await this.showActiveRtl(true);
      return;
    }
    if (this.activeViewMode !== "readonly_rtl" || !this.hierarchyPath.length) return;
    const root = this.requireProject();
    if (root.mode !== "existing") throw new Error("Open the RTL instance in its own draft to edit it.");
    const instancePath = this.hierarchyPath;
    const response = await root.rpc.request("project.promoteSubProject", {
      filePath: root.uri.fsPath, text: await this.readSpec(root), instancePath, bundleBuses: this.bundleBuses,
    });
    if (response.mode !== "editable" || !response.subSpecPath) {
      throw new Error("The backend could not create an editable sub-canvas.");
    }
    await this.showHierarchy(root, instancePath, response);
    void vscode.window.showInformationMessage(`Created editable sub-canvas: ${basename(response.subSpecPath)}`);
  }

  async mutate<M extends MutationMethod>(
    method: M,
    params: Omit<RpcMethods[M]["params"], "filePath" | "text" | "bundleBuses">,
    expectedPath = this.activeProject?.uri.fsPath,
    expectedContext?: SessionContext,
  ): Promise<{ applied?: number; issues?: Issue[] } | undefined> {
    const layoutOnly = method === "project.saveLayout" || method === "project.clearLayout" || method === "project.saveRegions";
    return this.enqueue(async () => {
      this.assertContext(expectedContext);
      if (this.reportReadonly(layoutOnly && !expectedContext)) {
        if (expectedContext) throw new Error("The canvas is read-only.");
        return;
      }
      const project = await this.syncProject(this.requireActiveProject(expectedPath));
      this.assertContext(expectedContext);
      const previous = this.snapshot(project);
      const owner = this.requireProject();
      const inputRevision = this.inputWatcher.revision(owner.id);
      if (layoutOnly) this.checkSpecEditable(project);
      else this.checkEditable(project, this.requireState(project));
      if (project.mode === "inspect") await this.validateFork(project);
      let result: MutationResponse | WidthMismatchResult;
      try {
        const change = method === "project.updateInstance"
          ? params as Omit<RpcMethods["project.updateInstance"]["params"], "filePath" | "text" | "bundleBuses">
          : undefined;
        const preview = change && this.instancePreview && change.instanceName === this.instancePreview.params.instanceName
          && change.params !== undefined ? this.instancePreview : undefined;
        if (preview && expectedContext && change) {
          if (!sameContext(preview.ctx, this.context) || change.instanceName !== preview.params.instanceName
            || change.newName !== preview.params.newName || !this.sameParameters(change.params, preview.params.params)) {
            throw new Error("Instance edits changed. Preview the new values first.");
          }
          const base = await project.rpc.request("project.load", this.doc(project));
          if (base.fingerprint !== preview.baseFingerprint || await this.readSpec(project) !== previous.yamlText) {
            throw new Error("Instance preview is stale. Preview the updated design again.");
          }
          result = preview.result;
        } else {
          result = await project.rpc.request(method, { ...params, ...this.doc(project) } as RpcMethods[M]["params"]);
        }
      } catch (error) {
        if (layoutOnly && isMethodNotFound(error) && !expectedContext) {
          this.output.appendLine(`[Chip Composer] ${method} failed with Method not found. Backend Python environment is outdated; reload window or point socComposer.pythonPath to an updated backend`);
          return;
        }
        throw error;
      }
      if (!await this.inputWatcher.isCurrent(owner.id, inputRevision)) {
        throw new RpcError(-32010, "RTL inputs changed while editing. Reload the canvas and retry.");
      }
      this.assertContext(expectedContext);
      if (!("state" in result)) {
        const { needsWidthMapping, ...prompt } = result;
        this.view.post({ type: "widthMismatch", prompt: { ...prompt, screenX: 0, screenY: 0 } });
        return;
      }
      await this.commitEdit(project, previous, result, layoutOnly);
      const widthMismatches = result.widthMismatches ?? [];
      if (method === "project.smartConnect" || (method === "project.connectBus" && widthMismatches.length > 0)) {
        this.view.post({
          type: "smartConnectResult", applied: result.applied ?? 0, skipped: result.skipped ?? 0, widthMismatches,
        });
        if (method === "project.smartConnect" && widthMismatches.length > 0) {
          this.output.appendLine(`Smart Connect skipped ${widthMismatches.length} connection(s) due to width mismatches.`);
        }
      }
      return { applied: result.applied, issues: result.issues };
    });
  }

  private sameParameters(left: Record<string, string> = {}, right: Record<string, string> = {}): boolean {
    return Object.keys(left).length === Object.keys(right).length
      && Object.keys(left).every((key) => Object.hasOwn(right, key) && right[key] === left[key]);
  }

  private async validateFork(project: ActiveProject): Promise<void> {
    const base = await project.rpc.request("project.load", this.doc(project));
    this.validateState(project, base.state);
    if (base.lossless === false) throw new Error("The inspected RTL cannot be edited losslessly.");
  }

  private async commitEdit(project: ActiveProject, previous: ProjectSnapshot, result: ProjectResult, layoutOnly = false): Promise<void> {
    await this.applyMutation(project, previous, result, layoutOnly, () => {
      this.pushHistory(project.undo, { ...previous, layoutOnly });
      project.redo.length = 0;
      if (project.mode === "inspect") project.mode = "draft";
    });
  }

  private pushHistory(history: HistoryEntry[], entry: HistoryEntry): void {
    history.push(entry);
    if (history.length > historyLimit) history.shift();
  }

  async exportTable(): Promise<void> {
    const project = this.activeProject ?? this.requireProject();
    const expected = this.context;
    const destination = await vscode.window.showSaveDialog({
      title: "Export Connection Table",
      defaultUri: vscode.Uri.file(join(dirname(project.uri.fsPath), `${this.activeState?.topModule ?? this.requireState(project).topModule}-connections.csv`)),
      filters: tableFilters,
    });
    if (!destination) return;
    const suffix = extname(destination.fsPath).slice(1).toLowerCase();
    const format = suffix === "yml" ? "yaml" : suffix;
    if (destination.scheme !== "file" || (format !== "csv" && format !== "yaml" && format !== "json")) {
      throw new Error("Choose a local .csv, .yaml, or .json file for the connection table.");
    }
    const { outputPath } = await this.enqueue(async () => {
      return this.withTapeoutSource(expected, (source, { filePath, text }) =>
        source.rpc.request("project.exportTable", { filePath, text, outputPath: destination.fsPath, format }));
    });
    void vscode.window.showInformationMessage(`Exported connection table to ${basename(outputPath)}.`);
  }

  async importTable(): Promise<void> {
    if (this.reportReadonly()) return;
    const project = this.requireActiveProject(this.activeProject?.uri.fsPath);
    const files = await vscode.window.showOpenDialog({
      title: "Import Connection Table",
      canSelectMany: false,
      defaultUri: vscode.Uri.file(dirname(project.uri.fsPath)),
      filters: tableFilters,
    });
    const table = files?.[0];
    if (!table) return;
    if (table.scheme !== "file") throw new Error("Choose a local connection table file.");
    await this.mutate("project.importTable", { tablePath: table.fsPath }, project.uri.fsPath);
  }

  async importIpxact(resource?: vscode.Uri, place?: boolean): Promise<void> {
    if (this.reportReadonly()) return;
    const project = this.requireActiveProject(this.activeProject?.uri.fsPath);
    let xmlUri = resource;
    if (!xmlUri) {
      const files = await vscode.window.showOpenDialog({
        title: "Import IEEE 1685 IP-XACT XML",
        canSelectMany: false,
        defaultUri: vscode.Uri.file(dirname(project.uri.fsPath)),
        filters: { "IP-XACT XML": ["xml"] },
      });
      xmlUri = files?.[0];
    }
    if (!xmlUri) return;
    if (xmlUri.scheme !== "file") throw new Error("Choose a local IP-XACT .xml file.");
    let shouldPlace = place;
    if (shouldPlace === undefined) {
      const choice = await vscode.window.showQuickPick(
        [
          { label: "Import & Place on Canvas", description: "Register IP and place an instance", place: true },
          { label: "Import to IP Library Only", description: "Register package without placing an instance", place: false },
        ],
        { title: "Import IP-XACT Component" },
      );
      if (!choice) return;
      shouldPlace = choice.place;
    }
    await this.mutate("project.importIpxact", { xmlPath: xmlUri.fsPath, place: shouldPlace }, project.uri.fsPath);
    void vscode.window.showInformationMessage(`Imported IP-XACT component from ${basename(xmlUri.fsPath)}.`);
  }

  async exportIpxact(): Promise<void> {
    const project = this.requireActiveProject(this.activeProject?.uri.fsPath);
    const topModule = this.requireState(project).topModule;
    const schemaChoice = await vscode.window.showQuickPick(
      [
        { label: "IEEE 1685-2014 (Recommended)", description: "ipxact: namespace", schemaVersion: "1685-2014" as const },
        { label: "IEEE 1685-2009", description: "spirit: namespace", schemaVersion: "1685-2009" as const },
      ],
      { title: "Select IEEE 1685 IP-XACT Schema Version" },
    );
    if (!schemaChoice) return;
    const destination = await vscode.window.showSaveDialog({
      title: "Export IEEE 1685 IP-XACT XML",
      defaultUri: vscode.Uri.file(join(dirname(project.uri.fsPath), `${topModule}.ipxact.xml`)),
      filters: { "IP-XACT XML": ["xml"] },
    });
    if (!destination) return;
    if (destination.scheme !== "file") throw new Error("Choose a local .xml file for IP-XACT export.");
    const result = await this.enqueue(async () => {
      const active = await this.syncProject(this.requireActiveProject(project.uri.fsPath));
      return active.rpc.request("project.exportIpxact", {
        filePath: active.uri.fsPath,
        text: await this.readSpec(active),
        outputPath: destination.fsPath,
        schemaVersion: schemaChoice.schemaVersion,
      });
    });
    const openAction = "Open XML";
    const choice = await vscode.window.showInformationMessage(
      `Exported IP-XACT (${result.schemaVersion}, ${result.portCount} ports, ${result.busInterfaceCount} bus interfaces) to ${basename(result.xmlPath)}.`,
      openAction,
    );
    if (choice === openAction) {
      const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(result.xmlPath));
      await vscode.window.showTextDocument(doc, { preview: false });
    }
  }

  async exportReviewPack(payload?: { canvasSvg?: string; lang?: Language; outputDir?: string }): Promise<void> {
    const project = this.activeProject ?? this.requireProject();
    const expected = this.context;
    const defaultDir = join(dirname(project.uri.fsPath), "review_pack");
    let outputDir = payload?.outputDir;
    if (!outputDir) {
      if (payload?.canvasSvg) {
        outputDir = defaultDir;
      } else {
        const destChoice = await vscode.window.showQuickPick(
          [
            { label: "Export to review_pack/", description: defaultDir, action: "default" as const },
            { label: "Choose Output Folder...", description: "Select a custom directory", action: "browse" as const },
          ],
          { title: "Export Design Review Pack (MD / HTML / SVG)" },
        );
        if (!destChoice) return;
        if (destChoice.action === "default") {
          outputDir = defaultDir;
        } else {
          const folders = await vscode.window.showOpenDialog({
            title: "Select Review Pack Output Folder",
            canSelectFiles: false,
            canSelectFolders: true,
            canSelectMany: false,
            defaultUri: vscode.Uri.file(dirname(project.uri.fsPath)),
          });
          const folder = folders?.[0];
          if (!folder) return;
          if (folder.scheme !== "file") throw new Error("Choose a local output folder.");
          outputDir = folder.fsPath;
        }
      }
    }
    const lang = payload?.lang ?? this.language;
    const result = await this.enqueue(async () => {
      return this.withTapeoutSource(expected, (source, params) => source.rpc.request("project.exportReviewPack", {
        ...params, outputDir, lang, ...(payload?.canvasSvg ? { canvasSvg: payload.canvasSvg } : {}),
      }));
    });
    const openHtml = "Open HTML in Browser";
    const openMarkdown = "Open Markdown";
    const choice = await vscode.window.showInformationMessage(
      `Exported Design Review Pack to ${basename(result.outputDir)}/ (${basename(result.htmlPath)}).`,
      openHtml,
      openMarkdown,
    );
    if (choice === openHtml) {
      await vscode.env?.openExternal?.(vscode.Uri.file(result.htmlPath));
    } else if (choice === openMarkdown) {
      const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(result.markdownPath));
      await vscode.window.showTextDocument(doc, { preview: false });
    }
  }

  private async tapeoutSource(expected?: SessionContext) {
    this.assertContext(expected);
    const project = this.activeProject ?? this.requireProject();
    const state = this.activeState;
    const text = await this.readSpec(project);
    if (state && (this.inspectedState || !text && originalPath(state, project))) {
      if (this.inspectedYamlText) {
        return { project, params: { filePath: state.yamlPath, text: this.inspectedYamlText },
          outputDir: join(dirname(project.uri.fsPath), "handoff") };
      }
      // Legacy inspection replies omit YAML. Reverse-import this level into a temporary spec for the export.
      const directory = await mkdtemp(join(tmpdir(), "chip-composer-export-"));
      try {
        const filePath = join(directory, "export.chip.yaml");
        const watched = this.watchedPaths(project);
        const filelists = watched.filter((path) => /\.f$/i.test(path));
        const rtl = [originalPath(state, project) || this.activeRtlPath, ...watched.filter((path) => /\.s?v$/i.test(path) && !/\.generated\.s?v$/i.test(path))];
        const sources = [...new Set([...filelists, ...rtl].filter((path): path is string => Boolean(path)))];
        const existing = (await Promise.all(sources.map(async (path) => await stat(path).then((info) => info.isFile(), () => false)
          ? path : undefined))).filter((path): path is string => Boolean(path));
        const result = await project.rpc.request("project.reverseImport", { sources: existing, topModule: state.topModule,
          outputYamlPath: filePath, bundleBuses: this.bundleBuses });
        return { project, params: { filePath, text: result.yamlText }, outputDir: join(dirname(project.uri.fsPath), "handoff"), directory };
      } catch (error) {
        await rm(directory, { recursive: true, force: true });
        throw error;
      }
    }
    return { project, params: { filePath: project.uri.fsPath, text } };
  }

  private async withTapeoutSource<T>(expected: SessionContext | undefined,
    run: (project: ActiveProject, params: { filePath: string; text: string; outputDir?: string }) => Promise<T>): Promise<T> {
    const { project, params, outputDir, directory } = await this.tapeoutSource(expected);
    try {
      this.assertContext(expected);
      return await run(project, { ...params, ...(outputDir && { outputDir }) });
    } finally { if (directory) await rm(directory, { recursive: true, force: true }); }
  }

  async exportSdcUpf(): Promise<void> {
    const expected = this.context;
    const result = await this.enqueue(async () => {
      const result = await this.withTapeoutSource(expected, (project, params) => project.rpc.request("project.exportSdcUpf", params));
      const summary = this.language === "zh"
        ? `${result.clockCount} 个时钟，${result.powerDomainCount} 个电源域` : result.summary;
      this.view.post({ type: "sdcUpfResult", payload: {
        sdcPath: result.sdcPath, upfPath: result.upfPath, summary, issueCount: result.issues.length,
      } });
      return result;
    });
    await this.showHandoffFiles(
      this.language === "zh" ? "已导出 SDC 时序与 UPF 电源意图" : "Exported SDC timing and UPF power intent",
      [
        [this.language === "zh" ? "打开 SDC" : "Open SDC", result.sdcPath],
        [this.language === "zh" ? "打开 UPF" : "Open UPF", result.upfPath],
      ],
    );
  }

  async exportPadWrapper(): Promise<void> {
    const expected = this.context;
    const result = await this.enqueue(async () => {
      return this.withTapeoutSource(expected, (project, params) => project.rpc.request("project.exportPadWrapper", params));
    });
    await this.showHandoffFiles(
      this.language === "zh" ? "已导出 ASIC IO Pad 封装与引脚表" : "Exported ASIC IO pad wrapper and pinout",
      [
        [this.language === "zh" ? "打开封装 RTL" : "Open Pad Wrapper", result.padWrapperPath],
        [this.language === "zh" ? "打开引脚表" : "Open Pinout", result.pinoutMdPath],
      ],
    );
  }

  private async showHandoffFiles(message: string, files: [label: string, path: string][]): Promise<void> {
    const choice = await vscode.window.showInformationMessage(message, ...files.map(([label]) => label));
    const file = files.find(([label]) => label === choice);
    if (file) {
      const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(file[1]));
      await vscode.window.showTextDocument(doc, { preview: false });
    }
  }

  async runSmokeSim(): Promise<void> {
    const expected = this.context;
    const view = this.view;
    await this.enqueue(async () => {
      let payload: SmokeSimResult;
      try {
        payload = await this.withTapeoutSource(expected, (project, { outputDir, ...params }) =>
          project.rpc.request("project.runSmokeSim", params));
      } catch (error) {
        payload = {
          passed: false, exitCode: null, topModule: this.activeState?.topModule ?? "",
          cyclesRun: 0, clocksDriven: [], resetsDriven: [], outputsChecked: 0,
          summary: errorMessage(error), stdout: "", stderr: "", durationMs: 0,
        };
      }
      this.output.appendLine([payload.summary, payload.stdout, payload.stderr].filter(Boolean).join("\n"));
      if (view === this.view && (!expected || sameContext(expected, this.context))) {
        view.post({ type: "smokeSimResult", payload });
      }
    });
  }

  async configureBusTemplates(): Promise<void> {
    if (this.reportReadonly()) return;
    const project = this.requireActiveProject(this.activeProject?.uri.fsPath);
    const choice = await vscode.window.showQuickPick(
      [
        {
          label: "Insert Starter Custom Bus Template & Team Header",
          description: "Add CUSTOM_CMD bus template and team naming/header block to .chip.yaml",
          action: "starter" as const,
        },
        {
          label: "Open Spec YAML (.chip.yaml)",
          description: "Edit bus_templates and naming directly",
          action: "openYaml" as const,
        },
      ],
      { title: "Configure Custom Bus Templates & Team Naming" },
    );
    if (!choice) return;
    if (choice.action === "openYaml") {
      await this.openSpecYaml();
      return;
    }
    const current = await this.enqueue(async () => {
      const active = await this.syncProject(this.requireActiveProject(project.uri.fsPath));
      return active.rpc.request("project.getTeamConventions", {
        filePath: active.uri.fsPath,
        text: await this.readSpec(active),
      });
    });
    const starterTemplate: BusProtocolTemplate = {
      name: "CUSTOM_CMD",
      display_name: "Custom Command Bus",
      signal_class: "bus_ctrl",
      color_hex: "#0d9488",
      master_prefixes: ["m_cmd_"],
      slave_prefixes: ["s_cmd_"],
      min_match_members: 2,
      members: [
        { role: "valid", aliases: ["vld"], direction_from_master: "out", required: true, width_hint: 1 },
        { role: "ready", aliases: ["rdy"], direction_from_master: "in", required: true, width_hint: 1 },
        { role: "addr", aliases: ["address"], direction_from_master: "out", required: false, width_hint: 32 },
        { role: "data", aliases: ["wdata"], direction_from_master: "out", required: false, width_hint: 32 },
      ],
    };
    const busTemplates = current.busTemplates.some((tpl) => tpl.name.toLowerCase() === "custom_cmd")
      ? current.busTemplates
      : [...current.busTemplates, starterTemplate];
    const naming: NamingConvention = current.naming ?? {
      net_template: "{src_inst}_{src_port}",
      header_template: "Copyright (c) 2026 {company}\nAuthor: {author}\nModule: {top_name} ({hdl_lang})",
      author: "SoC Integration Team",
      company: "Your Silicon Team",
      indent_spaces: 2,
      port_align: true,
      signal_prefix: "",
    };
    await this.mutate("project.saveTeamConventions", { busTemplates, naming }, project.uri.fsPath);
    const openYaml = "Open Spec YAML";
    const next = await vscode.window.showInformationMessage(
      "Saved starter custom bus template and team naming conventions to .chip.yaml.",
      openYaml,
    );
    if (next === openYaml) await this.openSpecYaml();
  }

  async requestDiagramExport(format: DiagramFormat): Promise<void> {
    this.requireProject();
    await this.view.open();
    this.view.post({ type: "requestExportDiagram", format });
  }

  async openSearch(): Promise<void> {
    this.requireProject();
    await this.view.open();
    this.view.post({ type: "openSearch" });
  }

  async checkIpSyncDiff(request?: RequestContext): Promise<void> {
    await this.enqueue(async () => {
      this.assertContext(request?.ctx);
      const project = await this.syncProject(this.requireActiveProject(this.activeProject?.uri.fsPath));
      this.assertContext(request?.ctx);
      const diff = await project.rpc.request("project.syncDiff", this.doc(project));
      if (!request) await this.view.open();
      const ctx = request?.ctx ?? this.context;
      this.view.post({
        type: "syncDiffResult",
        ...(ctx && { ctx }),
        ...(request && { requestId: request.requestId }),
        diff,
      });
    });
  }

  private isInterfaceEndpoint(state: CanvasState | undefined, endpoint: string): boolean {
    return Boolean(state?.nodes.some((node) => node.busGroups.some((group) =>
      group.pins.some((pin) => pin.endpoint === endpoint && pin.signalKind === "sv_interface"))));
  }

  private async exportDiagram({ format, content, suggestedName }: Extract<HostMessage, { type: "exportDiagram" }>): Promise<void> {
    if (format !== "svg" && format !== "png") return;
    const project = this.requireProject();
    const name = basename(suggestedName?.replace(/\\/g, "/") ?? "") || this.activeState?.topModule || "schematic";
    const filename = name.toLowerCase().endsWith(`.${format}`) ? name : `${name}.${format}`;
    const title = format.toUpperCase();
    const destination = await vscode.window.showSaveDialog({
      title: `Export Schematic as ${title}`,
      defaultUri: vscode.Uri.file(join(dirname(this.activeProject?.uri.fsPath ?? project.uri.fsPath), filename)),
      filters: { [title]: [format] },
    });
    if (!destination) return;
    const bytes = format === "svg" ? Buffer.from(content, "utf8")
      : Buffer.from(content.replace(/^data:image\/png;base64,/i, ""), "base64");
    if (destination.scheme !== "file" || extname(destination.fsPath).toLowerCase() !== `.${format}`) {
      throw new Error(`Choose a local .${format} file.`);
    }
    await writeTextAtomically(destination.fsPath, bytes, undefined, undefined, true);
  }

  async applyQuickFix(request: QuickFixRequest): Promise<void> {
    this.assertContext(request.ctx);
    const active = this.activeState;
    const current = active?.drcFindings.some((finding) => finding.ruleId === request.finding.ruleId
      && finding.endpoint === request.finding.endpoint && finding.net === request.finding.net
      && !finding.waived && (!request.findingId || finding.id === request.findingId));
    if (!current || active?.yamlPath !== request.projectPath) throw new Error("The diagnostic belongs to an older canvas revision.");
    if (request.fix.action === "locate") {
      await this.view.open(false);
      const line = request.finding.verilogLine || this.findHighlightLine(request.finding.endpoint);
      if (line) this.setCursor("verilog", line);
      return;
    }
    if (this.reportReadonly()) return;
    let reason: string | undefined;
    if (request.fix.action === "waive") {
      reason = await vscode.window.showInputBox({
        title: "Add DRC Waiver",
        prompt: "Enter the reason for waiving this finding",
        validateInput: (input) => input.trim() ? undefined : "A waiver reason is required.",
      });
      if (!reason?.trim()) {
        return;
      }
    }
    await this.mutate("project.applyQuickFix", {
      action: request.fix.action,
      endpoint: request.fix.endpoint ?? request.finding.endpoint,
      ruleId: request.fix.ruleId ?? request.finding.ruleId,
      reason: reason?.trim(),
    }, request.projectPath, request.ctx);
  }

  async switchLanguage(language: Language = this.language === "en" ? "zh" : "en"): Promise<void> {
    await this.updateSetting("language", language);
  }

  async toggleTheme(theme: CanvasTheme = this.theme === "light" ? "dark" : "light"): Promise<void> {
    await this.updateSetting("theme", theme);
    this.publishTheme();
  }

  private async updateSetting<T>(key: string, value: T): Promise<void> {
    const configuration = this.configuration();
    const current = configuration.inspect<T>(key);
    const target = current?.workspaceFolderValue !== undefined ? vscode.ConfigurationTarget.WorkspaceFolder
      : current?.workspaceValue !== undefined ? vscode.ConfigurationTarget.Workspace
        : vscode.ConfigurationTarget.Global;
    await configuration.update(key, value, target);
  }

  async openSpecYaml(uri = this.activeProject?.uri): Promise<void> {
    if (!uri) return;
    const project = this.activeProject;
    const resource = project && project.mode !== "existing" && sameUri(uri, project.uri) ? project.yamlPreview : uri;
    if (resource) await vscode.window.showTextDocument(resource, { viewColumn: vscode.ViewColumn.One, preview: false });
  }

  async showWrapperPreview(): Promise<void> {
    const project = this.activeProject;
    const state = this.activeState;
    if (!project || !state) throw new Error("Open a Chip Composer canvas to preview its RTL wrapper.");
    if (originalPath(state, project)) return this.previewRtlChanges();
    await this.showVirtualRtl(project, state.wrapperPath, state.wrapperCode);
  }

  async openOriginalRtl(): Promise<void> {
    const project = this.activeProject;
    const state = this.activeState;
    if (!state) throw new Error("Open a Chip Composer canvas to view its RTL source.");
    const path = originalPath(state, project);
    if (path) {
      const line = originalRtlLine(state.sourceLineMap, ["top"], state.designHierarchy?.wrapperLine || 1);
      await this.reveal(vscode.Uri.file(path), line);
      return;
    }
    void vscode.window.showInformationMessage(this.language === "zh" ? "此项目没有原 RTL 源码，正在打开项目文件。"
      : "This project has no original RTL source. Opening its project file.");
    if (project && (project.mode === "existing" || project.yamlPreview)) await this.openSpecYaml(project.uri);
    else await this.showActiveRtl(false);
  }

  async applySurgicalPatch(): Promise<void> {
    const project = this.activeProject;
    const state = this.activeState;
    const path = originalPath(state, project);
    if (!project || !path || !state?.sourceHasChanges || this.editMode(project) === "readonly") return;
    const zh = this.language === "zh";
    const apply = zh ? "应用补丁" : "Apply Patch";
    const context = this.context;
    const text = await this.readSpec(project);
    const bytes = await readFile(path);
    const digest = contentDigest(bytes);
    const preview = await this.requestRtlPreview(project, "auto");
    if (!preview?.canApplyPatch || !preview.hasChanges) {
      throw new Error(preview?.reason || (zh ? "当前后端无法应用此 RTL 补丁。" : "The backend cannot apply this RTL patch."));
    }
    const normalize = (value: string) => value.replace(/^\uFEFF/, "").replace(/\r\n/g, "\n");
    if (normalize(bytes.toString("utf8")) !== normalize(preview.originalText)) {
      throw new Error(zh ? "原 RTL 已更新，请重新加载。" : "Original RTL changed. Reload the canvas.");
    }
    const choice = await vscode.window.showWarningMessage(
      zh ? `应用补丁到原 RTL？ ${basename(path)}` : `Apply patch to original RTL? ${basename(path)}`,
      { modal: true }, apply,
    );
    if (choice !== apply) return;
    await this.enqueue(async () => {
      this.assertContext(context);
      if (openDocument(vscode.Uri.file(path))?.isDirty || contentDigest(await readFile(path)) !== digest ||
        await this.readSpec(project) !== text) {
        throw new Error(zh ? "原 RTL 或项目已更新，请重新加载。" : "Original RTL or the project changed. Reload the canvas.");
      }
      try {
        const result = await project.rpc.request("project.applySurgicalPatch", {
          ...this.doc(project), text, expectedOriginalSha256: digest,
        });
        if (!result.ok) throw new Error(result.reason || (zh ? "无法应用 RTL 补丁。" : "The RTL patch could not be applied."));
        const saved = await readFile(path);
        if (contentDigest(saved) === result.newSha256) this.inputWatcher.suppress(path, saved);
        await this.syncProject(project, true);
      } catch (error) {
        if (!(error instanceof RpcError) || error.code !== -32601) throw error;
        void vscode.window.showInformationMessage(zh ? "当前后端不支持应用 RTL 补丁。" : "This backend does not support applying RTL patches.");
      }
    });
  }

  private async listGitRefs(): Promise<void> {
    const project = this.activeProject ?? this.project;
    if (!project) return;
    const ctx = this.context;
    const view = this.view;
    let gitRefs = project.state?.gitRefs ?? [];
    try {
      const result = await project.rpc.request("project.listGitRefs", { filePath: project.uri.fsPath });
      gitRefs = result?.gitRefs ?? gitRefs;
    } catch (error) {
      if (!(error instanceof RpcError) || error.code !== -32601) throw error;
    }
    if (view === this.view && sameContext(ctx, this.context)) this.view.post({ type: "gitRefs", gitRefs });
  }

  async previewRtlChanges(): Promise<void> {
    const project = this.activeProject;
    const state = this.activeState;
    if (!project || !state) throw new Error("Open a Chip Composer canvas to preview RTL changes.");
    const result = await this.requestRtlPreview(project, "auto");
    if (project !== this.activeProject || state !== this.activeState) return;
    const path = originalPath(state, project) || result?.originalRtlPath;
    if (!path) {
      await this.showVirtualRtl(project, result?.wrapperPath ?? state.wrapperPath, result?.proposedText ?? state.wrapperCode);
      return;
    }

    // On older backends only the snapshot's explicit patch modes can vouch for generated text.
    const reason = result ? !result.canApplyPatch && result.reason : state.patchFallbackReason;
    const hasChanges = result?.hasChanges ?? state.sourceHasChanges;
    const mode = result?.renderMode ?? state.rtlRenderMode;
    const zh = this.language === "zh";
    if (reason) {
      await vscode.window.showWarningMessage(zh ? `无法预览无损 RTL 补丁：${reason}` : `Cannot preview a lossless RTL patch: ${reason}`);
      return;
    }
    if (hasChanges === false || mode === "original_exact" || (hasChanges === undefined && await readFile(path, "utf8") === state.wrapperCode)) {
      void vscode.window.showInformationMessage(zh ? "当前无 RTL 修改，与原文件完全一致" : "No RTL edits — identical to original RTL");
      await this.reveal(vscode.Uri.file(path), originalRtlLine(state.sourceLineMap, ["top"], state.designHierarchy?.wrapperLine || 1));
      return;
    }
    if (hasChanges !== true || mode !== "surgical_patch" || result?.canApplyPatch === false) {
      await vscode.window.showWarningMessage(zh ? "当前后端无法提供无损 RTL 补丁预览。"
        : "The current backend cannot provide a lossless RTL patch preview.");
      return;
    }
    await stat(path);
    const patched = this.previews.update(project.id, this.previewFilename(path, ".patched"), result?.proposedText ?? state.wrapperCode);
    await vscode.commands.executeCommand("vscode.diff", vscode.Uri.file(path), patched,
      zh ? `${basename(path)} · RTL 修改补丁` : `${basename(path)} · RTL Changes`, { viewColumn: vscode.ViewColumn.One });
  }

  async regenerateCleanWrapperPreview(): Promise<void> {
    const project = this.activeProject;
    const state = this.activeState;
    if (!project || !state) throw new Error("Open a Chip Composer canvas to reconstruct its RTL wrapper.");
    if (state.partialImport) {
      const zh = this.language === "zh";
      const confirm = zh ? "重建预览" : "Regenerate Preview";
      const choice = await vscode.window.showWarningMessage(zh ? "纯封装重建将省略手写注释、always 块和胶合逻辑。"
        : "Clean wrapper reconstruction omits handwritten comments, always blocks, and glue logic.", { modal: true }, confirm);
      if (choice !== confirm || project !== this.activeProject || state !== this.activeState) return;
    }
    const result = await this.requestRtlPreview(project, "clean_wrapper");
    const wrapper = result ?? (originalPath(state, project) && project.yamlText
      ? (await project.rpc.request("project.load", this.doc(project))).state : state);
    if (project !== this.activeProject || state !== this.activeState) return;
    const path = originalPath(state, project) ?? wrapper.wrapperPath;
    await this.showVirtualRtl(project, this.previewFilename(path, ".clean-wrapper-preview"),
      "proposedText" in wrapper ? wrapper.proposedText : wrapper.wrapperCode);
  }

  private async requestRtlPreview(project: ActiveProject, mode: RtlPreviewMode): Promise<PreviewRtlChangesResult | undefined> {
    if (!project.yamlText) return undefined;
    try {
      return await project.rpc.request("project.previewRtlChanges", {
        ...this.doc(project), text: await this.readSpec(project), mode,
      }, rpcProjectTimeout);
    } catch (error) {
      if (!isMethodNotFound(error)) throw error;
    }
  }

  private previewFilename(path: string, suffix: string): string {
    const extension = extname(path);
    return `${basename(path, extension)}${suffix}${extension}`;
  }

  private async showVirtualRtl(project: ActiveProject, path: string, text: string): Promise<void> {
    const uri = this.previews.update(project.id, path, text);
    await vscode.window.showTextDocument(uri, { viewColumn: vscode.ViewColumn.One, preview: false });
  }

  async saveDraft(expectedContext = this.context): Promise<void> {
    const project = this.requireActiveProject(this.activeProject?.uri.fsPath);
    if (project.mode === "existing" || !project.yamlText) throw new Error("Open a serializable draft to save it as .chip.yaml.");
    const defaultPath = await nextAvailableProjectPath(dirname(project.uri.fsPath), this.requireState(project).topModule);
    const chosen = await vscode.window.showSaveDialog({
      title: "Save Draft as .chip.yaml",
      defaultUri: vscode.Uri.file(defaultPath),
      filters: { "Chip Composer YAML": ["yaml"] },
    });
    if (!chosen) return;
    const destination = normalizeSaveAsUri(chosen);
    await this.enqueue(async () => {
      this.assertContext(expectedContext);
      if (project !== this.activeProject || project.mode === "existing") throw new Error("The active draft changed.");
      const doc = this.doc(project);
      const originalRtl = originalPath(this.activeState, project);
      const { result, destination: path } = await saveDraftAs(destination, doc, (path) =>
        project.rpc.request("project.prepareSaveAs", { ...doc, destination: path,
          ...(originalRtl && { originalRtl }) }));
      const oldPath = project.uri.fsPath;
      project.uri = vscode.Uri.file(path);
      project.backendPath = path;
      project.mode = "existing";
      project.undo.length = 0;
      project.redo.length = 0;
      this.sessions.delete(oldPath);
      this.sessions.set(path, project);
      this.publish(project, this.validateState(project, result.state), result.yamlText, result);
      await this.showActiveRtl(true);
      void vscode.window.showInformationMessage(`Saved ${basename(path)}.`);
    });
  }

  async generateWrapper(): Promise<void> {
    const projectPath = this.activeProject?.uri.fsPath;
    await this.enqueue(async () => {
      if (!originalPath(this.activeState, this.activeProject) && this.reportReadonly()) return;
      const project = await this.syncProject(this.requireActiveProject(projectPath), true);
      if (project.mode !== "existing") throw new Error("Save the draft before generating an RTL file.");
      const state = this.requireState(project);
      if (originalPath(state, project)) {
        if (project.overlay || project.hasOverlayError || openDocument(project.uri)?.isDirty) {
          throw new Error("Save or revert the spec YAML before generating RTL.");
        }
        try {
          const result = await project.rpc.request("project.generateWrapper", {
            filePath: project.uri.fsPath, text: project.yamlText, mode: "auto",
          }, rpcProjectTimeout);
          void vscode.window.showInformationMessage(`Generated ${basename(result.outputPath)}.`);
        } catch (error) {
          // v3.4.3 rejects the mode parameter before its generator runs.
          if (!isMethodNotFound(error) && !(error instanceof RpcError && error.code === -32602
            && /unexpected keyword argument ['"]mode['"]/.test(error.message))) throw error;
          await this.previewRtlChanges();
        }
        return;
      }
      this.checkEditable(project, state);
      if (blocked(state)) throw new Error("Resolve blocking design findings before generating the RTL wrapper.");
      await this.checkWrapperTarget(project, state, project.inputPaths);
      if (project.managed) {
        await this.writeWrapper(project, state, project.managed);
      } else {
        await rejectExisting(state.wrapperPath);
        await writeTextAtomically(state.wrapperPath, state.wrapperCode, undefined, () => {
          this.checkSpecEditable(project);
          this.inputWatcher.suppress(state.wrapperPath, state.wrapperCode);
        });
        project.managed = await readOutput(state.wrapperPath);
      }
      void vscode.window.showInformationMessage(`Generated ${basename(state.wrapperPath)}.`);
    });
  }

  async runVerilator(expectedContext?: SessionContext): Promise<void> {
    const projectPath = this.activeProject?.uri.fsPath;
    await this.enqueue(async () => {
      this.assertContext(expectedContext);
      if (this.reportReadonly()) return;
      try {
        const project = await this.syncProject(this.requireActiveProject(projectPath));
        const result = await project.rpc.request("project.runVerilator", {
          filePath: project.uri.fsPath, text: project.yamlText,
        }, 150_000);
        this.output.appendLine([result.message, result.stderr].filter(Boolean).join("\n"));
        this.lintResult = {
          type: "verilatorResult", passed: result.passed, walltimeMs: result.walltimeMs, message: result.message,
          ...(this.context && { ctx: this.context }), ...(project.fingerprint && { fingerprint: project.fingerprint }),
        };
      } catch (error) {
        if (expectedContext) throw error;
        this.lintResult = { type: "verilatorResult", passed: false, message: errorMessage(error) };
      }
      this.view.post(this.lintResult);
      if (this.lintResult.passed) {
        void vscode.window.showInformationMessage(this.lintResult.message);
      } else {
        void vscode.window.showWarningMessage(this.lintResult.message, "Show Chip Composer Output").then((choice) => {
          if (choice) {
            this.output.show(true);
          }
        });
      }
    });
  }

  async moveHistory(from: "undo" | "redo", expectedContext = this.context): Promise<void> {
    const projectPath = this.activeProject?.uri.fsPath;
    await this.enqueue(async () => {
      this.assertContext(expectedContext);
      if (!this.project || this.reportReadonly()) return;
      const project = await this.syncProject(this.requireActiveProject(projectPath));
      this.assertContext(expectedContext);
      const target = project[from].at(-1);
      if (!target) return;
      const previous = this.snapshot(project);
      if (target.layoutOnly) this.checkSpecEditable(project);
      else this.checkEditable(project, this.requireState(project));
      const result = await project.rpc.request("project.updateText", {
        ...this.doc(project), text: target.yamlText,
      });
      await this.applyMutation(project, previous, {
        ...result, state: { ...result.state, wrapperCode: target.wrapperCode }, yamlText: target.yamlText,
      }, target.layoutOnly, () => {
        project[from].pop();
        this.pushHistory(project[from === "undo" ? "redo" : "undo"], { ...previous, layoutOnly: target.layoutOnly });
        project.originalWrapperText = target.originalWrapperText;
      });
    });
  }

  async revealRtl(path: string | vscode.Uri, line: number, wrapperLine?: number): Promise<void> {
    let uri = typeof path === "string" ? vscode.Uri.file(path) : path;
    if (/\.generated\.s?v$/i.test(uri.fsPath)) {
      const original = originalPath(this.activeState, this.activeProject);
      if (!original || /\.generated\.s?v$/i.test(original)) return;
      uri = vscode.Uri.file(original);
      line = wrapperLine ?? line;
    }
    await this.reveal(uri, line);
    if (!this.hierarchyPath.length && wrapperLine && wrapperLine > 0) {
      clearTimeout(this.cursorTimer);
      this.setCursor("verilog", wrapperLine);
    }
  }

  private enqueue<T>(operation: () => T | Promise<T>): Promise<T> {
    const result = this.pendingOperation.then(() => {
      if (this.disposed) {
        throw new Error("Chip Composer was disposed.");
      }
      return operation();
    });
    this.pendingOperation = result.catch(() => undefined);
    return result;
  }

  private runInBackground(operation: Promise<unknown>): void {
    void operation.catch((error) => {
      if (!this.disposed) {
        this.output.appendLine(errorMessage(error));
      }
    });
  }

  private requireProject(): ActiveProject {
    if (!this.project) {
      throw new Error("Open the Chip Composer project for this action.");
    }
    return this.project;
  }

  private requireActiveProject(expectedPath?: string): ActiveProject {
    const project = this.activeProject;
    if (!project || project.uri.fsPath !== expectedPath) {
      throw new Error("Open the matching Chip Composer canvas for this action.");
    }
    return project;
  }

  private reportReadonly(silent = false): boolean {
    if (this.activeViewMode === "editable" && this.editMode() !== "readonly") return false;
    if (!silent) void vscode.window.showInformationMessage("This RTL canvas is read-only. Save a serializable model as a separate project to continue.");
    return true;
  }

  private assertContext(expected?: SessionContext): void {
    if (expected && !sameContext(expected, this.context)) {
      throw new RpcError(-32010, "The canvas changed. Review the latest revision and retry.");
    }
  }

  private advanceRevision(): void {
    if (this.project) this.project.revision++;
    this.plans.clear();
    this.instancePreview = undefined;
  }

  private async resetClients(): Promise<void> {
    for (const rpc of this.clients.values()) rpc.dispose();
    this.clients.clear();
    for (const project of this.sessions.values()) {
      project.rpc = this.client(workspaceRoot(project.uri) ?? dirname(project.uri.fsPath), project.uri);
      for (const child of project.children?.values() ?? []) child.rpc = project.rpc;
    }
  }

  private doc(project: ActiveProject): Doc {
    return { filePath: project.uri.fsPath, text: this.snapshot(project).yamlText, bundleBuses: this.bundleBuses };
  }

  private readSpec(project: ActiveProject): Promise<string> {
    if (project.mode !== "existing") return Promise.resolve(project.yamlText ?? "");
    const document = openDocument(project.uri);
    return document?.isDirty ? Promise.resolve(document.getText()) : readFile(project.backendPath, "utf8");
  }

  private newProject(uri: vscode.Uri, backendPath: string, mode: SessionMode, rpc?: RpcClient): ActiveProject {
    return {
      uri, backendPath, mode, id: randomUUID(), revision: 0, lossless: true, undo: [], redo: [],
      rpc: rpc ?? this.client(workspaceRoot(uri) ?? dirname(uri.fsPath), uri),
    };
  }

  private activateProject(project: ActiveProject, standalone = false): void {
    if (standalone && !this.smartViews.has(project)) this.smartViews.set(project, this.createView());
    const view = this.smartViews.get(project) ?? this.primaryView;
    if (this.project === project && this.view === view) return;
    this.view = view;
    if (view === this.primaryView) this.primaryProject = project;
    this.project = project;
    this.sessions.set(project.uri.fsPath, project);
    this.subProjects = project.children ??= new Map();
    this.bundleBuses = this.configuration(project.uri).get<boolean>("bundleBuses", true);
    this.resetHierarchy();
    this.advanceRevision();
    this.diagnostics.clear();
    this.publishLanguage();
  }

  private async sync(uri: vscode.Uri): Promise<ActiveProject> {
    const project = await this.loadProject(uri);
    if (!project) throw new Error("Chip Composer could not load the project.");
    return project;
  }

  private async loadProject(
    uri: vscode.Uri, smart?: SmartSession, token?: vscode.CancellationToken, launch?: LaunchCommand,
  ): Promise<ActiveProject | undefined> {
    const existing = this.sessions.get(uri.fsPath);
    if (existing) {
      existing.originalRtl = originalPath(smart?.state, existing) || smart?.originalRtl;
      await this.syncProject(existing, Boolean(smart));
      if (token?.isCancellationRequested) return;
      if (existing !== this.project || smart && !this.smartViews.has(existing)) {
        if (launch) existing.rpc = this.client(workspaceRoot(uri) ?? dirname(uri.fsPath), uri, launch);
        this.activateProject(existing, Boolean(smart));
        this.publish(existing, this.requireState(existing), this.snapshot(existing).yamlText);
      }
      return existing;
    }
    const rpc = this.client(workspaceRoot(uri) ?? dirname(uri.fsPath), uri, launch);
    const project = this.newProject(uri, await realpath(uri.fsPath), "existing", rpc);
    const text = await readFile(project.backendPath, "utf8");
    project.originalRtl = smart?.originalRtl || savedOriginalRtl(text, project.backendPath);
    const bundleBuses = this.configuration(uri).get<boolean>("bundleBuses", true);
    const result = smart?.yamlText === text ? smart : await project.rpc.request("project.load", {
      filePath: uri.fsPath, text, bundleBuses,
    });
    const state = this.validateState(project, result.state, result.state.hierarchyContext);
    if (await readFile(project.backendPath, "utf8") !== text || await realpath(uri.fsPath) !== project.backendPath) {
      throw new Error("The project changed during loading. Try again.");
    }
    await this.captureOutput(project, state, result.inputPaths);
    if (token?.isCancellationRequested) return;
    this.activateProject(project, Boolean(smart));
    this.publish(project, state, text, result);
    if (openDocument(uri)?.isDirty) await this.syncProject(project);
    return project;
  }

  private async syncProject(project: ActiveProject, force = false, current?: () => boolean | Promise<boolean>): Promise<ActiveProject> {
    const { uri } = project;
    const owner = this.isCurrentProject(project) ? this.project : project;
    const revision = owner && this.inputWatcher.revision(owner.id);
    const isFresh = current ?? (() => !owner || this.inputWatcher.isCurrent(owner.id, revision ?? 0));
    const text = await this.readSpec(project);
    const dirty = project.mode === "existing" && Boolean(openDocument(uri)?.isDirty);
    if (!force && project.state && !project.overlay && !project.hasOverlayError && project.yamlText === text && !dirty) return project;
    if (!text && project.mode === "inspect") return project;
    try {
      const result = await project.rpc.request("project.updateText", { filePath: uri.fsPath, text, bundleBuses: this.bundleBuses });
      if (!await isFresh()) return project;
      const state = this.validateState(project, result.state);
      if (await this.readSpec(project) !== text || Boolean(openDocument(uri)?.isDirty) !== dirty) {
        throw new Error("The project changed during synchronization.");
      }
      if (!await isFresh()) return project;
      this.diagnostics.clearTextError(uri);
      project.hasOverlayError = false;
      if (dirty) {
        project.overlay = state;
        if (project === this.activeProject) {
          this.advanceRevision();
          this.publishCanvas(state);
        }
      } else {
        const previous = project.state && this.snapshot(project);
        if (previous && project.yamlText !== text) {
          this.pushHistory(project.undo, { ...previous, layoutOnly: false });
          project.redo.length = 0;
        }
        this.publish(project, state, text, result);
      }
    } catch (error) {
      if (openDocument(uri) && error instanceof RpcError) {
        const line = /^Line (\d+):/i.exec(error.message);
        project.hasOverlayError = true;
        this.diagnostics.showTextError(uri, error.message, line ? Number(line[1]) : 1);
        this.updateCanAdd();
      }
      throw error;
    }
    return project;
  }

  private validateState(project: ActiveProject, state: CanvasState,
    hierarchyContext = project === this.project ? state?.hierarchyContext : project.state?.hierarchyContext): CanvasState {
    if (state?.protocolVersion !== 2) {
      throw new Error("The Chip Composer backend must support canvas protocol version 2.");
    }
    const path = project.uri.fsPath;
    if (resolve(state.yamlPath) !== project.backendPath) {
      throw new Error("The Chip Composer backend returned state for a different project.");
    }
    const original = originalPath(state, project);
    const sourcePath = original && resolve(dirname(path), original);
    const previousSource = originalPath(project.state, project);
    return { ...state, hierarchyContext, yamlPath: path, wrapperPath: resolve(dirname(path), state.wrapperPath),
      ...(sourcePath && { originalRtlPath: sourcePath,
        sourceLineMap: state.sourceLineMap ?? (sourcePath === previousSource ? project.state?.sourceLineMap : undefined),
        partialImport: state.partialImport ?? (sourcePath === previousSource ? project.state?.partialImport : undefined)
          ?? (project.mode === "inspect" && !project.lossless ? true : undefined),
      }),
    };
  }

  private resetCanvasCursor(): void {
    clearTimeout(this.cursorTimer);
    this.cursor = undefined;
    this.lintResult = undefined;
  }

  private resetHierarchy(): void {
    this.hierarchyPath = [];
    this.activeViewMode = "editable";
    this.activeSubSpecPath = undefined;
    this.activeRtlPath = undefined;
    this.inspectedState = undefined;
    this.inspectedInputPaths = undefined;
    this.inspectedYamlText = undefined;
    this.resetCanvasCursor();
  }

  private publish(project: ActiveProject, state: CanvasState, yamlText: string, result?: Partial<ProjectResult>): void {
    project.state = state;
    project.originalRtl = originalPath(state, project);
    project.yamlText = yamlText;
    project.overlay = undefined;
    if (result?.fingerprint !== undefined) project.fingerprint = result.fingerprint;
    if (result?.inputPaths !== undefined) project.inputPaths = result.inputPaths;
    if (result?.lossless !== undefined) project.lossless = result.lossless;
    if (result) project.editMode = result.editMode;
    if (result?.issues !== undefined) state.issues = result.issues;
    if (project === this.activeProject) {
      this.advanceRevision();
      this.publishCanvas(state);
    }
  }

  private publishCanvas(state: CanvasState): void {
    const project = this.activeProject;
    const originalRtlPath = originalPath(state, project);
    this.activeRtlPath = originalRtlPath || (project ? state.wrapperPath : this.activeRtlPath);
    if (project) {
      project.previewUri = this.previews.update(project.id, state.wrapperPath, state.wrapperCode);
      if (project.mode !== "existing" && project.yamlText) {
        project.yamlPreview = this.previews.update(project.id, project.uri.fsPath, project.yamlText);
      }
    }
    const ctx = this.context;
    this.tree.setProject(state.ipTree, state.yamlPath, state.designHierarchy, ctx, {
      originalRtlPath, sourceLineMap: state.sourceLineMap,
      issues: state.issues, editable: this.editable(project),
    });
    this.updateDiagnostics(state);
    const topModule = this.project?.state?.topModule;
    const title = [topModule, ...this.hierarchyPath].filter(Boolean).join(" › ");
    this.view.setTitle(title ? `Chip Composer — ${title}` : "Chip Composer");
    const root = this.project;
    if (root) this.inputWatcher.track(root.id, this.watchedPaths(root));
    this.postState();
    this.updateCanAdd();
  }

  private updateDiagnostics(state: CanvasState): void {
    const project = this.activeProject;
    const preview = project && !originalPath(state, project) && (project.mode === "draft" || !project.originalWrapperText && !project.managed)
      ? project.previewUri : undefined;
    this.diagnostics.update(state, this.context, {
      wrapperUri: preview ?? (this.activeRtlPath ? vscode.Uri.file(this.activeRtlPath) : undefined),
      yamlUri: project?.mode !== "existing" ? project?.yamlPreview : undefined,
      editable: this.editable(project),
    });
  }

  private postState(): void {
    const state = this.activeState;
    const ctx = this.context;
    if (!state || !ctx) return;
    const project = this.activeProject;
    this.view.post({
      type: "state", state, ctx, language: this.language, bundleBuses: this.bundleBuses, theme: this.theme,
      mode: project?.mode ?? "inspect", lossless: project?.lossless ?? false,
      editMode: this.editMode(project), canSaveDraft: Boolean(project?.yamlText), rtlChanged: Boolean(this.project?.rtlChanged),
      dirty: Boolean(project && (project.mode === "draft" || project.overlay)),
      canUndo: this.editable(project) && Boolean(project?.undo.length),
      canRedo: this.editable(project) && Boolean(project?.redo.length),
      ...(project?.fingerprint && { fingerprint: project.fingerprint }),
    });
  }

  private postSnapshot(): void {
    this.postState();
    if (this.cursor) this.view.post(this.cursor);
    if (this.lintResult) this.view.post(this.lintResult);
  }

  private async applyMutation(
    project: ActiveProject,
    previous: ProjectSnapshot,
    result: ProjectResult,
    layoutOnly: boolean,
    onChanged: () => void,
    fromWrapper = false,
  ): Promise<void> {
    const state = this.validateState(project, result.state);
    if (layoutOnly) {
      state.wrapperCode = previous.wrapperCode;
      state.wrapperPath = this.requireState(project).wrapperPath;
    }
    if (result.issues) state.issues = result.issues;
    const managed = !originalPath(state, project) && !layoutOnly && !fromWrapper && project.mode === "existing" && project.lossless
      && result.lossless !== false && !blocked(state) && state.wrapperPath === project.managed?.path
      ? project.managed : undefined;
    if (managed) {
      await this.checkWrapperTarget(project, state, result.inputPaths ?? project.inputPaths);
      await assertManagedOutput(managed);
    }
    const spec = project.mode === "existing" ? await readOutput(project.backendPath) : undefined;
    const yamlText = spec ? await this.persistSpec(project, spec, previous.yamlText, result.yamlText) : result.yamlText;
    const changed = yamlText !== previous.yamlText || state.wrapperCode !== previous.wrapperCode;
    try {
      if (managed && changed) await this.writeWrapper(project, state, managed);
    } catch (error) {
      if (spec && yamlText !== previous.yamlText) {
        try {
          await writeTextAtomically(spec.path, previous.yamlText, yamlText, () => this.checkSpecEditable(project));
        } catch (rollbackError) {
          throw new Error(`${errorMessage(error)} Could not restore the spec: ${errorMessage(rollbackError)}`);
        }
      }
      throw error;
    }
    if (changed) onChanged();
    this.publish(project, state, yamlText, result);
    if (changed && project.mode === "draft" && project.originalRtl && !fromWrapper
      && !vscode.workspace.textDocuments.some((document) => project.previewUri && sameUri(document.uri, project.previewUri))) {
      await this.showActiveRtl(true).catch((error) => this.output.appendLine(errorMessage(error)));
    }
  }

  private requireState(project: ActiveProject): CanvasState {
    if (!project.state) throw new Error("Load the Chip Composer project first.");
    return project.state;
  }

  private snapshot(project: ActiveProject): ProjectSnapshot {
    const state = this.requireState(project);
    if (project.yamlText === undefined) throw new Error("Load the Chip Composer project first.");
    return { yamlText: project.yamlText, wrapperCode: state.wrapperCode, originalWrapperText: project.originalWrapperText };
  }

  private checkEditable(project: ActiveProject, state: CanvasState): void {
    this.checkSpecEditable(project);
    if (project.pendingWrapperSave || (project.mode === "existing" && openDocument(vscode.Uri.file(state.wrapperPath))?.isDirty)) {
      throw new Error("Save or revert the RTL wrapper before editing the canvas.");
    }
  }

  private checkSpecEditable(project: ActiveProject): void {
    if (this.editMode(project) === "readonly") throw new Error("This canvas is read-only.");
    if (project.mode === "existing" && (project.hasOverlayError || openDocument(project.uri)?.isDirty)) {
      throw new Error("Save or revert the spec YAML before editing the canvas.");
    }
  }

  private async persistSpec(project: ActiveProject, spec: ManagedOutput, previous: string, revised: string): Promise<string> {
    this.checkSpecEditable(project);
    if (spec.text !== previous || await realpath(project.uri.fsPath) !== project.backendPath) {
      throw new Error("The spec YAML changed on disk. Retry the workbench action.");
    }
    const text = previous.includes("\r\n") ? revised.replace(/\r?\n/g, "\r\n") : revised;
    if (text !== previous) {
      await writeTextAtomically(spec.path, text, previous, async () => {
        await assertManagedOutput(spec);
        this.checkSpecEditable(project);
      });
    }
    return text;
  }

  private async checkWrapperTarget(project: ActiveProject, state: CanvasState, inputPaths?: string[]): Promise<void> {
    const path = state.wrapperPath;
    const base = dirname(state.yamlPath);
    if (!/\.(?:v|sv)$/i.test(path) || path === project.backendPath || await realpath(dirname(path)) !== dirname(path)) {
      throw new Error("Choose a separate local RTL output for the wrapper.");
    }
    const sources = new Set(inputPaths ?? []);
    const original = originalPath(state, project);
    if (original) sources.add(original);
    function collect(nodes: HierarchyNode[]): void {
      for (const node of nodes) {
        if (node.sourceFile) sources.add(node.sourceFile);
        collect(node.children);
      }
    }
    for (const node of state.nodes) if (node.sourceFile) sources.add(node.sourceFile);
    for (const ip of state.ipTree) {
      if (ip.sourcePath) sources.add(ip.sourcePath);
      collect(ip.hierarchy ?? []);
    }
    for (const instance of state.designHierarchy?.instances ?? []) {
      if (instance.sourceFile) sources.add(instance.sourceFile);
      collect(instance.children);
    }
    for (const source of sources) {
      const absolute = resolve(base, source);
      if (absolute === path || await realpath(absolute).catch(() => absolute) === path) {
        throw new Error("Wrapper output would overwrite a project input. Choose a separate output path.");
      }
    }
  }

  private async captureOutput(project: ActiveProject, state: CanvasState, inputPaths?: string[]): Promise<void> {
    if (originalPath(state, project)) return;
    try {
      const output = await readOutput(state.wrapperPath);
      project.originalWrapperText = output.text;
      if (inputPaths && output.text.replace(/\r\n/g, "\n") === state.wrapperCode.replace(/\r\n/g, "\n")) {
        await this.checkWrapperTarget(project, state, inputPaths);
        project.managed = output;
      }
    } catch (error) {
      if (!isMissing(error)) this.output.appendLine(errorMessage(error));
    }
  }

  private async showActiveRtl(preserveFocus: boolean): Promise<void> {
    const path = this.activeRtlPath;
    if (!path) return;
    const editor = await this.showRtl(path, preserveFocus, this.activeProject, this.activeState);
    this.publishRtlCursor(editor);
  }

  private async rtlUri(path: string, project?: ActiveProject, state?: CanvasState): Promise<vscode.Uri> {
    if (project && state?.wrapperPath === path && originalPath(state, project) !== path) {
      const exists = project.mode !== "draft" && await stat(path).then((info) => info.isFile(), (error: unknown) => {
        if (isMissing(error)) return false;
        throw error;
      });
      if (!exists) return project.previewUri = this.previews.update(project.id, path, state.wrapperCode);
    }
    return vscode.Uri.file(path);
  }

  private async showRtl(path: string, preserveFocus: boolean, project?: ActiveProject, state?: CanvasState): Promise<vscode.TextEditor> {
    return vscode.window.showTextDocument(await this.rtlUri(path, project, state), {
      viewColumn: vscode.ViewColumn.One, preview: false, preserveFocus,
    });
  }

  private publishRtlCursor(editor: vscode.TextEditor): void {
    clearTimeout(this.cursorTimer);
    this.setCursor("verilog", editor.selection.active.line + 1);
  }

  private async writeWrapper(project: ActiveProject, state: CanvasState, expected: ManagedOutput): Promise<void> {
    const text = expected.text.includes("\r\n") ? state.wrapperCode.replace(/\r?\n/g, "\r\n") : state.wrapperCode;
    const validate = async () => {
      await assertManagedOutput(expected);
      this.checkEditable(project, state);
    };
    await validate();
    if (text !== expected.text) {
      await writeTextAtomically(expected.path, text, expected.text, async () => {
        await validate();
        this.inputWatcher.suppress(expected.path, text);
      });
      project.managed = await readOutput(expected.path);
      if (project.managed.text !== text) project.managed = undefined;
    }
    project.originalWrapperText = text;
  }

  private documentChanged(event: vscode.TextDocumentChangeEvent): void {
    const { document } = event;
    if (!event.contentChanges.length) return;
    const project = [this.activeProject, this.project].find((candidate) => candidate?.mode === "existing"
      && (sameUri(document.uri, candidate.uri) || document.uri.fsPath === candidate.state?.wrapperPath));
    if (!project) return;
    this.updateCanAdd();
    if (!sameUri(document.uri, project.uri)) return;
    clearTimeout(this.textTimers.get(project));
    const timer = setTimeout(() => {
      this.textTimers.delete(project);
      this.runInBackground(this.enqueue(async () => {
        if (this.isCurrentProject(project) && !document.isClosed) await this.syncProject(project);
      }));
    }, 250);
    this.textTimers.set(project, timer);
  }

  private documentSaved(document: vscode.TextDocument): void {
    if (document.uri.scheme !== "file") return;
    const project = [this.activeProject, this.project].find((candidate) => candidate?.mode === "existing"
      && (sameUri(document.uri, candidate.uri) || document.uri.fsPath === candidate.state?.wrapperPath));
    if (!project) return;
    if (document.uri.fsPath === project.state?.wrapperPath) {
      if (originalPath(project.state, project)) return;
      if (project.managed?.text === document.getText() || project.originalWrapperText === document.getText()) return;
      const save = { path: document.uri.fsPath, text: document.getText() };
      this.inputWatcher.suppress(save.path, save.text);
      project.pendingWrapperSave = save;
      project.wrapperSyncStatus = "pending";
      project.managed = undefined;
      this.updateCanAdd();
      this.runInBackground(this.enqueue(() => this.syncFromWrapper(project, save)));
      return;
    }
    clearTimeout(this.textTimers.get(project));
    this.textTimers.delete(project);
    this.runInBackground(this.enqueue(async () => {
      if (!this.isCurrentProject(project) || document.isDirty) return;
      await this.syncProject(project);
      const state = this.requireState(project);
      const managed = project.managed;
      if (!originalPath(state, project) && managed && managed.path === state.wrapperPath && project.lossless && !blocked(state)
        && this.configuration(project.uri).get("autoGenerateWrapper", true)) {
        await this.checkWrapperTarget(project, state, project.inputPaths);
        await this.writeWrapper(project, state, managed);
      }
      if (this.activeProject === project && this.configuration(project.uri).get("autoVerilatorOnSave", false)) {
        this.runInBackground(this.runVerilator());
      }
    }));
  }

  private isCurrentProject(project: ActiveProject): boolean {
    return project === this.project || project === this.subProjects.get(project.uri.fsPath);
  }

  private async syncFromWrapper(project: ActiveProject, save: NonNullable<ActiveProject["pendingWrapperSave"]>): Promise<void> {
    const current = () => this.isCurrentProject(project) && project.pendingWrapperSave === save
      && project.state?.wrapperPath === save.path;
    try {
      if (!current() || !project.lossless) return;
      const previous = this.snapshot(project);
      const spec = await readOutput(project.backendPath);
      if (spec.text !== previous.yamlText || openDocument(project.uri)?.isDirty) {
        throw new RpcError(-32012, "The project YAML also changed. Save it and retry the RTL sync.");
      }
      const result = await project.rpc.request("project.syncFromWrapper", { ...this.doc(project), wrapperText: save.text });
      if (!current()) return;
      if (await readFile(save.path, "utf8") !== save.text) throw new RpcError(-32012, "The wrapper changed again during synchronization.");
      if (result.lossless === false) throw new Error("The saved RTL cannot be mapped losslessly.");
      await this.applyMutation(project, previous, result, false, () => {
        this.pushHistory(project.undo, { ...previous, layoutOnly: false });
        project.redo.length = 0;
      }, true);
      project.originalWrapperText = save.text;
      project.wrapperSyncStatus = undefined;
      if (this.activeProject === project && this.configuration(project.uri).get("autoVerilatorOnSave", false)) {
        this.runInBackground(this.runVerilator());
      }
    } catch (error) {
      if (!current()) return;
      project.wrapperSyncStatus = error instanceof RpcError && error.code === -32012 ? "conflict" : "failed";
      this.output.appendLine(`Could not sync ${basename(save.path)} to the canvas. ${errorMessage(error)}`);
      vscode.window.setStatusBarMessage("Check the Chip Composer output, then fix and save the wrapper again.", 8000);
    } finally {
      if (project.pendingWrapperSave === save) {
        project.pendingWrapperSave = undefined;
        if (project.wrapperSyncStatus === "pending") project.wrapperSyncStatus = undefined;
        if (this.activeProject === project) this.publishCanvas(this.activeState ?? this.requireState(project));
      }
    }
  }

  private selectionChanged(editor: vscode.TextEditor): void {
    const uri = editor.document.uri;
    const project = this.activeProject;
    const kind = (project && (sameUri(uri, project.uri) || (project.yamlPreview && sameUri(uri, project.yamlPreview)))) ? "yaml"
      : uri.fsPath === this.activeRtlPath || (project?.previewUri && sameUri(uri, project.previewUri)) ? "verilog" : undefined;
    if (!kind) {
      return;
    }
    clearTimeout(this.cursorTimer);
    const line = editor.selection.active.line + 1;
    this.cursorTimer = setTimeout(() => {
      if (project === this.activeProject) {
        this.setCursor(kind, line);
      }
    }, 40);
  }

  private setCursor(fileKind: FileKind, line: number): void {
    this.cursor = { type: "cursorChanged", fileKind, line };
    this.view.post(this.cursor);
  }

  private async reveal(uri: vscode.Uri, line: number, preserveFocus = false): Promise<void> {
    if (!Number.isInteger(line) || line < 1) {
      return;
    }
    const project = [this.activeProject, this.project].find((candidate) => candidate?.state?.wrapperPath === uri.fsPath);
    const resource = project?.state && originalPath(this.activeState, this.activeProject) !== uri.fsPath
      ? await this.rtlUri(uri.fsPath, project, project.state) : uri;
    const document = await vscode.workspace.openTextDocument(resource);
    const row = document.lineAt(Math.min(line - 1, document.lineCount - 1));
    const position = row.range.start;
    const selection = new vscode.Selection(position, position);
    const editor = await vscode.window.showTextDocument(document, {
      viewColumn: vscode.ViewColumn.One, selection, preview: false, preserveFocus,
    });
    editor.revealRange(row.range, vscode.TextEditorRevealType.InCenter);
    clearTimeout(this.highlightTimers.get(editor));
    editor.setDecorations(this.decoration, [row.range]);
    this.highlightTimers.set(editor, setTimeout(() => {
      editor.setDecorations(this.decoration, []);
      this.highlightTimers.delete(editor);
    }, 900));
    this.selectionChanged(editor);
  }

  private findHighlightLine(endpoint: string): number | undefined {
    const state = this.activeState;
    const edge = state?.edges.find((candidate) => candidate.sourceEndpoint === endpoint || candidate.targetEndpoint === endpoint);
    const pin = state?.nodes.flatMap((node) => node.busGroups.flatMap((group) => group.pins)).find((item) => item.endpoint === endpoint);
    return edge?.verilogLine || pin?.verilogLine || undefined;
  }

  private receive(message: HostMessage): void {
    const request = this.requestContext(message);
    const reply = (ok: boolean, issues: Issue[], applied?: number) => {
      const ctx = this.context;
      if (!request || !ctx || request.ctx.sessionId !== ctx.sessionId) return;
      this.view.post({ type: "operationResult", ctx, requestId: request.requestId, ok, issues,
        ...(applied !== undefined && { applied }) });
    };
    void this.handleMessage(message).then((result) => {
      reply(true, result?.issues ?? [], result?.applied);
    }, (error) => {
      this.output.appendLine(errorMessage(error));
      if (request) {
        if (request.ctx.sessionId === this.context?.sessionId) {
          this.postState();
          reply(false, issueFor(error));
        }
        if (message.type === "saveDraft") {
          void vscode.window.showErrorMessage(errorMessage(error));
        }
      } else {
        void vscode.window.showErrorMessage(errorMessage(error));
      }
    });
  }

  private requestContext(message: HostMessage): RequestContext | undefined {
    if (!message || !("ctx" in message) || !message.ctx || typeof message.ctx.sessionId !== "string"
      || !Number.isInteger(message.ctx.revision) || !Array.isArray(message.ctx.instancePath)
      || !message.ctx.instancePath.every((part) => typeof part === "string")
      || typeof message.requestId !== "string" || !message.requestId) return;
    return { ctx: message.ctx, requestId: message.requestId };
  }

  private async withVersionedProject<T>(
    request: RequestContext, operation: (project: ActiveProject) => Promise<T>,
  ): Promise<T> {
    return this.enqueue(async () => {
      this.assertContext(request.ctx);
      const project = await this.syncProject(this.requireActiveProject(this.activeProject?.uri.fsPath));
      this.assertContext(request.ctx);
      this.checkEditable(project, this.requireState(project));
      return operation(project);
    });
  }

  private async planStitch(request: RequestContext, scope: Scope): Promise<{ issues: Issue[] }> {
    return this.withVersionedProject(request, async (project) => {
      const plan = await project.rpc.request("project.planStitch", { ...this.doc(project), scope });
      if (this.plans.size >= 20) this.plans.delete(this.plans.keys().next().value!);
      this.plans.set(plan.planId, { ctx: request.ctx, scope, plan });
      this.view.post({ type: "stitchPlan", ...request, plan });
      return { issues: plan.issues };
    });
  }

  private async applyStitch(request: RequestContext, planId: string, selected: Choice[]): Promise<{ applied: number; issues: Issue[] }> {
    return this.withVersionedProject(request, async (project) => {
      const stored = this.plans.get(planId);
      if (!stored || !sameContext(stored.ctx, request.ctx)) throw new RpcError(-32010, "The stitch plan is stale. Plan the connections again.");
      if (!selected.length) return { applied: 0, issues: [] };
      const previous = this.snapshot(project);
      const result = await project.rpc.request("project.applyStitch", {
        ...this.doc(project), scope: stored.scope, fingerprint: stored.plan.fingerprint, planId, selected,
      });
      if (result.applied > 0) await this.commitEdit(project, previous, result);
      return { applied: result.applied, issues: result.issues };
    });
  }

  private async previewInstance(
    request: RequestContext, instanceName: string, newName: string | undefined, params: Record<string, string>,
  ): Promise<{ issues: Issue[] }> {
    return this.withVersionedProject(request, async (project) => {
      this.instancePreview = undefined;
      const changes = { instanceName, newName, params };
      const base = await project.rpc.request("project.load", this.doc(project));
      if (!base.fingerprint) throw new Error("Instance previews require a backend with snapshot fingerprints.");
      const result = await project.rpc.request("project.previewInstance", { ...this.doc(project), ...changes });
      const node = result.state.nodes.find((item) => item.id === (newName ?? instanceName));
      this.instancePreview = { ctx: request.ctx, params: changes, baseFingerprint: base.fingerprint, result };
      this.view.post({ type: "instancePreview", ...request,
        parameters: node?.parameters ?? [], affectedConnIds: result.affectedConnIds, issues: result.issues });
      return { issues: result.issues };
    });
  }

  private async editP0Feature(
    message: Extract<HostMessage, { type: "insertSynchronizer" | "updateBitSlice" }>,
    expectedPath: string | undefined, ctx?: SessionContext,
  ): Promise<{ issues: Issue[] }> {
    return this.enqueue(async () => {
      this.assertContext(ctx);
      if (this.reportReadonly(!ctx)) throw new Error("The canvas is read-only.");
      const project = await this.syncProject(this.requireActiveProject(expectedPath));
      this.assertContext(ctx);
      const previous = this.snapshot(project);
      this.checkEditable(project, this.requireState(project));
      if (project.mode === "inspect") await this.validateFork(project);
      const saveToDisk = project.mode === "existing";
      if (saveToDisk && await realpath(project.uri.fsPath) !== project.backendPath) {
        throw new Error("The spec YAML moved. Reopen the project before editing.");
      }
      const doc = { ...this.doc(project), saveToDisk };
      const result = message.type === "insertSynchronizer"
        ? await project.rpc.request("project.insertSynchronizer", { ...message.payload, ...doc })
        : await project.rpc.request("project.updateBitSlice", { ...message.payload, ...doc });
      if (saveToDisk) {
        const state = this.validateState(project, result.canvasState);
        if (result.yamlText !== previous.yamlText) {
          this.pushHistory(project.undo, { ...previous, layoutOnly: false });
          project.redo.length = 0;
        }
        await this.refreshPublishedEdit(project, state, result);
      } else {
        await this.commitEdit(project, previous, { ...result, state: result.canvasState });
      }
      return { issues: result.issues ?? [] };
    });
  }

  private async refreshPublishedEdit(project: ActiveProject, state: CanvasState, result: ProjectResult): Promise<void> {
    project.managed = undefined;
    await this.captureOutput(project, state, result.inputPaths);
    this.publish(project, state, result.yamlText, result);
    await this.showActiveRtl(true).catch((error) => this.output.appendLine(errorMessage(error)));
  }

  private async traceCrossHierarchy(message: Extract<HostMessage, { type: "traceCrossHierarchy" }>, request?: RequestContext) {
    await this.enqueue(async () => {
      this.assertContext(request?.ctx);
      const root = this.requireProject();
      const text = await this.readSpec(root);
      const { trace } = await root.rpc.request("project.traceCrossHierarchy", {
        ...this.doc(root), levelPath: this.hierarchyPath, ...message.payload, text,
      });
      this.assertContext(request?.ctx);
      if (await this.readSpec(root) !== text) throw new Error("The project changed while tracing the signal. Try again.");
      this.view.post({ type: "crossHierarchyTraceResult", payload: trace, ...request });
    });
  }

  private async bubbleUpToTop(message: Extract<HostMessage, { type: "bubbleUpToTop" }>, request?: RequestContext) {
    await this.enqueue(async () => {
      this.assertContext(request?.ctx);
      const root = this.requireProject();
      const { instancePath, dryRun } = message.payload;
      if (instancePath.length !== this.hierarchyPath.length + 1 ||
        this.hierarchyPath.some((step, index) => step !== instancePath[index])) {
        throw new Error("Select a port in the current hierarchy level.");
      }
      const saveToDisk = root.mode === "existing";
      this.checkEditable(root, this.requireState(root));
      if (this.activeProject && this.activeProject !== root) this.checkEditable(this.activeProject, this.requireState(this.activeProject));
      const previous = this.snapshot(root);
      if (await this.readSpec(root) !== previous.yamlText) throw new Error("The root manifest changed. Refresh the canvas and retry.");
      if (root.mode === "inspect") await this.validateFork(root);
      const params = { ...message.payload, ...this.doc(root), saveToDisk };
      const check = saveToDisk || dryRun ? await root.rpc.request("project.bubbleUpToTop", { ...params, dryRun: true }) : undefined;
      if (check?.result.conflicts.length || dryRun) {
        this.view.post({ type: "bubbleUpResult", ...request, payload: {
          ok: !check?.result.conflicts.length, topPortName: check?.result.topPortName,
          error: check?.result.conflicts.join(" · ") || undefined,
        } });
        return;
      }
      const affected = new Set(check?.result.modifiedFiles);
      for (const document of vscode.workspace.textDocuments) {
        if (document.isDirty && document.uri.scheme === "file" &&
          affected.has(await realpath(document.uri.fsPath).catch(() => document.uri.fsPath))) {
          throw new Error("Save or revert the affected YAML and RTL documents before exposing the port.");
        }
      }
      this.assertContext(request?.ctx);
      const response = await root.rpc.request("project.bubbleUpToTop", params);
      const { applied, topPortName, conflicts, modifiedFiles } = response.result;
      if (applied && saveToDisk && modifiedFiles.length) {
        if (instancePath.length > 1) {
          root.undo.length = root.redo.length = 0;
          this.subProjects.clear();
        } else {
          this.pushHistory(root.undo, { ...previous, layoutOnly: false });
          root.redo.length = 0;
        }
        this.resetHierarchy();
        await this.refreshPublishedEdit(root, this.validateState(root, response.canvasState), response);
      } else if (applied && !saveToDisk) {
        await this.commitEdit(root, previous, { ...response, state: response.canvasState });
      }
      this.view.post({ type: "bubbleUpResult", ...request, ...(request && this.context && { ctx: this.context }),
        payload: { ok: applied, topPortName, error: conflicts.join(" · ") || undefined } });
      if (applied) void vscode.window.showInformationMessage(this.language === "zh"
        ? `端口 ${topPortName} 已提升至顶层。` : `Exposed ${topPortName} at the chip top.`);
    });
  }

  private async broadcastDft(
    message: Extract<HostMessage, { type: "broadcastDft" }>,
    expectedPath: string | undefined, ctx?: SessionContext,
  ): Promise<{ applied?: number; issues: Issue[] }> {
    return this.enqueue(async () => {
      this.assertContext(ctx);
      if (this.reportReadonly(!ctx)) throw new Error("The canvas is read-only.");
      const project = await this.syncProject(this.requireActiveProject(expectedPath));
      this.assertContext(ctx);
      const previous = this.snapshot(project);
      this.checkEditable(project, this.requireState(project));
      if (project.mode === "inspect") await this.validateFork(project);
      const saveToDisk = project.mode === "existing";
      if (saveToDisk && await realpath(project.uri.fsPath) !== project.backendPath) {
        throw new Error("The spec YAML moved. Reopen the project before editing.");
      }
      const doc = { ...this.doc(project), saveToDisk };
      const response = await project.rpc.request("project.broadcastDft", { ...message.payload, ...doc });
      const { applied, top_port_name: topPortName, connected_pins: connectedPins } = response.result;
      if (applied) {
        if (saveToDisk) {
          const state = this.validateState(project, response.canvasState);
          if (response.yamlText !== previous.yamlText) {
            this.pushHistory(project.undo, { ...previous, layoutOnly: false });
            project.redo.length = 0;
          }
          await this.refreshPublishedEdit(project, state, response);
        } else {
          await this.commitEdit(project, previous, { ...response, state: response.canvasState });
        }
        const count = connectedPins.length;
        void vscode.window.showInformationMessage(this.language === "zh"
          ? `已将 DFT 信号 ${topPortName} 广播至 ${count} 个引脚。`
          : `Broadcast DFT signal ${topPortName} to ${count} pin(s).`);
      } else {
        void vscode.window.showInformationMessage(this.language === "zh"
          ? `未找到可广播的 ${message.payload.signalKind} 引脚。`
          : `No eligible ${message.payload.signalKind} pins to broadcast.`);
      }
      return { applied: connectedPins.length, issues: response.issues ?? [] };
    });
  }

  private async computeArchDiff(
    message: Extract<HostMessage, { type: "computeArchDiff" }>,
    request?: RequestContext,
  ): Promise<void> {
    await this.enqueue(async () => {
      this.assertContext(request?.ctx);
      const project = this.activeProject ?? this.project;
      if (!project) throw new Error("Load a Chip Composer project before comparing Git architecture revisions.");
      const gitRef = message.payload?.gitRef?.trim() || "HEAD";
      const text = project.mode === "existing" ? await this.readSpec(project) : project.yamlText;
      const payload = await project.rpc.request("project.computeArchDiff", {
        filePath: project.uri.fsPath,
        ...(text !== undefined ? { text } : {}),
        bundleBuses: this.bundleBuses,
        gitRef,
      });
      this.assertContext(request?.ctx);
      this.view.post({ type: "archDiffResult", payload, ...request });
    });
  }

  private async handleMessage(message: HostMessage): Promise<{ applied?: number; issues?: Issue[] } | undefined> {
    if (!message || typeof message.type !== "string") return;
    const state = this.activeState;
    const specPath = this.activeProject?.uri.fsPath;
    const request = this.requestContext(message);
    const ctx = request?.ctx;
    const versioned = !["ready", "cancelOpen", "toggleLanguage", "toggleTheme", "revealSource", "openOriginalRtl", "previewRtlChanges", "drillDown",
      "navigateBreadcrumb", "toggleBundle", "openYaml", "runVerilator", "exportDiagram", "exportReviewPack",
      "exportSdcUpf", "exportPadWrapper", "runSmokeSim", "applySurgicalPatch", "reloadRtl", "listGitRefs"].includes(message.type);
    if (this.viewVersions.get(this.view) === 1 && versioned && !request) throw new Error("Refresh the canvas to obtain the current session context.");
    this.assertContext(ctx);
    switch (message.type) {
      case "ready":
        this.viewVersions.set(this.view, message.api === 1 ? 1 : 0);
        this.updateCanAdd();
        this.postSnapshot();
        break;
      case "cancelOpen":
        this.cancelOpen?.(message.scanId);
        break;
      case "saveDraft":
        if (!request) throw new Error("Save As requires the active session and revision.");
        await this.saveDraft(ctx);
        break;
      case "quickAdd": {
        if (!request) throw new Error("Quick Add requires the active session and revision.");
        const moduleName = state?.ipTree.find((entry) => entry.id === message.packageId)?.topModule;
        if (!moduleName) throw new Error("This package has no selectable top in the active library.");
        return this.mutate("project.instantiateIp", { moduleName, packageId: message.packageId, position: message.position }, specPath, ctx);
      }
      case "planStitch":
        if (!request) throw new Error("Planning requires the active session and revision.");
        return this.planStitch(request, message.scope);
      case "applyStitch":
        if (!request) throw new Error("Applying a stitch plan requires the active session and revision.");
        return this.applyStitch(request, message.planId, message.selected);
      case "previewInstance":
        if (!request) throw new Error("Instance preview requires the active session and revision.");
        return this.previewInstance(request, message.instanceName, message.newName, message.params);
      case "revealSource": {
        if (!state) return;
        const base = dirname(state.yamlPath || this.requireProject().uri.fsPath);
        const explicitRtl = message.file === "rtl" && message.path ? resolve(base, message.path) : undefined;
        const original = originalPath(state, this.activeProject);
        const useOriginal = original && message.file !== "yaml" && (!explicitRtl || explicitRtl === state.wrapperPath || /\.generated\.s?v$/i.test(explicitRtl));
        const path = message.file === "yaml" ? specPath : useOriginal ? original : explicitRtl ?? this.activeRtlPath;
        if (path && (message.file === "yaml" || !/\.generated\.s?v$/i.test(path))) {
          const yamlPreview = message.file === "yaml" && this.activeProject?.mode !== "existing" ? this.activeProject?.yamlPreview : undefined;
          const line = useOriginal && message.key
            ? originalRtlLine(state.sourceLineMap, sourceKeys(state, message.key), message.line) : message.line;
          await this.reveal(yamlPreview ?? vscode.Uri.file(resolve(base, path)), line,
            message.preserveFocus === true || this.hierarchyPath.length > 0);
        }
        break;
      }
      case "reloadRtl":
        await this.refresh();
        break;
      case "listGitRefs":
        await this.listGitRefs();
        break;
      case "applySurgicalPatch":
        await this.applySurgicalPatch();
        break;
      case "openOriginalRtl":
        await this.openOriginalRtl();
        break;
      case "previewRtlChanges":
        await this.previewRtlChanges();
        break;
      case "drillDown":
        await this.enqueue(() => { this.assertContext(ctx); return this.drillInto([...this.hierarchyPath, message.instance]); });
        break;
      case "navigateBreadcrumb":
        await this.enqueue(() => { this.assertContext(ctx); return this.navigateBreadcrumb(message.depth); });
        break;
      case "promoteSubProject":
        if (!this.hierarchyPath.length && this.activeProject?.mode === "inspect" && !this.activeProject.lossless) {
          await this.saveDraft(ctx);
        } else {
          await this.enqueue(() => { this.assertContext(ctx); return this.promoteSubProject(); });
        }
        break;
      case "requestSyncDiff":
        await this.checkIpSyncDiff(request);
        break;
      case "applySyncDiff":
        return this.mutate("project.applySyncDiff", {
          ...(message.acceptRenames !== undefined && { acceptRenames: message.acceptRenames }),
        }, specPath, ctx);
      case "saveRegions":
        return this.mutate("project.saveRegions", { regions: message.regions }, specPath, ctx);
      case "insertSynchronizer":
      case "updateBitSlice":
        return this.editP0Feature(message, specPath, ctx);
      case "traceCrossHierarchy":
        await this.traceCrossHierarchy(message, request);
        break;
      case "bubbleUpToTop":
        await this.bubbleUpToTop(message, request);
        break;
      case "broadcastDft":
        return this.broadcastDft(message, specPath, ctx);
      case "computeArchDiff":
        await this.computeArchDiff(message, request);
        break;
      case "connect": {
        const { type: _type, ctx: _ctx, requestId: _requestId, ...params } = message;
        if (!params.isBus && (this.isInterfaceEndpoint(state, params.source) || this.isInterfaceEndpoint(state, params.target))) {
          return this.mutate("project.connectInterface", {
            source: params.source,
            destination: params.target,
            ...(params.replaceExisting !== undefined && { replaceExisting: params.replaceExisting }),
          }, specPath, ctx);
        }
        return this.mutate("project.connect", params, specPath, ctx);
      }
      case "disconnect":
      case "promoteToTop":
      case "renameTopPort":
      case "removeTopPort":
      case "updateInstance":
      case "removeInstance":
      case "duplicateInstance":
      case "renameNet":
      case "saveLayout":
      case "clearLayout":
      case "connectBus":
      case "toggleInvert":
      case "setConcat": {
        const { type, ctx: _ctx, requestId: _requestId, ...params } = message;
        return this.mutate(`project.${type}`, params, specPath, ctx);
      }
      case "setTieOff":
        return this.mutate("project.setTieOff", { endpoint: message.endpoint, value: message.value }, specPath, ctx);
      case "setFloating":
        return this.mutate("project.setFloating", { endpoint: message.endpoint, floating: message.floating }, specPath, ctx);
      case "smartConnect":
        return this.mutate("project.smartConnect", {}, specPath, ctx);
      case "undo":
      case "redo":
        await this.moveHistory(message.type, ctx);
        break;
      case "exportDiagram":
        await this.exportDiagram(message);
        break;
      case "exportReviewPack":
        await this.exportReviewPack(message.payload);
        break;
      case "exportSdcUpf":
        await this.exportSdcUpf();
        break;
      case "exportPadWrapper":
        await this.exportPadWrapper();
        break;
      case "runSmokeSim":
        await this.runSmokeSim();
        break;
      case "toggleTheme":
        if (message.theme === "light" || message.theme === "dark") await this.toggleTheme(message.theme);
        break;
      case "openYaml":
        await this.openSpecYaml();
        break;
      case "toggleBundle":
        await this.refresh(message.bundleBuses, ctx);
        break;
      case "runVerilator":
        await this.runVerilator(ctx);
        break;
      case "applyQuickFix": {
        if (!ctx && this.reportReadonly()) break;
        const finding = state?.drcFindings.find((item) => item.endpoint === message.endpoint
          && (!message.ruleId || item.ruleId === message.ruleId));
        const fix = finding && quickFixesFor(finding).find((item) => item.action === message.action);
        if (!specPath || !finding || !fix) throw new Error("The diagnostic is no longer available.");
        await this.applyQuickFix({ projectPath: specPath, finding, fix, ctx });
        break;
      }
      case "toggleLanguage":
        if (message.language === "en" || message.language === "zh") await this.switchLanguage(message.language);
        break;
    }
  }

  dispose(): void {
    this.disposed = true;
    for (const timer of this.textTimers.values()) clearTimeout(timer);
    this.textTimers.clear();
    clearTimeout(this.cursorTimer);
    for (const timer of this.highlightTimers.values()) {
      clearTimeout(timer);
    }
    for (const listener of this.listeners) {
      listener.dispose();
    }
    for (const rpc of this.clients.values()) {
      rpc.dispose();
    }
    this.primaryView.dispose();
    for (const view of this.smartViews.values()) view.dispose();
    this.previews.dispose();
    this.decoration.dispose();
  }
}

export function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
