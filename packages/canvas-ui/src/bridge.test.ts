import { describe, expect, it, vi } from 'vitest';
import { HostBridge } from './bridge';
import type { CanvasMessage, HostMessage } from './types';

describe('host bridge', () => {
  it('accepts the backend smoke payload and simulates a complete standalone run', async () => {
    const host = new EventTarget();
    const bridge = new HostBridge(Object.assign(host, { acquireVsCodeApi: () => ({ postMessage: vi.fn() }) }) as unknown as Window);
    const receive = vi.fn();
    bridge.subscribe(receive);
    host.dispatchEvent(new MessageEvent('message', { data: { type: 'smokeSimResult', payload: {
      passed: true, exit_code: 0, top_module: 'soc_top', cycles_run: 12, clocks_driven: ['clk'], resets_driven: ['rst_n'],
      outputs_checked: 3, summary: 'Passed', stdout: 'SMOKE_PASS', stderr: '', duration_ms: 142,
    } } }));
    expect(receive).toHaveBeenLastCalledWith({ type: 'smokeSimResult', payload: {
      passed: true, exitCode: 0, topModule: 'soc_top', cyclesRun: 12, clocksDriven: ['clk'], resetsDriven: ['rst_n'],
      outputsChecked: 3, summary: 'Passed', stdout: 'SMOKE_PASS', stderr: '', durationMs: 142,
    } });

    vi.useFakeTimers();
    try {
      const preview = new HostBridge(new EventTarget() as unknown as Window);
      await preview.previewReady;
      preview.subscribe(receive);
      preview.post({ type: 'ready' });
      expect(receive).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'state',
        state: expect.objectContaining({ ioPadRing: expect.objectContaining({ packageName: 'QFN48' }) }) }));
      preview.post({ type: 'runSmokeSim' });
      vi.runAllTimers();
      expect(receive).toHaveBeenLastCalledWith({ type: 'smokeSimResult', payload: expect.objectContaining({
        passed: true, cyclesRun: 32, clocksDriven: ['clk_in'], outputsChecked: 11, stdout: expect.stringContaining('SMOKE_PASS'),
      }) });
    } finally {
      vi.useRealTimers();
    }
  });

  it('posts the webview contract unchanged and receives only protocol events', () => {
    const host = new EventTarget();
    const postMessage = vi.fn();
    const acquireVsCodeApi = vi.fn(() => ({ postMessage }));
    const bridge = new HostBridge(Object.assign(host, { acquireVsCodeApi }) as unknown as Window);
    const receive = vi.fn();
    const unsubscribe = bridge.subscribe(receive);
    const connect: HostMessage = { type: 'connect', source: 'a.data', target: 'b.data', widthMapping: 'PART_SELECT', msb: 3, lsb: 2 };
    const update: CanvasMessage = { type: 'cursorChanged', fileKind: 'yaml', line: 9 };
    bridge.post({ type: 'ready' });
    bridge.post(connect);
    host.dispatchEvent(new MessageEvent('message', { data: update }));
    host.dispatchEvent(new MessageEvent('message', { data: { type: 'unrelated' } }));
    unsubscribe();
    host.dispatchEvent(new MessageEvent('message', { data: update }));
    expect(acquireVsCodeApi).toHaveBeenCalledTimes(1);
    expect(postMessage.mock.calls).toEqual([[{ type: 'ready' }], [connect]]);
    expect(receive.mock.calls).toEqual([[update]]);
  });

  it('publishes a folded acceptance fixture and echoes exact source reveals in the browser', async () => {
    const bridge = new HostBridge(new EventTarget() as unknown as Window);
    await bridge.previewReady;
    const receive = vi.fn<(message: CanvasMessage) => void>();
    bridge.subscribe(receive);
    bridge.post({ type: 'ready' });
    const state = receive.mock.calls[0][0];
    expect(state.type).toBe('state');
    if (state.type !== 'state') return;
    expect(state.state.protocolVersion).toBe(2);
    expect(state.state.nodes.some((node) => node.title === 'u_apb')).toBe(true);
    expect(state.state.edges.some((edge) => edge.isBus)).toBe(true);
    bridge.post({ type: 'revealSource', file: 'verilog', line: 9 });
    expect(receive).toHaveBeenLastCalledWith({ type: 'cursorChanged', fileKind: 'verilog', line: 9 });
  });

  it('keeps preview RTL, YAML and routing in sync when a port is promoted, renamed and removed', async () => {
    const bridge = new HostBridge(new EventTarget() as unknown as Window);
    await bridge.previewReady;
    const receive = vi.fn<(message: CanvasMessage) => void>();
    bridge.subscribe(receive);
    const lastState = () => receive.mock.calls.map(([message]) => message).reverse()
      .find((message) => message.type === 'state')?.state;

    bridge.post({ type: 'ready' });
    bridge.post({ type: 'promoteToTop', endpoint: 'u_gpio.irq_enable' });
    expect(lastState()?.wrapperCode).toContain('input wire irq_enable');
    expect(lastState()?.edges.some((edge) => edge.sourceEndpoint === 'TOP:irq_enable' && edge.targetEndpoint === 'u_gpio.irq_enable')).toBe(true);
    bridge.post({ type: 'renameTopPort', oldName: 'irq_enable', newName: 'board_irq_enable' });
    expect(lastState()?.wrapperCode).toContain('.irq_enable(board_irq_enable)');
    expect(bridge.preview?.readYaml()).toContain("source: 'TOP:board_irq_enable'");
    bridge.post({ type: 'removeTopPort', portName: 'board_irq_enable' });
    expect(lastState()?.wrapperCode).not.toContain('board_irq_enable');
    expect(lastState()?.edges.some((edge) => edge.targetEndpoint === 'u_gpio.irq_enable')).toBe(false);
    bridge.post({ type: 'openYaml' });
    expect(receive).toHaveBeenLastCalledWith({ type: 'cursorChanged', fileKind: 'yaml', line: 1 });
  });

  it('persists tie-off, floating and width mapping changes in the standalone preview', async () => {
    const bridge = new HostBridge(new EventTarget() as unknown as Window);
    await bridge.previewReady;
    const receive = vi.fn<(message: CanvasMessage) => void>();
    bridge.subscribe(receive);
    const lastState = () => receive.mock.calls.map(([message]) => message).reverse()
      .find((message) => message.type === 'state')?.state;
    const pin = (endpoint: string) => lastState()?.nodes.flatMap((node) => node.busGroups.flatMap((group) => group.pins))
      .find((candidate) => candidate.endpoint === endpoint);

    bridge.post({ type: 'ready' });
    bridge.post({ type: 'setTieOff', endpoint: 'u_gpio.irq_enable', value: "1'b0" });
    expect(pin('u_gpio.irq_enable')?.tieOff).toBe("1'b0");
    expect(lastState()?.wrapperCode).toContain(".irq_enable(1'b0)");
    expect(bridge.preview?.readYaml()).toContain("u_gpio.irq_enable = 1'b0");
    bridge.post({ type: 'setTieOff', endpoint: 'u_gpio.irq_enable', value: '' });
    expect(pin('u_gpio.irq_enable')?.tieOff).toBe('');
    expect(lastState()?.wrapperCode).toContain('.irq_enable()');
    bridge.post({ type: 'setFloating', endpoint: 'u_fifo.full', floating: true });
    expect(pin('u_fifo.full')?.isFloating).toBe(true);
    expect(lastState()?.wrapperCode).toContain('.full()');
    bridge.post({ type: 'setFloating', endpoint: 'u_fifo.full', floating: false });
    expect(pin('u_fifo.full')?.isFloating).toBe(false);
    expect(lastState()?.wrapperCode).toContain('.full(u_fifo__full)');

    bridge.post({ type: 'smartConnect' });
    expect(receive).toHaveBeenLastCalledWith({ type: 'smartConnectResult', applied: 0, skipped: 1,
      widthMismatches: [expect.objectContaining({ source: 'u_fifo.dout', target: 'TOP:fifo_dout', sourceWidth: 32, targetWidth: 8,
        allowedMappings: ['TRUNCATE', 'PART_SELECT'] })] });
    bridge.post({ type: 'connect', source: 'u_fifo.dout', target: 'TOP:fifo_dout', widthMapping: 'TRUNCATE' });
    const mapped = lastState()!.edges.find((edge) => edge.targetEndpoint === 'TOP:fifo_dout')!;
    expect(mapped.mappingLabel).toBe('TRUNCATE');
    expect(lastState()?.wrapperCode).toContain('assign fifo_dout = u_fifo__dout[7:0];');
    bridge.post({ type: 'connect', source: 'u_fifo.dout', target: 'TOP:fifo_dout', widthMapping: 'PART_SELECT',
      msb: 15, lsb: 8, replaceExisting: true });
    expect(lastState()?.edges.filter((edge) => edge.targetEndpoint === 'TOP:fifo_dout')).toEqual([
      expect.objectContaining({ id: mapped.id, mappingMsb: 15, mappingLsb: 8, mappingLabel: 'PART_SELECT[15:8]' }),
    ]);
    expect(lastState()?.wrapperCode).toContain('assign fifo_dout = u_fifo__dout[15:8];');
    bridge.post({ type: 'smartConnect' });
    expect(receive).toHaveBeenLastCalledWith({ type: 'smartConnectResult', applied: 0, skipped: 0, widthMismatches: [] });
  });

  it('forwards v2.1 inbound protocol messages and supports preview planStitch, previewInstance, and quickAdd', async () => {
    const host = new EventTarget();
    const postMessage = vi.fn();
    const bridge = new HostBridge(Object.assign(host, { acquireVsCodeApi: () => ({ postMessage }) }) as unknown as Window);
    const receive = vi.fn();
    bridge.subscribe(receive);
    const ctx = { sessionId: 's1', revision: 1, instancePath: [] };
    const messages: CanvasMessage[] = [
      { type: 'openProgress', scanId: 'scan-1', phase: 'walk', done: 1, total: 3 },
      { type: 'stitchPlan', ctx, requestId: 'r1', plan: { planId: 'p1', fingerprint: '1', rows: [], unmatched: [], planned: 0, skipped: 0, issues: [] } },
      { type: 'instancePreview', ctx, requestId: 'r2', parameters: [], affectedConnIds: [], issues: [] },
      { type: 'operationResult', ctx, requestId: 'r3', ok: true, issues: [], applied: 1 },
      { type: 'syncDiffResult', ctx, requestId: 'r4', diff: { hasChanges: false, modules: [], affectedConnections: [], suggestedRenames: [] } },
    ];
    for (const data of messages) host.dispatchEvent(new MessageEvent('message', { data }));
    expect(receive.mock.calls.map(([msg]) => msg)).toEqual(messages);

    const preview = new HostBridge(new EventTarget() as unknown as Window);
    await preview.previewReady;
    const previewEvents: CanvasMessage[] = [];
    preview.subscribe((msg) => previewEvents.push(msg));
    preview.post({ type: 'ready', api: 1 });
    const latestCtx = () => {
      const stateMsg = [...previewEvents].reverse().find((msg) => msg.type === 'state');
      return stateMsg && stateMsg.type === 'state' ? stateMsg.ctx! : ctx;
    };
    preview.post({ type: 'planStitch', ctx: latestCtx(), requestId: 'req-plan', scope: { mode: 'auto', owners: [] } });
    expect(previewEvents.at(-1)).toMatchObject({ type: 'stitchPlan', requestId: 'req-plan' });
    preview.post({ type: 'quickAdd', ctx: latestCtx(), requestId: 'req-add', packageId: 'apb_slave', position: { x: 120, y: 80 } });
    expect(previewEvents.at(-1)).toMatchObject({ type: 'operationResult', requestId: 'req-add', ok: true });
    preview.post({ type: 'previewInstance', ctx: latestCtx(), requestId: 'req-prev', instanceName: 'u_apb', newName: 'u_apb',
      params: { ADDR_WIDTH: '16' } });
    expect(previewEvents.at(-1)).toMatchObject({ type: 'instancePreview', requestId: 'req-prev', issues: [] });
    preview.post({ type: 'saveRegions', ctx: latestCtx(), requestId: 'req-reg',
      regions: [{ id: 'mem', label: 'Memory', nodeIds: ['u_fifo', 'u_sram_ctrl'] }] });
    expect(previewEvents.at(-1)).toMatchObject({ type: 'operationResult', requestId: 'req-reg', ok: true });
    preview.post({ type: 'requestSyncDiff', ctx: latestCtx(), requestId: 'req-diff' });
    expect(previewEvents.at(-1)).toMatchObject({ type: 'syncDiffResult', requestId: 'req-diff', diff: { hasChanges: false } });
  });
});

