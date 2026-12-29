import { createHash } from "node:crypto";
import { readFile, realpath } from "node:fs/promises";
import { basename, dirname, resolve } from "node:path";
import * as vscode from "vscode";

type WatchedFile = {
  logicalPath: string;
  path: string;
  digest: Promise<string | undefined>;
  watchers: vscode.Disposable[];
};
type Session = {
  files: Map<string, WatchedFile>;
  pending: Set<string>;
  timer?: NodeJS.Timeout;
  checking?: Promise<void>;
  revision: number;
};

export const contentDigest = (content: string | Uint8Array) => createHash("sha256").update(content).digest("hex");
const diskDigest = (path: string) => readFile(path).then(contentDigest, () => undefined);

export class InputWatcher implements vscode.Disposable {
  private readonly sessions = new Map<string, Session>();
  private readonly saved: vscode.Disposable;

  constructor(private readonly changed: (sessionId: string, revision: number) => void, private readonly debounceMs = 160) {
    this.saved = vscode.workspace.onDidSaveTextDocument(({ uri }) => {
      if (uri.scheme === "file") void this.notify(uri.fsPath);
    });
  }

  track(sessionId: string, paths: Iterable<string>): void {
    const session = this.session(sessionId);
    const wanted = new Set([...paths].filter(Boolean).map((path) => resolve(path)));
    for (const [path, file] of session.files) {
      if (wanted.has(path)) continue;
      file.watchers.forEach((watcher) => watcher.dispose());
      session.files.delete(path);
      session.pending.delete(path);
    }
    for (const path of wanted) {
      if (session.files.has(path)) continue;
      const file: WatchedFile = { logicalPath: path, path, digest: diskDigest(path), watchers: [] };
      session.files.set(path, file);
      this.watch(sessionId, session, file, path);
      void realpath(path).then((canonical) => {
        if (this.sessions.get(sessionId) !== session || session.files.get(path) !== file || canonical === path) return;
        file.path = canonical;
        this.watch(sessionId, session, file, canonical);
      }, () => {});
    }
  }

  private watch(sessionId: string, session: Session, file: WatchedFile, path: string): void {
    const escaped = basename(path).replace(/[?*\[\]{}]/g, (char) => `[${char}]`);
    const watcher = vscode.workspace.createFileSystemWatcher?.(new vscode.RelativePattern(dirname(path), escaped), false, false, false);
    if (!watcher) return;
    const notify = () => this.schedule(sessionId, session, file);
    file.watchers.push(watcher, watcher.onDidChange(notify), watcher.onDidCreate(notify), watcher.onDidDelete(notify));
  }

  async notify(path: string): Promise<void> {
    const logical = resolve(path);
    const canonical = await realpath(logical).catch(() => logical);
    for (const [sessionId, session] of this.sessions) {
      for (const [tracked, file] of session.files) {
        if (tracked === logical || file.path === canonical) this.schedule(sessionId, session, file);
      }
    }
  }

  private schedule(sessionId: string, session: Session, file: WatchedFile): void {
    if (session.files.get(file.logicalPath) !== file || this.sessions.get(sessionId) !== session) return;
    session.pending.add(file.logicalPath);
    clearTimeout(session.timer);
    session.timer = setTimeout(() => { void this.check(sessionId, session); }, this.debounceMs);
  }

  private check(sessionId: string, session: Session): Promise<void> {
    clearTimeout(session.timer);
    session.timer = undefined;
    if (!session.checking && session.pending.size) {
      session.checking = this.flush(sessionId, session).finally(() => {
        session.checking = undefined;
        if (session.pending.size && !session.timer) void this.check(sessionId, session);
      });
    }
    return session.checking ?? Promise.resolve();
  }

  private async flush(sessionId: string, session: Session): Promise<void> {
    const paths = [...session.pending];
    session.pending.clear();
    const changed = await Promise.all(paths.map(async (path) => {
      const file = session.files.get(path);
      if (!file) return false;
      const before = file.digest;
      const after = await diskDigest(path);
      if (file.digest !== before || session.files.get(path) !== file) return false;
      file.digest = Promise.resolve(after);
      return (await before) !== after;
    }));
    if (this.sessions.get(sessionId) === session && changed.includes(true)) {
      this.changed(sessionId, ++session.revision);
    }
  }

  suppress(path: string, content: string | Uint8Array): void {
    const logical = resolve(path);
    for (const session of this.sessions.values()) {
      for (const [tracked, file] of session.files) {
        if (logical === tracked || logical === file.path) file.digest = Promise.resolve(contentDigest(content));
      }
    }
  }

  revision(sessionId: string): number {
    return this.sessions.get(sessionId)?.revision ?? 0;
  }

  async isCurrent(sessionId: string, revision: number): Promise<boolean> {
    const session = this.sessions.get(sessionId);
    if (!session) return revision === 0;
    await Promise.all([...session.files.values()].map(({ digest }) => digest));
    while (session.pending.size || session.checking) await this.check(sessionId, session);
    return this.sessions.get(sessionId) === session && session.revision === revision;
  }

  private session(sessionId: string): Session {
    let session = this.sessions.get(sessionId);
    if (!session) {
      session = { files: new Map(), pending: new Set(), revision: 0 };
      this.sessions.set(sessionId, session);
    }
    return session;
  }

  untrack(sessionId: string): void {
    const session = this.sessions.get(sessionId);
    if (!session) return;
    this.track(sessionId, []);
    clearTimeout(session.timer);
    this.sessions.delete(sessionId);
  }

  dispose(): void {
    this.saved.dispose();
    for (const sessionId of this.sessions.keys()) this.untrack(sessionId);
  }
}
