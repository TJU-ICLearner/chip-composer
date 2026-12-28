// ============================================================
// Chip Composer | ASIC Integration Team
// tapeout_chip_top (SystemVerilog) | Chip Composer v3.4.0
// ============================================================

// RTL Integration Studio
// Top module  : tapeout_chip_top
// Language    : SystemVerilog
// Project     : tapeout_chip_top
// DRC STATUS : PASSED (0 error(s), 2 warning(s))

module tapeout_chip_top (
  input  logic       clk_sys,
  input  logic       rst_sys_n,
  input  logic       clk_peri,
  input  logic       rst_peri_n,
  input  logic [3:0] ext_irq,
  output logic       dma_irq,
  output logic       uart_tx,
  output logic       uart_overflow
);

  logic [15:0] w_irq_bus;
  logic w_fifo_tx_valid;
  logic w_wr_ready;
  logic w_fifo_rx_ready;
  logic w_rd_valid;
  logic [7:0] w_fifo_tx_data;
  logic [7:0] w_rd_data;
  logic w_raw_alarm;

  apb_if u_apb ();
  axis_if u_axis ();

  asic_cpu u_cpu (
    .clk_sys       (clk_sys),
    .rst_sys_n     (rst_sys_n),
    .m_apb         (u_apb.master),
    .irq_lo        (w_irq_bus[7:0]),
    .fifo_tx_data  (w_fifo_tx_data),
    .fifo_tx_valid (w_fifo_tx_valid),
    .fifo_tx_ready (w_wr_ready),
    .raw_alarm     (w_raw_alarm),
    .scan_mode     (1'b0)
  );

  asic_dma u_dma (
    .clk_sys   (clk_sys),
    .rst_sys_n (rst_sys_n),
    .s_apb     (u_apb.slave),
    .m_axis    (u_axis.master),
    .irq_hi    (w_irq_bus[15:8]),
    .dma_irq   (dma_irq),
    .scan_mode (1'b0)
  );

  asic_irq_ctrl u_irq_ctrl (
    .clk_sys   (clk_sys),
    .rst_sys_n (rst_sys_n),
    .ext_irq   (ext_irq),
    .irq_bus   (w_irq_bus)
  );

  asic_cdc_fifo u_cdc_fifo (
    .wr_clk   (clk_sys),
    .wr_rst_n (rst_sys_n),
    .wr_data  (w_fifo_tx_data),
    .wr_valid (w_fifo_tx_valid),
    .wr_ready (w_wr_ready),
    .rd_clk   (clk_peri),
    .rd_rst_n (rst_peri_n),
    .rd_data  (w_rd_data),
    .rd_valid (w_rd_valid),
    .rd_ready (w_fifo_rx_ready)
  );

  asic_uart u_uart (
    .clk_peri      (clk_peri),
    .rst_peri_n    (rst_peri_n),
    .s_axis        (u_axis.slave),
    .fifo_rx_data  (w_rd_data),
    .fifo_rx_valid (w_rd_valid),
    .fifo_rx_ready (w_fifo_rx_ready),
    .ext_alarm_in  (w_raw_alarm),
    .uart_tx       (uart_tx),
    .rx_ovf        (uart_overflow)
  );

endmodule
