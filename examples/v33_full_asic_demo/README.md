# Chip Composer v3.3.0 全特性数字 ASIC 集成演练（`v33_full_asic_demo`）

本示例是一套真实可综合、通过 **Verilator 5.050 `-Wall` 零警告**验证的数字 ASIC 顶层集成工程（`asic_chip_top`），在一个工程中完整呈现 **Chip Composer v3.0–v3.3** 的全部核心功能。

在 VS Code 中打开本目录，右键点击 [asic_chip_top.chip.yaml](asic_chip_top.chip.yaml)，选择 **用 Chip Composer 打开**。建议在工程副本中进行会写盘的同步器插入、DFT 广播、Sync Diff 与 IP-XACT 导入体验。

## 芯片架构一览

| 实例名 | 模块 | 时钟 / 复位域 | 电源域 | 演练亮点 |
| --- | --- | --- | --- | --- |
| `u_cpu` | `asic_cpu` | `clk_sys` / `rst_sys_n` | `PD_CORE` (`0.75V`, 可关断) | 真实 4 状态 FSM（含 `ST_FAULT_TRAP` 死锁）、APB Master、`raw_alarm` 跨时钟/电源域、`scan_mode` Tie `1'b0` |
| `u_dma` | `asic_dma` | `clk_sys` / `rst_sys_n` | `PD_CORE` (`0.75V`, 可关断) | APB Slave + AXI-Stream Master、`irq_hi[7:0]` 位切片接收端、`scan_mode` Tie `1'b0` |
| `u_irq_ctrl` | `asic_irq_ctrl` | `clk_sys` / `rst_sys_n` | `PD_AON` (`1.2V`, 常开) | `irq_bus[15:0]` 位切片扇出源（`[7:0]` → `u_cpu.irq_lo`，`[15:8]` → `u_dma.irq_hi`） |
| `u_cdc_fifo` | `asic_cdc_fifo` | `wr_clk`=`clk_sys` / `rd_clk`=`clk_peri` | `PD_AON` (`1.2V`, 常开) | `chip_cdc="async_fifo"` + `chip_iso="clamp0"` + `chip_level_shift="low2high"`，`FIFO_LINK` 私有协议 |
| `u_uart` | `asic_uart` | `clk_peri` / `rst_peri_n` | `PD_AON` (`1.2V`, 常开) | AXI-Stream Slave（内部例化 `u_axis_ingress` 支持下钻）、`rx_ovf` 主动悬空 `⊘ NC`、配套 v2 升级文件 |

---

## 1. 四模式画布叠加视图（语义色 / 时钟域 / 复位域 / 电源域）

1. 在画布顶部工具栏依次切换 **语义色**、**时钟域**、**复位域**、**电源域** 四种着色模式：
   - **语义色**：直观区分 `apb_if`、`axis_if` SystemVerilog 接口连线、`FIFO_LINK` 私有总线、时钟/复位线与普通信号。
   - **时钟域**：对比 `clk_sys` 与 `clk_peri`，观察 `u_cdc_fifo` 左右读写端如何分别归属两个时钟域。
   - **复位域**：对比 `rst_sys_n` 与 `rst_peri_n`（均为 `active_low`）。
   - **电源域**：查看 `PD_CORE (0.75V, Switchable)` 与 `PD_AON (1.2V, Always-On)` 两个电源域，以及跨电源域连线标注：
     - `u_cpu.fifo_tx_data` / `fifo_tx_valid` → `u_cdc_fifo`：由 `chip_iso + chip_level_shift` 标记为 **Protected**（已覆盖隔离与电平转换）。
     - `u_cpu.raw_alarm` → `u_uart.ext_alarm_in`：无保护跨开关域到常开域，同时触发 `needs_iso + needs_ls`（`PWR_MISSING_ISOLATION` + `PWR_LEVEL_SHIFTER_NEEDED`）。
     - `u_irq_ctrl.irq_bus` → `u_cpu.irq_lo` / `u_dma.irq_hi`：跨电压域（`1.2V -> 0.75V`），触发电平转换提示（`needs_ls`）。

## 2. Clock / Reset Tree 拓扑视图

