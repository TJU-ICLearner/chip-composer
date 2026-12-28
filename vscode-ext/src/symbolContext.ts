import type { SymbolTarget } from "./types";

const identifier = /^[A-Za-z_][A-Za-z0-9_$]*$/;
const nonModule = new Set([
  "module", "macromodule", "interface", "program", "function", "task", "class", "checker",
  "input", "output", "inout", "wire", "logic", "reg", "assign", "assert", "assume", "cover",
]);

type Token = { value: string; offset: number; pair?: number };

export function resolveSymbolContext(
  documentText: string, selectionStart: number, selectionEnd: number, activeLine: number, activeChar: number,
  fileKind: SymbolTarget["fileKind"] = "verilog",
): SymbolTarget | undefined {
  const lines = documentText.split("\n");
  if (lines[activeLine] === undefined) return;
  const lineStart = (line: number) => lines.slice(0, line).reduce((offset, row) => offset + row.length + 1, 0);
  const start = Math.min(selectionStart, selectionEnd);
  const selected = documentText.slice(start, Math.max(selectionStart, selectionEnd));
  const selection = selected.trim().replace(/^\./, "");
  if (selected && !identifier.test(selection)) return;
  const offset = selected ? start + selected.indexOf(selection) : lineStart(activeLine) + activeChar;
  const line = selected ? documentText.slice(0, offset).split("\n").length : activeLine + 1;

  // Preserve offsets while excluding Verilog comments and strings from the syntax scan.
  const syntax = fileKind === "yaml" ? documentText : documentText.replace(
    /\/\*[\s\S]*?(?:\*\/|$)|\/\/[^\r\n]*|"(?:\\.|[^"\\\r\n])*"/g, (text) => text.replace(/[^\r\n]/g, " "),
  );
  const scanStart = lineStart(Math.max(0, line - 121));
  const scanEnd = lineStart(Math.min(lines.length, line + 120));
  const tokens: Token[] = [];
  const stack: number[] = [];
  const closing: Record<string, string> = { ")": "(", "]": "[", "}": "{" };
  for (const match of syntax.slice(scanStart, scanEnd).matchAll(/[A-Za-z_][A-Za-z0-9_$]*|[0-9][A-Za-z0-9_$]*|[^\s]/g)) {
    const value = match[0];
    const index = tokens.length;
    const token = { value, offset: scanStart + match.index! };
    tokens.push(token);
    if (value === "(" || value === "[" || value === "{") stack.push(index);
    if (closing[value] && tokens[stack.at(-1)!]?.value === closing[value]) {
      const opener = stack.pop()!;
      tokens[opener].pair = index;
      tokens[index].pair = opener;
    }
  }

  const index = tokens.findIndex(({ value, offset: tokenStart }, i) => identifier.test(value) && (
    (tokenStart <= offset && offset < tokenStart + value.length)
    || (!selected && offset === tokenStart + value.length && /[\r\n]/.test(syntax[offset] ?? "\n"))
    || (!selected && tokens[i - 1]?.value === "." && tokens[i - 1].offset === offset && tokenStart === offset + 1)
  ));
  const symbol = selection || tokens[index]?.value;
  if (!symbol) return;
  const auto = { symbol, kind: "auto", netName: symbol, portName: symbol, line } as const;
  if (fileKind === "yaml") return { ...auto, fileKind };
  if (index < 0 || tokens[index].value !== symbol) return auto;

  function instanceAt(open: number): string | undefined {
    if (tokens[open]?.value !== "(") return;
    const name = tokens[open - 1]?.value;
    if (!name || !identifier.test(name)) return;
    let type = open - 2;
    if (tokens[type]?.value === ")") {
      const param = tokens[type].pair;
      if (param === undefined || tokens[param - 1]?.value !== "#") return;
      type = param - 2;
    }
    const module = tokens[type]?.value;
    if (!module || !identifier.test(module) || nonModule.has(module) || nonModule.has(tokens[type - 1]?.value ?? "")) return;
    return name;
  }

  if (instanceAt(index + 1)) return { symbol, kind: "instance", instanceName: symbol, line };
  for (let open = index - 1; open >= 0; open--) {
    const close = tokens[open].pair;
    if (close !== undefined && close < index) {
      if (close < open) open = close;
      continue;
    }
    const instanceName = instanceAt(open);
    if (!instanceName) continue;
    // Walk the top-level port entries, skipping complete expressions between commas.
    for (let entry = open + 1; entry <= index; entry++) {
      const pin = tokens[entry + 1];
      const expression = tokens[entry + 2];
      if (tokens[entry].value === "." && pin && identifier.test(pin.value) && expression?.value === "(") {
        const end = expression.pair;
        if (entry + 1 === index) {
          const first = tokens[entry + 3]?.value;
          return { symbol, kind: "port", instanceName, portName: symbol,
            ...(first && identifier.test(first) && { netName: first }), line };
        }
        if (index > entry + 2 && (end === undefined || index < end)) {
          return { symbol, kind: "net", instanceName, portName: pin.value, netName: symbol, line };
        }
        if (end !== undefined) entry = end;
      }
    }
    break;
  }
  return auto;
}
