(* chip_pwr = "PD_AON" *)
module asic_uart_v2_upgrade (
    input  logic        clk_peri,
    input  logic        rst_peri_n,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) axis_if.slave       s_axis,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) input  logic [15:0] fifo_rx_data,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) input  logic        fifo_rx_valid,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) output logic        fifo_rx_ready,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) input  logic        ext_alarm_in,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) output logic        tx_out,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) output logic        tx_busy,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) output logic        rx_valid,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) output logic        rx_ovf
);
    logic [7:0]  axis_data;
    logic        axis_valid, axis_ready;
    logic        tx_idle;
    logic [19:0] tx_shift_q;
    logic [4:0]  tx_bits_q;

    // Cross the AXI-Stream byte payload safely from the DMA clock domain.
    asic_cdc_fifo u_axis_ingress (
        .wr_clk   (s_axis.aclk),
        .wr_rst_n (s_axis.areset_n),
        .wr_data  (s_axis.tdata),
        .wr_valid (s_axis.tvalid),
        .wr_ready (s_axis.tready),
        .rd_clk   (clk_peri),
        .rd_rst_n (rst_peri_n),
        .rd_data  (axis_data),
        .rd_valid (axis_valid),
        .rd_ready (axis_ready)
    );

    assign tx_busy       = (tx_bits_q != 5'd0);
    assign tx_idle       = !tx_busy && !ext_alarm_in;
    assign axis_ready    = tx_idle;
    assign fifo_rx_ready = tx_idle && !axis_valid;
    assign tx_out        = tx_shift_q[0];

    always_ff @(posedge clk_peri or negedge rst_peri_n) begin
        if (!rst_peri_n) begin
            tx_shift_q <= '1;
            tx_bits_q  <= '0;
            rx_ovf     <= 1'b0;
            rx_valid   <= 1'b0;
        end else begin
            rx_ovf   <= ext_alarm_in && (axis_valid || fifo_rx_valid);
            rx_valid <= (axis_valid && axis_ready) || (fifo_rx_valid && fifo_rx_ready);
            if (tx_busy) begin
                tx_shift_q <= {1'b1, tx_shift_q[19:1]};
                tx_bits_q  <= tx_bits_q - 5'd1;
            end else if (axis_valid && axis_ready) begin
                tx_shift_q <= {10'h3FF, 1'b1, axis_data, 1'b0};
                tx_bits_q  <= 5'd10;
            end else if (fifo_rx_valid && fifo_rx_ready) begin
                // Transmit low byte first, then high byte.
                tx_shift_q <= {1'b1, fifo_rx_data[15:8], 1'b0, 1'b1, fifo_rx_data[7:0], 1'b0};
                tx_bits_q  <= 5'd20;
            end
        end
    end
endmodule
