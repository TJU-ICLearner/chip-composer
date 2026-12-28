# Chip Composer v3.4.0 ASIC tape-out demo

Open [tapeout_chip_top.chip.yaml](tapeout_chip_top.chip.yaml) with Chip Composer. The manifest describes a five-IP ASIC with `clk_sys` and `clk_peri`, a 0.75 V switchable core, a 1.2 V always-on domain, and a QFN48 package. All RTL sources are in [rtl/](rtl/).

1. Expand the CPU or DMA signal group to see the `scan_mode` tie. Open **Views ▾ → DFT Global Broadcast** to inspect both pins. Follow the interrupt controller's `irq_bus` slices to see `[7:0]` feed the CPU and `[15:8]` feed the DMA.
2. Open the clock/reset trees and compare the planned FIFO crossing with the direct `raw_alarm` path. The demo deliberately exposes the alarm CDC/RDC warnings so you can click the findings in **Diagnostics** and locate the UART input. The **Address Map & Bus Matrix** shows the DMA and UART windows and reserved subsystem regions. Click an FSM badge to inspect the controller's states.
3. Open **Views ▾ → IO Pad Ring** to see all four package sides, VDD/VSS rails, bit-level IRQ assignments, and alternate functions. Pinmux names document package functions. The wrapper binds each pad to its primary core signal. Unlisted pin positions are reserved.
4. Export the SDC/UPF pair and the pad wrapper from the canvas. Inspect `handoff/tapeout_chip_top_constraints.sdc`, `handoff/tapeout_chip_top_power.upf`, `handoff/tapeout_chip_top_pad_top.sv` and the pinout tables. The UPF includes implementation notes for the remaining isolation, level-shifting and control requirements.
5. Run **Views ▾ → Run Verilator Smoke Simulation**. With Verilator 5.050, the demo drives two clocks and two resets, checks three outputs over 40 cycles, and exits with code 0. Export the **Design Review Pack** for the Markdown and HTML timing, power and pinout summaries.

From the repository root, the focused integration test checks YAML and RPC behavior, lints the committed core wrapper and generated pad wrapper with `-Wall`, and runs the 40-cycle smoke simulation.

```sh
uv run pytest -q tests/test_v34_server_integration.py
uv run python scripts/verify_v21.py --strict --require-verilator 5.050
```