1. 打开右侧/底部 **Sign-off / Clock & Reset Tree** 面板，检查两棵时钟树（`clk_sys`、`clk_peri`）与两棵复位树（`rst_sys_n`、`rst_peri_n`，极性 `active_low`）的完整扇出拓扑。
2. 点击树节点可联动定位到画布对应实例与端口，并确认默认拓扑下 **0 极性冲突、0 多驱动时钟错误**。

## 3. Address Map 与 Bus Matrix

1. 切换到 **Address Map & Bus Matrix** 视图，检查已配置的芯片地址空间（`sys_bus`）：
   - `u_sram`：`0x2000_0000` – `0x2000_FFFF`（`64KB`，`axi`，`rw`）
   - `u_uart`：`0x4000_0000` – `0x4000_0FFF`（`4KB`，`apb`，`rw`）
   - `u_spi`：`0x4000_1000` – `0x4000_1FFF`（`4KB`，`apb`，`rw`，规划外设）
   - `u_dma`：`0x4000_3000` – `0x4000_3FFF`（`4KB`，`s_apb`，`rw`）
   - 注意 `0x4000_2000`（`4KB`）刻意留空，供第 10 节导入 IP-XACT 看门狗 `asic_wdt` 时零冲突落位！
2. 查看自动发现的 **Bus Matrix**（`u_cpu.m_apb -> u_dma.s_apb [apb]`、`u_dma.m_axis -> u_uart.s_axis [axi-stream]`、`u_cpu -> u_cdc_fifo -> u_uart [FIFO_LINK]`）。

## 4. DFT 全局广播（DFT Global Broadcast）与主动悬空 `⊘ NC`

1. 观察 `u_cpu.scan_mode` 与 `u_dma.scan_mode` 当前均通过外部 **Tie 值** 绑定为 `1'b0`，同时查看 `u_uart.rx_ovf` 上的 **⊘ NC**（主动悬空输出，在 [asic_chip_top.sv](asic_chip_top.sv) 中生成 `.rx_ovf () /* NC */`）。
2. 打开 **DFT Broadcast** 面板，确认系统自动发现 2 个 `scan_mode` 端口（状态 `tied: 1'b0`）。
3. 在副本中点击一键 **Broadcast `scan_mode`**，观察系统自动清除两处 Tie 值、新增顶层输入端口 `scan_mode` 并广播连接至 `u_cpu.scan_mode` 与 `u_dma.scan_mode`，且同步更新 `.chip.yaml` 与 `.sv`。

## 5. Planned CDC 与 Unplanned CDC 一键插入同步器

1. 沿 `u_cpu` → `u_cdc_fifo` → `u_uart` 检查 **Planned CDC**：数据与握手经过标注了 `(* chip_cdc = "async_fifo" *)` 的异步 FIFO，画布显示绿色实线与 `CDC ✓ · async_fifo` 标识。
2. 找到红色告警连线 `u_cpu.raw_alarm` → `u_uart.ext_alarm_in`（同时报 `CDC_CROSSING` 与 `RDC_CROSSING`）。
3. 在副本中点击该连线上的 **CDC** 徽章，选择 **Insert Synchronizer（2-FF / 握手同步器）**：画布自动生成 `u_sync_raw_alarm` 模块并重连为两段 Planned CDC，DRC 跨域警告清零且生成代码保持 Verilator 零警告。

## 6. Pin-Level Bit-Slice Fanout（引脚级位切片扇出）

1. 点选 `u_irq_ctrl.irq_bus[15:0]` 发出的两条连线，查看位切片徽章：
   - `u_irq_ctrl.irq_bus[7:0]` → `u_cpu.irq_lo`
   - `u_irq_ctrl.irq_bus[15:8]` → `u_dma.irq_hi`
2. 打开 [asic_chip_top.sv](asic_chip_top.sv) 验证生成的精确 SV 切片连接：`.irq_lo (w_irq_bus[7:0])` 与 `.irq_hi (w_irq_bus[15:8])`，位覆盖审计为完整 `[15:0]`、无重叠、无空洞。

## 7. FSM Inspector 状态机诊断（`u_cpu`）

