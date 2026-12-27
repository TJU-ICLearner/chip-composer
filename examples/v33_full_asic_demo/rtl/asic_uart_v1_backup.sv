(* chip_pwr = "PD_AON" *)
module asic_uart_v1_backup (
    input  logic       clk_peri,
    input  logic       rst_peri_n,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) axis_if.slave      s_axis,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) input  logic [7:0] fifo_rx_data,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) input  logic       fifo_rx_valid,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) output logic       fifo_rx_ready,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) input  logic       ext_alarm_in,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) output logic       uart_tx,
    (* chip_clk = "clk_peri", chip_rstn = "rst_peri_n" *) output logic       rx_ovf
);
    logic [7:0] axis_data;
    logic       axis_valid, axis_ready;
    logic       tx_idle;
    logic [9:0] tx_shift_q;
    logic [3:0] tx_bits_q;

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

    assign tx_idle       = (tx_bits_q == 4'd0) && !ext_alarm_in;
    assign axis_ready    = tx_idle;
    assign fifo_rx_ready = tx_idle && !axis_valid;
    assign uart_tx       = tx_shift_q[0];

    always_ff @(posedge clk_peri or negedge rst_peri_n) begin
        if (!rst_peri_n) begin
            tx_shift_q <= '1;
            tx_bits_q  <= '0;
            rx_ovf     <= 1'b0;
        end else begin
            // Flag pending ingress data stalled by the cross-domain alarm.
            rx_ovf <= ext_alarm_in && (axis_valid || fifo_rx_valid);
            if (tx_bits_q != 4'd0) begin
                tx_shift_q <= {1'b1, tx_shift_q[9:1]};
                tx_bits_q  <= tx_bits_q - 4'd1;
            end else if (axis_valid && axis_ready) begin
                tx_shift_q <= {1'b1, axis_data, 1'b0};
                tx_bits_q  <= 4'd10;
            end else if (fifo_rx_valid && fifo_rx_ready) begin
                tx_shift_q <= {1'b1, fifo_rx_data, 1'b0};
                tx_bits_q  <= 4'd10;
            end
        end
    end
endmodule
