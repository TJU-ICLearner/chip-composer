import { randomUUID } from "node:crypto";
import { lstat, readFile, realpath } from "node:fs/promises";
import { basename, dirname, isAbsolute, resolve } from "node:path";
import * as vscode from "vscode";
import { isMissing, writeTextAtomically } from "./projectPaths";
import type { Doc, SessionContext, Snapshot } from "./types";

export const PREVIEW_SCHEME = "chip-composer-preview";

// Legacy project.load omits origin metadata. Save As persists this top-level field.
export function savedOriginalRtl(text: string, projectPath: string): string | undefined {
  let value: unknown;
  if (text.trimStart().startsWith("{")) {
    try { value = JSON.parse(text).original_rtl; } catch { return undefined; }
  } else {
    const scalar = /^original_rtl:[ \t]*(.+)$/m.exec(text)?.[1].trim();
    if (!scalar) return undefined;
    if (scalar.startsWith('"')) {
      const quoted = /^"(?:[^"\\]|\\.)*"/.exec(scalar)?.[0];
      try { value = quoted && JSON.parse(quoted); } catch { return undefined; }
    } else if (scalar.startsWith("'")) {
      value = /^'((?:[^']|'')*)'/.exec(scalar)?.[1].replace(/''/g, "'");
    } else {
      value = scalar.replace(/\s+#.*$/, "").trimEnd();
    }
  }
  return typeof value === "string" && value && value !== "null" && value !== "~"
    ? resolve(dirname(projectPath), value) : undefined;
}

export function originalRtlLine(map: Record<string, number> | undefined, keys: string[], fallback: number): number {
  for (const key of keys) {
    const line = map && Object.hasOwn(map, key) ? map[key] : undefined;
    if (line !== undefined && Number.isInteger(line) && line > 0) return line;
  }
  return fallback;
}

export function topPortSourceKeys(endpoint: string): string[] {
  return [endpoint, `port:${endpoint}`, `top_port:${endpoint.slice(4)}`];
}

export function sameContext(left: SessionContext | undefined, right: SessionContext | undefined): boolean {
  return Boolean(left && right && left.sessionId === right.sessionId && left.revision === right.revision
    && Array.isArray(left.instancePath) && left.instancePath.length === right.instancePath.length
    && left.instancePath.every((part, index) => part === right.instancePath[index]));
}

export function logicalDraftPath(directory: string): string {
  // This path is only the base for backend relative references.
  return resolve(directory, `.chip-composer-${randomUUID()}.chip.yaml`);
}

export class PreviewStore implements vscode.TextDocumentContentProvider, vscode.Disposable {
  private readonly change = new vscode.EventEmitter<vscode.Uri>();
  readonly onDidChange = this.change.event;
  private readonly content = new Map<string, string>();

  update(sessionId: string, path: string, text: string): vscode.Uri {
    const uri = vscode.Uri.from({ scheme: PREVIEW_SCHEME, path: `/${sessionId}/${basename(path)}` });
    const key = uri.toString();
    if (this.content.get(key) !== text) {
      this.content.set(key, text);
      this.change.fire(uri);
    }
    return uri;
  }

  provideTextDocumentContent(uri: vscode.Uri): string {
    return this.content.get(uri.toString()) ?? "";
  }

  dispose(): void {
    this.change.dispose();
    this.content.clear();
  }
}

export async function rejectExisting(path: string): Promise<void> {
  const present = await lstat(path).then(() => true, (error: unknown) => {
    if (!isMissing(error)) throw error;
    return false;
  });
  if (present) throw new Error(`Choose a new filename. ${basename(path)} already exists.`);
}

export async function nextAvailableProjectPath(directory: string, topModule: string): Promise<string> {
  const stem = (topModule || "soc_top").trim() || "soc_top";
  for (let index = 1; ; index++) {
    const filename = index === 1 ? `${stem}.chip.yaml` : `${stem}.${index}.chip.yaml`;
    const candidate = resolve(directory, filename);
    const exists = await lstat(candidate).then(() => true, (error: unknown) => {
      if (!isMissing(error)) throw error;
      return false;
    });
    if (!exists) return candidate;
  }
}

export function normalizeSaveAsUri(uri: vscode.Uri): vscode.Uri {
  if (uri.scheme !== "file") return uri;
  const path = uri.fsPath;
  if (/\.(?:chip|soc|composer|stitch)\.yaml$/i.test(path) || /^soc_top\.yaml$/i.test(basename(path))) return uri;
  if (/\.yaml$/i.test(path)) return vscode.Uri.file(path.replace(/\.yaml$/i, ".chip.yaml"));
  return uri;
}

export async function saveDraftAs(
  uri: vscode.Uri,
  doc: Doc,
  prepare: (destination: string) => Promise<Snapshot & { outputPath: string }>,
): Promise<{ result: Snapshot & { outputPath: string }; destination: string }> {
  uri = normalizeSaveAsUri(uri);
  if (uri.scheme !== "file" || !/\.(?:chip|soc|composer|stitch)\.yaml$/i.test(uri.fsPath)) {
    throw new Error("Choose a local .chip.yaml, .soc.yaml, .composer.yaml, or .stitch.yaml project filename.");
  }
  const directory = await realpath(dirname(uri.fsPath));
  const destination = resolve(directory, basename(uri.fsPath));
  await rejectExisting(destination);
  const result = await prepare(destination);
  if (!result.yamlText || result.state.protocolVersion !== 2 || resolve(result.state.yamlPath) !== destination
    || !Array.isArray(result.inputPaths) || !result.outputPath || !isAbsolute(result.outputPath)
    || resolve(directory, result.state.wrapperPath) !== resolve(result.outputPath)) {
    throw new Error("The backend returned an invalid Save As snapshot.");
  }
  const outputDir = await realpath(dirname(result.outputPath)).catch((error: unknown) => {
    if (isMissing(error)) return dirname(result.outputPath);
    throw error;
  });
  const output = resolve(outputDir, basename(result.outputPath));
  const inputs = await Promise.all(result.inputPaths.map((path) => realpath(resolve(directory, path))
    .catch((error: unknown) => { if (isMissing(error)) return resolve(directory, path); throw error; })));
  if (output === destination || inputs.includes(destination) || inputs.includes(output)
    || destination === doc.filePath || output === doc.filePath || !/\.(?:v|sv)$/i.test(output)) {
    throw new Error("Save As would overlap a project input or its RTL output.");
  }
  await rejectExisting(output);
  await writeTextAtomically(destination, result.yamlText);
  return { result, destination };
}

export interface ManagedOutput {
  path: string;
  device: number;
  inode: number;
  text: string;
}

export async function readOutput(path: string): Promise<ManagedOutput> {
  const info = await lstat(path);
  if (!info.isFile() || info.nlink !== 1 || await realpath(path) !== path) {
    throw new Error("The RTL output must be a local file with no aliases.");
  }
  return { path, device: info.dev, inode: info.ino, text: await readFile(path, "utf8") };
}

export async function assertManagedOutput(expected: ManagedOutput): Promise<void> {
  const actual = await readOutput(expected.path);
  if (actual.device !== expected.device || actual.inode !== expected.inode || actual.text !== expected.text) {
    throw new Error("The RTL output changed outside Chip Composer. Review the preview before publishing.");
  }
}