it('applies synchronizers and slices and traverses bubbled ports in the standalone preview', async () => {
  const bridge = new HostBridge(new EventTarget() as unknown as Window);
  await bridge.previewReady;
  const receive = vi.fn<(message: CanvasMessage) => void>();
  bridge.subscribe(receive);
  const lastState = () => receive.mock.calls.map(([message]) => message).reverse().find((message) => message.type === 'state')?.state;
  bridge.post({ type: 'ready' });
  bridge.post({ type: 'insertSynchronizer', payload: { netName: 'pslverr', dstEndpoint: 'u_gpio.apb_fault', syncKind: '2ff_sync' } });
  expect(lastState()?.nodes.some((node) => node.cdcSyncKind === '2ff_sync')).toBe(true);
  expect(lastState()?.edges.find((edge) => edge.targetEndpoint === 'u_gpio.apb_fault')?.cdcClassification).toBe('planned');

  bridge.post({ type: 'updateBitSlice', payload: { netName: 'sample_data', srcEndpoint: 'u_sram_ctrl.sample_data',
    dstEndpoint: 'u_gpio.sample_low', srcSlice: '[15:8]' } });
  expect(lastState()?.edges.find((edge) => edge.targetEndpoint === 'u_gpio.sample_low')?.srcSlice).toBe('[15:8]');
  expect(lastState()?.wrapperCode).toContain('.sample_low(u_sram_ctrl__sample_data[15:8])');

  bridge.post({ type: 'traceCrossHierarchy', payload: { endpointOrNet: 'u_gpio.gpio_irq', levelPath: [], direction: 'both' } });
  expect(receive).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'crossHierarchyTraceResult', payload:
    expect.objectContaining({ fanin: expect.arrayContaining([expect.objectContaining({ levelPath: ['u_gpio', 'u_irq'],
      endpoint: 'u_event_latch.gpio_irq' })]) }) }));

  bridge.post({ type: 'drillDown', instance: 'u_gpio', module: 'gpio_ctrl' });
  bridge.post({ type: 'drillDown', instance: 'u_irq', module: 'gpio_irq' });
  bridge.post({ type: 'bubbleUpToTop', payload: { instancePath: ['u_gpio', 'u_irq', 'u_event_latch'], portName: 'event_debug' } });
  expect(receive).toHaveBeenLastCalledWith({ type: 'bubbleUpResult', payload: { ok: true, topPortName: 'event_debug' } });
  bridge.post({ type: 'navigateBreadcrumb', depth: 0 });
  expect(lastState()?.edges.some((edge) => edge.targetEndpoint === 'TOP:event_debug' && edge.sourceEndpoint === 'u_gpio.event_debug')).toBe(true);
});

