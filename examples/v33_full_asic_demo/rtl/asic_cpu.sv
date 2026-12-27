(* chip_pwr = "PD_CORE" *)
module asic_cpu (
    input  logic       clk_sys,
    input  logic       rst_sys_n,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) apb_if.master      m_apb,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) input  logic [7:0] irq_lo,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) output logic [7:0] fifo_tx_data,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) output logic       fifo_tx_valid,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) input  logic       fifo_tx_ready,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) output logic       raw_alarm,
    (* chip_clk = "clk_sys", chip_rstn = "rst_sys_n" *) input  logic       scan_mode
);
    typedef enum logic [1:0] {
        ST_IDLE,
        ST_FETCH,
        ST_EXEC,
        ST_FAULT_TRAP
    } cpu_state_t;

    cpu_state_t state_q, state_d;
    logic [7:0] cmd_cnt_q;
    logic [7:0] tx_payload_q;
    logic       tx_valid_q;

    always_ff @(posedge clk_sys or negedge rst_sys_n) begin
        if (!rst_sys_n) begin
            state_q      <= ST_IDLE;
            cmd_cnt_q    <= '0;
            tx_payload_q <= '0;
            tx_valid_q   <= 1'b0;
        end else begin
            state_q <= state_d;
            if (state_q == ST_EXEC && m_apb.pready && !m_apb.pslverr) begin
                tx_payload_q <= cmd_cnt_q ^ irq_lo
                              ^ m_apb.prdata[7:0]   ^ m_apb.prdata[15:8]
                              ^ m_apb.prdata[23:16] ^ m_apb.prdata[31:24];
                tx_valid_q   <= 1'b1;
                cmd_cnt_q    <= cmd_cnt_q + 8'd1;
            end else if (tx_valid_q && fifo_tx_ready) begin
                tx_valid_q <= 1'b0;
            end
        end
    end

    always_comb begin
        state_d = state_q;
        case (state_q)
            ST_IDLE: begin
                if (!scan_mode && (!tx_valid_q || (|irq_lo))) state_d = ST_FETCH;
            end
            ST_FETCH: begin
                state_d = ST_EXEC;
            end
            ST_EXEC: begin
                if (m_apb.pready && m_apb.pslverr) state_d = ST_FAULT_TRAP;
                else if (m_apb.pready) state_d = ST_IDLE;
            end
            ST_FAULT_TRAP: begin
                // Intentional self-loop deadlock for FSM Inspector sign-off demo.
                state_d = ST_FAULT_TRAP;
            end
            default: state_d = ST_IDLE;
        endcase
    end

    // Probe an unmapped address after 16 commands to exercise the trap branch.
    assign m_apb.paddr   = cmd_cnt_q[4] ? 16'h0040 : 16'h0000;
    assign m_apb.psel    = (state_q == ST_FETCH) || (state_q == ST_EXEC);
    assign m_apb.penable = (state_q == ST_EXEC);
    assign m_apb.pwrite  = !cmd_cnt_q[0];
    assign m_apb.pwdata  = {8'hA5, irq_lo, 8'h3C, cmd_cnt_q};

    assign fifo_tx_data  = tx_payload_q;
    assign fifo_tx_valid = tx_valid_q;
    assign raw_alarm     = (state_q == ST_FAULT_TRAP);
endmodule
