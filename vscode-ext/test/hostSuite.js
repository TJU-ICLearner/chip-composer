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

    const uri = vscode.Uri.parse("chip-composer-preview:/host-smoke/probe.v");
    const preview = await vscode.workspace.openTextDocument(uri);
    assert.equal(preview.uri.toString(), uri.toString());
    assert.equal(preview.getText(), "", "A new preview URI should be readable and empty");
    await new Promise(setImmediate);
    assert.deepEqual(unexpected, [], "The Extension Host reported uncaught errors");

    writeFileSync(path.join(sandbox, "host-passed"),
      `activation, ${commands.length} commands, and readable chip-composer-preview:`);
  } finally {
    process.off("uncaughtExceptionMonitor", recordError);
    process.off("unhandledRejection", recordError);
  }
}

module.exports = { run };
