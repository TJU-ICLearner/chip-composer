# Chip Composer v3.5.0

Chip Composer is an RTL-first integration workbench for digital IC and ASIC design in VS Code. Right-click a folder, filelist (`.f`), Verilog/SystemVerilog file, project manifest, or IEEE 1685 IP-XACT XML to open an interactive schematic. The Python backend elaborates RTL with `pyslang`, previews auto-stitching, checks clock/reset/power crossings, analyzes address maps and bus matrices, compares architecture changes across Git revisions, and runs Verilator on generated wrappers.

## What's new in v3.5.0

- **Source-backed edits.** Preview a surgical patch to the original RTL and apply it explicitly. The backend checks the source SHA-256 before writing and uses the reviewed RTL for smoke simulation.
- **Digital ASIC signoff.** Review CDC, RDC, and power crossings through bound SystemVerilog interfaces. Export endpoint-scoped SDC 2.1 exceptions, UPF 2.1 power states, and pad ring reports that flag missing clock or reset assignments.
- **Faster canvas startup.** Parser analysis is reused for unchanged input files, Git refs load when requested, and the canvas loads layout and drawers on demand.

## Highlights from v3.4.0

- **ASIC timing and power handoff.** Export SDC 2.1 clocks, asynchronous groups and CDC exceptions alongside IEEE 1801 UPF 2.1 power domains, isolation and level-shifter intent from **Views ▾**. The Markdown and HTML Design Review Packs now include timing, power and pad-ring validation summaries.
- **IO pad ring and pinout.** Inspect a four-sided package diagram, filter physical pins and jump to their core ports. Save assignments and pinmux alternate functions in `io_pad_ring` or preview automatically assigned pads. Export a SystemVerilog pad wrapper, behavioral pad cells, and CSV and Markdown pinouts.
- **Diagnostics and smoke simulation.** Click a diagnostic to focus the affected connection or IP. Run a generated SystemVerilog/C++ smoke testbench with Verilator to drive the top-level clocks, resets and inputs in an isolated build. Review the result and tool output in the canvas.
- **Playable ASIC tape-out demo.** Open `examples/v34_asic_tapeout_demo/tapeout_chip_top.chip.yaml` for a dual-clock, dual-voltage design with a QFN48 pad ring, two reviewed CDC paths through asynchronous FIFOs, and unplanned crossings on the direct alarm and both AXIS directions for diagnostics practice. [Demo walkthrough](examples/v34_asic_tapeout_demo/README.md)

## Highlights from v3.3.0 (P2)

- **Git Architecture Diff & Solid-Wire Overlay (`project.computeArchDiff` / `project.listGitRefs`)**: Compare the current `.chip.yaml` / `.soc.yaml` topology against `HEAD`, branches, or historical commits without mutating disk state. Inspect added/removed/modified IPs, nets, top ports, `Tie 值` tie-offs, and resolved/new CDC/RDC crossings in the `Views ▾` **Arch Diff (Git)** drawer with solid emerald (`NEW`), amber (`MOD`), and crimson (`DEL`) canvas highlighting (zero dashed lines).
- **IP Port Reordering, Orthogonal Wire Waypoints & Batch AlignBar**: Reorder IP bus groups and pins (`layout.port_order`), drag orthogonal solid-wire bend waypoints (`layout.edge_waypoints`), and multi-select IPs for floating **AlignBar** batch align/distribute. Layout-only saves persist cleanly in `.chip.yaml` / `.soc.yaml` without touching or regenerating the RTL wrapper.
- **[v3.3 Full Digital ASIC Showcase](examples/v33_full_asic_demo/README.md)**: Open `examples/v33_full_asic_demo/asic_chip_top.chip.yaml` to explore a Verilator 5.050 `-Wall` clean 5-IP digital ASIC (`u_cpu`, `u_dma`, `u_irq_ctrl`, `u_cdc_fifo`, `u_uart`) combining v3.0–v3.3 features in one project: dual-clock/reset trees, `PD_CORE` (0.75V) vs `PD_AON` (1.2V) power domains, Address Map & Bus Matrix, DFT `scan_mode` broadcast, Bit-Slice `[7:0]`/`[15:8]` fanout, FSM deadlock audit, SV `apb_if`/`axis_if`, UART v2 Sync Diff, IEEE 1685-2014 IP-XACT `asic_wdt` (`<memoryMaps>`), Git Arch Diff, and Design Review Pack.

