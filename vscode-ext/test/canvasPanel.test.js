const { readFileSync } = require("node:fs");
const assert = require("node:assert/strict");
const { mkdtemp, readdir, readFile, realpath, rm, writeFile } = require("node:fs/promises");
const { tmpdir } = require("node:os");
const { dirname, join } = require("node:path");
const { test } = require("node:test");
const { setTimeout: wait } = require("node:timers/promises");
const { contentProviders, diagnosticsByUri, requireWithVscode, vscode } = require("./vscodeStub");
const { CanvasPanel } = requireWithVscode("../out/canvasPanel");
const { DrcDiagnosticsManager } = requireWithVscode("../out/diagnostics");
const { IpTreeProvider, REVEAL_RTL_SOURCE } = requireWithVscode("../out/ipTreeProvider");
const { RpcError } = require("../out/rpcClient");
const { logicalDraftPath, PREVIEW_SCHEME } = requireWithVscode("../out/sessionStore");

async function waitForOperation(posts, requestId) {
  for (let attempt = 0; attempt < 200; attempt++) {
    const message = posts.find((item) => item.type === "operationResult" && item.requestId === requestId);
    if (message) return message;
    await wait(5);
  }
  assert.fail(`Missing operation result for ${requestId}`);
}

function mockWorkbench() {
  const opened = [];
  const shown = [];
  const log = [];
  const settings = {};
  const saved = new Set();
  let themeChanged;
  let selectionChanged;
  let documentChanged;
  const workbench = { opened, shown, log, settings };
  const disposable = () => ({ dispose() {} });
  vscode.workspace.textDocuments = [];
  const open = async (uri) => {
    const existing = vscode.workspace.textDocuments.find((doc) => doc.uri.fsPath === uri.fsPath);
    if (existing) return existing;
    const provider = contentProviders.get(uri.scheme);
    let contents = provider ? provider.provideTextDocumentContent(uri) : await readFile(uri.fsPath, "utf8");
    const getText = () => provider ? provider.provideTextDocumentContent(uri)
      : doc.isDirty ? contents : readFileSync(uri.fsPath, "utf8");
    const doc = {
      uri, version: 1, isDirty: false, eol: 1,
      getText,
      get lineCount() { return getText().split("\n").length; },
      lineAt: (lineNumber) => {
        const text = getText().split("\n")[lineNumber];
        return { text, lineNumber, firstNonWhitespaceCharacterIndex: text.search(/\S|$/),
          range: new vscode.Range(lineNumber, 0, lineNumber, text.length) };
      },
      positionAt: (offset) => new vscode.Position(0, offset),
      change(text) {
        contents = text;
        doc.version++;
        doc.isDirty = true;
        documentChanged({ document: doc, contentChanges: [{ text }] });
      },
      async save() {
        await writeFile(uri.fsPath, contents);
        doc.isDirty = false;
        saved.forEach((listener) => listener(doc));
        return true;
      },
    };
    vscode.workspace.textDocuments.push(doc);
    return doc;
  };
  Object.assign(vscode, {
    ColorThemeKind: { Light: 1, Dark: 2, HighContrast: 3, HighContrastLight: 4 },
    ConfigurationTarget: { Global: 1 },
    EndOfLine: { LF: 1, CRLF: 2 },
    ViewColumn: { One: 1, Two: 2, Beside: -2 },
    Selection: class {
      constructor(anchor, active) { Object.assign(this, { anchor, active }); }
    },
    TextEditorRevealType: { InCenter: 1 },
    window: {
      activeColorTheme: { kind: 4 },
      createTextEditorDecorationType: disposable,
      onDidChangeActiveTextEditor: disposable,
      onDidChangeTextEditorSelection(listener) { selectionChanged = listener; return disposable(); },
      onDidChangeActiveColorTheme(listener) { themeChanged = listener; return disposable(); },
      setStatusBarMessage(message) { log.push(message); return disposable(); },
      showInformationMessage(message) { log.push(message); },
      async showWarningMessage(message) { log.push(message); },
      async showTextDocument(resource, options) {
        const document = resource.uri ? resource : await open(resource);
        const editor = { document, selection: options.selection ?? { active: new vscode.Position(0, 0) },
          revealRange() {}, setDecorations() {} };
        opened.push([document.uri.fsPath, options.viewColumn]);
        shown.push({ editor, options });
        return editor;
      },
    },
  });
  Object.assign(vscode.workspace, {
    getWorkspaceFolder: () => undefined,
    getConfiguration: () => ({
      get: (key, fallback) => settings[key] ?? fallback,
      inspect: () => undefined,
      update: async (key, value) => { settings[key] = value; },
    }),
    openTextDocument: open,
    onDidChangeTextDocument(listener) { documentChanged = listener; return disposable(); },
    onDidSaveTextDocument(listener) { saved.add(listener); return { dispose: () => saved.delete(listener) }; },
    onDidOpenTextDocument: disposable,
    onDidCloseTextDocument: disposable,
    onDidChangeConfiguration: disposable,
  });
  return Object.assign(workbench, { open, fireSave: (doc) => saved.forEach((listener) => listener(doc)), fireTheme: () => themeChanged(),
    fireSelection: (textEditor) => selectionChanged({ textEditor }) });
}

test("syncs the RTL-first workbench through canvas edits, history, and manual saves", async (t) => {
  const directory = await realpath(await mkdtemp(join(tmpdir(), "chip-composer-panel-")));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const yamlPath = join(directory, "project.stitch.yaml");
  const wrapperPath = join(directory, "top.sv");
  const original = "output: top.sv\nport: clk\n";
  const renamed = original.replace("clk", "clock_in");
  const manuallyRenamed = original.replace("clk", "sys_clk");
  await writeFile(yamlPath, original);

  const posts = [];
  const titles = [];
  const calls = [];
  const workbench = mockWorkbench();
  const { opened, log, settings, open, fireSave, fireTheme } = workbench;
  const wrapperCode = (text) => `module top(input ${/port: (\w+)/.exec(text)[1]});\nendmodule\n`;
  await writeFile(wrapperPath, wrapperCode(original));
  const result = (yamlText) => ({
    yamlText, inputPaths: [],
    state: {
      protocolVersion: 2, topModule: "top", yamlPath, wrapperPath, wrapperCode: wrapperCode(yamlText),
      ipTree: [], nodes: [], edges: [], drcFindings: [], lineIndex: { yaml: {}, verilog: {} },
    },
  });
  const panel = new CanvasPanel(vscode.Uri.file(directory), { setLanguage() {}, setProject() {} },
    { clear() {}, update() {} }, { appendLine: (message) => log.push(message) }, () => {});
  t.after(() => panel.dispose());
  panel.view.open = async () => {};
  panel.view.post = (message) => posts.push(message);
  panel.view.setTitle = (title) => titles.push(title);
  let rejectEdit = true;
  panel.client = () => ({
    async request(method, params) {
      calls.push([method, params]);
      if (method === "project.renameTopPort") {
        if (rejectEdit) throw new Error("Backend rejected the edited port");
        return result(renamed);
      }
      if (method === "project.syncFromWrapper") {
        if (params.wrapperText.includes("broken")) throw new Error("RTL syntax error");
        return result(manuallyRenamed);
      }
      return result(params.text);
    },
  });

  await panel.open(vscode.Uri.file(yamlPath));
  assert.deepEqual(opened, [[wrapperPath, vscode.ViewColumn.One]]);
  assert.equal(await readFile(wrapperPath, "utf8"), wrapperCode(original));
  assert.equal(posts.find((message) => message.type === "state").theme, "light");
  assert.equal(titles.at(-1), "Chip Composer — top");
  assert.deepEqual(posts.at(-1), { type: "cursorChanged", fileKind: "verilog", line: 1 });

  const change = { type: "renameTopPort", oldName: "clk", newName: "clock_in" };
  await assert.rejects(panel.handleMessage(change), /Backend rejected the edited port/);
  assert.equal(await readFile(yamlPath, "utf8"), original);
  rejectEdit = false;
  await panel.handleMessage(change);
  assert.equal(await readFile(yamlPath, "utf8"), renamed);
  assert.equal(await readFile(wrapperPath, "utf8"), wrapperCode(renamed));
  assert.equal(calls.some(([method]) => method === "project.syncFromWrapper"), false);

  await panel.moveHistory("undo");
  assert.equal(await readFile(yamlPath, "utf8"), original);
  assert.equal(await readFile(wrapperPath, "utf8"), wrapperCode(original));
  await panel.moveHistory("redo");
  assert.equal(await readFile(yamlPath, "utf8"), renamed);
  assert.equal(await readFile(wrapperPath, "utf8"), wrapperCode(renamed));
  assert.deepEqual(opened, [[wrapperPath, vscode.ViewColumn.One]]);

  const wrapper = await open(vscode.Uri.file(wrapperPath));
  fireSave(wrapper);
  await panel.pendingOperation;
  assert.equal(calls.some(([method]) => method === "project.syncFromWrapper"), false);
  await panel.handleMessage({ type: "promoteToTop", endpoint: "u_dma.en" });
  assert.deepEqual(calls.at(-1), ["project.promoteToTop", {
    filePath: yamlPath, text: renamed, bundleBuses: true, endpoint: "u_dma.en",
  }]);
  await panel.handleMessage({ type: "removeTopPort", portName: "clock_in" });
  assert.deepEqual(calls.at(-1), ["project.removeTopPort", {
    filePath: yamlPath, text: renamed, bundleBuses: true, portName: "clock_in",
  }]);
  wrapper.change("broken RTL\n");
  await wrapper.save();
  await panel.pendingOperation;
  assert.equal(await readFile(yamlPath, "utf8"), renamed);
  assert.equal(await readFile(wrapperPath, "utf8"), "broken RTL\n");
  assert.ok(log.some((line) => line.includes("RTL syntax error")));
  wrapper.change(`// manually changed\n${wrapperCode(manuallyRenamed)}`);
  await wrapper.save();
  await panel.pendingOperation;
  assert.equal(await readFile(yamlPath, "utf8"), manuallyRenamed);
  assert.equal(await readFile(wrapperPath, "utf8"), `// manually changed\n${wrapperCode(manuallyRenamed)}`);
  await panel.moveHistory("undo");
  assert.equal(await readFile(yamlPath, "utf8"), renamed);
  assert.match(await readFile(wrapperPath, "utf8"), /^\/\/ manually changed/);
  await panel.moveHistory("redo");
  assert.equal(await readFile(yamlPath, "utf8"), manuallyRenamed);
  assert.equal(calls.filter(([method]) => method === "project.syncFromWrapper").length, 2);

  vscode.window.activeColorTheme.kind = vscode.ColorThemeKind.Dark;
  fireTheme();
  assert.deepEqual(posts.at(-1), { type: "themeChanged", theme: "dark" });
  await panel.handleMessage({ type: "toggleTheme", theme: "light" });
  assert.equal(settings.theme, "light");
  assert.deepEqual(posts.at(-1), { type: "themeChanged", theme: "light" });
  const postCount = posts.length;
  fireTheme();
  assert.equal(posts.length, postCount);
  await panel.handleMessage({ type: "openYaml" });
  assert.deepEqual(opened.at(-1), [yamlPath, vscode.ViewColumn.One]);


});

async function mutationWorkbench(t, suffix, original, respond, { output = true, openCanvas = true } = {}) {
  const directory = await realpath(await mkdtemp(join(tmpdir(), "chip-composer-mutation-")));
  const yamlPath = join(directory, `top.${suffix}.yaml`);
  const wrapperPath = join(directory, "top.sv");
  await writeFile(yamlPath, original);
  const workbench = mockWorkbench();
  const diagnostics = new DrcDiagnosticsManager();
  const panel = new CanvasPanel(vscode.Uri.file(directory), { setLanguage() {}, setProject() {} },
    diagnostics, { appendLine: (message) => workbench.log.push(message) }, () => {});
  t.after(async () => {
    panel.dispose();
    diagnostics.dispose();
    await rm(directory, { recursive: true, force: true });
  });

  const posts = [];
  const calls = [];
  const columns = [];
  const reveals = [];
  let receive;
  let dispose;
  const disposable = () => ({ dispose() {} });
  vscode.Uri.joinPath = (uri, ...segments) => vscode.Uri.file(join(uri.fsPath, ...segments));
  vscode.FileType = { File: 1 };
  vscode.workspace.fs = {
    stat: async () => ({ type: vscode.FileType.File }),
    writeFile: (uri, contents) => writeFile(uri.fsPath, contents),
  };
  vscode.window.createWebviewPanel = (_type, _title, column) => {
    columns.push(column);
    return {
      dispose: () => dispose(),
      reveal(...args) { reveals.push(args); },
      onDidDispose(listener) { dispose = listener; return disposable(); },
      onDidChangeViewState: disposable,
      webview: {
        asWebviewUri: (uri) => uri,
        onDidReceiveMessage(listener) { receive = listener; return disposable(); },
        postMessage: (message) => posts.push(message),
      },
    };
  };

  const result = (yamlText, wrapperCode, drcFindings = []) => ({
    yamlText, inputPaths: [],
    state: { protocolVersion: 2, topModule: "top", yamlPath, wrapperPath, wrapperCode,
      ipTree: [], nodes: [], edges: [], drcFindings, lineIndex: { yaml: {}, verilog: {} } },
  });
  if (output) {
    const loaded = await respond("project.load", { filePath: yamlPath, text: original }, result);
    await writeFile(wrapperPath, loaded.state.wrapperCode);
  }
  panel.client = () => ({
    async request(method, params) {
      calls.push([method, params]);
      const snap = (text, wrapper, findings) => {
        const snapshot = result(text, wrapper, findings);
        snapshot.state.yamlPath = params.filePath;
        return snapshot;
      };
      return respond(method, params, snap);
    },
  });
  if (openCanvas) await panel.open(vscode.Uri.file(yamlPath));
  return { ...workbench, panel, posts, calls, columns, reveals, yamlPath, wrapperPath,
    ready: (api) => receive({ type: "ready", api }), send: (message) => receive(message) };
}

