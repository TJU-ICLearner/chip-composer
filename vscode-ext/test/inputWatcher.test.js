const assert = require("node:assert/strict");
const { mkdtemp, rm, writeFile, realpath } = require("node:fs/promises");
const { tmpdir } = require("node:os");
const { join } = require("node:path");
const { test } = require("node:test");
const { requireWithVscode, vscode } = require("./vscodeStub");
const { InputWatcher } = requireWithVscode("../out/inputWatcher");

test("coalesces saves and filesystem events, suppresses self-writes, and rejects stale revisions", { timeout: 3000 }, async (t) => {
  const directory = await realpath(await mkdtemp(join(tmpdir(), "composer-input-watch-")));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const file = join(directory, "device.svh");
  await writeFile(file, "original");
  const listeners = {};
  vscode.RelativePattern = class { constructor(base, pattern) { Object.assign(this, { base, pattern }); } };
  vscode.workspace.onDidSaveTextDocument = (listener) => {
    listeners.save = listener;
    return { dispose() { delete listeners.save; } };
  };
  vscode.workspace.createFileSystemWatcher = (pattern, ignoreCreate, ignoreChange, ignoreDelete) => {
    assert.deepEqual([pattern.base, pattern.pattern, ignoreCreate, ignoreChange, ignoreDelete],
      [directory, "device.svh", false, false, false]);
    return {
      dispose() {},
      onDidChange(listener) { listeners.change = listener; return { dispose() {} }; },
      onDidCreate() { return { dispose() {} }; },
      onDidDelete() { return { dispose() {} }; },
    };
  };
  const calls = [];
  let signal;
  const firstChange = new Promise((resolve) => { signal = resolve; });
  const watcher = new InputWatcher((...args) => { calls.push(args); signal(); }, 25);
  t.after(() => watcher.dispose());
  watcher.track("session", [file, file]);
  await watcher.isCurrent("session", 0);

  await writeFile(file, "first external edit");
  listeners.save({ uri: vscode.Uri.file(file) });
  listeners.change();
  listeners.change();
  assert.deepEqual(calls, []);
  await firstChange;
  assert.deepEqual(calls, [["session", 1]]);

  watcher.suppress(file, "wrapper output");
  await writeFile(file, "wrapper output");
  await watcher.notify(file);
  assert.equal(await watcher.isCurrent("session", 1), true);
  assert.equal(calls.length, 1);

  await writeFile(file, "changed while RPC was running");
  await watcher.notify(file);
  assert.equal(await watcher.isCurrent("session", 1), false);
  assert.deepEqual(calls.at(-1), ["session", 2]);
  assert.equal(await watcher.isCurrent("session", 2), true);
});
