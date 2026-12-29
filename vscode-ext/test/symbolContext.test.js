const assert = require("node:assert/strict");
const { test } = require("node:test");
const { resolveSymbolContext } = require("../out/symbolContext");

// From apb_wdt_asild.v, retaining the instance headers and the port maps under test.
const rtl = `module apb_wdt_asild (
    input logic pclk,
    output wire wdt_rst_req_n_o
);
    wire        pre_warn_wdt;
    apb_wdt_core u_core (
        .wdt_rst_req_n_o   (wdt_rst_req_n_o),
        .pre_warn_pulse_o  (pre_warn_wdt),
        .win_viol_pulse_o  (win_viol_wdt),
        .rst_fired_pulse_o (rst_fired_wdt),
        .dcls_err_pulse_o  (dcls_err_wdt)
    );
    apb_wdt_sync_2ff #(.WIDTH(2), .RST_VAL(2'b00)) u_sync_status (
        .dst_clk  (pclk),
        .dst_rstn (presetn),
        .src_d    ({~wdt_rst_req_n_o, wdt_active_wdt}),
        .dst_q    ({rst_active_pclk, wdt_active_pclk})
    );
endmodule`;

function cursor(text, marker, displacement = 0) {
  const offset = text.indexOf(marker) + displacement;
  const lines = text.slice(0, offset).split("\n");
  return resolveSymbolContext(text, offset, offset, lines.length - 1, lines.at(-1).length);
}

test("recognizes the named pin and the connected net in the watchdog RTL", () => {
  const port = { symbol: "win_viol_pulse_o", kind: "port", instanceName: "u_core", portName: "win_viol_pulse_o",
    netName: "win_viol_wdt", line: 9 };
  assert.deepEqual(cursor(rtl, ".win_viol_pulse_o"), port);
  assert.deepEqual(cursor(rtl, ".win_viol_pulse_o", 7), port);
  assert.deepEqual(cursor(rtl, "(win_viol_wdt)", 2), { ...port, symbol: "win_viol_wdt", kind: "net" });
  assert.deepEqual(cursor(rtl, "wdt_active_wdt", 5), {
    symbol: "wdt_active_wdt", kind: "net", instanceName: "u_sync_status", portName: "src_d", netName: "wdt_active_wdt", line: 16,
  });
});

test("recognizes declarations, top ports, assign operands, and parameterized instance names", () => {
  const auto = (symbol, line) => ({ symbol, kind: "auto", netName: symbol, portName: symbol, line });
  assert.deepEqual(cursor(rtl, "pre_warn_wdt", 3), auto("pre_warn_wdt", 5));
  assert.deepEqual(cursor(rtl, "pclk", 2), auto("pclk", 2));
  assert.deepEqual(cursor("assign foo = bar;", "bar", 1), auto("bar", 1));
  assert.deepEqual(cursor(rtl, "u_sync_status", 4), {
    symbol: "u_sync_status", kind: "instance", instanceName: "u_sync_status", line: 13,
  });
  assert.deepEqual(cursor(rtl, "u_core", 2), { symbol: "u_core", kind: "instance", instanceName: "u_core", line: 6 });
});

test("handles reversed selection with a leading dot and multiline maps with comments and nested parameters", () => {
  const text = `dut #(
    .WIDTH(calc(4, 2)) // this ')' belongs to a comment
) u_core (
    /* port note: (, .fake(pin) */ .irq_o
      (alert$wire),
    .unused_o ()
);`;
  const begin = text.indexOf(" .irq_o");
  assert.deepEqual(resolveSymbolContext(text, begin + " .irq_o".length, begin, 3, 34), {
    symbol: "irq_o", kind: "port", instanceName: "u_core", portName: "irq_o", netName: "alert$wire", line: 4,
  });
  assert.deepEqual(cursor(text, "alert$wire", 6), {
    symbol: "alert$wire", kind: "net", instanceName: "u_core", portName: "irq_o", netName: "alert$wire", line: 5,
  });
  assert.deepEqual(cursor(text, ".unused_o", 3), {
    symbol: "unused_o", kind: "port", instanceName: "u_core", portName: "unused_o", line: 6,
  });
  assert.equal(cursor(text, "fake", 1), undefined);
  assert.equal(cursor(text, "  (alert", 0), undefined);
});

test("returns a YAML target with a YAML line number for a quoted scalar", () => {
  const yaml = 'instances:\r\n  - name: "u_core"';
  const offset = yaml.indexOf("u_core") + 2;
  const character = offset - yaml.indexOf("\n") - 1;
  assert.deepEqual(resolveSymbolContext(yaml, offset, offset, 1, character, "yaml"), {
    symbol: "u_core", kind: "auto", netName: "u_core", portName: "u_core", line: 2, fileKind: "yaml",
  });
});

test("recognizes SystemVerilog array instances, implicit pins, macros and sliced nets at token boundaries", () => {
  const lines = ["module top;", "dut #(.W(32)) u[3:0] (", "  .clk,", ...Array(140).fill("  // Other ports"),
    "  .data(wdata[31:0]),", "  .enable(`EN),", "  .fixed(1'b0)", ");", "reg done;", "endmodule"];
  const text = lines.join("\n");
  const at = (line, token, end = true, from = 0) => {
    const character = lines[line].indexOf(token, from) + (end ? token.length : 0);
    return resolveSymbolContext(text, 0, 0, line, character);
  };
  assert.deepEqual(at(1, "u", true, lines[1].indexOf("u[")), { symbol: "u", kind: "instance", instanceName: "u", line: 2 });
  assert.deepEqual(at(2, "clk"), { symbol: "clk", kind: "port", instanceName: "u", portName: "clk", netName: "clk", line: 3 });
  assert.deepEqual(at(143, "wdata"), { symbol: "wdata", kind: "net", instanceName: "u", portName: "data", netName: "wdata", line: 144 });
  assert.equal(at(144, "`EN").netName, "EN");
  assert.equal(at(145, "b0", false), undefined);
  assert.equal(at(147, "reg"), undefined);
});