async function sourceWorkbench(t, respond, mode = "inspect") {
  const originalText = "// handwritten\n\nmodule apb_wdt_asild(\n  input clk\n);\nwire tap = clk;\nalways @* begin end\nendmodule\n";
  const lossyText = "module apb_wdt_asild(input clk); endmodule\n";
  const yamlText = "top: apb_wdt_asild\noriginal_rtl: handwritten.v\n";
  let originalRtlPath;
  let wrapperPath;
  let originalMetadata;
  const stateFor = (yamlPath, metadata = {}) => ({
    protocolVersion: 2, topModule: "apb_wdt_asild", yamlPath, wrapperPath, wrapperCode: lossyText,
    ipTree: [], nodes: [{ id: "top_inputs", kind: "top_inputs" }], drcFindings: [], lineIndex: { yaml: {}, verilog: {} },
    edges: [{ id: "edge_tap", connIds: ["tap-clock"], netName: "tap", sourceEndpoint: "TOP:clk", targetEndpoint: "u_ip.clk" }],
    designHierarchy: { topModule: "apb_wdt_asild", wrapperFile: wrapperPath, wrapperLine: 1, instances: [],
      topPorts: [{ name: "clk", endpoint: "TOP:clk", direction: "INPUT", verilogLine: 1 }] },
    ...metadata,
  });
  const snapshot = (yamlPath, metadata) => ({ state: stateFor(yamlPath, metadata), yamlText, inputPaths: [originalRtlPath],
    lossless: true, fingerprint: "fixture", issues: [] });
  const workbench = await mutationWorkbench(t, "chip", yamlText, (method, params) => {
    if (method === "project.load" || method === "project.updateText") return snapshot(params.filePath, mode === "existing" ? originalMetadata : {});
    if (method === "project.prepareSaveAs") return { ...snapshot(params.destination), outputPath: wrapperPath };
    if (respond) return respond(method, params);
    throw new Error(`Unexpected RPC: ${method}`);
  }, { output: false, openCanvas: false });
  const { panel, yamlPath } = workbench;
  const directory = dirname(yamlPath);
  originalRtlPath = join(directory, "handwritten.v");
  wrapperPath = join(directory, "apb_wdt_asild.generated.v");
  originalMetadata = {
    originalRtlPath, partialImport: true, sourceLineMap: { top: 3, "top_port:clk": 4, "net:tap": 6 },
  };
  await writeFile(originalRtlPath, originalText);
  const tree = new IpTreeProvider();
  panel.tree = tree;
  t.after(() => tree.dispose());
  if (mode === "existing" || mode === "legacy") await panel.open(vscode.Uri.file(yamlPath));
  else {
    const draftPath = logicalDraftPath(directory);
    await panel.acceptSmart({ mode, ...snapshot(draftPath, originalMetadata) }, draftPath);
  }
  workbench.ready(1);
  return { ...workbench, tree, originalRtlPath, originalText, wrapperPath, lossyText };
}

for (const mode of ["inspect", "existing"]) {
  test(`reveals original top, boundary pin, and wire source lines in ${mode} mode`, async (t) => {
    const { panel, shown, tree, originalRtlPath, originalText, wrapperPath } = await sourceWorkbench(t, undefined, mode);
    const check = (line) => {
      const { editor, options } = shown.at(-1);
      assert.equal(editor.document.uri.toString(), vscode.Uri.file(originalRtlPath).toString());
      assert.equal(editor.document.uri.scheme, "file");
      assert.notEqual(editor.document.uri.fsPath, wrapperPath);
      assert.equal(editor.document.getText(), originalText);
      assert.equal(options.viewColumn, vscode.ViewColumn.One);
      assert.equal(options.selection.active.line + 1, line);
    };
    for (const [key, line] of [["top_inputs", 3], ["TOP:clk", 4], ["edge_tap", 6]]) {
      await panel.handleMessage({ type: "revealSource", file: "verilog", line: 1, key });
      check(line);
    }
    const [top] = tree.getChildren();
    const [[port]] = tree.getChildren(top).map((item) => tree.getChildren(item));
    for (const [item, line] of [[top, 3], [port, 4]]) {
      assert.equal(item.command.command, REVEAL_RTL_SOURCE);
      await panel.revealRtl(...item.command.arguments);
      check(line);
    }
    await panel.handleMessage({ type: "navigateBreadcrumb", depth: 0 });
    check(3);
  });
}

test("keeps the original RTL on Save As, refresh, and breadcrumb navigation with legacy snapshots", async (t) => {
  const { panel, calls, posts, shown, yamlPath, originalRtlPath, originalText } = await sourceWorkbench(t);
  const savedPath = join(dirname(yamlPath), "saved.chip.yaml");
  vscode.window.showSaveDialog = async () => vscode.Uri.file(savedPath);
  await panel.saveDraft();
  assert.equal(calls.find(([method]) => method === "project.prepareSaveAs")[1].originalRtl, originalRtlPath);
  assert.match(await readFile(savedPath, "utf8"), /original_rtl: handwritten\.v/);
  await panel.refresh();
  const { mode, state } = posts.findLast(({ type }) => type === "state");
  assert.equal(mode, "existing");
  assert.equal(state.originalRtlPath, originalRtlPath);
  assert.equal(state.sourceLineMap.top, 3);
  await panel.handleMessage({ type: "navigateBreadcrumb", depth: 0 });
  assert.equal(shown.at(-1).editor.document.uri.fsPath, originalRtlPath);
  assert.equal(shown.at(-1).options.selection.active.line, 2);
  assert.equal(await readFile(originalRtlPath, "utf8"), originalText);
});

test("opens saved original RTL from legacy YAML and safely handles an older preview backend", async (t) => {
  const { panel, calls, shown, posts, log, originalRtlPath } = await sourceWorkbench(t, (method) => {
    assert.equal(method, "project.previewRtlChanges");
    throw new RpcError(-32601, "Method not found");
  }, "legacy");
  assert.equal(posts.findLast(({ type }) => type === "state").state.originalRtlPath, originalRtlPath);
  await panel.handleMessage({ type: "openOriginalRtl" });
  assert.equal(shown.at(-1).editor.document.uri.fsPath, originalRtlPath);
  const warning = t.mock.method(vscode.window, "showWarningMessage", async () => {});
  await panel.showWrapperPreview();
  assert.match(warning.mock.calls[0].arguments[0], /cannot provide a lossless RTL patch/);
  assert.deepEqual(calls.map(([method]) => method), ["project.load", "project.previewRtlChanges"]);
  assert.equal(shown.at(-1).editor.document.uri.scheme, "file");
  assert.ok(log.every((message) => !message.includes("identical")));
});

test("shows no-edit information and opens a native RTL diff only for a safe patch", async (t) => {
  let response;
  const { panel, calls, shown, log, originalRtlPath, originalText, wrapperPath, settings } = await sourceWorkbench(t, (method) => {
    assert.equal(method, "project.previewRtlChanges");
    return response;
  });
  const execute = t.mock.method(vscode.commands, "executeCommand", async () => {});
  const base = { originalRtlPath, originalText, proposedText: originalText, wrapperPath,
    renderMode: "original_exact", hasChanges: false, hunkCount: 0, unifiedDiff: "", canApplyPatch: true };
  response = base;
  await panel.handleMessage({ type: "previewRtlChanges" });
  assert.ok(log.includes("No RTL edits — identical to original RTL"));
  assert.equal(shown.at(-1).editor.document.uri.fsPath, originalRtlPath);
  assert.equal(execute.mock.callCount(), 0);
  settings.language = "zh";
  await panel.previewRtlChanges();
  assert.ok(log.includes("当前无 RTL 修改，与原文件完全一致"));
  settings.language = "en";

  const proposedText = originalText.replace("tap = clk", "tap = ~clk");
  response = { ...base, proposedText, renderMode: "surgical_patch", hasChanges: true, hunkCount: 1 };
  await panel.showWrapperPreview();
  const [command, original, patched, title] = execute.mock.calls[0].arguments;
  assert.equal(command, "vscode.diff");
  assert.equal(original.toString(), vscode.Uri.file(originalRtlPath).toString());
  assert.match(patched.toString(), /^chip-composer-preview:\/[^/]+\/handwritten\.patched\.v$/);
  assert.equal(contentProviders.get(PREVIEW_SCHEME).provideTextDocumentContent(patched), proposedText);
  assert.match(title, /RTL Changes/);
  assert.deepEqual(calls.map(([method]) => method), Array(3).fill("project.previewRtlChanges"));
  assert.equal(calls.at(-1)[1].mode, "auto");

  vscode.window.showWarningMessage = async (message) => { log.push(message); };
  response = { ...response, renderMode: "clean_wrapper", canApplyPatch: false, reason: "Unsupported handwritten construct" };
  await panel.previewRtlChanges();
  assert.match(log.at(-1), /Unsupported handwritten construct/);
  assert.equal(execute.mock.callCount(), 1);
  assert.equal(await readFile(originalRtlPath, "utf8"), originalText);
});

test("requires confirmation before reconstructing a partial wrapper in a distinct read-only preview", async (t) => {
  const { panel, calls, shown, lossyText, wrapperPath, originalRtlPath, originalText } = await sourceWorkbench(t, (method) => {
    assert.equal(method, "project.previewRtlChanges");
    return { proposedText: lossyText, wrapperPath, renderMode: "clean_wrapper" };
  });
  const warnings = [];
  let accepted;
  vscode.window.showWarningMessage = async (...args) => {
    warnings.push(args);
    return accepted ? args[2] : undefined;
  };
  await panel.regenerateCleanWrapperPreview();
  assert.equal(calls.length, 0);
  assert.match(warnings[0][0], /handwritten comments, always blocks, and glue logic/);
  assert.deepEqual(warnings[0][1], { modal: true });
  accepted = true;
  await panel.regenerateCleanWrapperPreview();
  assert.equal(calls[0][1].mode, "clean_wrapper");
  const { document } = shown.at(-1).editor;
  assert.match(document.uri.toString(), /^chip-composer-preview:\/[^/]+\/handwritten\.clean-wrapper-preview\.v$/);
  assert.equal(document.getText(), lossyText);
  assert.equal(await readFile(originalRtlPath, "utf8"), originalText);
});

test("requests auto-mode generation for saved source-backed RTL", async (t) => {
  const { panel, calls, originalRtlPath, originalText, wrapperPath } = await sourceWorkbench(t, (method) => {
    assert.equal(method, "project.generateWrapper");
    return { outputPath: wrapperPath };
  }, "existing");
  await panel.generateWrapper();
  assert.equal(calls.at(-1)[0], "project.generateWrapper");
  assert.equal(calls.at(-1)[1].mode, "auto");
  assert.equal(await readFile(originalRtlPath, "utf8"), originalText);
});

test("reveals the existing canvas beside the source and delivers viewSymbol after the snapshot", async (t) => {
  const { panel, posts, ready, reveals, wrapperPath } = await mutationWorkbench(
    t, "chip", "top: top\n", (_method, params, result) => result(params.text, "module top; endmodule\n"),
  );
  const target = { symbol: "u_core", kind: "instance", instanceName: "u_core", line: 2 };
  assert.equal(await panel.viewSymbol(vscode.Uri.file(wrapperPath), target), true);
  assert.deepEqual(reveals, [[vscode.ViewColumn.Two, false]]);
  assert.deepEqual(posts, []);
  ready(1);
  assert.equal(posts[0].type, "state");
  assert.equal(posts.filter(({ type }) => type === "viewSymbol").length, 1);
  assert.deepEqual(posts.at(-1), { type: "viewSymbol", payload: { ...target, filePath: wrapperPath } });
  assert.equal(await panel.viewSymbol(vscode.Uri.file(wrapperPath), { symbol: "pclk" }), true);
  assert.deepEqual(posts.slice(-2).map(({ type }) => type), ["state", "viewSymbol"]);
});

