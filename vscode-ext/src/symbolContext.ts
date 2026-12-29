import type { SymbolTarget } from "./types";

const identifier = /^`?[A-Za-z_][A-Za-z0-9_$]*$/;
const nonModule = new Set([
  "module", "macromodule", "interface", "program", "function", "task", "class", "checker",
  "input", "output", "inout", "in", "out", "wire", "logic", "reg", "assign", "assert", "assume", "cover",
  "always", "always_comb", "always_ff", "always_latch", "initial", "begin", "end", "if", "else", "for",
  "case", "casex", "casez", "endcase", "default", "generate", "endgenerate", "endmodule", "endinterface",
  "parameter", "localparam", "signed", "unsigned", "integer", "int", "bit", "byte", "genvar", "return",
  "typedef", "struct", "union", "enum", "import", "package", "endpackage", "modport", "posedge", "negedge",
  "automatic", "static", "var", "ref", "const", "while", "repeat", "forever", "wait", "or", "and",
  "tri", "tri0", "tri1", "triand", "trior", "trireg", "wand", "wor", "uwire", "supply0", "supply1",
  "real", "realtime", "shortreal", "time", "string", "shortint", "longint", "chandle", "event", "void",
  "force", "release", "deassign", "specify", "endspecify", "primitive", "endprimitive", "bind", "alias",
  "break", "continue", "do", "foreach", "fork", "join", "join_any", "join_none", "disable", "inside",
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
  const selection = /^\.?(`?[A-Za-z_][A-Za-z0-9_$]*)(?:\s*\[[^\]\r\n]+\])*$/.exec(selected.trim())?.[1];
  if (selected && !selection) return;
  const offset = selection ? start + selected.indexOf(selection) : lineStart(activeLine) + activeChar;
  const line = selected ? documentText.slice(0, offset).split("\n").length : activeLine + 1;

  // Preserve offsets while excluding Verilog comments and strings from the syntax scan.
  const syntax = fileKind === "yaml" ? documentText : documentText.replace(
    /\/\*[\s\S]*?(?:\*\/|$)|\/\/[^\r\n]*|"(?:\\.|[^"\\\r\n])*"/g, (text) => text.replace(/[^\r\n]/g, " "),
  );

  const tokens: Token[] = [];
  const stack: number[] = [];
  const closing: Record<string, string> = { ")": "(", "]": "[", "}": "{" };
  for (const match of syntax.matchAll(/(?:[0-9][0-9_]*)?'(?:[sS]?[bBoOdDhH][ \t]*[0-9a-fA-FxXzZ?_]+|[01xXzZ])|`?[A-Za-z_][A-Za-z0-9_$]*|[0-9][A-Za-z0-9_$]*|[^\s]/g)) {
    const value = match[0];
    const index = tokens.length;
    const token = { value, offset: match.index! };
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
    || (!selected && offset === tokenStart + value.length)
    || (!selected && tokens[i - 1]?.value === "." && tokens[i - 1].offset === offset && tokenStart === offset + 1)
  ));
  const symbol = selection || tokens[index]?.value;
  if (!symbol || (fileKind !== "yaml" && nonModule.has(symbol)) || (selected && index < 0)) return;
  const bare = symbol.replace(/^`/, "");
  const auto = { symbol: bare, kind: "auto", netName: bare, portName: bare, line } as const;
  if (fileKind === "yaml") return { ...auto, fileKind };
  if (index < 0 || tokens[index].value.replace(/^`/, "") !== bare) return auto;

  function instanceAt(open: number): string | undefined {
    if (tokens[open]?.value !== "(") return;
    let nameIndex = open - 1;
    while (tokens[nameIndex]?.value === "]") {
      const pair = tokens[nameIndex].pair;
      if (pair === undefined) return;
      nameIndex = pair - 1;
    }
    const name = tokens[nameIndex]?.value;
    if (!name || !identifier.test(name) || nonModule.has(name)) return;
    let type = nameIndex - 1;
    if (tokens[type]?.value === ")") {
      const param = tokens[type].pair;
      if (param === undefined || tokens[param - 1]?.value !== "#") return;
      type = param - 2;
    }
    const module = tokens[type]?.value;
    if (!module || !identifier.test(module) || nonModule.has(module) || nonModule.has(tokens[type - 1]?.value ?? "")) return;
    return name;
  }

  let next = index + 1;
  while (tokens[next]?.value === "[" && tokens[next].pair !== undefined) next = tokens[next].pair! + 1;
  if (instanceAt(next) === symbol) return { symbol, kind: "instance", instanceName: symbol, line };
  for (let open = index - 1; open >= 0; open--) {
    if (["module", "endmodule", "macromodule", "interface", "endinterface"].includes(tokens[open].value)) break;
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
      if (tokens[entry].value === "." && pin && identifier.test(pin.value) &&
        (entry === open + 1 || tokens[entry - 1].value === ",")) {
        if (expression?.value === "," || expression?.value === ")") {
          if (entry + 1 === index) return { symbol, kind: "port", instanceName, portName: symbol, netName: symbol, line };
          continue;
        }
        if (expression?.value !== "(") continue;
        const end = expression.pair;
        if (entry + 1 === index) {
          const first = tokens[entry + 3]?.value;
          return { symbol, kind: "port", instanceName, portName: symbol,
            ...(first && identifier.test(first) && { netName: first.replace(/^`/, "") }), line };
        }
        if (index > entry + 2 && (end === undefined || index < end)) {
          return { symbol: bare, kind: "net", instanceName, portName: pin.value, netName: bare, line };
        }
        if (end !== undefined) entry = end;
      }
    }
    break;
  }
  return auto;
}
