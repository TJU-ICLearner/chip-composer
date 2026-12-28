import { acceptanceEdges, acceptanceNodes, endpoints, fixtureEdge, input, leafPort, node, output, previewSubCanvas } from '../preview/fixture';
import type { AddressMapReport, ArchitectureDiffReport, CanvasEdge, CanvasFsmInfo, CanvasState, ClockResetTreeReport, DftPinMatch,
  GitRefOption, IoPadEntry, IoPadRingReport, PadSide } from '../types';

const machines: CanvasFsmInfo[] = [
  {
    fsmName: 'GPIO event controller', stateVar: 'event_state', resetState: 'IDLE',
    states: [{ name: 'IDLE', is_reset: true }, { name: 'PENDING' }, { name: 'ACK' },
      { name: 'DIAG', is_reachable: false, is_deadlock: true }],
    transitions: [
      { src: 'IDLE', dst: 'PENDING', condition: 'irq_enable && event' },
      { src: 'IDLE', dst: 'IDLE', condition: '!event' },
      { src: 'PENDING', dst: 'ACK', condition: 'clear_irq' },
      { src: 'ACK', dst: 'IDLE', condition: "1'b1" },
    ],
    issues: [
      { code: 'FSM_UNREACHABLE_STATE', severity: 'WARNING', state: 'DIAG' },
      { code: 'FSM_DEADLOCK_STATE', severity: 'ERROR', state: 'DIAG' },
    ],
  },
  {
    fsmName: 'GPIO sampler', stateVar: 'sample_state', resetState: 'ARMED', states: ['ARMED', 'SAMPLE'],
    transitions: [
      { fromState: 'ARMED', toState: 'SAMPLE', condition: 'sample_en' },
      { fromState: 'SAMPLE', toState: 'ARMED', condition: 'sample_done' },
    ],
    issues: [],
  },
];

const previewPads: IoPadEntry[] = [
  { pinNumber: 1, side: 'NORTH', padName: 'PAD_VDD', portName: null, padCell: 'ASIC_PAD_VDD', ioType: 'PWR' },
  { pinNumber: 2, side: 'NORTH', padName: 'PAD_CLK_IN', portName: 'clk_in', padCell: 'ASIC_PAD_IN', ioType: 'IN', driveMa: 4 },
  { pinNumber: 3, side: 'NORTH', padName: 'PAD_ARST_N', portName: 'arst_n', padCell: 'ASIC_PAD_IN', ioType: 'IN', driveMa: 4 },
  { pinNumber: 4, side: 'WEST', padName: 'PAD_PWR_TEST', portName: 'gpio[7]', padCell: 'ASIC_PAD_ANA', ioType: 'ANALOG' },
  { pinNumber: 5, side: 'WEST', padName: 'PAD_APB_WRITE', portName: 'pwrite', padCell: 'ASIC_PAD_IN', ioType: 'IN', driveMa: 4 },
  { pinNumber: 6, side: 'SOUTH', padName: 'PAD_GPIO_0', portName: 'gpio[0]', padCell: 'ASIC_PAD_INOUT', ioType: 'INOUT',
    driveMa: 8, altFuncs: ['SPI0_MOSI', 'UART0_TX'] },
  { pinNumber: 7, side: 'SOUTH', padName: 'PAD_VSS', portName: null, padCell: 'ASIC_PAD_VSS', ioType: 'GND' },
  { pinNumber: 8, side: 'EAST', padName: 'PAD_GPIO_IRQ', portName: 'gpio_irq', padCell: 'ASIC_PAD_OUT', ioType: 'OUT', driveMa: 8 },
  { pinNumber: 9, side: 'EAST', padName: 'PAD_APB_ERR', portName: 'pslverr', padCell: 'ASIC_PAD_OUT', ioType: 'OUT', driveMa: 4 },
];

const previewPadRing: IoPadRingReport = {
  packageName: 'QFN48', entries: previewPads,
  sides: Object.fromEntries((['NORTH', 'WEST', 'SOUTH', 'EAST'] as PadSide[]).map((side) =>
    [side, previewPads.filter((entry) => entry.side === side)])),
  issues: [{ code: 'PAD_UNMAPPED_PORT', severity: 'WARNING', message: 'No pad assigned to debug_status[1], debug_status[0].',
    portName: 'debug_status' }],
  summary: { total_pads: previewPads.length, signal_pads: 7, power_pads: 1, ground_pads: 1, errors: 0, warnings: 1, infos: 0 },
};