test("Smart Open creates a new beside panel, keeps the editor in place, and sends the queued symbol on ready", async (t) => {
  const content = "module top; endmodule\n";
  const yamlText = "top: top\n";
  const { panel, posts, ready, columns, opened, yamlPath, wrapperPath } = await mutationWorkbench(
    t, "chip", yamlText, (_method, params, result) => result(params.text, content), { openCanvas: false },
  );
  assert.equal(await panel.viewSymbol(vscode.Uri.file(wrapperPath), { symbol: "foo" }), false);
  const target = { symbol: "win_viol_pulse_o", kind: "port", instanceName: "u_core", portName: "win_viol_pulse_o" };
  const draft = logicalDraftPath(dirname(wrapperPath));
  await panel.acceptSmart({
    mode: "inspect", originalRtl: wrapperPath, lossless: true, fingerprint: "rtl", inputPaths: [wrapperPath],
    issues: [], yamlText, state: { protocolVersion: 2, topModule: "top", yamlPath: draft, wrapperPath, wrapperCode: content,
      ipTree: [], nodes: [], edges: [], drcFindings: [], lineIndex: { yaml: {}, verilog: {} } },
  }, draft, undefined, undefined, undefined, target);
  assert.deepEqual(opened, []);
  assert.deepEqual(columns, [{ viewColumn: vscode.ViewColumn.Beside, preserveFocus: false }]);
  assert.deepEqual(posts, []);
  ready(1);
  assert.notEqual(posts[0].state.yamlPath, yamlPath);
  assert.deepEqual(posts.map(({ type }) => type), ["state", "viewSymbol"]);
  assert.deepEqual(posts[1].payload, target);
});

for (const { type, suffix, payload, revisedYaml, originalPort, revisedPort, ruleId, severity } of [
  { type: "setTieOff", suffix: "stitch", payload: { endpoint: "u_ip.en", value: "1'b1" },
    revisedYaml: "  - tie: u_ip.en = 1'b1\n", originalPort: ".en ()", revisedPort: ".en (1'b1)",
    ruleId: "UNCONNECTED_INPUT", severity: "ERROR" },
  { type: "setFloating", suffix: "soc", payload: { endpoint: "u_ip.done", floating: true },
    revisedYaml: "  - pin: u_ip.done -> NC\n", originalPort: ".done ()", revisedPort: ".done () /* NC */",
    ruleId: "FLOATING_OUTPUT", severity: "WARNING" },
]) {
  test(`${type} updates YAML, the open RTL wrapper, diagnostics, and undo history`, async (t) => {
    const original = "top: top\n";
    const revised = `${original}connect:\n${revisedYaml}`;
    const wrapperCode = (port) => `module top;\n  ip u_ip (${port});\nendmodule\n`;
    const finding = { ruleId, severity, endpoint: payload.endpoint, description: "Unconnected port", verilogLine: 2 };
    const env = await mutationWorkbench(t, suffix, original, (method, params, result) => {
      const text = method === `project.${type}` ? revised : params.text;
      return text === original ? result(text, wrapperCode(originalPort), [finding]) : result(text, wrapperCode(revisedPort));
    });
    const { panel, posts, calls, yamlPath, wrapperPath, opened, shown } = env;
    const diagnosticCodes = () => (diagnosticsByUri.get(wrapperPath) ?? []).map((diagnostic) => diagnostic.code);
    const state = () => posts.findLast((message) => message.type === "state").state;
    const wrapper = shown[0].editor.document;
    env.ready();
    assert.deepEqual(diagnosticCodes(), [ruleId]);

    await panel.handleMessage({ type, ...payload });
    assert.deepEqual(calls.at(-1), [`project.${type}`, { ...payload, filePath: yamlPath, text: original, bundleBuses: true }]);
    assert.equal(await readFile(yamlPath, "utf8"), revised);
    assert.equal(await readFile(wrapperPath, "utf8"), wrapperCode(revisedPort));
    assert.equal(wrapper.getText(), wrapperCode(revisedPort));
    assert.deepEqual(opened, [[wrapperPath, vscode.ViewColumn.One]]);
    assert.equal(state().wrapperCode, wrapperCode(revisedPort));
    assert.deepEqual(state().drcFindings, []);
    assert.deepEqual(diagnosticCodes(), []);

    await panel.moveHistory("undo");
    assert.equal(await readFile(yamlPath, "utf8"), original);
    assert.equal(wrapper.getText(), wrapperCode(severity === "ERROR" ? revisedPort : originalPort));
    assert.equal(state().wrapperCode, wrapperCode(originalPort));
    assert.deepEqual(diagnosticCodes(), [ruleId]);
    await panel.moveHistory("redo");
    assert.equal(await readFile(yamlPath, "utf8"), revised);
    assert.equal(wrapper.getText(), wrapperCode(revisedPort));
    assert.deepEqual(diagnosticCodes(), []);
  });
}

test("smartConnect posts width mismatches from the command and from the Webview", async (t) => {
  const widthMismatches = [{
    source: "TOP:data", target: "u_ip.data", sourceWidth: 16, targetWidth: 8,
    allowedMappings: ["TRUNCATE", "PART_SELECT"], rule: "exact", reason: "Port widths differ",
  }];
  const feedback = { applied: 1, skipped: 2, widthMismatches };
  let backendFeedback = feedback;
  const original = "top: top\n";
  const { panel, posts, calls, log, yamlPath, ready } = await mutationWorkbench(t, "soc", original, (method, params, result) => {
    const response = result(params.text, "module top; endmodule\n");
    return method === "project.smartConnect" ? { ...response, ...backendFeedback } : response;
  });
  const expected = { type: "smartConnectResult", ...feedback };

  await panel.mutate("project.smartConnect", {});
  assert.deepEqual(posts, []);
  ready();
  assert.equal(posts[0].type, "state");
  assert.deepEqual(posts.at(-1), expected);

  await panel.handleMessage({ type: "smartConnect" });
  assert.deepEqual(posts.at(-1), expected);
  assert.equal(log.filter((line) => line.includes("width mismatches")).length, 2);

  backendFeedback = { connectedCount: 1, planSummary: "1 ready, 0 skipped" };
  await panel.handleMessage({ type: "smartConnect" });
  assert.deepEqual(posts.at(-1), { type: "smartConnectResult", applied: 0, skipped: 0, widthMismatches: [] });
  assert.equal(log.filter((line) => line.includes("width mismatches")).length, 2);
  assert.deepEqual(calls.slice(1), Array(3).fill(["project.smartConnect", {
    filePath: yamlPath, text: original, bundleBuses: true,
  }]));
});

test("a project switch before the Webview is ready discards queued results and actions for the previous project", async (t) => {
  const text = "top: top\n";
  const { panel, posts, yamlPath, ready } = await mutationWorkbench(t, "soc", text, (method, params, result) => ({
    ...result(params.text, "module top; endmodule\n"), applied: 1,
  }));
  await panel.mutate("project.smartConnect", {});
  await panel.requestDiagramExport("svg");
  await panel.openSearch();
  const nextProject = join(dirname(yamlPath), "other.soc.yaml");
  await writeFile(nextProject, text);
  await panel.open(vscode.Uri.file(nextProject));
  ready();
  assert.deepEqual(posts.map((message) => message.type), ["state", "cursorChanged"]);
  assert.equal(posts[0].state.yamlPath, nextProject);
});

test("instance lifecycle, net rename, inversion, and concat IPC persist state and support undo and redo", async (t) => {
  const actions = [
    { type: "updateInstance", instanceName: "u_ip", newName: "u_core", params: { WIDTH: "8" } },
    { type: "duplicateInstance", instanceName: "u_core", newName: "u_copy" },
    { type: "removeInstance", instanceName: "u_copy" },
    { type: "renameNet", netId: "net-data", newName: "core_data" },
    { type: "toggleInvert", connId: "conn-data", invert: true },
    { type: "setConcat", target: "u_core.data", sources: ["TOP:hi", "TOP:lo"] },
  ];
  const original = "top: top\n";
  const specs = [original];
  const wrapperCode = (text) => `module top;\n${text.split("\n").filter((line) => line.startsWith("#"))
    .map((line) => `  // ${line.slice(2)}\n`).join("")}endmodule\n`;
  const { panel, calls, posts, ready, yamlPath, wrapperPath, shown } = await mutationWorkbench(t, "soc", original,
    (method, params, result) => {
      const action = actions.find(({ type }) => method === `project.${type}`);
      const text = action ? `${params.text}# ${action.type}\n` : params.text;
      return result(text, wrapperCode(text));
    });
  ready();

  async function assertState(text) {
    assert.equal(await readFile(yamlPath, "utf8"), text);
    assert.equal(await readFile(wrapperPath, "utf8"), wrapperCode(text));
    assert.equal(shown[0].editor.document.getText(), wrapperCode(text));
    assert.equal(posts.findLast(({ type }) => type === "state").state.wrapperCode, wrapperCode(text));
  }

  for (const action of actions) {
    const { type, ...payload } = action;
    const text = specs.at(-1);
    await panel.handleMessage(action);
    assert.deepEqual(calls.at(-1), [`project.${type}`, { ...payload, filePath: yamlPath, text, bundleBuses: true }]);
    specs.push(`${text}# ${type}\n`);
    await assertState(specs.at(-1));
  }
  for (const text of specs.slice(0, -1).reverse()) {
    await panel.handleMessage({ type: "undo" });
    assert.equal(calls.at(-1)[0], "project.updateText");
    await assertState(text);
  }
  for (const text of specs.slice(1)) {
    await panel.handleMessage({ type: "redo" });
    await assertState(text);
  }
});

test("saveLayout and clearLayout persist YAML and history without touching dirty RTL", async (t) => {
  const original = "top: top\r\n";
  const layout = "top: top\r\nlayout:\r\n  u_ip: {x: 120, y: -40}\r\n";
  const positions = { u_ip: { x: 120, y: -40 } };
  const wrapperCode = "module top; endmodule\n";
  const { panel, calls, posts, ready, yamlPath, wrapperPath, shown, log } = await mutationWorkbench(t,
    "stitch", original, (method, params, result) => {
      if (method === "project.saveLayout") {
        const response = result(layout.replace(/\r\n/g, "\n"), `${wrapperCode}// backend preview\n`);
        return { ...response, state: { ...response.state, savedPositions: positions } };
      }
      const text = method === "project.clearLayout" ? original : params.text;
      const response = result(text, wrapperCode);
      return text === layout ? { ...response, state: { ...response.state, savedPositions: positions } } : response;
    });
  const wrapper = shown[0].editor.document;
  const unsaved = `${wrapperCode}// unsaved edit\n`;
  wrapper.change(unsaved);
  const editedVersion = wrapper.version;
  ready();
  const lastState = () => posts.findLast(({ type }) => type === "state").state;

  await panel.handleMessage({ type: "saveLayout", positions });
  assert.deepEqual(calls.at(-1), ["project.saveLayout", { filePath: yamlPath, text: original, bundleBuses: true, positions }]);
  assert.equal(await readFile(yamlPath, "utf8"), layout);
  assert.deepEqual(lastState().savedPositions, positions);
  assert.equal(lastState().wrapperCode, wrapperCode);

  await panel.handleMessage({ type: "clearLayout" });
  assert.deepEqual(calls.at(-1), ["project.clearLayout", { filePath: yamlPath, text: layout, bundleBuses: true }]);
  assert.equal(await readFile(yamlPath, "utf8"), original);
  assert.equal(lastState().savedPositions, undefined);
  await panel.handleMessage({ type: "undo" });
  assert.equal(await readFile(yamlPath, "utf8"), layout);
  assert.deepEqual(lastState().savedPositions, positions);
  await panel.handleMessage({ type: "redo" });
  assert.equal(await readFile(yamlPath, "utf8"), original);
  assert.equal(lastState().savedPositions, undefined);

  assert.equal(await readFile(wrapperPath, "utf8"), wrapperCode);
  assert.equal(wrapper.getText(), unsaved);
  assert.equal(wrapper.version, editedVersion);
  assert.equal(wrapper.isDirty, true);
  assert.deepEqual(log, []);
});

test("layout persistence preserves an external YAML edit made during the RPC", async (t) => {
  const original = "top: top\n";
  const external = `${original}# external edit\n`;
  const wrapperCode = "module top; endmodule\n";
  const { panel, yamlPath, wrapperPath } = await mutationWorkbench(t, "soc", original, async (method, params, result) => {
    if (method === "project.saveLayout") {
      await writeFile(params.filePath, external);
      return result(`${original}layout: {}\n`, wrapperCode);
    }
    return result(params.text, wrapperCode);
  });
  await assert.rejects(panel.handleMessage({ type: "saveLayout", positions: {} }), /changed on disk/);
  assert.equal(await readFile(yamlPath, "utf8"), external);
  assert.equal(await readFile(wrapperPath, "utf8"), wrapperCode);
});

test("clearLayout and saveLayout degrade gracefully on -32601 Method not found from an outdated backend", async (t) => {
  const original = "top: top\n";
  const wrapperCode = "module top; endmodule\n";
  const { panel, log, yamlPath } = await mutationWorkbench(t, "soc", original, async (method, params, result) => {
    if (method === "project.clearLayout" || method === "project.saveLayout") {
      throw new RpcError(-32601, "Method not found");
    }
    return result(params.text, wrapperCode);
  });

  await panel.handleMessage({ type: "clearLayout" });
  await panel.handleMessage({ type: "saveLayout", positions: { u_ip: { x: 10, y: 20 } } });
  assert.equal(await readFile(yamlPath, "utf8"), original);
  assert.equal(log.filter((line) => line.includes("Backend Python environment is outdated")).length, 2);
});

