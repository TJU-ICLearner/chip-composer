import { dirname, resolve } from "node:path";
import * as vscode from "vscode";
import { originalRtlLine, topPortSourceKeys } from "./sessionStore";
import type { CanvasState, DrcFinding, QuickFix, SessionContext } from "./types";

const SOURCE = "Chip Composer";
export const APPLY_QUICK_FIX = "socComposer.applyQuickFix";

export interface QuickFixRequest {
  projectPath: string;
  finding: DrcFinding;
  fix: QuickFix | { action: "locate"; title: string };
  ctx?: SessionContext;
  findingId?: string;
}

interface DiagnosticMetadata {
  projectPath: string;
  finding: DrcFinding;
  ctx?: SessionContext;
  findingId?: string;
  editable?: boolean;
}

function diagnosticKey(uri: vscode.Uri, diagnostic: vscode.Diagnostic): string {
  const { start, end } = diagnostic.range;
  return JSON.stringify([uri.toString(), diagnostic.code, diagnostic.message, start.line, start.character, end.line, end.character]);
}

export function mapSeverity(severity: DrcFinding["severity"]): vscode.DiagnosticSeverity {
  switch (severity) {
    case "ERROR": return vscode.DiagnosticSeverity.Error;
    case "WARNING": return vscode.DiagnosticSeverity.Warning;
    case "INFO": return vscode.DiagnosticSeverity.Information;
  }
}

export function quickFixesFor(finding: DrcFinding): QuickFixRequest["fix"][] {
  return [
    ...finding.quickFixes.map((fix) => {
      const title = fix.action === "tie_off_0" ? "Tie-off 0" : fix.action === "waive" ? "Add DRC Waiver..." : fix.title;
      return { ...fix, title };
    }),
    { action: "locate", title: "Locate in IP Canvas" },
  ];
}

function lineRange(uri: vscode.Uri, line: number): vscode.Range {
  const index = Math.max(0, line - 1);
  const document = vscode.workspace.textDocuments.find((open) => open.uri.toString() === uri.toString());
  if (document) {
    const textLine = document.lineAt(Math.min(index, document.lineCount - 1));
    return new vscode.Range(textLine.lineNumber, textLine.firstNonWhitespaceCharacterIndex, textLine.lineNumber, textLine.text.length);
  }
  return new vscode.Range(index, 0, index, 1);
}

export class DrcDiagnosticsManager implements vscode.Disposable {
  private readonly collection = vscode.languages.createDiagnosticCollection(SOURCE);
  private readonly text = vscode.languages.createDiagnosticCollection(`${SOURCE} Spec`);
  private diagnostics = new WeakMap<vscode.Diagnostic, DiagnosticMetadata>();
  private readonly metadataByKey = new Map<string, DiagnosticMetadata>();

