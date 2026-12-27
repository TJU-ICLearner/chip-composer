(* chip_pwr = "PD_CORE" *)
module asic_dma (
    input  logic       clk_sys,
    input  logic       rst_sys_n,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) apb_if.slave       s_apb,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) axis_if.master     m_axis,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) input  logic [7:0] irq_hi,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) output logic       dma_irq,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) input  logic       scan_mode
);
    logic [31:0] desc_q;
    logic        stream_valid_q;
    logic        invalid_addr, apb_access, stream_pop;

    assign invalid_addr = (s_apb.paddr != 16'h0000);
    assign apb_access   = s_apb.psel && s_apb.penable;
    assign stream_pop   = stream_valid_q && m_axis.tready;

    assign s_apb.prdata  = desc_q ^ {24'h0, irq_hi};
    assign s_apb.pready  = invalid_addr || !s_apb.pwrite || !stream_valid_q || stream_pop;
    assign s_apb.pslverr = apb_access && invalid_addr;

    assign m_axis.aclk     = clk_sys;
    assign m_axis.areset_n = rst_sys_n;
    assign m_axis.tdata    = desc_q[7:0] ^ desc_q[15:8] ^ desc_q[23:16] ^ desc_q[31:24] ^ irq_hi;
    assign m_axis.tvalid   = stream_valid_q && !scan_mode;

    always_ff @(posedge clk_sys or negedge rst_sys_n) begin
        if (!rst_sys_n) begin
            desc_q         <= '0;
            stream_valid_q <= 1'b0;
            dma_irq        <= 1'b0;
        end else begin
            dma_irq <= stream_pop || (!scan_mode && (|irq_hi));
            if (apb_access && s_apb.pready && s_apb.pwrite && !invalid_addr) begin
                desc_q         <= s_apb.pwdata;
                stream_valid_q <= 1'b1;
            end else if (stream_pop) begin
                stream_valid_q <= 1'b0;
            end
        end
    end
endmodule