test("connectBus applies compatible members and forwards width mismatches after the new state", async (t) => {
  const original = "top: top\n";
  const changed = `${original}connect:\n  - pin: TOP:valid -> u_ip.valid\n`;
  const widthMismatches = [{ source: "TOP:data", target: "u_ip.data", sourceWidth: 16, targetWidth: 8,
    allowedMappings: ["TRUNCATE"], rule: "Bus bundle", reason: "Port widths differ" }];
  const feedback = { applied: 1, skipped: 1, widthMismatches };
  const wrapperCode = "module top; endmodule\n";
  const newCode = "module top(input valid); endmodule\n";
  const { panel, calls, posts, ready, yamlPath, wrapperPath } = await mutationWorkbench(t, "soc", original,
    (method, params, result) => {
      if (method !== "project.connectBus") return result(params.text, wrapperCode);
      return params.text === original ? { ...result(changed, newCode), ...feedback }
        : { ...result(changed, newCode), applied: 0, skipped: 0, widthMismatches: [] };
    });
  ready();
  const payload = { sourceGroup: "TOP::bus:master", targetGroup: "u_ip::bus:slave", replaceExisting: true };
  await panel.handleMessage({ type: "connectBus", ...payload });
  assert.deepEqual(calls.at(-1), ["project.connectBus", { ...payload, filePath: yamlPath, text: original, bundleBuses: true }]);
  assert.equal(await readFile(yamlPath, "utf8"), changed);
  assert.equal(await readFile(wrapperPath, "utf8"), newCode);
  assert.equal(posts.at(-2).state.wrapperCode, newCode);
  assert.deepEqual(posts.at(-1), { type: "smartConnectResult", ...feedback });

  await panel.handleMessage({ type: "connectBus", ...payload });
  assert.equal(posts.at(-1).type, "state");
  assert.equal(posts.filter(({ type }) => type === "smartConnectResult").length, 1);
});

test("diagram and search requests reach the Webview, and diagram exports preserve SVG and PNG bytes", async (t) => {
  const { panel, posts, ready, yamlPath } = await mutationWorkbench(t, "soc", "top: top\n",
    (_method, params, result) => result(params.text, "module top; endmodule\n"));
  await panel.requestDiagramExport("svg");
  await panel.openSearch();
  assert.deepEqual(posts, []);
  ready();
  await panel.requestDiagramExport("png");
  assert.deepEqual(posts.slice(-3), [
    { type: "requestExportDiagram", format: "svg" }, { type: "openSearch" }, { type: "requestExportDiagram", format: "png" },
  ]);

  const dialog = t.mock.fn(async ({ defaultUri }) => defaultUri);
  vscode.window.showSaveDialog = dialog;
  const svg = '<svg xmlns="http://www.w3.org/2000/svg"><title>总线</title></svg>';
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jSakAAAAASUVORK5CYII=", "base64");
  const directory = dirname(yamlPath);
  await writeFile(join(directory, "architecture.svg"), "<svg/>");
  await writeFile(join(directory, "top.png"), Buffer.from("old PNG"));
  await panel.handleMessage({ type: "exportDiagram", format: "svg", content: svg, suggestedName: "../architecture.svg" });
  await panel.handleMessage({ type: "exportDiagram", format: "png", content: png.toString("base64") });
  await panel.handleMessage({ type: "exportDiagram", format: "png", content: `data:image/png;base64,${png.toString("base64")}`,
    suggestedName: "diagram" });
  assert.equal(await readFile(join(directory, "architecture.svg"), "utf8"), svg);
  assert.deepEqual(await readFile(join(directory, "top.png")), png);
  assert.deepEqual(await readFile(join(directory, "diagram.png")), png);
  assert.deepEqual(dialog.mock.calls.map(({ arguments: [options] }) => options.filters), [{ SVG: ["svg"] }, { PNG: ["png"] }, { PNG: ["png"] }]);

  vscode.window.showSaveDialog = async () => undefined;
  await panel.handleMessage({ type: "exportDiagram", format: "svg", content: svg, suggestedName: "canceled" });
  await assert.rejects(readFile(join(directory, "canceled.svg")), { code: "ENOENT" });
});

test("table exports pass live spec text and format, and table import immediately syncs YAML, RTL, and Canvas", async (t) => {
  const original = "top: top\n";
  const imported = `${original}connect:\n  - pin: TOP:clk -> u_ip.clk\n`;
  const wrapperCode = "module top; endmodule\n";
  const importedCode = "module top(input clk); endmodule\n";
  const { panel, calls, posts, ready, yamlPath, wrapperPath, shown, log, open } = await mutationWorkbench(t,
    "soc", original, async (method, params, result) => {
      if (method === "project.exportTable") {
        await writeFile(params.outputPath, params.format);
        return { outputPath: params.outputPath };
      }
      if (method === "project.importTable") return result(imported, importedCode);
      return result(params.text, wrapperCode);
    });
  ready();
  const dir = dirname(yamlPath);
  const spec = await open(vscode.Uri.file(yamlPath));
  const edit = `${original}# unsaved\n`;
  spec.change(edit);
  for (const [extension, format] of [["csv", "csv"], ["yml", "yaml"], ["JSON", "json"]]) {
    const outputPath = join(dir, `connection-table.${extension}`);
    vscode.window.showSaveDialog = async ({ defaultUri, filters }) => {
      assert.equal(defaultUri.fsPath, join(dir, "top-connections.csv"));
      assert.deepEqual(filters, { CSV: ["csv"], YAML: ["yaml", "yml"], JSON: ["json"] });
      return vscode.Uri.file(outputPath);
    };
    await panel.exportTable();
    assert.deepEqual(calls.at(-1), ["project.exportTable", { filePath: yamlPath, text: edit, outputPath, format }]);
    assert.equal(await readFile(outputPath, "utf8"), format);
    assert.match(log.at(-1), /^Exported connection table/);
  }
  vscode.window.showSaveDialog = async () => undefined;
  vscode.window.showOpenDialog = async () => undefined;
  const callCount = calls.length;
  await panel.exportTable();
  await panel.importTable();
  assert.equal(calls.length, callCount);
  assert.equal(await readFile(yamlPath, "utf8"), original);

  spec.change(original);
  await spec.save();
  await panel.pendingOperation;
  const tablePath = join(dir, "connection-table.csv");
  vscode.window.showOpenDialog = async ({ defaultUri, canSelectMany, filters }) => {
    assert.equal(defaultUri.fsPath, dir);
    assert.equal(canSelectMany, false);
    assert.ok(filters.CSV.includes("csv"));
    return [vscode.Uri.file(tablePath)];
  };
  await panel.importTable();
  assert.deepEqual(calls.at(-1), ["project.importTable", { filePath: yamlPath, text: original, bundleBuses: true, tablePath }]);
  assert.equal(await readFile(yamlPath, "utf8"), imported);
  assert.equal(await readFile(wrapperPath, "utf8"), importedCode);
  assert.equal(shown[0].editor.document.getText(), importedCode);
  assert.equal(posts.at(-1).state.wrapperCode, importedCode);
  await panel.handleMessage({ type: "undo" });
  assert.equal(await readFile(yamlPath, "utf8"), original);
  assert.equal(await readFile(wrapperPath, "utf8"), wrapperCode);
});

async function hierarchyWorkbench(t) {
  const directory = await realpath(await mkdtemp(join(tmpdir(), "chip-composer-hierarchy-")));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const rootPath = join(directory, "peri_subsys_top.soc.yaml");
  const rootText = "top: peri_subsys_top\n";
  const subSpecPath = join(directory, "dma_top.soc.yaml");
  const subText = "top: dma_top\n";
  const moduleCode = (name) => `module ${name};\n  wire ready;\nendmodule\n`;
  const [rootRtl, dmaRtl, fifoRtl, subRtl] = ["peri_subsys_top", "dma_top", "dma_fifo", "dma_editable"]
    .map((name) => join(directory, `${name}.sv`));
  await Promise.all([
    writeFile(rootPath, rootText), writeFile(rootRtl, moduleCode("peri_subsys_top")),
    writeFile(dmaRtl, moduleCode("dma_top")), writeFile(fifoRtl, moduleCode("dma_fifo")),
  ]);

  const workbench = mockWorkbench();
  const calls = [];
  const titles = [];
  const posts = [];
  const treePaths = [];
  const panel = new CanvasPanel(vscode.Uri.file(directory), {
    setLanguage() {}, setProject(_entries, path) { treePaths.push(path); },
  }, { clear() {}, update() {} }, { appendLine: (message) => workbench.log.push(message) }, () => {});
  t.after(() => panel.dispose());
  const viewOpen = [];
  panel.view.open = async () => { viewOpen.push(true); };
  panel.view.post = (message) => posts.push(message);
  panel.view.setTitle = (title) => titles.push(title);

  const canvasState = (topModule, yamlPath, wrapperPath, wrapperCode = moduleCode(topModule)) => ({
    protocolVersion: 2, topModule, yamlPath, wrapperPath, wrapperCode,
    ipTree: [], nodes: [], edges: [], drcFindings: [], lineIndex: { yaml: {}, verilog: {} },
  });
  const [rootCrumb, dmaCrumb, fifoCrumb] = [
    { instance: "peri_subsys_top", module: "peri_subsys_top", sourceFile: rootRtl, specPath: rootPath },
    { instance: "u_dma", module: "dma_top", sourceFile: dmaRtl },
    { instance: "u_fifo", module: "dma_fifo", sourceFile: fifoRtl },
  ];
  const rootState = canvasState("peri_subsys_top", rootPath, rootRtl);
  const resultForSub = (text) => ({ yamlText: text, inputPaths: [], state: canvasState("dma_top", subSpecPath, subRtl,
    text === subText ? moduleCode("dma_top") : `${moduleCode("dma_top")}// connected\n`) });
  let promoted = false;
  panel.client = () => ({
    async request(method, params) {
      calls.push([method, params]);
      if (method === "project.inspectHierarchy" || method === "project.promoteSubProject") {
        const [first, second] = params.instancePath;
        assert.equal(first, "u_dma");
        assert.ok(second === undefined || second === "u_fifo");
        if (method === "project.promoteSubProject") {
          promoted = true;
          await writeFile(subSpecPath, subText);
          await writeFile(subRtl, moduleCode("dma_top"));
        }
        if (promoted && !second) {
          const breadcrumb = [rootCrumb, { ...dmaCrumb, specPath: subSpecPath }];
          const hierarchyContext = { mode: "editable", canPromoteEditable: false, rtlFile: subRtl, specPath: subSpecPath, breadcrumb };
          const { state, yamlText } = resultForSub(await readFile(subSpecPath, "utf8"));
          return { state: { ...state, hierarchyContext }, mode: "editable", breadcrumb, rtlFile: subRtl, subSpecPath, yamlText, inputPaths: [] };
        }
        const crumb = second ? fifoCrumb : dmaCrumb;
        const breadcrumb = second ? [rootCrumb, dmaCrumb, fifoCrumb] : [rootCrumb, dmaCrumb];
        const rtlFile = crumb.sourceFile;
        const hierarchyContext = { mode: "readonly_rtl", canPromoteEditable: true, rtlFile, breadcrumb };
        return { state: { ...canvasState(crumb.module, "", ""), hierarchyContext }, mode: "readonly_rtl", breadcrumb, rtlFile };
      }
      if (method === "project.connect") return resultForSub(`${params.text}# connected\n`);
      if (params.filePath === subSpecPath) return resultForSub(params.text);
      return { state: rootState, yamlText: params.text };
    },
  });
  await panel.open(vscode.Uri.file(rootPath));
  return { ...workbench, panel, rootPath, rootText, rootRtl, dmaRtl, fifoRtl, subSpecPath, subText, subRtl, calls,
    titles, posts, treePaths, viewOpen, lastState: () => posts.findLast((message) => message.type === "state").state };
}

