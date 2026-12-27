module dma_core (
    input logic clk_core,
    input logic rst_core_n,
    (* chip_clk = "clk_core", chip_rstn = "rst_core_n" *) apb_if.slave s_apb,
    (* chip_clk = "clk_core", chip_rstn = "rst_core_n" *) axis_if.master m_axis,
    (* chip_clk = "clk_core", chip_rstn = "rst_core_n" *) output logic dma_irq,
    (* chip_clk = "clk_core", chip_rstn = "rst_core_n" *) output logic dma_active
);
    logic [31:0] command_q;
    logic stream_valid_q;
    logic invalid_address, apb_access, stream_pop;

    assign invalid_address = s_apb.paddr != 16'h0000;
    assign apb_access = s_apb.psel && s_apb.penable;
    assign stream_pop = stream_valid_q && m_axis.tready;

    assign s_apb.prdata = command_q;
    assign s_apb.pready = invalid_address || !s_apb.pwrite || !stream_valid_q || stream_pop;
    assign s_apb.pslverr = apb_access && invalid_address;
    assign m_axis.aclk = clk_core;
    assign m_axis.areset_n = rst_core_n;
    assign m_axis.tdata = command_q[7:0] ^ command_q[15:8] ^ command_q[23:16] ^ command_q[31:24];
    assign m_axis.tvalid = stream_valid_q;

    always_ff @(posedge clk_core or negedge rst_core_n) begin
        if (!rst_core_n) begin
            command_q <= '0;
            stream_valid_q <= 1'b0;
            dma_irq <= 1'b0;
            dma_active <= 1'b0;
        end else begin
            dma_irq <= stream_pop;
            if (apb_access && s_apb.pready && s_apb.pwrite && !invalid_address) begin
                command_q <= s_apb.pwdata;
                stream_valid_q <= 1'b1;
                dma_active <= 1'b1;
            end else if (stream_pop) begin
                stream_valid_q <= 1'b0;
            end
        end
    end
endmodule
