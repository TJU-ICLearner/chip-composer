const assert = require("node:assert/strict");
const { realpathSync, writeFileSync } = require("node:fs");
const path = require("node:path");
const vscode = require("vscode");

const commands = [
  "socComposer.openSmart",
  "socComposer.addTargets",
  "socComposer.openCanvas",
  "socComposer.switchProject",
  "socComposer.exportTable",
  "socComposer.importTable",
  "socComposer.syncIpDiff",
  "socComposer.importIpxact",
  "socComposer.exportIpxact",
  "socComposer.exportReviewPack",
  "socComposer.exportSdcUpf",
  "socComposer.exportPadWrapper",
  "socComposer.runSmokeSim",
  "socComposer.configureBusTemplates",
  "socComposer.viewInChipComposer",
  "socComposer.openOriginalRtl",
  "socComposer.previewRtlChanges",
  "socComposer.regenerateCleanWrapperPreview",
];

async function run() {
  const unexpected = [];
  const recordError = (error) => unexpected.push(error?.stack || String(error));
  process.on("uncaughtExceptionMonitor", recordError);
  process.on("unhandledRejection", recordError);
  try {
    const extension = vscode.extensions.getExtension("tju-iclearner.chip-composer");
    assert(extension, "Cannot find the installed Chip Composer extension");
    assert.equal(extension.packageJSON.version, process.env.CHIP_COMPOSER_TEST_VERSION);
    const sandbox = path.dirname(__dirname);
    assert.equal(
      path.dirname(realpathSync(extension.extensionPath)),
      realpathSync(path.join(sandbox, "extensions")),
      "The Extension Host must load Chip Composer from the isolated VSIX installation",
    );
    await extension.activate();
    assert(extension.isActive, "Chip Composer did not activate");

    const registered = await vscode.commands.getCommands(true);
    for (const command of commands) assert(registered.includes(command), `Missing registered command: ${command}`);
    const viewCommand = "socComposer.viewInChipComposer";
    assert(extension.packageJSON.contributes.menus["editor/context"].some(({ command }) => command === viewCommand));

    const uri = vscode.Uri.parse("chip-composer-preview:/host-smoke/probe.v");
    const preview = await vscode.workspace.openTextDocument(uri);
    assert.equal(preview.uri.toString(), uri.toString());
    assert.equal(preview.getText(), "", "A new preview URI should be readable and empty");
    const rtlPath = path.join(sandbox, "probe.sv");
    writeFileSync(rtlPath, "watchdog u_core (\n  .win_viol_pulse_o (win_viol_wdt)\n);\n");
    const editor = await vscode.window.showTextDocument(vscode.Uri.file(rtlPath));
    editor.selection = new vscode.Selection(1, 2, 1, 19);
    const { CanvasPanel } = require(path.join(extension.extensionPath, "out", "canvasPanel"));
    const viewSymbol = CanvasPanel.prototype.viewSymbol;
    const requests = [];
    try {
      CanvasPanel.prototype.viewSymbol = async (resource, payload) => { requests.push([resource.fsPath, payload]); return true; };
      await vscode.commands.executeCommand(viewCommand);
      assert.deepEqual(requests, [[editor.document.uri.fsPath, { symbol: "win_viol_pulse_o", kind: "port",
        instanceName: "u_core", portName: "win_viol_pulse_o", netName: "win_viol_wdt", line: 2 }]]);
    } finally {
      CanvasPanel.prototype.viewSymbol = viewSymbol;
    }
    await new Promise(setImmediate);
    assert.deepEqual(unexpected, [], "The Extension Host reported uncaught errors");

    writeFileSync(path.join(sandbox, "host-passed"),
      `activation, ${commands.length} commands, editor symbol routing, and readable chip-composer-preview`);
  } finally {
    process.off("uncaughtExceptionMonitor", recordError);
    process.off("unhandledRejection", recordError);
  }
}

module.exports = { run };