test("drills into read-only RTL and syncs the cursor in both directions", async (t) => {
  const env = await hierarchyWorkbench(t);
  const { panel, rootPath, rootText, dmaRtl, calls, titles, shown, posts, lastState, log } = env;
  const rootDocument = await env.open(vscode.Uri.file(rootPath));
  rootDocument.change(`${rootText}# unsaved root YAML\n`);
  await panel.handleMessage({ type: "drillDown", instance: "u_dma", module: "dma_top" });
  assert.deepEqual(calls.at(-1), ["project.inspectHierarchy", {
    filePath: rootPath, text: rootDocument.getText(), instancePath: ["u_dma"], bundleBuses: true,
  }]);
  assert.equal(titles.at(-1), "Chip Composer — peri_subsys_top › u_dma");
  assert.equal(lastState().topModule, "dma_top");
  assert.equal(lastState().hierarchyContext.mode, "readonly_rtl");
  const { editor, options } = shown.at(-1);
  assert.equal(editor.document.uri.fsPath, dmaRtl);
  assert.equal(options.viewColumn, vscode.ViewColumn.One);
  assert.equal(options.preserveFocus, true);
  assert.deepEqual(posts.at(-1), { type: "cursorChanged", fileKind: "verilog", line: 1 });

  editor.selection.active = new vscode.Position(1, 0);
  env.fireSelection(editor);
  env.fireSelection(shown[0].editor);
  await wait(65);
  assert.deepEqual(posts.at(-1), { type: "cursorChanged", fileKind: "verilog", line: 2 });
  await panel.handleMessage({ type: "revealSource", file: "verilog", line: 3 });
  assert.equal(shown.at(-1).editor.document.uri.fsPath, dmaRtl);
  assert.equal(shown.at(-1).options.selection.active.line, 2);

  const callCount = calls.length;
  const originalRtl = await readFile(dmaRtl, "utf8");
  await panel.handleMessage({ type: "connect", source: "TOP:clk", target: "u_fifo.clk" });
  await panel.handleMessage({ type: "setTieOff", endpoint: "u_fifo.clk", value: "1'b0" });
  await panel.handleMessage({ type: "setFloating", endpoint: "u_fifo.ready", floating: true });
  await panel.handleMessage({ type: "applyQuickFix", action: "tie_off_0", endpoint: "u_fifo.clk" });
  await panel.mutate("project.smartConnect", {});
  await panel.moveHistory("undo");
  await panel.generateWrapper();
  env.fireSave(editor.document);
  await panel.pendingOperation;
  assert.equal(calls.length, callCount);
  assert.equal(log.filter((message) => /RTL canvas is read-only/.test(message)).length, 7);
  assert.equal(await readFile(dmaRtl, "utf8"), originalRtl);
  assert.equal(await readFile(rootPath, "utf8"), rootText);
});

test("v2.0 edits and history commands leave read-only hierarchy files and the spec unchanged", async (t) => {
  const { panel, calls, log, dmaRtl, rootPath, rootText } = await hierarchyWorkbench(t);
  await panel.drillToPath(["u_dma"]);
  const callCount = calls.length;
  const rtl = await readFile(dmaRtl, "utf8");
  for (const message of [
    { type: "updateInstance", instanceName: "u_ctrl", newName: "u_control" },
    { type: "removeInstance", instanceName: "u_ctrl" },
    { type: "duplicateInstance", instanceName: "u_ctrl" },
    { type: "renameNet", netId: "net-data", newName: "core_data" },
    { type: "saveLayout", positions: { u_ctrl: { x: 1, y: 2 } } },
    { type: "clearLayout" },
    { type: "connectBus", sourceGroup: "TOP::bus:master", targetGroup: "u_ctrl::bus:slave" },
    { type: "toggleInvert", connId: "conn-data", invert: true },
    { type: "setConcat", target: "u_ctrl.data", sources: ["TOP:hi", "TOP:lo"] },
    { type: "undo" },
    { type: "redo" },
  ]) {
    await panel.handleMessage(message);
  }
  await panel.importTable();
  assert.equal(calls.length, callCount);
  assert.equal(log.filter((message) => /RTL canvas is read-only/.test(message)).length, 10);
  assert.equal(await readFile(dmaRtl, "utf8"), rtl);
  assert.equal(await readFile(rootPath, "utf8"), rootText);
});

test("navigates three levels through breadcrumbs and direct TreeView paths", async (t) => {
  const { panel, calls, titles, opened, treePaths, viewOpen, lastState, rootRtl, rootPath, dmaRtl, fifoRtl } = await hierarchyWorkbench(t);
  await panel.handleMessage({ type: "drillDown", instance: "u_dma", module: "dma_top" });
  await panel.handleMessage({ type: "drillDown", instance: "u_fifo", module: "dma_fifo" });
  assert.deepEqual(calls.at(-1)[1].instancePath, ["u_dma", "u_fifo"]);
  assert.equal(titles.at(-1), "Chip Composer — peri_subsys_top › u_dma › u_fifo");
  assert.equal(lastState().hierarchyContext.breadcrumb.length, 3);
  assert.deepEqual(opened.at(-1), [fifoRtl, vscode.ViewColumn.One]);
  await panel.handleMessage({ type: "navigateBreadcrumb", depth: 1 });
  assert.deepEqual(calls.at(-1)[1].instancePath, ["u_dma"]);
  assert.deepEqual(opened.at(-1), [dmaRtl, vscode.ViewColumn.One]);
  await panel.handleMessage({ type: "navigateBreadcrumb", depth: 0 });
  assert.equal(titles.at(-1), "Chip Composer — peri_subsys_top");
  assert.equal(lastState().yamlPath, rootPath);
  assert.deepEqual(opened.at(-1), [rootRtl, vscode.ViewColumn.One]);

  await panel.drillToPath(["u_dma", "u_fifo"]);
  assert.deepEqual(calls.at(-1)[1].instancePath, ["u_dma", "u_fifo"]);
  assert.deepEqual(opened.at(-1), [fifoRtl, vscode.ViewColumn.One]);
  assert.equal(viewOpen.length, 2);
  await panel.popHierarchy();
  assert.deepEqual(opened.at(-1), [dmaRtl, vscode.ViewColumn.One]);
  await panel.popHierarchy();
  assert.deepEqual(opened.at(-1), [rootRtl, vscode.ViewColumn.One]);
  assert.equal(treePaths[0], rootPath);
  assert.equal(treePaths.at(-1), rootPath);
  assert.ok(treePaths.slice(1, -1).includes(""));
});

test("promotes read-only RTL and edits the new spec and wrapper with separate undo history", async (t) => {
  const { panel, calls, lastState, rootPath, rootText, rootRtl, dmaRtl, subRtl, subSpecPath, subText, opened, log } = await hierarchyWorkbench(t);
  const rootCode = await readFile(rootRtl, "utf8");
  const originalRtl = await readFile(dmaRtl, "utf8");
  await panel.drillToPath(["u_dma"]);
  await panel.handleMessage({ type: "promoteSubProject" });
  assert.deepEqual(calls.at(-1), ["project.promoteSubProject", {
    filePath: rootPath, text: rootText, instancePath: ["u_dma"], bundleBuses: true,
  }]);
  assert.equal(lastState().hierarchyContext.mode, "editable");
  assert.equal(lastState().hierarchyContext.canPromoteEditable, false);
  assert.deepEqual(opened.at(-1), [subRtl, vscode.ViewColumn.One]);
  assert.ok(log.includes("Created editable sub-canvas: dma_top.soc.yaml"));

  const connection = {
    source: "TOP:data", target: "u_fifo.data", widthMapping: "PART_SELECT", msb: 15, lsb: 8, replaceExisting: true,
  };
  await panel.handleMessage({ type: "connect", ...connection });
  assert.deepEqual(calls.at(-1), ["project.connect", {
    ...connection, filePath: subSpecPath, text: subText, bundleBuses: true,
  }]);
  assert.equal(lastState().hierarchyContext.breadcrumb[1].instance, "u_dma");
  assert.equal(await readFile(subSpecPath, "utf8"), `${subText}# connected\n`);
  assert.match(await readFile(subRtl, "utf8"), /\/\/ connected/);
  await panel.mutate("project.smartConnect", {});
  assert.equal(calls.at(-1)[1].filePath, subSpecPath);
  await panel.handleMessage({ type: "promoteToTop", endpoint: "u_fifo.ready" });
  assert.equal(calls.at(-1)[1].filePath, subSpecPath);

  await panel.popHierarchy();
  await panel.moveHistory("undo");
  assert.equal(await readFile(subSpecPath, "utf8"), `${subText}# connected\n`);
  await panel.drillToPath(["u_dma"]);
  await panel.moveHistory("undo");
  assert.equal(await readFile(subSpecPath, "utf8"), subText);
  assert.doesNotMatch(await readFile(subRtl, "utf8"), /\/\/ connected/);
  await panel.handleMessage({ type: "openYaml" });
  assert.deepEqual(opened.at(-1), [subSpecPath, vscode.ViewColumn.One]);
  assert.equal(await readFile(rootPath, "utf8"), rootText);
  assert.equal(await readFile(rootRtl, "utf8"), rootCode);
  assert.equal(await readFile(dmaRtl, "utf8"), originalRtl);
});

test("Smart Open draft edits stay in memory with virtual RTL preview and Save As writes only the chosen YAML", async (t) => {
  const directory = await realpath(await mkdtemp(join(tmpdir(), "chip-composer-draft-")));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const ipFile = join(directory, "ip_a.sv");
  await writeFile(ipFile, "module ip_a(input clk); endmodule\n");

  const workbench = mockWorkbench();
  const diagnostics = new DrcDiagnosticsManager();
  const panel = new CanvasPanel(vscode.Uri.file(directory), { setLanguage() {}, setProject() {} },
    diagnostics, { appendLine: (message) => workbench.log.push(message) }, () => {});
  t.after(() => { panel.dispose(); diagnostics.dispose(); });

  const posts = [];
  const calls = [];
  let receive;
  const disposable = () => ({ dispose() {} });
  vscode.Uri.joinPath = (uri, ...segments) => vscode.Uri.file(join(uri.fsPath, ...segments));
  vscode.FileType = { File: 1 };
  vscode.workspace.fs = { stat: async () => ({ type: vscode.FileType.File }) };
  vscode.window.createWebviewPanel = () => ({
    dispose() {},
    reveal() {},
    onDidDispose: disposable,
    onDidChangeViewState: disposable,
    webview: {
      asWebviewUri: (uri) => uri,
      onDidReceiveMessage(listener) { receive = listener; return disposable(); },
      postMessage: (message) => posts.push(message),
    },
  });

  const draftPath = logicalDraftPath(directory);
  const draftYaml = "top: soc_top\noutput: soc_top.generated.sv\n";
  const editedYaml = `${draftYaml}connect:\n  - pin: TOP:clk -> u_a.clk\n`;
  const savedPath = join(directory, "saved_top.soc.yaml");
  const savedOutput = join(directory, "soc_top.generated.sv");
  const makeState = (yamlPath, code) => ({
    protocolVersion: 2, topModule: "soc_top", yamlPath, wrapperPath: savedOutput, wrapperCode: code,
    ipTree: [{ kind: "ip_package", id: "pkg:a", label: "ip_a.sv", topModule: "ip_a", sourcePath: ipFile, inCanvas: false, instanceNames: [], hierarchy: [] }],
    nodes: [], edges: [], drcFindings: [], lineIndex: { yaml: {}, verilog: {} },
  });

  panel.client = () => ({
    async request(method, params) {
      calls.push([method, params]);
      if (method === "project.instantiateIp") {
        return { state: makeState(params.filePath, "module soc_top(input clk); endmodule\n"), yamlText: editedYaml, fingerprint: "fp2", inputPaths: [ipFile], issues: [], lossless: true };
      }
      if (method === "project.updateText") {
        return { state: makeState(params.filePath, "module soc_top; endmodule\n"), yamlText: params.text, fingerprint: "fp1", inputPaths: [ipFile], issues: [], lossless: true };
      }
      if (method === "project.prepareSaveAs") {
        return {
          state: makeState(params.destination, "module soc_top(input clk); endmodule\n"),
          yamlText: editedYaml, fingerprint: "fp3", inputPaths: [ipFile], issues: [], lossless: true, outputPath: savedOutput,
        };
      }
      throw new Error(`Unexpected RPC: ${method}`);
    },
  });

  await panel.acceptSmart({
    mode: "draft", state: makeState(draftPath, "module soc_top; endmodule\n"),
    yamlText: draftYaml, fingerprint: "fp1", inputPaths: [ipFile], issues: [], lossless: true,
  }, draftPath);
  receive({ type: "ready", api: 1 });

  // Preview opened using virtual scheme, zero files added to the user's RTL directory
  assert.equal(workbench.shown.at(-1).editor.document.uri.scheme, PREVIEW_SCHEME);
  assert.equal(workbench.shown.at(-1).editor.document.getText(), "module soc_top; endmodule\n");
  assert.deepEqual(await readdir(directory), ["ip_a.sv"]);

  // Draft edit via v2.1 quickAdd strips ctx/requestId, updates virtual preview, writes nothing to disk
  const firstState = posts.findLast((m) => m.type === "state");
  assert.equal(firstState.mode, "draft");
  assert.equal(firstState.dirty, true);
  receive({ type: "quickAdd", ctx: firstState.ctx, requestId: "req-add", packageId: "pkg:a", position: { x: 100, y: 200 } });
  await waitForOperation(posts, "req-add");
  assert.deepEqual(calls.at(-1), ["project.instantiateIp", {
    moduleName: "ip_a", packageId: "pkg:a", position: { x: 100, y: 200 }, filePath: draftPath, text: draftYaml, bundleBuses: true,
  }]);
  assert.equal(workbench.shown.at(-1).editor.document.getText(), "module soc_top(input clk); endmodule\n");
  assert.deepEqual(await readdir(directory), ["ip_a.sv"]);
  const opResult = posts.findLast((m) => m.type === "operationResult");
  assert.equal(opResult.requestId, "req-add");
  assert.equal(opResult.ok, true);

  // Explicit Save As writes ONLY saved_top.soc.yaml (not the generated RTL file)
  vscode.window.showSaveDialog = async () => vscode.Uri.file(savedPath);
  const currentState = posts.findLast((m) => m.type === "state");
  receive({ type: "saveDraft", ctx: currentState.ctx, requestId: "req-save" });
  await waitForOperation(posts, "req-save");
  assert.deepEqual((await readdir(directory)).sort(), ["ip_a.sv", "saved_top.soc.yaml"]);
  assert.equal(await readFile(savedPath, "utf8"), editedYaml);
  assert.equal(posts.findLast((m) => m.type === "state").mode, "existing");
  assert.equal(posts.findLast((m) => m.type === "operationResult").ok, true);
});

