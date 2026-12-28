(* chip_pwr = "PD_AON" *)
module asic_irq_ctrl (
    input  logic        clk_sys,
    input  logic        rst_sys_n,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) input  logic [3:0]  ext_irq,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) output logic [15:0] irq_bus
);
    logic [3:0] irq_sync_q;
    logic [3:0] irq_prev_q;
    logic [3:0] irq_rise;

    assign irq_rise = irq_sync_q & ~irq_prev_q;

    always_ff @(posedge clk_sys or negedge rst_sys_n) begin
        if (!rst_sys_n) begin
            irq_sync_q <= '0;
            irq_prev_q <= '0;
            irq_bus    <= '0;
        end else begin
            irq_sync_q <= ext_irq;
            irq_prev_q <= irq_sync_q;
            // Lower byte [7:0] targets u_cpu.irq_lo; upper byte [15:8] targets u_dma.irq_hi.
            irq_bus[3:0]   <= irq_sync_q;
            irq_bus[7:4]   <= irq_rise;
            irq_bus[11:8]  <= irq_sync_q ^ irq_prev_q;
            irq_bus[15:12] <= {irq_rise[0], irq_rise[1], irq_rise[2], irq_rise[3]};
        end
    end
endmodule