it('adapts hierarchy RPC results for the trace drawer and bubble-up feedback', () => {
  const host = new EventTarget();
  const bridge = new HostBridge(Object.assign(host, { acquireVsCodeApi: () => ({ postMessage: vi.fn() }) }) as unknown as Window);
  const receive = vi.fn();
  bridge.subscribe(receive);
  host.dispatchEvent(new MessageEvent('message', { data: { type: 'crossHierarchyTraceResult', payload: {
    origin: { level_path: [], instance_name: null, port_name: 'gpio_irq', net_name: 'irq' },
    fanin_hops: [{ level_path: ['u_gpio'], instance_name: 'u_irq', port_name: 'gpio_irq', net_name: 'irq',
      clock_domain: 'clk_peri', source_file: 'gpio.sv', line: 4 }],
    fanout_hops: [],
  } } }));
  expect(receive).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'crossHierarchyTraceResult', payload: expect.objectContaining({
    origin: expect.objectContaining({ endpoint: 'TOP:gpio_irq', levelPath: [] }),
    fanin: [{ endpoint: 'u_irq.gpio_irq', levelPath: ['u_gpio'], netName: 'irq', clockDomain: 'clk_peri',
      source: { file: 'rtl', path: 'gpio.sv', line: 4 } }],
  }) }));
  host.dispatchEvent(new MessageEvent('message', { data: { type: 'bubbleUpResult', payload: {
    applied: false, top_port_name: 'gpio_irq', conflicts: ['Root port already exists'],
  } } }));
  expect(receive).toHaveBeenLastCalledWith({ type: 'bubbleUpResult',
    payload: { ok: false, topPortName: 'gpio_irq', error: 'Root port already exists' } });
});