test("v2.1 Webview IPC handles planStitch, applyStitch, previewInstance, cancelOpen, and stale revision recovery", async (t) => {
  const original = "top: top\n";
  const stitched = `${original}connect:\n  - pin: TOP:clk -> u_ip.clk\n`;
  const updated = `${stitched}# param W=16\n`;
  const wrapperCode = "module top; endmodule\n";
  const stitchedCode = "module top(input clk); endmodule\n";
  const updatedCode = "module top(input clk); /* W=16 */ endmodule\n";
  let currentFp = "fp-0";

  const env = await mutationWorkbench(t, "soc", original, (method, params, result) => {
    if (method === "project.load") {
      return { ...result(params.text, params.text === original ? wrapperCode : stitchedCode), fingerprint: currentFp, issues: [], lossless: true };
    }
    if (method === "project.planStitch") {
      return {
        planId: "plan-1", fingerprint: currentFp,
        rows: [{ id: "r1", source: "TOP:clk", target: "u_ip.clk", rule: "clk-rst", reason: "Unique clock",
          status: "ready", confidence: "high", checked: true, sourceWidth: 1, targetWidth: 1, allowedMappings: [] }],
        unmatched: [], planned: 1, skipped: 0, issues: [],
      };
    }
    if (method === "project.applyStitch") {
      currentFp = "fp-1";
      return { ...result(stitched, stitchedCode), fingerprint: currentFp, issues: [], lossless: true, applied: 1 };
    }
    if (method === "project.previewInstance") {
      const snap = result(updated, updatedCode);
      snap.state.nodes = [{
        id: "u_ip2", kind: "ip", title: "u_ip2", subtitle: "ip", params: { W: "16" },
        parameters: [{ name: "W", defaultExpr: "8", effective: "16", overridable: true }],
        yamlLine: 2, verilogLine: 2, sourceFile: "", sourceLine: null, hasError: false, hasWarning: false, busGroups: [],
      }];
      return { ...snap, fingerprint: "fp-2", issues: [], lossless: true, affectedConnIds: ["c1"] };
    }
    return { ...result(params.text, wrapperCode), fingerprint: currentFp, issues: [], lossless: true };
  });

  const { panel, posts, calls, ready, send } = env;
  const cancelled = [];
  panel.setOpenCanceller((scanId) => cancelled.push(scanId));
  ready(1);

  send({ type: "cancelOpen", scanId: "scan-42" });
  assert.deepEqual(cancelled, ["scan-42"]);

  const ctx0 = posts.findLast((m) => m.type === "state").ctx;
  const scope = { mode: "clk-rst", owners: ["u_ip"] };
  send({ type: "planStitch", ctx: ctx0, requestId: "req-plan", scope });
  await waitForOperation(posts, "req-plan");
  const planMsg = posts.find((m) => m.type === "stitchPlan");
  assert.equal(planMsg.requestId, "req-plan");
  assert.equal(planMsg.plan.planId, "plan-1");
  assert.equal("ctx" in calls.at(-1)[1], false);
  assert.equal("requestId" in calls.at(-1)[1], false);

  send({ type: "applyStitch", ctx: ctx0, requestId: "req-apply", planId: "plan-1", selected: [{ id: "r1" }] });
  const applyRes = await waitForOperation(posts, "req-apply");
  assert.equal(applyRes.requestId, "req-apply");
  assert.equal(applyRes.ok, true);
  assert.equal(applyRes.applied, 1);

  // Stale ctx0 is rejected with latest state + operationResult { ok: false }
  send({ type: "disconnect", ctx: ctx0, requestId: "req-stale", connIds: ["c1"] });
  const staleRes = await waitForOperation(posts, "req-stale");
  assert.equal(staleRes.requestId, "req-stale");
  assert.equal(staleRes.ok, false);
  assert.equal(staleRes.issues[0].code, "-32010");

  // Preview instance -> confirm updateInstance commits preview snapshot cleanly
  const ctx1 = posts.findLast((m) => m.type === "state").ctx;
  send({ type: "previewInstance", ctx: ctx1, requestId: "req-prev", instanceName: "u_ip", newName: "u_ip2", params: { W: "16" } });
  await waitForOperation(posts, "req-prev");
  const previewMsg = posts.find((m) => m.type === "instancePreview");
  assert.equal(previewMsg.requestId, "req-prev");
  assert.deepEqual(previewMsg.affectedConnIds, ["c1"]);
  assert.equal(previewMsg.parameters[0].effective, "16");

  send({ type: "updateInstance", ctx: ctx1, requestId: "req-upd", instanceName: "u_ip", newName: "u_ip2", params: { W: "16" } });
  assert.equal((await waitForOperation(posts, "req-upd")).ok, true);
  assert.equal(posts.findLast((m) => m.type === "state").state.wrapperCode, updatedCode);
});

test("v3.1 Webview routes synchronizer, bit-slice, cross-hierarchy trace, and bubble-up requests", async (t) => {
  const original = "top: top\n";
  const wrapper = "module top; endmodule\n";
  const trace = { endpointOrNet: "TOP:done", levelPath: [], fanin: [], fanout: [] };
  const env = await mutationWorkbench(t, "chip", original, async (method, params, snapshot) => {
    const { filePath, text } = params;
    if (method === "project.traceCrossHierarchy") return { trace };
    if (["project.insertSynchronizer", "project.updateBitSlice", "project.bubbleUpToTop"].includes(method)) {
      assert.equal(params.saveToDisk, true);
      const modifiedFiles = [filePath, join(dirname(filePath), "top.sv")];
      const result = { applied: !params.dryRun, topPortName: "done", modifiedFiles, conflicts: [] };
      const next = params.dryRun ? text : `${text}# ${method}\n`;
      const code = params.dryRun ? wrapper : `${wrapper}// ${method}\n`;
      if (!params.dryRun) {
        await writeFile(filePath, next);
        await writeFile(modifiedFiles[1], code);
      }
      const data = snapshot(next, code);
      return { ...data, canvasState: data.state, result };
    }
    return snapshot(text, wrapper);
  });
  const { ready, send, posts, calls, yamlPath, wrapperPath, log, panel } = env;
  ready(1);
  async function request(type, payload) {
    send({ type, payload, ctx: panel.context, requestId: type });
    await panel.pendingOperation;
    await wait(0);
    const reply = posts.findLast((message) => message.type === "operationResult" && message.requestId === type);
    assert.equal(reply.ok, true, JSON.stringify(reply));
  }

  const sync = { netName: "raw_status_err", dstEndpoint: "u_uart.ext_err_in", syncKind: "handshake" };
  await request("insertSynchronizer", sync);
  assert.deepEqual(calls.at(-1), ["project.insertSynchronizer", {
    ...sync, filePath: yamlPath, text: original, bundleBuses: true, saveToDisk: true,
  }]);
  assert.match(await readFile(wrapperPath, "utf8"), /project.insertSynchronizer/);

  const slice = { srcEndpoint: "u_ip.data", dstEndpoint: "u_sink.word", dstSlice: "[7:0]", originalConnId: "c1" };
  await request("updateBitSlice", slice);
  assert.equal(calls.at(-1)[1].originalConnId, "c1");
  assert.match(await readFile(yamlPath, "utf8"), /project.updateBitSlice/);

  await request("traceCrossHierarchy", { endpointOrNet: "TOP:done" });
  assert.deepEqual(posts.findLast((message) => message.type === "crossHierarchyTraceResult").payload, trace);

  await request("bubbleUpToTop", { instancePath: ["u_ip"], portName: "done" });
  assert.deepEqual(calls.slice(-2).map(([method, params]) => [method, params.dryRun]), [
    ["project.bubbleUpToTop", true], ["project.bubbleUpToTop", undefined],
  ]);
  assert.equal(posts.findLast((message) => message.type === "bubbleUpResult").payload.topPortName, "done");
  assert.match(posts.findLast((message) => message.type === "state").state.wrapperCode, /project.bubbleUpToTop/);
  assert.ok(log.includes("Exposed done at the chip top."));
});

test("v3.2 Webview routes broadcastDft, refreshes wrapper/canvas, and shows localized toast", async (t) => {
  const original = "top: top\n";
  const wrapper = "module top; endmodule\n";
  const env = await mutationWorkbench(t, "chip", original, async (method, params, snapshot) => {
    const { filePath, text } = params;
    if (method === "project.broadcastDft") {
      assert.equal(params.saveToDisk, true);
      const next = `${text}# ${method}:${params.topPortName}\n`;
      const code = `${wrapper}// ${method}:${params.topPortName}\n`;
      await writeFile(filePath, next);
      await writeFile(join(dirname(filePath), "top.sv"), code);
      const data = snapshot(next, code);
      return {
        ...data,
        canvasState: data.state,
        result: {
          applied: true,
          signal_kind: params.signalKind,
          top_port_name: params.topPortName || params.signalKind,
          net_name: params.topPortName || params.signalKind,
          connected_pins: params.targets ?? ["u_ip.scan_mode"],
          cleared_tie_offs: ["u_ip.scan_mode"],
          skipped_pins: [],
        },
      };
    }
    return snapshot(text, wrapper);
  });
  const { ready, send, posts, calls, yamlPath, wrapperPath, log, panel } = env;
  ready(1);

  const payload = { signalKind: "scan_mode", topPortName: "chip_scan_mode", targets: ["u_ip.scan_mode", "u_uart.scan_mode"] };
  send({ type: "broadcastDft", payload, ctx: panel.context, requestId: "req-dft" });
  await panel.pendingOperation;
  await wait(0);

  const reply = posts.findLast((message) => message.type === "operationResult" && message.requestId === "req-dft");
  assert.equal(reply.ok, true, JSON.stringify(reply));
  assert.equal(reply.applied, 2);
  assert.deepEqual(calls.at(-1), ["project.broadcastDft", {
    ...payload, filePath: yamlPath, text: original, bundleBuses: true, saveToDisk: true,
  }]);
  assert.match(await readFile(wrapperPath, "utf8"), /project\.broadcastDft:chip_scan_mode/);
  assert.match(posts.findLast((message) => message.type === "state").state.wrapperCode, /project\.broadcastDft:chip_scan_mode/);
  assert.ok(log.includes("Broadcast DFT signal chip_scan_mode to 2 pin(s)."));
});

