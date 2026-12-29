const assert = require("node:assert/strict");
const { readFileSync, realpathSync, writeFileSync } = require("node:fs");
const path = require("node:path");
const vscode = require("vscode");

async function verifyBundledBackend(extension, sandbox) {
  const { RpcClient } = require(path.join(extension.extensionPath, "out", "rpcClient"));
  const version = extension.packageJSON.version;
  const wheel = path.join(extension.extensionPath, "resources", "backend", `rtl_studio-${version}-py3-none-any.whl`);
  const rpc = new RpcClient({
    cwd: sandbox,
    command: {
      executable: process.env.CHIP_COMPOSER_TEST_PYTHON,
      args: ["-c", [
        "import pathlib, runpy, sys",
        "sys.path.insert(0, sys.argv[1])",
        "import rtl_studio",
        "assert pathlib.Path(rtl_studio.__file__).is_relative_to(sys.argv[1])",
        "runpy.run_module('rtl_studio.server.rpc_server', run_name='__main__')",
      ].join("\n"), wheel],
    },
  });
  try {
    const caps = await rpc.request("backend.capabilities", {});
    assert.equal(caps.backendVersion, version);
    for (const method of ["project.applySurgicalPatch", "project.listGitRefs"]) {
      assert(caps.methods.includes(method), `Missing bundled backend method: ${method}`);
    }

    const leaf = path.join(sandbox, "leaf.v");
    const original = path.join(sandbox, "original.v");
    const spec = path.join(sandbox, "original.chip.yaml");
    writeFileSync(leaf, "module leaf(input a); endmodule\n");
    const text = "module original(input a, b, output y); assign y = a ^ b; leaf u(.a(a)); endmodule\n";
    writeFileSync(original, text);
    writeFileSync(spec, [
      "top: original", "language: verilog", "original_rtl: original.v", "partial_import: true",
      "ips:", "  u: {from: leaf.v}", "top_ports:", "  - {name: a, dir: INPUT}",
      "  - {name: b, dir: INPUT}", "  - {name: y, dir: OUTPUT}", "connect:", "  - pin: TOP:a -> u.a", "",
    ].join("\n"));
    const { state, yamlText } = await rpc.request("project.load", { filePath: spec });
    assert.equal(state.editMode, "surgical");
    assert.equal(state.originalRtlPath, original);
    assert.equal(state.wrapperCode, text);
    assert.equal(state.gitRefs, undefined);
    assert.deepEqual(await rpc.request("project.listGitRefs", { filePath: spec }), { gitRefs: [] });
    const edited = yamlText.replace("TOP:a -> u.a", "TOP:b -> u.a");
    const { createHash } = require("node:crypto");
    const applied = await rpc.request("project.applySurgicalPatch", {
      filePath: spec, text: edited, expectedOriginalSha256: createHash("sha256").update(text).digest("hex"),
    });
    assert.equal(applied.ok, true, applied.reason);
    assert.equal(readFileSync(original, "utf8"), text.replace(".a(a)", ".a(b)"));
  } finally {
    rpc.dispose();
  }
}

async function run() {
  const unexpected = [];
  const recordError = (error) => unexpected.push(error?.stack || String(error));
  process.on("uncaughtExceptionMonitor", recordError);
  process.on("unhandledRejection", recordError);
  try {
    const extension = vscode.extensions.getExtension("tju-iclearner.chip-composer");
    assert(extension, "Cannot find the installed Chip Composer extension");
    assert.equal(extension.packageJSON.version, process.env.CHIP_COMPOSER_TEST_VERSION);
    const sandbox = realpathSync(path.dirname(__dirname));
    assert.equal(
      path.dirname(realpathSync(extension.extensionPath)),
      realpathSync(path.join(sandbox, "extensions")),
      "The Extension Host must load Chip Composer from the isolated VSIX installation",
    );
    await extension.activate();
    assert(extension.isActive, "Chip Composer did not activate");

    const { APPLY_QUICK_FIX } = require(path.join(extension.extensionPath, "out", "diagnostics"));
    const { OPEN_TREE_FILE, REVEAL_RTL_SOURCE } = require(path.join(extension.extensionPath, "out", "ipTreeProvider"));
    const commands = [
      ...extension.packageJSON.contributes.commands.map(({ command }) => command),
      APPLY_QUICK_FIX, OPEN_TREE_FILE, REVEAL_RTL_SOURCE,
    ];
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
      assert.deepEqual(requests, [[editor.document.uri.fsPath, { filePath: editor.document.uri.fsPath, symbol: "win_viol_pulse_o", kind: "port",
        instanceName: "u_core", portName: "win_viol_pulse_o", netName: "win_viol_wdt", line: 2 }]]);
    } finally {
      CanvasPanel.prototype.viewSymbol = viewSymbol;
    }
    await verifyBundledBackend(extension, sandbox);
    await new Promise(setImmediate);
    assert.deepEqual(unexpected, [], "The Extension Host reported uncaught errors");

    writeFileSync(path.join(sandbox, "host-passed"),
      `activation, ${commands.length} commands, editor symbol routing, readable chip-composer-preview, and bundled backend surgical RPC`);
  } finally {
    process.off("uncaughtExceptionMonitor", recordError);
    process.off("unhandledRejection", recordError);
  }
}

module.exports = { run };
