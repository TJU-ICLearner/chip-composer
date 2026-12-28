// Shared SystemVerilog bus interfaces for the Chip Composer v3.3 ASIC demo.
/* verilator lint_off DECLFILENAME */
interface apb_if #(
    parameter int ADDR_W = 16,
    parameter int DATA_W = 32
);
    logic [ADDR_W-1:0] paddr;
    logic [DATA_W-1:0] pwdata, prdata;
    logic psel, penable, pwrite, pready, pslverr;

    modport master (
        output paddr, pwdata, psel, penable, pwrite,
        input  prdata, pready, pslverr
    );
    modport slave (
        input  paddr, pwdata, psel, penable, pwrite,
        output prdata, pready, pslverr
    );
endinterface

interface axis_if #(
    parameter int DATA_W = 8
);
    // Carry source clock and reset alongside the AXI-Stream handshake.
    logic aclk, areset_n;
    logic [DATA_W-1:0] tdata;
    logic tvalid, tready;

    modport master (output aclk, areset_n, tdata, tvalid, input tready);
    modport slave  (input  aclk, areset_n, tdata, tvalid, output tready);
endinterface
/* verilator lint_on DECLFILENAME */
