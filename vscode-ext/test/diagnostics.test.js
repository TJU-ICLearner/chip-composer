const assert = require("node:assert/strict");
const { join } = require("node:path");
const { test } = require("node:test");
const { diagnosticsByUri, requireWithVscode, vscode } = require("./vscodeStub");
const { DrcDiagnosticsManager, SocComposerCodeActionProvider } = requireWithVscode("../out/diagnostics");

const root = join(__dirname, "workspace");
const yamlPath = join(root, "soc_top.yaml");
const wrapperPath = join(root, "soc_top.v");
const baseFinding = {
  ruleId: "UNDRIVEN_INPUT", severity: "ERROR", instance: "u_dma", port: "en", endpoint: "u_dma.en",
  net: "", description: "Enable is undriven", rtlFile: "rtl/dma.sv", rtlLine: 9,
  yamlLine: 4, verilogLine: 7, waived: false,
  quickFixes: [
    { id: "tie_off_0", action: "tie_off_0", title: "Tie Input to Zero", endpoint: "u_dma.en" },
    { id: "waive", action: "waive", title: "Add DRC Waiver (UNDRIVEN_INPUT)", endpoint: "u_dma.en", ruleId: "UNDRIVEN_INPUT" },
  ],
};

test("publishes one Problems entry per finding, regardless of whether YAML is open", (t) => {
  const manager = new DrcDiagnosticsManager();
  t.after(() => { manager.dispose(); vscode.workspace.textDocuments = []; });
  const originalRtlPath = join(root, "original.sv");
  const wrapperUri = vscode.Uri.file(originalRtlPath);
  const mapped = { ...baseFinding, rtlFile: wrapperPath, rtlLine: 30 };
  const waived = { ...baseFinding, ruleId: "WAIVED", waived: true };
  const state = { yamlPath, wrapperPath, originalRtlPath, sourceLineMap: { "pin:u_dma.en": 42 },
    drcFindings: [mapped, baseFinding, waived] };
  function verify() {
    manager.update(state, undefined, { wrapperUri, editable: true });
    assert.equal(diagnosticsByUri.has(yamlPath), false);
    assert.equal(diagnosticsByUri.has(wrapperPath), false);
    assert.equal(diagnosticsByUri.get(originalRtlPath)[0].range.start.line, 41);
    assert.equal(diagnosticsByUri.get(join(root, "rtl/dma.sv"))[0].range.start.line, 8);
    assert.equal([...diagnosticsByUri.values()].flat().length, 2);
  }
  verify();
  vscode.workspace.textDocuments = [{ uri: vscode.Uri.file(yamlPath), lineCount: 15 }];
  verify();
});

test("offers native actions with their original finding and ignores unrelated diagnostics", (t) => {
  const manager = new DrcDiagnosticsManager();
  t.after(() => manager.dispose());
  const output = {
    ...baseFinding, endpoint: "u_dma.done",
    quickFixes: [{ id: "export_to_top", action: "export_to_top", title: "Export to Wrapper Top Port", endpoint: "u_dma.done" }],
  };
  manager.update({ yamlPath, wrapperPath, drcFindings: [baseFinding, output] });
  const rtl = join(root, "rtl/dma.sv");
  const [inputDiagnostic, outputDiagnostic] = diagnosticsByUri.get(rtl);
  const provider = new SocComposerCodeActionProvider(manager);
  const document = { uri: vscode.Uri.file(rtl) };
  const copiedDiagnostic = { ...inputDiagnostic };
  const actions = provider.provideCodeActions(document, undefined, {
    diagnostics: [copiedDiagnostic, outputDiagnostic, { ...inputDiagnostic, source: "another-extension" }],
  });
  assert.deepEqual(actions.map(({ title }) => title), [
    "Tie-off 0", "Add DRC Waiver...", "Locate in IP Canvas", "Export to Wrapper Top Port", "Locate in IP Canvas",
  ]);
  assert.equal(actions[0].kind, vscode.CodeActionKind.QuickFix);
  assert.equal(actions[0].diagnostics[0], copiedDiagnostic);
  assert.deepEqual(actions[0].command.arguments, [{
    projectPath: yamlPath, finding: baseFinding, fix: { ...baseFinding.quickFixes[0], title: "Tie-off 0" },
  }]);
});

test("keeps text parse errors separate from DRC and restricts read-only quick fixes to locate", (t) => {
  const manager = new DrcDiagnosticsManager();
  t.after(() => manager.dispose());
  const yamlUri = vscode.Uri.file(yamlPath);
  const previewUri = vscode.Uri.from({ scheme: "chip-composer-preview", path: "/sess-1/soc_top.v" });
  const ctx = { sessionId: "sess-1", revision: 2, instancePath: [] };
  const finding = { ...baseFinding, rtlFile: "", rtlLine: 0, id: "finding-1" };

  manager.showTextError(yamlUri, "Line 3: bad yaml", 3);
  manager.update({ yamlPath, wrapperPath, drcFindings: [finding] }, ctx, { wrapperUri: previewUri, editable: false });
  assert.equal(diagnosticsByUri.get(yamlPath)[0].message, "Line 3: bad yaml");

  const previewDiagnostics = diagnosticsByUri.get(previewUri.fsPath);
  assert.equal(previewDiagnostics.length, 1);
  const provider = new SocComposerCodeActionProvider(manager);
  const actions = provider.provideCodeActions({ uri: previewUri }, undefined, { diagnostics: previewDiagnostics });
  assert.deepEqual(actions.map((action) => action.title), ["Locate in IP Canvas"]);
  assert.deepEqual(actions[0].command.arguments[0].ctx, ctx);
  assert.equal(actions[0].command.arguments[0].findingId, "finding-1");

  manager.clearTextError(yamlUri);
  assert.equal(diagnosticsByUri.has(yamlPath), false);
  assert.equal(diagnosticsByUri.get(previewUri.fsPath).length, 1);
});