export function createPreviewState() {
  const nodes = acceptanceNodes();
  const gpio = nodes.find(({ id }) => id === 'u_gpio')!;
  const clocks = nodes.find(({ id }) => id === 'u_clk_gen')!;
  const resets = nodes.find(({ id }) => id === 'u_rst_ctrl')!;
  gpio.busGroups.push(...node(gpio.id, gpio.subtitle, [leafPort(input('fifo_data', 32), 'left'),
    leafPort(input('apb_fault'), 'left'), leafPort(input('mem_full'), 'left'),
    leafPort(input('sample_low', 8), 'left'), leafPort(input('sample_high', 8), 'left')]).busGroups);
  gpio.fsms = machines;
  const apb = nodes.find(({ id }) => id === 'u_apb')!;
  apb.busGroups.push(...node(apb.id, apb.subtitle, [leafPort(input('scan_en'), 'left'),
    leafPort(input('test_mode', 1, "1'b0"), 'left')]).busGroups);
  const fifo = nodes.find(({ id }) => id === 'u_fifo')!;
  fifo.busGroups.push(...node(fifo.id, fifo.subtitle, [leafPort(input('scan_mode', 1, "1'b0"), 'left')]).busGroups);
  const fifo64 = nodes.find(({ id }) => id === 'u_fifo64')!;
  fifo64.busGroups.push(...node(fifo64.id, fifo64.subtitle, [leafPort(input('scan_en', 1, "1'b0"), 'left')]).busGroups);
  const sampler = nodes.find(({ id }) => id === 'u_sram_ctrl')!;
  sampler.busGroups.push(...node(sampler.id, sampler.subtitle, [leafPort(output('sample_data', 32, 'bus_data'), 'right')]).busGroups);
  clocks.busGroups.push(...node(clocks.id, clocks.subtitle, [leafPort(output('clk_peri', 1, 'clock'), 'right'),
    leafPort(input('test_mode'), 'left')]).busGroups);
  resets.busGroups.push(...node(resets.id, resets.subtitle, [leafPort(output('rst_peri_n', 1, 'reset'), 'right'),
    leafPort(output('rst_mem_n', 1, 'reset'), 'right')]).busGroups);
  for (const ip of nodes.filter(({ kind }) => kind === 'ip')) {
    const peripheral = ip.id === 'u_gpio' || ip.id === 'u_fifo64';
    const dualClock = ip === clocks || ip === resets;
    ip.clockDomains = dualClock ? ['clk_core', 'clk_peri'] : [peripheral ? 'clk_peri' : 'clk_core'];
    ip.resetDomains = ip === resets ? ['rst_core_n', 'rst_peri_n', 'rst_mem_n'] :
      [ip.id === 'u_gpio' ? 'rst_peri_n' : ip.id === 'u_fifo64' ? 'rst_mem_n' : 'rst_core_n'];
    ip.powerDomain = dualClock ? 'PD_AON' : peripheral ? 'PD_IO' : 'PD_CORE';
  }
  const sync = node('u_cdc_fifo', 'async_fifo', [
    ['WRITE', 'CLOCK', 'left', [input('wr_clk'), input('wr_rst_n')]],
    ['READ', 'CLOCK', 'left', [input('rd_clk'), input('rd_rst_n')]],
    leafPort(input('wr_data', 32), 'left'), leafPort(output('rd_data', 32), 'right'),
    leafPort(input('scan_en'), 'left'), leafPort(input('mbist_en'), 'left'),
  ]);
  sync.clockDomains = ['clk_core', 'clk_peri'];
  sync.resetDomains = ['rst_core_n', 'rst_peri_n'];
  sync.powerDomain = 'PD_CORE';
  sync.cdcSyncKind = 'async_fifo';
  nodes.push(sync);
  const pins = endpoints(nodes);
  for (const [endpoint, { pin }] of pins) {
    const peripheral = endpoint.endsWith('clk_peri') || endpoint.includes('rst_peri') || /\.rd_/.test(endpoint);
    if (endpoint.startsWith(`${sync.id}.`) || endpoint === 'u_clk_gen.clk_peri' || endpoint.startsWith('u_rst_ctrl.rst_')) {
      pin.clockDomain = peripheral || endpoint.endsWith('rst_mem_n') ? 'clk_peri' : 'clk_core';
      pin.resetDomain = endpoint.endsWith('rst_mem_n') ? 'rst_mem_n' : peripheral ? 'rst_peri_n' : 'rst_core_n';
    }
  }

  const edge = (id: string, from: string, to: string, metadata: Partial<CanvasEdge> = {}) => {
    const source = pins.get(from)!;
    const target = pins.get(to)!;
    const targetClock = target.pin.clockDomain ?? target.node.clockDomains?.[0];
    const targetReset = target.pin.resetDomain ?? target.node.resetDomains?.[0];
    return { ...fixtureEdge(id, from, to, '', {}, pins),
      clockDomain: source.pin.clockDomain ?? targetClock ?? source.node.clockDomains?.[0],
      resetDomain: source.pin.resetDomain ?? targetReset ?? source.node.resetDomains?.[0],
      powerDomain: source.node.powerDomain ?? target.node.powerDomain, ...metadata };
  };
  const connections = acceptanceEdges().map((wire) => {
    const peripheral = wire.targetNode === 'u_gpio' || wire.targetNode === 'u_fifo64';
    const clock = peripheral && wire.sourceEndpoint === 'u_clk_gen.clk_out';
    const reset = peripheral && wire.sourceEndpoint === 'u_rst_ctrl.srst_n';
    if (clock) return edge(wire.id, 'u_clk_gen.clk_peri', wire.targetEndpoint);
    if (reset) return edge(wire.id, wire.targetNode === 'u_gpio' ? 'u_rst_ctrl.rst_peri_n' : 'u_rst_ctrl.rst_mem_n', wire.targetEndpoint);
    const { clockDomain, resetDomain, powerDomain } = edge(wire.id, wire.sourceEndpoint, wire.targetEndpoint);
    const powerCrossing = wire.sourceEndpoint === 'u_clk_gen.clk_out' && wire.targetEndpoint === 'u_sram_ctrl.clk'
      ? { srcDomain: 'PD_AON', dstDomain: 'PD_CORE', needsIso: false, needsLs: true, classification: 'protected' as const, protectedKind: 'LS_HL' }
      : undefined;
    return { ...wire, clockDomain, resetDomain, powerDomain, ...(powerCrossing && { powerCrossing }) };
  });
  connections.push(
    edge('demo_wr_clk', 'u_clk_gen.clk_out', 'u_cdc_fifo.wr_clk'),
    edge('demo_rd_clk', 'u_clk_gen.clk_peri', 'u_cdc_fifo.rd_clk'),
    edge('demo_wr_rst', 'u_rst_ctrl.srst_n', 'u_cdc_fifo.wr_rst_n'),
    edge('demo_rd_rst', 'u_rst_ctrl.rst_peri_n', 'u_cdc_fifo.rd_rst_n'),
    edge('demo_wr_data', 'u_sram_ctrl.rdata', 'u_cdc_fifo.wr_data'),
    edge('demo_planned', 'u_cdc_fifo.rd_data', 'u_gpio.fifo_data', { cdcClassification: 'planned', cdcKind: 'async_fifo',
      cdcCrossing: { sourceDomain: 'clk_core', targetDomain: 'clk_peri' },
      powerCrossing: { srcDomain: 'PD_CORE', dstDomain: 'PD_IO', needsIso: true, needsLs: true, classification: 'protected', protectedKind: 'ISO_LS_CELL' } }),
    edge('demo_unplanned', 'u_apb.pslverr', 'u_gpio.apb_fault', { cdcClassification: 'unplanned',
      cdcCrossing: { sourceDomain: 'clk_core', targetDomain: 'clk_peri', suggestion: 'Add a synchronizer for apb_fault.' },
      powerCrossing: { srcDomain: 'PD_CORE', dstDomain: 'PD_IO', needsIso: true, needsLs: true, classification: 'unprotected' } }),
    edge('demo_slice_low', 'u_sram_ctrl.sample_data', 'u_gpio.sample_low', { srcSlice: '[7:0]',
      powerCrossing: { srcDomain: 'PD_CORE', dstDomain: 'PD_IO', needsIso: true, needsLs: false, classification: 'unprotected' } }),
    edge('demo_slice_high', 'u_sram_ctrl.sample_data', 'u_gpio.sample_high', { srcSlice: '[23:16]' }),
    edge('demo_rdc', 'u_fifo64.full', 'u_gpio.mem_full', { resetDomain: 'rst_mem_n',
      rdcCrossing: { srcResetDomain: 'rst_mem_n', dstResetDomain: 'rst_peri_n', classification: 'unplanned' } }),
  );
  const clockResetTrees: ClockResetTreeReport = {
    clockTrees: [{
      label: 'TOP:clk_in', endpoint: 'TOP:clk_in',
      children: [{
        label: 'u_clk_gen (clk_gen)', nodeId: 'u_clk_gen', endpoint: 'u_clk_gen.clk_in',
        children: [
          {
            label: 'clk_core (u_clk_gen.clk_out)',
            children: [
              { label: 'u_rst_ctrl.clk', nodeId: 'u_rst_ctrl', endpoint: 'u_rst_ctrl.clk' },
              { label: 'u_apb.pclk', nodeId: 'u_apb', endpoint: 'u_apb.pclk' },
              { label: 'u_sram_ctrl.clk', nodeId: 'u_sram_ctrl', endpoint: 'u_sram_ctrl.clk' },
              { label: 'u_fifo.clk', nodeId: 'u_fifo', endpoint: 'u_fifo.clk' },
              { label: 'u_cdc_fifo.wr_clk', nodeId: 'u_cdc_fifo', endpoint: 'u_cdc_fifo.wr_clk' },
            ],
          },
          {
            label: 'clk_peri (u_clk_gen.clk_peri)',
            children: [
              { label: 'u_gpio.clk', nodeId: 'u_gpio', endpoint: 'u_gpio.clk' },
              { label: 'u_fifo64.clk', nodeId: 'u_fifo64', endpoint: 'u_fifo64.clk' },
              { label: 'u_cdc_fifo.rd_clk', nodeId: 'u_cdc_fifo', endpoint: 'u_cdc_fifo.rd_clk' },
            ],
          },
        ],
      }],
    }],
    resetTrees: [{
      label: 'TOP:arst_n', endpoint: 'TOP:arst_n', polarity: 'active_low',
      children: [{
        label: 'u_rst_ctrl (rst_ctrl)', nodeId: 'u_rst_ctrl', endpoint: 'u_rst_ctrl.arst_n', polarity: 'active_low',
        children: [
          {
            label: 'rst_core_n (u_rst_ctrl.srst_n)', polarity: 'active_low',
            children: [
              { label: 'u_apb.presetn', nodeId: 'u_apb', endpoint: 'u_apb.presetn', polarity: 'active_low' },
              { label: 'u_sram_ctrl.rst_n', nodeId: 'u_sram_ctrl', endpoint: 'u_sram_ctrl.rst_n', polarity: 'active_low' },
              { label: 'u_fifo.rst_n', nodeId: 'u_fifo', endpoint: 'u_fifo.rst_n', polarity: 'active_low' },
            ],
          },
          {
            label: 'rst_peri_n (u_rst_ctrl.rst_peri_n)', polarity: 'active_low',
            children: [
              { label: 'u_gpio.rst_n', nodeId: 'u_gpio', endpoint: 'u_gpio.rst_n', polarity: 'active_low' },
              { label: 'u_cdc_fifo.rd_rst_n', nodeId: 'u_cdc_fifo', endpoint: 'u_cdc_fifo.rd_rst_n', polarity: 'active_low' },
            ],
          },
          {
            label: 'rst_mem_n (u_rst_ctrl.rst_mem_n)', polarity: 'active_high',
            children: [
              { label: 'u_fifo64.rst_n', nodeId: 'u_fifo64', endpoint: 'u_fifo64.rst_n', polarity: 'active_low' },
            ],
          },
        ],
      }],
    }],
    issues: [{ code: 'RESET_POLARITY_MISMATCH', message: 'u_fifo64.rst_n expects active_low but receives active_high domain rst_mem_n.' }],
  };
  const addressMap: AddressMapReport = {
    regions: [
      { id: 'reg_apb', slave: 'u_apb', start: '0x4000_0000', end: '0x4000_0FFF', protocol: 'APB' },
      { id: 'reg_gpio', slave: 'u_gpio', start: '0x4000_0800', end: '0x4000_17FF', protocol: 'APB' },
      { id: 'reg_sram', slave: 'u_sram_ctrl', start: '0x4001_0000', end: '0x4001_FFFF', protocol: 'SRAM' },
      { id: 'reg_fifo64', slave: 'u_fifo64', start: '0x4002_0000', end: '0x4002_0FFF', protocol: 'FIFO' },
    ],
    issues: [{ code: 'ADDR_OVERLAP', message: 'u_apb (0x4000_0000 – 0x4000_0FFF) overlaps u_gpio (0x4000_0800 – 0x4000_17FF).',
      regionIds: ['reg_apb', 'reg_gpio'] }],
    matrix: {
      masters: ['u_apb', 'u_sram_ctrl', 'u_cdc_fifo'],
      slaves: ['u_gpio', 'u_fifo', 'u_fifo64', 'u_cdc_fifo'],
      links: [
        { master: 'u_apb', slave: 'u_gpio', protocol: 'APB' },
        { master: 'u_sram_ctrl', slave: 'u_cdc_fifo', protocol: 'SRAM' },
        { master: 'u_sram_ctrl', slave: 'u_gpio', protocol: 'BUS' },
        { master: 'u_cdc_fifo', slave: 'u_gpio', protocol: 'FIFO' },
      ],
    },
  };
  const powerSummary: NonNullable<CanvasState['powerSummary']> = {
    domains: [
      { name: 'PD_AON', voltage: 0.85, alwaysOn: true },
      { name: 'PD_CORE', voltage: 0.75, alwaysOn: false },
      { name: 'PD_IO', voltage: 1.8, alwaysOn: false },
    ],
    unprotectedCount: 2,
  };
  const dftPins: DftPinMatch[] = [
    { signalKind: 'scan_en', endpoint: 'u_apb.scan_en', connected: false, tieOff: null },
    { signalKind: 'scan_en', endpoint: 'u_fifo64.scan_en', connected: false, tieOff: "1'b0" },
    { signalKind: 'scan_en', endpoint: 'u_cdc_fifo.scan_en', connected: false, tieOff: null },
    { signalKind: 'scan_mode', endpoint: 'u_fifo.scan_mode', connected: false, tieOff: "1'b0" },
    { signalKind: 'mbist_en', endpoint: 'u_cdc_fifo.mbist_en', connected: false, tieOff: null },
    { signalKind: 'test_mode', endpoint: 'u_apb.test_mode', connected: false, tieOff: "1'b0" },
    { signalKind: 'test_mode', endpoint: 'u_clk_gen.test_mode', connected: true, tieOff: null },
  ];
  return { nodes, connections, clockResetTrees, addressMap, powerSummary, dftPins, ioPadRing: structuredClone(previewPadRing) };
}