## Highlights from v3.2.0 (P1)

- **Clock & Reset Tree Explorer & Linter**: Extract hierarchical clock and reset forests from wired timing nets, inspect reset polarity pills (`active_low` / `active_high`), flag `RESET_POLARITY_MISMATCH`, `CLOCK_MULTI_SOURCE`, and `UNSYNC_ASYNC_RESET`, and click any sink to focus its IP on Canvas.
- **Chip Address Map, Bus Interconnect Matrix & IEEE 1685 `<memoryMaps>`**: Persist `address_map` regions in `.chip.yaml` / `.soc.yaml`, validate overlaps (`ADDR_OVERLAP`) and alignment, inspect the auto-discovered Master × Slave bus matrix, round-trip `<memoryMaps>` in IEEE 1685 IP-XACT XML, and include address map & matrix tables in the Design Review Pack.
- **Low-Power Domain Overlay & ISO/LS Audit**: Declare `(* chip_pwr = "PD_..." *)` RTL attributes or `power_domains` in YAML, switch the Canvas to the 4th color mode (**Power**), audit missing isolation (`PWR_MISSING_ISOLATION`) and level shifters (`PWR_LEVEL_SHIFTER_NEEDED`), and export the power audit table in the Design Review Pack.
- **DFT Global Signal Broadcast**: Auto-discover conventional DFT pins (`scan_mode`, `scan_en`, `test_mode`, `mbist_en`, `cg_bypass`) across all placed IPs and broadcast a top-level port in one undoable action (`project.broadcastDft`), optionally clearing existing `Tie 值` / tie-offs.

## Highlights from v3.1.0 (P0)

- **CDC quick insert** splits an unplanned crossing from its Canvas badge. Select a 2-FF synchronizer, asynchronous FIFO, reset synchronizer, or handshake synchronizer to match the signal and its timing requirements. Chip Composer wires the clock and reset pins from the design's domains.
- **Pin bit slices** connect or edit portions of vectors from pin and wire menus. The Canvas shows mapped bits, gaps, and overlaps. Slice selections are stored as `src_slice` and `dst_slice` on YAML `pin` rules.
- **Cross-hierarchy trace** follows fanin and fanout through wrapper boundaries. Open a hop to locate its port or source line.
- **Bubble Up to Top** exposes an instance port through each intervening wrapper. Save a draft before bubbling through subsystems.

## Platform features

- **Chip Composer project manifests** use `.chip.yaml`. Existing `.soc.yaml` and `.stitch.yaml` projects open and save with the same YAML schema.
- **Clock and reset domains** use IEEE 1800 attributes such as `(* chip_clk = "clk_core", chip_rstn = "rst_core_n" *)` on a port and `(* chip_cdc = "async_fifo" *)` on a module. Planned CDC is informational. Direct unplanned CDC and RDC are warnings and support scoped waivers.
- **Quad-mode Canvas** switches among semantic, clock-domain, reset-domain, and power-domain colors. Each hierarchy level remembers its pan and zoom. All signal wires use solid strokes, and Tie and ⊘ NC appear as external socket stubs.
- **FSM static linter and ASIC primitive filter** surface reset, reachability, and deadlock findings from the state diagram. The optional `primitive_filter` block hides selected standard-cell or helper modules from the hierarchy.
- **Design Review Pack** exports a standalone HTML report, Markdown, and solid-wire SVG in English or Chinese. The sign-off table includes CDC and RDC alongside an FSM static audit.
- **[Digital IC showcase](examples/v30_chip_composer_demo/README.md)** opens the dual-clock `chip_core_top.chip.yaml` reference design. Explore the async FIFO, raw status crossing, controller FSM, UART upgrade, and IP-XACT timer.