1. 点击 `u_cpu` 卡片上的 **FSM** 徽章，打开 `state_q` 状态转换图（`ST_IDLE` → `ST_FETCH` → `ST_EXEC` → `ST_FAULT_TRAP`）。
2. 查看 `FSM_DEADLOCK_STATE` 告警：`ST_FAULT_TRAP` 仅存在自环出边（模拟 CPU 连续 16 次 APB 访问后触发非法地址错误并锁死），点击告警即可高亮定位到源码对应行。

## 8. 端口拖拽重排（Port Reorder）、连线拐点（Waypoints）与层次下钻

1. 在任意 IP 卡片侧边拖动端口句柄尝试 **Port Reorder**，或在连线上双击/拖动添加自定义 **Waypoints** 拐点微调走线，并折叠/展开 `Core Domain Subsystem`、`AON IRQ & CDC Bridge`、`Peripheral Domain Subsystem` 三个区域分组。
2. 双击进入 `u_uart` 内部，再下钻至 `u_axis_ingress` 查看异步 FIFO 内部结构；注意 `primitive_filter` 已自动折叠底层两级触发器原语 `asic_sync_bits`。

## 9. UART 升级 Sync Diff 同步差异演练

保持当前画布打开，在示例目录执行以下命令模拟 `asic_uart` 升级到 v2（保留原模块名）：

```sh
sed 's/^module asic_uart_v2_upgrade (/module asic_uart (/' \
  rtl/asic_uart_v2_upgrade.sv > rtl/asic_uart.sv
```

回到画布点击 **同步差异 / Sync Diff**：确认 `fifo_rx_data` 由 8 位扩宽为 16 位、`uart_tx` 改名为 `tx_out`、新增 `tx_busy` 与 `rx_valid`。体验完毕后用以下命令恢复 v1：

```sh
sed 's/^module asic_uart_v1_backup (/module asic_uart (/' \
  rtl/asic_uart_v1_backup.sv > rtl/asic_uart.sv
```

## 10. Git Arch Diff 架构可视化对比

在执行第 4 节 DFT 广播或第 5 节一键插入同步器后，点击工具栏 **Git Arch Diff**，对比工作区与 `HEAD` 提交之间的顶层架构变更（新增实例、新增顶层端口、变更连线与 Tie 值差异一目了然）。

## 11. 导入 IEEE 1685-2014 IP-XACT（含 `<memoryMaps>`）

在 VS Code 资源管理器中右键点击 [ipxact/asic_wdt_1685_2014.xml](ipxact/asic_wdt_1685_2014.xml)，选择 **导入 IEEE 1685 IP-XACT XML**：
- 组件 VLNV：`chip.composer:asic:asic_wdt:1.0`
- APB3 Slave 接口（`s_apb`，8 个标准 `portMaps`）及参数 `WDT_WIDTH = 32`
- `<ipxact:memoryMaps>` 自动解析为 `wdt_regs @ 0x4000_2000 (4KB)`，恰好无缝填入第 3 节预留的地址空槽。

## 12. 导出设计评审包（Design Review Pack）

在画布工具栏点击 **导出设计评审包**，选择中文或英文及输出目录，一键生成包含顶层端口、SV 接口、Bit-Slice 映射、地址表、电源域分析、DFT 状态、Tie/NC 清单与 DRC/CDC 审计的 Markdown、独立 HTML 与 SVG 图纸。

## 13. 命令行 Verilator 5.050 零警告验证

在仓库根目录运行：

```sh
verilator --lint-only -Wall --top-module asic_chip_top \
  examples/v33_full_asic_demo/rtl/asic_interfaces.sv \
  examples/v33_full_asic_demo/rtl/asic_cpu.sv \
  examples/v33_full_asic_demo/rtl/asic_dma.sv \
  examples/v33_full_asic_demo/rtl/asic_irq_ctrl.sv \
  examples/v33_full_asic_demo/rtl/asic_cdc_fifo.sv \
  examples/v33_full_asic_demo/rtl/asic_uart.sv \
  examples/v33_full_asic_demo/asic_chip_top.sv
```

默认工程以 **退出码 0、零警告** 通过 Verilator 5.050 `-Wall` 检查。顶层封装中为故意悬空的 `u_uart.rx_ovf () /* NC */` 在文件头按设计关闭了 `PINCONNECTEMPTY`；画布中仍会完整保留故意设计的跨域与 FSM 告警供交互演示。