export function createPreviewLevel(module: string) {
  const { nodes, edges } = previewSubCanvas(module);
  for (const item of nodes) item.clockDomains = ['clk_peri'];
  const leaf = nodes.find(({ id }) => id === 'u_event_latch');
  if (leaf) leaf.busGroups.push(...node(leaf.id, leaf.subtitle, [leafPort(output('event_debug'), 'right')]).busGroups);
  return { nodes, edges };
}

export const previewGitRefs: GitRefOption[] = [
  { ref: 'HEAD~1', label: 'HEAD~1 · Add CDC FIFO & GPIO bit-slices' },
  { ref: 'HEAD', label: 'HEAD · Current commit' },
  { ref: 'main', label: 'main · Baseline SoC architecture' },
];

export function createPreviewArchDiff(gitRef = 'HEAD~1'): { diff: ArchitectureDiffReport; gitRefs: GitRefOption[] } {
  const baseLabel = gitRef || 'HEAD~1';
  if (baseLabel === 'HEAD') {
    return {
      gitRefs: previewGitRefs,
      diff: {
        baseLabel,
        headLabel: 'Working Tree',
        instanceDiffs: [
          { name: 'u_apb', status: 'modified', module: 'apb_slave', paramChanges: { ADDR_WIDTH: { old: '6', new: '8' } }, detail: 'ADDR_WIDTH: 6 → 8' },
        ],
        netDiffs: [
          { netName: 'sample_data', edgeId: 'demo_slice_low', status: 'modified', source: 'u_sram_ctrl.sample_data', target: 'u_gpio.sample_low', detail: 'Bit-slice [7:0]' },
        ],
        topPortDiffs: [],
        tieOffDiffs: [
          { endpoint: 'u_fifo64.scan_en', status: 'modified', oldValue: null, newValue: "1'b0" },
        ],
        crossingDiffs: [],
        nodeStatuses: { u_apb: 'modified' },
        edgeStatuses: { demo_slice_low: 'modified' },
        summary: {
          addedInstances: 0, removedInstances: 0, modifiedInstances: 1,
          addedNets: 0, removedNets: 0, modifiedNets: 1,
          tieOffChanges: 1, resolvedCrossings: 0, newCrossings: 0,
        },
      },
    };
  }
  return {
    gitRefs: previewGitRefs,
    diff: {
      baseLabel,
      headLabel: 'Working Tree',
      instanceDiffs: [
        { name: 'u_cdc_fifo', status: 'added', module: 'async_fifo', detail: 'Added dual-clock async_fifo (clk_core → clk_peri)' },
        { name: 'u_apb', status: 'modified', module: 'apb_slave', paramChanges: { ADDR_WIDTH: { old: '6', new: '8' } }, detail: 'ADDR_WIDTH: 6 → 8' },
        { name: 'u_legacy_uart', status: 'removed', module: 'uart_lite', detail: 'Removed legacy UART controller' },
      ],
      netDiffs: [
        { netName: 'rd_data', edgeId: 'demo_planned', status: 'added', source: 'u_cdc_fifo.rd_data', target: 'u_gpio.fifo_data', detail: 'Added CDC FIFO data bus' },
        { netName: 'sample_data', edgeId: 'demo_slice_low', status: 'modified', source: 'u_sram_ctrl.sample_data', target: 'u_gpio.sample_low', detail: 'Updated slice [7:0]' },
        { netName: 'full', edgeId: 'demo_rdc', status: 'removed', source: 'u_fifo64.full', target: 'u_gpio.mem_full', detail: 'Deprecated cross-reset direct link' },
      ],
      topPortDiffs: [
        { name: 'gpio_irq', status: 'added', direction: 'OUTPUT', newWidth: 1 },
      ],
      tieOffDiffs: [
        { endpoint: 'u_fifo64.scan_en', status: 'modified', oldValue: null, newValue: "1'b0" },
      ],
      crossingDiffs: [
        { kind: 'cdc', netName: 'rd_data', edgeId: 'demo_planned', status: 'resolved', sourceDomain: 'clk_core', targetDomain: 'clk_peri', detail: 'Synchronized via async_fifo' },
        { kind: 'cdc', netName: 'pslverr', edgeId: 'demo_unplanned', status: 'new', sourceDomain: 'clk_core', targetDomain: 'clk_peri', detail: 'Unplanned CDC crossing' },
      ],
      nodeStatuses: {
        u_cdc_fifo: 'added',
        u_apb: 'modified',
        u_legacy_uart: 'removed',
      },
      edgeStatuses: {
        demo_planned: 'added',
        demo_slice_low: 'modified',
        demo_rdc: 'removed',
      },
      summary: {
        addedInstances: 1,
        removedInstances: 1,
        modifiedInstances: 1,
        addedNets: 1,
        removedNets: 1,
        modifiedNets: 1,
        addedTopPorts: 1,
        removedTopPorts: 0,
        modifiedTopPorts: 0,
        tieOffChanges: 1,
        resolvedCrossings: 1,
        newCrossings: 1,
      },
    },
  };
}