## Integration workflow

- **Custom bus templates and team naming** configure private protocols in `bus_templates` and RTL headers and net naming in `naming`. Canvas recognizes matching bundles, and Auto-Stitch uses them to propose connections.
- **IEEE 1685 IP-XACT XML Import & Export (`project.importIpxact` / `project.exportIpxact`)**: Import IEEE 1685-2009 (`spirit:`) and 1685-2014 (`ipxact:`) component XML files directly from the Command Palette or Explorer context menu (right-click `.xml`), and export Chip Composer top wrappers with inferred VLNV, ports, parameters, and bus interfaces to IEEE 1685-2014 or 1685-2009 XML.
- **Canvas editing** supports parameter previews, subsystem regions, IP Upgrade Sync Diff, surgical RTL patching, signal tracing, concatenation, and inversion. Export schematics as SVG or PNG and exchange connections as CSV, YAML, or JSON.

## Quickstart

Install VS Code 1.90 or newer, Python 3.12, `uv`, and Verilator. Download `chip-composer-3.4.0.vsix` and use the matching repository tag. The VSIX includes the Python backend wheel. [Chip Composer releases](https://github.com/TJU-ICLearner/chip-composer/releases)

From the repository root, install the backend and the downloaded extension. Use the VSIX path on your machine if it is in a different folder.

```sh
uv sync --frozen --python 3.12
code --install-extension ./chip-composer-3.4.0.vsix
code .
```

Try **Zero-Config Smart Open** by right-clicking `examples/multi_ip_import_demo/{ip_a_mac,ip_b_sensor,loose_rtl}` and choosing **Open with Chip Composer**—all 4 top IPs (`mac_top`, `sensor_hub`, `pwm_top`, `watchdog`) open in an in-memory draft without touching any source folder. Or open `examples/subsys_demo/peri_subsys_top.sv` and choose **Preview Canvas** to explore a 6-IP subsystem, drill into `u_dma -> u_fifo -> u_mem`, and run **Chip Composer: Run Verilator Lint**.

- **[v2.3 + v2.4 All-Features Showcase Demo](examples/v24_showcase_demo/README.md)**: Open `examples/v24_showcase_demo/soc_showcase_top.soc.yaml` to try collapsible Subsystem Regions, SystemVerilog `interface/modport` bindings (`apb_if`, `axis_if`), dual-clock CDC crossing (`clk_fast -> clk_slow`), interactive IP Upgrade Sync Diff (`uart_peri` v1 → v2), IEEE 1685-2014 IP-XACT XML import, custom bus templates & team header conventions, and one-click Design Review Pack export.
- [Quickstart and demo walkthrough](docs/SoC_Composer_Quickstart.md)
- [User manual, YAML schema, and command reference](docs/SoC_Composer_User_Manual.md)

## Python CLI and standalone workbench

The `rtl-studio` CLI supports hierarchy inspection, DRC, wrapper generation, reverse import, and connection table exchange. Run `uv run rtl-studio --help` for commands or use `uv run rtl-studio doctor` to check your setup. The optional PySide6 app includes a bundled sample.

```sh
uv sync --frozen --extra gui
uv run rtl-studio gui --example
```

## Development and CI

GitHub Actions runs the Python, canvas, and VS Code extension suites, including real JSON-RPC integration tests with Verilator 5.050. The release workflow packages the VS Code extension as a VSIX. [CI workflow](.github/workflows/ci.yml) · [Release workflow](.github/workflows/release.yml)

```sh
uv sync --frozen --extra gui
QT_QPA_PLATFORM=offscreen uv run pytest -q
(cd packages/canvas-ui && npm ci && npm test && npm run build)
(cd vscode-ext && npm ci && npm run compile && npm test)
./scripts/build_vsix.sh
uv run python scripts/verify_v21.py --strict --require-verilator 5.050
node vscode-ext/test/runHost.js
```

Chip Composer is available under the [MIT License](LICENSE).
