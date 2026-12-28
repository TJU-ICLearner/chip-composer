(* chip_cdc = "async_fifo", chip_pwr = "PD_AON", chip_iso = "clamp0", chip_level_shift = "low2high" *)
module asic_cdc_fifo #(
    parameter int ADDR_W = 2
) (
    input  logic       wr_clk,
    input  logic       wr_rst_n,
    (* chip_clk = "wr_clk", chip_rstn = "wr_rst_n" *) input  logic [7:0] wr_data,
    (* chip_clk = "wr_clk", chip_rstn = "wr_rst_n" *) input  logic       wr_valid,
    (* chip_clk = "wr_clk", chip_rstn = "wr_rst_n" *) output logic       wr_ready,
    input  logic       rd_clk,
    input  logic       rd_rst_n,
    (* chip_clk = "rd_clk", chip_rstn = "rd_rst_n" *) output logic [7:0] rd_data,
    (* chip_clk = "rd_clk", chip_rstn = "rd_rst_n" *) output logic       rd_valid,
    (* chip_clk = "rd_clk", chip_rstn = "rd_rst_n" *) input  logic       rd_ready
);
    localparam int PTR_W = ADDR_W + 1;
    localparam logic [PTR_W-1:0] FULL_MASK = {2'b11, {(ADDR_W-1){1'b0}}};

    logic [7:0]       storage [0:(1 << ADDR_W)-1];
    logic [PTR_W-1:0] wr_bin, wr_gray, wr_bin_next, wr_gray_next, rd_gray_in_wr;
    logic [PTR_W-1:0] rd_bin, rd_gray, rd_bin_next, rd_gray_next, wr_gray_in_rd;
    logic             wr_full, rd_empty;
    logic             wr_push, rd_pop;
    logic             fifo_rst_n, wr_live_n, rd_live_n;

    assign fifo_rst_n = wr_rst_n && rd_rst_n;

    asic_sync_bits u_wr_release (
        .clk(wr_clk), .rst_n(fifo_rst_n), .d(1'b1), .q(wr_live_n)
    );
    asic_sync_bits u_rd_release (
        .clk(rd_clk), .rst_n(fifo_rst_n), .d(1'b1), .q(rd_live_n)
    );

    asic_sync_bits #(.WIDTH(PTR_W)) u_rd_ptr_in_wr (
        .clk(wr_clk), .rst_n(wr_live_n), .d(rd_gray), .q(rd_gray_in_wr)
    );
    asic_sync_bits #(.WIDTH(PTR_W)) u_wr_ptr_in_rd (
        .clk(rd_clk), .rst_n(rd_live_n), .d(wr_gray), .q(wr_gray_in_rd)
    );

    assign wr_ready = wr_live_n && !wr_full;
    assign rd_valid = rd_live_n && !rd_empty;
    assign wr_push  = wr_valid && wr_ready;
    assign rd_pop   = rd_valid && rd_ready;

    assign wr_bin_next  = wr_bin + PTR_W'(wr_push);
    assign wr_gray_next = (wr_bin_next >> 1) ^ wr_bin_next;
    assign rd_bin_next  = rd_bin + PTR_W'(rd_pop);
    assign rd_gray_next = (rd_bin_next >> 1) ^ rd_bin_next;

    always_ff @(posedge wr_clk or negedge wr_live_n) begin
        if (!wr_live_n) begin
            wr_bin  <= '0;
            wr_gray <= '0;
            wr_full <= 1'b0;
        end else begin
            wr_bin  <= wr_bin_next;
            wr_gray <= wr_gray_next;
            wr_full <= (wr_gray_next == (rd_gray_in_wr ^ FULL_MASK));
        end
    end

    always_ff @(posedge rd_clk or negedge rd_live_n) begin
        if (!rd_live_n) begin
            rd_bin   <= '0;
            rd_gray  <= '0;
            rd_empty <= 1'b1;
        end else begin
            rd_bin   <= rd_bin_next;
            rd_gray  <= rd_gray_next;
            rd_empty <= (rd_gray_next == wr_gray_in_rd);
        end
    end

    always_ff @(posedge wr_clk) begin
        if (wr_push) storage[wr_bin[ADDR_W-1:0]] <= wr_data;
    end
    assign rd_data = storage[rd_bin[ADDR_W-1:0]];
endmodule

// Two-flop synchronizer primitive kept alongside the FIFO for single-file import.
/* verilator lint_off DECLFILENAME */
module asic_sync_bits #(
    parameter int WIDTH = 1
) (
    input  logic             clk,
    input  logic             rst_n,
    input  logic [WIDTH-1:0] d,
    output logic [WIDTH-1:0] q
);
    (* async_reg = "true" *) logic [WIDTH-1:0] sample_q, sync_q;

    always_ff @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            sample_q <= '0;
            sync_q   <= '0;
        end else begin
            sample_q <= d;
            sync_q   <= sample_q;
        end
    end
    assign q = sync_q;
endmodule
/* verilator lint_on DECLFILENAME */