test("v2.3.0 webview messages route syncDiff, saveRegions (layout-only), and SV interface connect cleanly", async (t) => {
  const directory = await realpath(await mkdtemp(join(tmpdir(), "chip-composer-v23-panel-")));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const yamlPath = join(directory, "top.soc.yaml");
  const wrapperPath = join(directory, "top.sv");
  const original = "top: top\nlanguage: sv\n";
  const withRegions = `${original}regions:\n  - id: r1\n    label: Core\n    nodes: [u_m, u_s]\n`;
  const withIface = `${withRegions}interfaces:\n  - type: apb_if\n    name: u_apb_if_0\n    source: u_m.m_apb\n    destination: u_s.s_apb\n`;
  const migratedYaml = `${withIface}# migrated\n`;
  const baseWrapper = "module top; endmodule\n";
  const ifaceWrapper = "module top; apb_if u_apb_if_0 (); endmodule\n";
  const migratedWrapper = "module top; /* migrated */ endmodule\n";
  await writeFile(yamlPath, original);
  await writeFile(wrapperPath, baseWrapper);

  const posts = [];
  const calls = [];
  mockWorkbench();
  const makeState = (yamlText, wrapperCode, regions = []) => ({
    yamlText,
    inputPaths: [],
    fingerprint: `fp-${yamlText.length}`,
    lossless: true,
    issues: [],
    state: {
      protocolVersion: 2,
      topModule: "top",
      language: "sv",
      yamlPath,
      wrapperPath,
      wrapperCode,
      stats: { ips: 2, modules: 2, connections: 0, topPorts: 0, drcErrors: 0, drcWarnings: 0 },
      ipTree: [],
      regions,
      nodes: [
        {
          id: "u_m", kind: "ip", title: "u_m", subtitle: "apb_m", params: {}, yamlLine: 1, verilogLine: 1,
          sourceFile: "", sourceLine: null, hasError: false, hasWarning: false,
          busGroups: [{
            id: "u_m.m_apb", label: "m_apb", protocol: "", side: "right", count: 1,
            pins: [{
              endpoint: "u_m.m_apb", portName: "m_apb", direction: "INOUT", width: null, range: "",
              connected: false, tieOff: "", stale: false, hasError: false, hasWarning: false,
              yamlLine: 1, verilogLine: 1, signalKind: "sv_interface",
            }],
          }],
        },
        {
          id: "u_s", kind: "ip", title: "u_s", subtitle: "apb_s", params: {}, yamlLine: 1, verilogLine: 1,
          sourceFile: "", sourceLine: null, hasError: false, hasWarning: false,
          busGroups: [{
            id: "u_s.s_apb", label: "s_apb", protocol: "", side: "left", count: 1,
            pins: [{
              endpoint: "u_s.s_apb", portName: "s_apb", direction: "INOUT", width: null, range: "",
              connected: false, tieOff: "", stale: false, hasError: false, hasWarning: false,
              yamlLine: 1, verilogLine: 1, signalKind: "sv_interface",
            }],
          }],
        },
      ],
      edges: [],
      drcFindings: [],
      lineIndex: { yaml: {}, verilog: {} },
    },
  });

  const panel = new CanvasPanel(vscode.Uri.file(directory), { setLanguage() {}, setProject() {} },
    { clear() {}, update() {} }, { appendLine() {} }, () => {});
  t.after(() => panel.dispose());
  panel.view.open = async () => {};
  panel.view.post = (message) => posts.push(message);
  panel.view.setTitle = () => {};
  panel.client = () => ({
    async request(method, params) {
      calls.push([method, params]);
      if (method === "project.saveRegions") return makeState(withRegions, "SHOULD_NOT_BE_WRITTEN", params.regions);
      if (method === "project.connectInterface") {
        return { ...makeState(withIface, ifaceWrapper, [{ id: "r1", label: "Core", nodeIds: ["u_m", "u_s"] }]), binding: { interfaceType: "apb_if" } };
      }
      if (method === "project.syncDiff") {
        return {
          hasChanges: true,
          modules: [{ module: "apb_m", addedPorts: [], removedPorts: [], widthChangedPorts: [] }],
          affectedConnections: [],
          suggestedRenames: [{ oldPort: "u_m.old_p", newPort: "u_m.new_p", confidence: 0.9 }],
        };
      }
      if (method === "project.applySyncDiff") {
        return { ...makeState(migratedYaml, migratedWrapper), summary: { renamed_connections: 1 } };
      }
      return makeState(params.text, baseWrapper);
    },
  });

  await panel.open(vscode.Uri.file(yamlPath));
  panel.receive({ type: "ready", api: 1 });
  const ctx0 = posts.findLast((m) => m.type === "state").ctx;

  // 1. saveRegions is layout-only: YAML updated, RTL wrapper untouched on disk!
  panel.receive({ type: "saveRegions", ctx: ctx0, requestId: "req-reg", regions: [{ id: "r1", label: "Core", nodeIds: ["u_m", "u_s"] }] });
  await panel.pendingOperation;
  assert.equal(calls.at(-1)[0], "project.saveRegions");
  assert.equal(await readFile(wrapperPath, "utf8"), baseWrapper);
  assert.equal(await readFile(yamlPath, "utf8"), withRegions);

  // 2. connect between sv_interface pins routes to project.connectInterface!
  const ctx1 = posts.findLast((m) => m.type === "state").ctx;
  panel.receive({ type: "connect", ctx: ctx1, requestId: "req-if", source: "u_m.m_apb", target: "u_s.s_apb" });
  await panel.pendingOperation;
  assert.equal(calls.at(-1)[0], "project.connectInterface");
  assert.equal(calls.at(-1)[1].destination, "u_s.s_apb");
  assert.equal(await readFile(wrapperPath, "utf8"), ifaceWrapper);

  // 3. requestSyncDiff posts syncDiffResult with ctx + requestId + diff
  const ctx2 = posts.findLast((m) => m.type === "state").ctx;
  panel.receive({ type: "requestSyncDiff", ctx: ctx2, requestId: "req-diff" });
  await panel.pendingOperation;
  const diffMsg = posts.find((m) => m.type === "syncDiffResult");
  assert.equal(diffMsg.requestId, "req-diff");
  assert.deepEqual(diffMsg.ctx, ctx2);
  assert.equal(diffMsg.diff.hasChanges, true);

  // 4. applySyncDiff refreshes RTL wrapper and Canvas state
  panel.receive({ type: "applySyncDiff", ctx: ctx2, requestId: "req-apply-diff", acceptRenames: [["u_m.old_p", "u_m.new_p"]] });
  await panel.pendingOperation;
  assert.equal(calls.at(-1)[0], "project.applySyncDiff");
  assert.deepEqual(calls.at(-1)[1].acceptRenames, [["u_m.old_p", "u_m.new_p"]]);
  assert.equal(await readFile(wrapperPath, "utf8"), migratedWrapper);
});

test("v2.4 CanvasPanel handles exportReviewPack IPC, IP-XACT import/export, and configureBusTemplates", async (t) => {
  const directory = await realpath(await mkdtemp(join(tmpdir(), "chip-composer-v24-panel-")));
  const yamlPath = join(directory, "soc_top.soc.yaml");
  const wrapperPath = join(directory, "soc_top.sv");
  const xmlPath = join(directory, "peri_ip.xml");
  const reviewHtml = join(directory, "review_pack", "soc_top_review_pack.html");
  const reviewMd = join(directory, "review_pack", "soc_top_review_pack.md");
  const baseYaml = "top: soc_top\nlanguage: sv\n";
  const withTemplatesYaml = `${baseYaml}bus_templates:\n  - name: CUSTOM_CMD\n`;
  const withIpxactYaml = `${withTemplatesYaml}packages:\n  peri_ip:\n    from: peri_ip.xml\n`;
  await writeFile(yamlPath, baseYaml);
  await writeFile(wrapperPath, "module soc_top; endmodule\n");
  await writeFile(xmlPath, "<ipxact:component/>");
  t.after(() => rm(directory, { recursive: true, force: true }));

  const calls = [];
  const openedExternal = [];
  const shownDocs = [];
  const infos = [];
  const quickPickQueue = [
    { label: "IEEE 1685-2014 (Recommended)", schemaVersion: "1685-2014" },
    { label: "Import & Place on Canvas", place: true },
    { label: "Insert Starter Custom Bus Template & Team Header", action: "starter" },
  ];

  mockWorkbench();
  vscode.window.showQuickPick = async () => quickPickQueue.shift();
  vscode.window.showSaveDialog = async () => vscode.Uri.file(xmlPath);
  vscode.window.showInformationMessage = async (message, ...buttons) => {
    infos.push(message);
    if (buttons.includes("Open HTML in Browser")) return "Open HTML in Browser";
    if (buttons.includes("Open XML")) return "Open XML";
    return undefined;
  };
  const origShowDoc = vscode.window.showTextDocument;
  vscode.window.showTextDocument = async (doc, opts) => {
    shownDocs.push(doc.uri?.fsPath ?? doc.fsPath);
    return origShowDoc(doc, opts);
  };
  const origEnv = vscode.env;
  vscode.env = { openExternal: async (uri) => { openedExternal.push(uri.fsPath); return true; } };
  t.after(() => { vscode.env = origEnv; });

  const makeState = (yamlText) => ({
    yamlText,
    fingerprint: `fp-${yamlText.length}`,
    inputPaths: [yamlPath],
    issues: [],
    lossless: true,
    state: {
      protocolVersion: 2,
      topModule: "soc_top",
      language: "sv",
      yamlPath,
      wrapperPath,
      wrapperCode: "module soc_top; endmodule\n",
      stats: { ips: 0, modules: 0, connections: 0, topPorts: 0, drcErrors: 0, drcWarnings: 0 },
      ipTree: [],
      nodes: [],
      edges: [],
      drcFindings: [],
      lineIndex: { yaml: {}, verilog: {} },
    },
  });

  const panel = new CanvasPanel(vscode.Uri.file(directory), { setLanguage() {}, setProject() {} },
    { clear() {}, update() {} }, { appendLine() {} }, () => {});
  t.after(() => panel.dispose());
  panel.view.open = async () => {};
  panel.view.post = () => {};
  panel.view.setTitle = () => {};
  panel.client = () => ({
    async request(method, params) {
      calls.push([method, params]);
      if (method === "project.exportReviewPack") {
        return {
          outputDir: join(directory, "review_pack"),
          markdownPath: reviewMd,
          htmlPath: reviewHtml,
          svgPath: join(directory, "review_pack", "soc_top_architecture.svg"),
          summary: { signoff_status: "PASS" },
        };
      }
      if (method === "project.exportIpxact") {
        return { xmlPath, vlnv: "soc.composer:soc:soc_top:1.0", schemaVersion: params.schemaVersion, portCount: 2, busInterfaceCount: 1 };
      }
      if (method === "project.importIpxact") {
        return { ...makeState(withIpxactYaml), vlnv: "soc.composer:ip:peri_ip:1.0", moduleName: "peri_ip", portCount: 4, busInterfaceCount: 1, warnings: [] };
      }
      if (method === "project.getTeamConventions") {
        return { busTemplates: [], naming: null };
      }
      if (method === "project.saveTeamConventions") {
        return { ...makeState(withTemplatesYaml), teamConventions: { busTemplates: params.busTemplates, naming: params.naming } };
      }
      return makeState(params.text ?? baseYaml);
    },
  });

  await panel.open(vscode.Uri.file(yamlPath));
  panel.receive({ type: "ready", api: 1 });

  // 1. Live Canvas SVG exportReviewPack IPC
  const liveSvg = '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0 L10 10" stroke="#0284c7"/></svg>';
  panel.receive({ type: "exportReviewPack", payload: { canvasSvg: liveSvg, lang: "zh" } });
  await wait(30);
  const reviewCall = calls.find(([m]) => m === "project.exportReviewPack");
  assert.ok(reviewCall);
  assert.equal(reviewCall[1].canvasSvg, liveSvg);
  assert.equal(reviewCall[1].lang, "zh");
  assert.deepEqual(openedExternal, [reviewHtml]);

  // 2. exportIpxact
  await panel.exportIpxact();
  const expCall = calls.find(([m]) => m === "project.exportIpxact");
  assert.ok(expCall);
  assert.equal(expCall[1].schemaVersion, "1685-2014");
  assert.ok(shownDocs.includes(xmlPath));

  // 3. importIpxact
  await panel.importIpxact(vscode.Uri.file(xmlPath));
  const impCall = calls.find(([m]) => m === "project.importIpxact");
  assert.ok(impCall);
  assert.equal(impCall[1].xmlPath, xmlPath);
  assert.equal(impCall[1].place, true);

  // 4. configureBusTemplates
  await panel.configureBusTemplates();
  const saveConvCall = calls.find(([m]) => m === "project.saveTeamConventions");
  assert.ok(saveConvCall);
  assert.equal(saveConvCall[1].busTemplates[0].name, "CUSTOM_CMD");
  assert.ok(saveConvCall[1].naming.header_template.includes("{company}"));
});