  update(state: CanvasState, ctx?: SessionContext, options?: {
    wrapperUri?: vscode.Uri; yamlUri?: vscode.Uri; editable: boolean;
  }): void {
    this.clearDrc();
    const groups = new Map<string, [vscode.Uri, vscode.Diagnostic[]]>();
    const projectUri = options?.yamlUri ?? vscode.Uri.file(state.yamlPath);
    const base = dirname(state.yamlPath);
    const original = state.originalRtlPath && resolve(base, state.originalRtlPath);
    const canvasRtl = state.wrapperPath && resolve(base, state.wrapperPath);
    const wrapperUri = options?.wrapperUri ?? (original || canvasRtl ? vscode.Uri.file(original || canvasRtl) : undefined);
    const add = (uri: vscode.Uri, line: number, finding: DrcFinding, severity: vscode.DiagnosticSeverity) => {
      const message = finding.endpoint && !finding.description.includes(finding.endpoint)
        ? `${finding.description} (${finding.endpoint})` : finding.description;
      const diagnostic = new vscode.Diagnostic(lineRange(uri, line), message, severity);
      diagnostic.code = finding.ruleId;
      diagnostic.source = SOURCE;
      const metadata = { projectPath: state.yamlPath, finding,
        ...(ctx && { ctx, editable: options?.editable, ...(finding.id && { findingId: finding.id }) }) };
      this.diagnostics.set(diagnostic, metadata);
      this.metadataByKey.set(diagnosticKey(uri, diagnostic), metadata);
      const key = uri.toString();
      let group = groups.get(key);
      if (!group) {
        group = [uri, []];
        groups.set(key, group);
      }
      group[1].push(diagnostic);
    };

    const crossings = new Set<string>();
    for (const finding of state.drcFindings) {
      if (finding.waived) continue;
      if (/^(?:CDC|RDC)_CROSSING$/.test(finding.ruleId) && (finding.endpoint || finding.net)) {
        const normalize = (value: string) => value?.replace(/\s+/g, "").replace(/^top[:.]/i, "TOP:").replace(/\[.*?\]$/, "");
        const key = JSON.stringify([finding.ruleId, normalize(finding.endpoint), normalize(finding.net)]);
        if (crossings.has(key)) continue;
        crossings.add(key);
      }
      const severity = mapSeverity(finding.severity);
      const fallbackLine = finding.verilogLine || state.designHierarchy?.wrapperLine || 1;
      const source = finding.rtlFile && resolve(base, finding.rtlFile);
      const wrapperIsOriginal = original && wrapperUri?.scheme === "file" && resolve(wrapperUri.fsPath) === original;
      const generatedLocation = original && source && source === canvasRtl && source !== original;
      if (source && finding.rtlLine > 0 && !generatedLocation) {
        // A finding has one Problems entry. Source locations take precedence over the wrapper and YAML.
        const uri = wrapperUri?.scheme === "file" && resolve(wrapperUri.fsPath) === source ? wrapperUri : vscode.Uri.file(source);
        add(uri, finding.rtlLine, finding, severity);
      } else if (wrapperUri) {
        const endpoint = finding.endpoint ?? "";
        const keys = endpoint.startsWith("TOP:") ? topPortSourceKeys(endpoint) :
          [endpoint, `pin:${endpoint}`, `port:${endpoint}`];
        if (finding.net) keys.push(`net:${finding.net}`);
        if (finding.instance) keys.push(finding.instance, `ip:${finding.instance}`);
        const line = wrapperIsOriginal ? originalRtlLine(state.sourceLineMap, keys, fallbackLine) : fallbackLine;
        add(wrapperUri, line, finding, severity);
      } else {
        add(projectUri, finding.yamlLine || 1, finding, severity);
      }
    }
    this.collection.set([...groups.values()]);
  }

  showTextError(uri: vscode.Uri, message: string, line: number): void {
    const diagnostic = new vscode.Diagnostic(lineRange(uri, line), message, vscode.DiagnosticSeverity.Error);
    diagnostic.source = `${SOURCE} Spec`;
    this.text.set(uri, [diagnostic]);
  }

  clearTextError(uri: vscode.Uri): void {
    this.text.delete(uri);
  }

  getMetadata(uri: vscode.Uri, diagnostic: vscode.Diagnostic): DiagnosticMetadata | undefined {
    return this.diagnostics.get(diagnostic) ?? this.metadataByKey.get(diagnosticKey(uri, diagnostic));
  }

  clear(): void {
    this.clearDrc();
    this.text.clear();
  }

  private clearDrc(): void {
    this.collection.clear();
    this.metadataByKey.clear();
    this.diagnostics = new WeakMap();
  }

  dispose(): void {
    this.collection.dispose();
    this.text.dispose();
  }
}

export class SocComposerCodeActionProvider implements vscode.CodeActionProvider {
  static readonly metadata = { providedCodeActionKinds: [vscode.CodeActionKind.QuickFix] };

  constructor(private readonly diagnostics: DrcDiagnosticsManager) {}

  provideCodeActions(
    document: vscode.TextDocument,
    _range: vscode.Range | vscode.Selection,
    context: vscode.CodeActionContext,
  ): vscode.CodeAction[] {
    return context.diagnostics.flatMap((diagnostic) => {
      if (diagnostic.source !== SOURCE) {
        return [];
      }
      const metadata = this.diagnostics.getMetadata(document.uri, diagnostic);
      if (!metadata) {
        return [];
      }
      return quickFixesFor(metadata.finding).filter((fix) => metadata.editable !== false || fix.action === "locate").map((fix) => {
        const action = new vscode.CodeAction(fix.title, vscode.CodeActionKind.QuickFix);
        action.diagnostics = [diagnostic];
        const { editable, ...target } = metadata;
        const request: QuickFixRequest = { ...target, fix };
        action.command = { command: APPLY_QUICK_FIX, title: fix.title, arguments: [request] };
        return action;
      });
    });
  }
}
