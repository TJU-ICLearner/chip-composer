// ============================================================
// Chip Composer | ASIC Integration Team
// chip_core_top (SystemVerilog) | Chip Composer
// ============================================================
// verilator lint_off PINCONNECTEMPTY

// RTL Integration Studio
// Top module  : chip_core_top
// Language    : SystemVerilog
// Project     : chip_core_top
// DRC STATUS : PASSED (0 error(s), 2 warning(s))

module chip_core_top (
  input  logic clk_core,
  input  logic rst_core_n,
  input  logic clk_peri,
  input  logic rst_peri_n,
  output logic dma_irq,
  output logic uart_tx
);

  logic [7:0] w_fifo_tx_data;
  logic w_raw_status_err;
  logic w_dma_active;
  logic w_wr_ready;
  logic w_fifo_rx_ready;
  logic w_rd_valid;
  logic [7:0] w_rd_data;
  logic w_fifo_tx_valid;

  apb_if u_apb ();
  axis_if u_axis ();

  ctrl_fsm_ip u_ctrl_fsm (
    .clk_core       (clk_core),
    .rst_core_n     (rst_core_n),
    .m_apb          (u_apb.master),
    .fifo_tx_data   (w_fifo_tx_data),
    .fifo_tx_valid  (w_fifo_tx_valid),
    .fifo_tx_ready  (w_wr_ready),
    .raw_status_err (w_raw_status_err),
    .scan_mode      (1'b0)
  );

  dma_core u_dma (
    .clk_core   (clk_core),
    .rst_core_n (rst_core_n),
    .s_apb      (u_apb.slave),
    .m_axis     (u_axis.master),
    .dma_irq    (dma_irq),
    .dma_active (w_dma_active)
  );

  cdc_sync_fifo u_cdc_fifo (
    .wr_clk   (clk_core),
    .wr_rst_n (rst_core_n),
    .wr_data  (w_fifo_tx_data),
    .wr_valid (w_fifo_tx_valid),
    .wr_ready (w_wr_ready),
    .rd_clk   (clk_peri),
    .rd_rst_n (rst_peri_n),
    .rd_data  (w_rd_data),
    .rd_valid (w_rd_valid),
    .rd_ready (w_fifo_rx_ready)
  );

  peri_uart u_uart (
    .clk_peri         (clk_peri),
    .rst_peri_n       (rst_peri_n),
    .s_axis           (u_axis.slave),
    .fifo_rx_data     (w_rd_data),
    .fifo_rx_valid    (w_rd_valid),
    .fifo_rx_ready    (w_fifo_rx_ready),
    .ext_err_in       (w_raw_status_err),
    .dma_active_async (w_dma_active),
    .uart_tx          (uart_tx),
    .rx_ovf () /* NC */
  );

endmodule