test("v3.3 CanvasPanel forwards portOrder/edgeWaypoints in layout-only saveLayout and handles computeArchDiff IPC", async (t) => {
  const directory = await realpath(await mkdtemp(join(tmpdir(), "chip-composer-v33-panel-")));
  const yamlPath = join(directory, "asic_chip_top.chip.yaml");
  const wrapperPath = join(directory, "asic_chip_top.sv");
  const baseYaml = "top: asic_chip_top\nlanguage: sv\n";
  const layoutYaml = `${baseYaml}layout:\n  u_cpu: { x: 120, y: 80 }\n  port_order:\n    u_cpu: [u_cpu.clk_sys, u_cpu.irq_lo]\n  edge_waypoints:\n    edge_alarm: [{ x: 300, y: 180 }]\n`;
  const wrapperContent = "module asic_chip_top; endmodule\n";
  await writeFile(yamlPath, baseYaml);
  await writeFile(wrapperPath, wrapperContent);
  t.after(() => rm(directory, { recursive: true, force: true }));

  const calls = [];
  const posted = [];
  mockWorkbench();

  const makeState = (yamlText, overrides = {}) => ({
    yamlText,
    fingerprint: `fp-${yamlText.length}`,
    inputPaths: [yamlPath],
    issues: [],
    lossless: true,
    state: {
      protocolVersion: 2,
      topModule: "asic_chip_top",
      language: "sv",
      yamlPath,
      wrapperPath,
      wrapperCode: wrapperContent,
      stats: { ips: 1, modules: 1, connections: 1, topPorts: 1, drcErrors: 0, drcWarnings: 0 },
      ipTree: [],
      nodes: [],
      edges: [],
      drcFindings: [],
      lineIndex: { yaml: {}, verilog: {} },
      ...overrides,
    },
  });

  const archDiffPayload = {
    diff: {
      baseLabel: "HEAD~1",
      headLabel: "working",
      instanceDiffs: [{ name: "u_sync_alarm", status: "added", module: "cdc_2ff_sync" }],
      netDiffs: [{ netName: "raw_alarm", status: "modified", detail: "Synchronizer inserted" }],
      topPortDiffs: [],
      tieOffDiffs: [],
      crossingDiffs: [{ kind: "cdc", netName: "raw_alarm", status: "resolved" }],
      nodeStatuses: { u_sync_alarm: "added" },
      edgeStatuses: { raw_alarm: "modified" },
      summary: { addedInstances: 1, removedInstances: 0, modifiedInstances: 0, addedNets: 0, removedNets: 0, modifiedNets: 1, resolvedCrossings: 1, newCrossings: 0 },
    },
    gitRefs: [{ ref: "HEAD", label: "HEAD (abc1234)" }, { ref: "HEAD~1", label: "HEAD~1 (def5678)" }],
  };

  const panel = new CanvasPanel(vscode.Uri.file(directory), { setLanguage() {}, setProject() {} },
    { clear() {}, update() {} }, { appendLine() {} }, () => {});
  t.after(() => panel.dispose());
  panel.view.open = async () => {};
  panel.view.post = (message) => { posted.push(message); };
  panel.view.setTitle = () => {};
  panel.client = () => ({
    async request(method, params) {
      calls.push([method, params]);
      if (method === "project.saveLayout") {
        return makeState(layoutYaml, {
          savedPositions: params.positions,
          portOrder: params.portOrder,
          edgeWaypoints: params.edgeWaypoints,
        });
      }
      if (method === "project.computeArchDiff") {
        return archDiffPayload;
      }
      return makeState(params.text ?? baseYaml, { gitRefs: archDiffPayload.gitRefs });
    },
  });

  await panel.open(vscode.Uri.file(yamlPath));
  panel.receive({ type: "ready", api: 1 });
  const ctx = panel.context;

  // 1. saveLayout forwards portOrder & edgeWaypoints without touching RTL wrapper
  const positions = { u_cpu: { x: 120, y: 80 } };
  const portOrder = { u_cpu: ["u_cpu.clk_sys", "u_cpu.irq_lo"] };
  const edgeWaypoints = { edge_alarm: [{ x: 300, y: 180 }] };
  panel.receive({ type: "saveLayout", positions, portOrder, edgeWaypoints, ctx, requestId: "req-layout" });
  await wait(30);
  const saveCall = calls.find(([m]) => m === "project.saveLayout");
  assert.ok(saveCall);
  assert.deepEqual(saveCall[1].positions, positions);
  assert.deepEqual(saveCall[1].portOrder, portOrder);
  assert.deepEqual(saveCall[1].edgeWaypoints, edgeWaypoints);
  assert.equal(await readFile(wrapperPath, "utf8"), wrapperContent);
  assert.equal(await readFile(yamlPath, "utf8"), layoutYaml);

  // 2. computeArchDiff posts archDiffResult back to Webview with matching ctx/requestId
  const nextCtx = panel.context;
  panel.receive({ type: "computeArchDiff", payload: { gitRef: "HEAD~1" }, ctx: nextCtx, requestId: "req-diff" });
  await wait(30);
  const diffCall = calls.find(([m]) => m === "project.computeArchDiff");
  assert.ok(diffCall);
  assert.equal(diffCall[1].gitRef, "HEAD~1");
  const diffMsg = posted.find((m) => m.type === "archDiffResult");
  assert.ok(diffMsg);
  assert.equal(diffMsg.requestId, "req-diff");
  assert.deepEqual(diffMsg.payload, archDiffPayload);
});

test("v3.4 CanvasPanel forwards tape-out actions and opens localized export links", async (t) => {
  const directory = await realpath(await mkdtemp(join(tmpdir(), "chip-composer-v34-panel-")));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const yamlPath = join(directory, "tapeout.chip.yaml");
  const wrapperPath = join(directory, "tapeout.sv");
  const sdcPath = join(directory, "tapeout_constraints.sdc");
  const upfPath = join(directory, "tapeout_power.upf");
  const padWrapperPath = join(directory, "tapeout_pad_top.sv");
  const pinoutMdPath = join(directory, "tapeout_pinout.md");
  const yamlText = "top: tapeout\nlanguage: sv\n";
  const wrapperCode = "module tapeout; endmodule\n";
  await Promise.all([writeFile(yamlPath, yamlText), writeFile(wrapperPath, wrapperCode),
    writeFile(upfPath, "# IEEE 1801 UPF 2.1"), writeFile(padWrapperPath, wrapperCode)]);

  const { shown } = mockWorkbench();
  const notifications = [];
  vscode.window.showInformationMessage = async (text, ...labels) => {
    notifications.push([text, labels]);
    return labels.includes("打开 UPF") ? "打开 UPF" : "打开封装 RTL";
  };
  const posted = [];
  const calls = [];
  const smokeResult = {
    passed: true, exitCode: 0, topModule: "tapeout", cyclesRun: 40, clocksDriven: ["clk_sys", "clk_peri"],
    resetsDriven: ["rst_sys_n"], outputsChecked: 3, summary: "Smoke simulation passed", stdout: "SMOKE_PASS",
    stderr: "", durationMs: 42,
  };
  const panel = new CanvasPanel(vscode.Uri.file(directory), { setLanguage() {}, setProject() {} },
    { clear() {}, update() {} }, { appendLine() {} }, () => {});
  t.after(() => panel.dispose());
  panel.view.open = async () => {};
  panel.view.post = (message) => { posted.push(message); };
  panel.view.setTitle = () => {};
  panel.client = () => ({
    async request(method, params) {
      calls.push([method, params]);
      if (method === "project.exportSdcUpf") return {
        sdcPath, upfPath, clockCount: 2, powerDomainCount: 2, summary: "2 clocks, 2 power domains", issues: [],
      };
      if (method === "project.exportPadWrapper") return { padWrapperPath, pinoutMdPath };
      if (method === "project.runSmokeSim") return smokeResult;
      return {
        yamlText, inputPaths: [yamlPath], lossless: true,
        state: { protocolVersion: 2, topModule: "tapeout", language: "sv", yamlPath, wrapperPath, wrapperCode,
          stats: { drcErrors: 0, drcWarnings: 0 }, ipTree: [], nodes: [], edges: [], drcFindings: [],
          lineIndex: { yaml: {}, verilog: {} } },
      };
    },
  });

  await panel.open(vscode.Uri.file(yamlPath));
  await panel.handleMessage({ type: "ready", api: 1 });
  await panel.handleMessage({ type: "toggleLanguage", language: "zh" });
  for (const type of ["exportSdcUpf", "exportPadWrapper", "runSmokeSim"]) {
    await panel.handleMessage({ type });
    assert.deepEqual(calls.find(([method]) => method === `project.${type}`)?.[1], { filePath: yamlPath, text: yamlText });
  }
  assert.deepEqual(notifications.map(([, labels]) => labels), [["打开 SDC", "打开 UPF"], ["打开封装 RTL", "打开引脚表"]]);
  assert.deepEqual(shown.map(({ editor }) => editor.document.uri.fsPath), [wrapperPath, upfPath, padWrapperPath]);
  const sdc = posted.find(({ type }) => type === "sdcUpfResult");
  assert.equal(sdc.payload.summary, "2 个时钟，2 个电源域");
  assert.equal(sdc.payload.upfPath, upfPath);
  assert.equal(sdc.payload.issueCount, 0);
  assert.deepEqual(posted.find(({ type }) => type === "smokeSimResult").payload, smokeResult);
});

test("allows read-only and surgical signoff and table exports with the active model", async (t) => {
  for (const [mode, editMode] of [["inspect", "readonly"], ["existing", "surgical"]]) {
    const cases = [];
    const { panel, posts, originalRtlPath } = await sourceWorkbench(t, (method, params) => {
      cases.push([method, params]);
      if (method === "project.exportTable") return { outputPath: params.outputPath };
      if (method === "project.exportSdcUpf") return { sdcPath: "out.sdc", upfPath: "out.upf", issues: [] };
      if (method === "project.exportPadWrapper") return { padWrapperPath: "pads.sv", pinoutMdPath: "pads.md" };
      if (method === "project.runSmokeSim") return { passed: true, summary: "Complete", stdout: "", stderr: "" };
      throw new Error("Unexpected RPC " + method);
    }, mode);
    assert.equal(posts.findLast(({ type }) => type === "state").editMode, editMode);
    vscode.window.showSaveDialog = async ({ defaultUri }) => defaultUri;
    await panel.exportTable();
    await panel.exportSdcUpf();
    await panel.exportPadWrapper();
    await panel.runSmokeSim();
    assert.deepEqual(cases.map(([method]) => method), [
      "project.exportTable", "project.exportSdcUpf", "project.exportPadWrapper", "project.runSmokeSim",
    ]);
    assert.equal(cases.every(([, { text }]) => text.includes("original_rtl: handwritten.v")), true);
    assert.equal((await readFile(originalRtlPath, "utf8")).includes("always"), true);
  }
});

test("loads Git refs only on demand with a legacy RPC fallback and allows local chunk and worker CSP sources", async (t) => {
  let legacy = false;
  const { panel, posts, calls, ready } = await mutationWorkbench(t, "chip", "top: top\n", (method, params, snapshot) => {
    if (method === "project.listGitRefs") {
      if (legacy) throw new RpcError(-32601, "Method not found");
      return { gitRefs: [{ ref: "HEAD~1", label: "Previous commit" }] };
    }
    return snapshot(params.text, "module top; endmodule\n");
  });
  ready(1);
  assert.equal(calls.some(([method]) => method === "project.listGitRefs"), false);
  await panel.handleMessage({ type: "listGitRefs" });
  assert.deepEqual(posts.at(-1), { type: "gitRefs", gitRefs: [{ ref: "HEAD~1", label: "Previous commit" }] });
  legacy = true;
  await panel.handleMessage({ type: "listGitRefs" });
  assert.deepEqual(posts.at(-1), { type: "gitRefs", gitRefs: [] });
  const html = await panel.view.renderHtml({
    cspSource: "local-origin", asWebviewUri: ({ fsPath }) => fsPath,
  }, vscode.Uri.file("/assets"));
  assert.match(html, /script-src 'nonce-[^']+' local-origin; connect-src local-origin; worker-src blob: local-origin;/);
  assert.match(html, /type="module" src="[^"]+index\.js"/);
});

test("confirms a surgical patch and checks the original SHA-256 again before applying it", async (t) => {
  const { createHash } = require("node:crypto");
  const hash = (text) => createHash("sha256").update(text).digest("hex");
  let preview;
  const { panel, calls, originalRtlPath, originalText, yamlPath } = await sourceWorkbench(t, async (method, params) => {
    if (method === "project.previewRtlChanges") return preview;
    if (method !== "project.applySurgicalPatch") throw new Error("Unexpected RPC " + method);
    assert.equal(params.filePath, yamlPath);
    assert.equal(params.expectedOriginalSha256, hash(originalText));
    await writeFile(originalRtlPath, preview.proposedText);
    return { ok: true, appliedPath: originalRtlPath, newSha256: hash(preview.proposedText), hunkCount: 1 };
  }, "existing");
  panel.activeState.sourceHasChanges = true;
  preview = { canApplyPatch: true, hasChanges: true, originalText, proposedText: originalText.replace("tap = clk", "tap = !clk") };
  vscode.window.showWarningMessage = async (_message, options, apply) => {
    assert.equal(options.modal, true);
    await writeFile(originalRtlPath, "// external edit\n" + originalText);
    return apply;
  };
  await assert.rejects(panel.applySurgicalPatch(), /Original RTL or the project changed/);
  assert.equal(calls.some(([method]) => method === "project.applySurgicalPatch"), false);
  assert.match(await readFile(originalRtlPath, "utf8"), /external edit/);

  await writeFile(originalRtlPath, originalText);
  vscode.window.showWarningMessage = async (_message, _options, apply) => apply;
  await panel.applySurgicalPatch();
  assert.equal(await readFile(originalRtlPath, "utf8"), preview.proposedText);
});

test("v3.5.1 Save As picks non-colliding default filename, normalizes bare .yaml, and surfaces failures via error toast", async (t) => {
  const { panel, posts, yamlPath } = await sourceWorkbench(t);
  const dir = dirname(yamlPath);
  const existingDefault = join(dir, "apb_wdt_asild.chip.yaml");
  await writeFile(existingDefault, "top: old\n");

  const shownErrors = [];
  vscode.window.showErrorMessage = async (msg) => { shownErrors.push(msg); };

  // 1. Failing saveDraft via versioned webview request MUST show an error toast (never silently swallow).
  vscode.window.showSaveDialog = async ({ defaultUri }) => {
    assert.equal(defaultUri.fsPath, join(dir, "apb_wdt_asild.2.chip.yaml"));
    return vscode.Uri.file(existingDefault);
  };
  const currentCtx = panel.context;
  panel.receive({ type: "saveDraft", ctx: currentCtx, requestId: "req-save-fail" });
  const failReply = await waitForOperation(posts, "req-save-fail");
  assert.equal(failReply.ok, false);
  assert.equal(shownErrors.length, 1);
  assert.match(shownErrors[0], /already exists/);

  // 2. Picking a bare .yaml filename normalizes to .chip.yaml and succeeds cleanly.
  vscode.window.showSaveDialog = async () => vscode.Uri.file(join(dir, "fresh_top.yaml"));
  panel.receive({ type: "saveDraft", ctx: panel.context, requestId: "req-save-norm" });
  const okReply = await waitForOperation(posts, "req-save-norm");
  assert.equal(okReply.ok, true);
  assert.match(await readFile(join(dir, "fresh_top.chip.yaml"), "utf8"), /original_rtl: handwritten\.v/);
  assert.equal(posts.findLast(({ type }) => type === "state").mode, "existing");
});
