module ctrl_fsm_ip (
    input logic clk_core,
    input logic rst_core_n,
    (* chip_clk = "clk_core", chip_rstn = "rst_core_n" *) apb_if.master m_apb,
    (* chip_clk = "clk_core", chip_rstn = "rst_core_n" *) output logic [7:0] fifo_tx_data,
    (* chip_clk = "clk_core", chip_rstn = "rst_core_n" *) output logic fifo_tx_valid,
    (* chip_clk = "clk_core", chip_rstn = "rst_core_n" *) input logic fifo_tx_ready,
    (* chip_clk = "clk_core", chip_rstn = "rst_core_n" *) output logic raw_status_err,
    (* chip_clk = "clk_core", chip_rstn = "rst_core_n" *) input logic scan_mode
);
    typedef enum logic [2:0] { ST_IDLE, ST_FETCH, ST_EXEC, ST_DONE, ST_FAULT_LOCK } ctrl_state_t;
    ctrl_state_t state_q, state_d;
    logic [7:0] command_q, result_q;

    always_ff @(posedge clk_core or negedge rst_core_n) begin
        if (!rst_core_n) begin
            state_q <= ST_IDLE;
            command_q <= '0;
            result_q <= '0;
        end else begin
            state_q <= state_d;
            if (state_q == ST_EXEC && m_apb.pready && !m_apb.pslverr) begin
                result_q <= command_q ^ m_apb.prdata[7:0] ^ m_apb.prdata[15:8]
                          ^ m_apb.prdata[23:16] ^ m_apb.prdata[31:24];
            end
            if (state_q == ST_DONE && fifo_tx_ready) command_q <= command_q + 8'd1;
        end
    end

    always_comb begin
        state_d = state_q;
        case (state_q)
            ST_IDLE: begin
                if (!scan_mode) state_d = ST_FETCH;
            end
            ST_FETCH: state_d = ST_EXEC;
            ST_EXEC: begin
                if (m_apb.pready && m_apb.pslverr) state_d = ST_FAULT_LOCK;
                else if (m_apb.pready) state_d = ST_DONE;
            end
            ST_DONE: begin
                if (fifo_tx_ready) state_d = ST_IDLE;
            end
            ST_FAULT_LOCK: state_d = ST_FAULT_LOCK;
            default: state_d = ST_IDLE;
        endcase
    end

    // After sixteen commands, probe an unmapped address to exercise the trap.
    assign m_apb.paddr = command_q[4] ? 16'h0040 : 16'h0000;
    assign m_apb.psel = state_q == ST_FETCH || state_q == ST_EXEC;
    assign m_apb.penable = state_q == ST_EXEC;
    assign m_apb.pwrite = !command_q[0];
    assign m_apb.pwdata = {8'h5a, 8'hc3, 8'h00, command_q};
    assign fifo_tx_data = result_q;
    assign fifo_tx_valid = state_q == ST_DONE;
    assign raw_status_err = state_q == ST_FAULT_LOCK;
endmodule
