import { acceptanceEdges, acceptanceNodes, endpoints, fixtureEdge, input, leafPort, node, output, previewSubCanvas } from '../preview/fixture';
import type { CanvasEdge, CanvasFsmInfo } from '../types';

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

export function createPreviewState() {
  const nodes = acceptanceNodes();
  const gpio = nodes.find(({ id }) => id === 'u_gpio')!;
  const clocks = nodes.find(({ id }) => id === 'u_clk_gen')!;
  const resets = nodes.find(({ id }) => id === 'u_rst_ctrl')!;
  gpio.busGroups.push(...node(gpio.id, gpio.subtitle, [leafPort(input('fifo_data', 32), 'left'),
    leafPort(input('apb_fault'), 'left'), leafPort(input('mem_full'), 'left'),
    leafPort(input('sample_low', 8), 'left'), leafPort(input('sample_high', 8), 'left')]).busGroups);
  gpio.fsms = machines;
  const sampler = nodes.find(({ id }) => id === 'u_sram_ctrl')!;
  sampler.busGroups.push(...node(sampler.id, sampler.subtitle, [leafPort(output('sample_data', 32, 'bus_data'), 'right')]).busGroups);
  clocks.busGroups.push(...node(clocks.id, clocks.subtitle, [leafPort(output('clk_peri', 1, 'clock'), 'right')]).busGroups);
  resets.busGroups.push(...node(resets.id, resets.subtitle, [leafPort(output('rst_peri_n', 1, 'reset'), 'right'),
    leafPort(output('rst_mem_n', 1, 'reset'), 'right')]).busGroups);
  for (const ip of nodes.filter(({ kind }) => kind === 'ip')) {
    const peripheral = ip.id === 'u_gpio' || ip.id === 'u_fifo64';
    const dualClock = ip === clocks || ip === resets;
    ip.clockDomains = dualClock ? ['clk_core', 'clk_peri'] : [peripheral ? 'clk_peri' : 'clk_core'];
    ip.resetDomains = ip === resets ? ['rst_core_n', 'rst_peri_n', 'rst_mem_n'] :
      [ip.id === 'u_gpio' ? 'rst_peri_n' : ip.id === 'u_fifo64' ? 'rst_mem_n' : 'rst_core_n'];
  }
  const sync = node('u_cdc_fifo', 'async_fifo', [
    ['WRITE', 'CLOCK', 'left', [input('wr_clk'), input('wr_rst_n')]],
    ['READ', 'CLOCK', 'left', [input('rd_clk'), input('rd_rst_n')]],
    leafPort(input('wr_data', 32), 'left'), leafPort(output('rd_data', 32), 'right'),
  ]);
  sync.clockDomains = ['clk_core', 'clk_peri'];
  sync.resetDomains = ['rst_core_n', 'rst_peri_n'];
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
      resetDomain: source.pin.resetDomain ?? targetReset ?? source.node.resetDomains?.[0], ...metadata };
  };
  const connections = acceptanceEdges().map((wire) => {
    const peripheral = wire.targetNode === 'u_gpio' || wire.targetNode === 'u_fifo64';
    const clock = peripheral && wire.sourceEndpoint === 'u_clk_gen.clk_out';
    const reset = peripheral && wire.sourceEndpoint === 'u_rst_ctrl.srst_n';
    if (clock) return edge(wire.id, 'u_clk_gen.clk_peri', wire.targetEndpoint);
    if (reset) return edge(wire.id, wire.targetNode === 'u_gpio' ? 'u_rst_ctrl.rst_peri_n' : 'u_rst_ctrl.rst_mem_n', wire.targetEndpoint);
    const { clockDomain, resetDomain } = edge(wire.id, wire.sourceEndpoint, wire.targetEndpoint);
    return { ...wire, clockDomain, resetDomain };
  });
  connections.push(
    edge('demo_wr_clk', 'u_clk_gen.clk_out', 'u_cdc_fifo.wr_clk'),
    edge('demo_rd_clk', 'u_clk_gen.clk_peri', 'u_cdc_fifo.rd_clk'),
    edge('demo_wr_rst', 'u_rst_ctrl.srst_n', 'u_cdc_fifo.wr_rst_n'),
    edge('demo_rd_rst', 'u_rst_ctrl.rst_peri_n', 'u_cdc_fifo.rd_rst_n'),
    edge('demo_wr_data', 'u_sram_ctrl.rdata', 'u_cdc_fifo.wr_data'),
    edge('demo_planned', 'u_cdc_fifo.rd_data', 'u_gpio.fifo_data', { cdcClassification: 'planned', cdcKind: 'async_fifo',
      cdcCrossing: { sourceDomain: 'clk_core', targetDomain: 'clk_peri' } }),
    edge('demo_unplanned', 'u_apb.pslverr', 'u_gpio.apb_fault', { cdcClassification: 'unplanned',
      cdcCrossing: { sourceDomain: 'clk_core', targetDomain: 'clk_peri', suggestion: 'Add a synchronizer for apb_fault.' } }),
    edge('demo_slice_low', 'u_sram_ctrl.sample_data', 'u_gpio.sample_low', { srcSlice: '[7:0]' }),
    edge('demo_slice_high', 'u_sram_ctrl.sample_data', 'u_gpio.sample_high', { srcSlice: '[23:16]' }),
    edge('demo_rdc', 'u_fifo64.full', 'u_gpio.mem_full', { resetDomain: 'rst_mem_n',
      rdcCrossing: { srcResetDomain: 'rst_mem_n', dstResetDomain: 'rst_peri_n', classification: 'unplanned' } }),
  );
  return { nodes, connections };
}

export function createPreviewLevel(module: string) {
  const { nodes, edges } = previewSubCanvas(module);
  for (const item of nodes) item.clockDomains = ['clk_peri'];
  const leaf = nodes.find(({ id }) => id === 'u_event_latch');
  if (leaf) leaf.busGroups.push(...node(leaf.id, leaf.subtitle, [leafPort(output('event_debug'), 'right')]).busGroups);
  return { nodes, edges };
}
