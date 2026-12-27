# Chip Composer 数字 IC 集成演练

在 VS Code 中打开本目录，右键点击 [chip_core_top.chip.yaml](chip_core_top.chip.yaml)，选择 **用 Chip Composer 打开**。建议在工程副本中做会写入文件的同步和导入实验。

## 切换连线配色与检查跨域

1. 在画布工具栏依次点击 **语义色**、**时钟域**、**复位域**。在语义色视图找到 `apb_if` 和 `axis_if` 两条 modport 连线。切换后对照 `clk_core`、`clk_peri` 与 `rst_core_n`、`rst_peri_n`，观察 `u_cdc_fifo` 的读写端如何分别归入两个域。
2. 沿 `u_ctrl_fsm` → `u_cdc_fifo` → `u_uart` 查看 **Planned CDC**。数据和握手经过异步 FIFO，画布以绿色实线和 `CDC ✓ · async_fifo` 标记这条路径。展开卡片端口组可查看 `FIFO_LINK` 私有模板识别的数据、有效和就绪信号。
3. 对比 `u_ctrl_fsm.raw_status_err` → `u_uart.ext_err_in` 的裸连。在画布和 DRC 面板查看红色实线上的 **Unplanned CDC** 与 **RDC** 告警。也可点选 `u_dma.dma_active` → `u_uart.dma_active_async`，查看另一条由 UART 内部两级触发器同步的状态路径。
4. 在工程副本中点击 `raw_status_err` 连线上的 **CDC** 徽章，选择 **握手同步器**。确认画布生成 `u_sync_raw_status_err`，原连线拆为两段 Planned CDC，且顶层 RTL 与 `.chip.yaml` 已更新。运行 **Chip Composer: Run Verilator Lint** 验证生成结果。
5. 查看 `u_ctrl_fsm.scan_mode` 的 **Tie 值** `1'b0` 和 `u_uart.rx_ovf` 上的 **⊘ NC**，再打开 [chip_core_top.sv](chip_core_top.sv) 查看外部 Tie 值、空接输出和团队文件头。

## 查看 FSM 与下钻层次

1. 点击 `u_ctrl_fsm` 卡片的 **FSM** 徽章。状态机从 `ST_IDLE` 出发。在 `ST_EXEC` 收到 APB 错误响应时进入 `ST_FAULT_LOCK`，该状态唯一的出边是自环。点击 `FSM_DEADLOCK_STATE` 查看它对应的状态。每次复位后，控制器处理 16 条命令，随后访问未映射地址触发该分支。
2. 用标题栏按钮折叠 **Core Domain Subsystem**、**CDC Bridge** 和 **Peripheral Domain Subsystem**，观察连线怎样汇聚到分组边界，再展开分组。
3. 调整顶层画布的缩放和平移，进入 `u_uart`，再进入其内部的 `u_axis_ingress`，可看到两级 Gray 指针同步器和复位释放电路。在每层设置不同的缩放和平移，通过面包屑来回切换，观察每层恢复各自的视口。

## 试用 UART 升级 Sync Diff

保持 v1 画布打开。从示例目录运行下面的命令，将 v2 模块装入工程引用的源文件并保留模块名。

```sh
sed 's/^module peri_uart_v2_upgrade (/module peri_uart (/' \
  rtl/peri_uart_v2_upgrade.sv > rtl/peri_uart.sv
```

回到画布，点击 **同步差异 / Sync Diff**。确认 `tx_busy`、`rx_valid`、`tx_out` 新增，`uart_tx` 移除，`fifo_rx_data` 从 8 位变为 16 位。受影响连线包括原来的顶层 TX 和 FIFO 数据线。若在副本里应用同步，可把 `tx_out` 接回顶层 `uart_tx`，对 FIFO 的 8 位数据选择零扩展，并将尚未使用的 `tx_busy`、`rx_valid` 标记为 **⊘ NC**。

仅查看差异时，用下面的命令恢复 v1。如果应用了迁移，也把副本中的 YAML 和顶层 RTL 恢复为原版。

```sh
sed 's/^module peri_uart_v1_backup (/module peri_uart (/' \
  rtl/peri_uart_v1_backup.sv > rtl/peri_uart.sv
```

## 导入 IP-XACT 与导出评审包

1. 在 VS Code 资源管理器中右键点击 [chip_timer_1685_2014.xml](ipxact/chip_timer_1685_2014.xml)，选择 **导入 IEEE 1685 IP-XACT XML**，以库组件方式导入。检查 `chip.composer:asic_peri:chip_timer:1.0` 的 APB Slave 接口、8 个端口映射和 `CNT_WIDTH` 参数。
2. 在原版画布的工具栏点击 **导出设计评审包**，选择语言和目录。打开 Markdown 或独立 HTML 验证顶层端口、接口、Tie 值、主动悬空端口和 DRC 审计，再查看同目录的 SVG。

## 命令行验证

从本目录运行 Verilator 5.050。

```sh
verilator --lint-only -Wall --top-module chip_core_top \
  rtl/chip_interfaces.sv rtl/cdc_sync_fifo.sv rtl/ctrl_fsm_ip.sv \
  rtl/dma_core.sv rtl/peri_uart.sv chip_core_top.sv
```

默认工程通过 Verilator 且输出零条警告。封装保留 `rx_ovf` 的空端口连接，按设计关闭 `PINCONNECTEMPTY`。画布仍会显示本演练故意保留的跨域与 FSM 告警。
