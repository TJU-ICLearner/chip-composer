import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { App } from './App';
import { HostBridge } from './bridge';
import { allGroups, expandBundles, structuredMembers } from './graph';
import { groupKey, sockets, visibleEdges, type OpenGroups } from './layout/geometry';
import { acceptanceEdges, acceptanceNodes, acceptanceState, previewSubCanvas } from './preview/fixture';
import { createPreviewArchDiff, createPreviewState } from './standalone/previewState';
import type { CanvasMessage, HierarchyContext, SmartConnectMismatch, SmokeSimResult } from './types';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function connectedCanvas() {
  vi.stubGlobal('ResizeObserver', class {
    private observed = new Map<Element, ReturnType<typeof setTimeout>>();
    constructor(private callback: ResizeObserverCallback) {}
    observe(target: Element) {
      this.observed.set(target, setTimeout(() => this.callback([{ target } as ResizeObserverEntry], this), 0));
    }
    unobserve(target: Element) {
      clearTimeout(this.observed.get(target));
      this.observed.delete(target);
    }
    disconnect() {
      this.observed.forEach((timer) => clearTimeout(timer));
      this.observed.clear();
    }
  });
  vi.stubGlobal('DOMMatrixReadOnly', class { m22 = 1; });
  vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockReturnValue(200);
  vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(100);
  const getRect = HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    return this.matches('.react-flow, .react-flow__renderer') ? new DOMRect(0, 0, 1000, 700) : getRect.call(this);
  });
  const windowHost = new EventTarget();
  const postMessage = vi.fn();
  const bridge = new HostBridge(Object.assign(windowHost, { acquireVsCodeApi: () => ({ postMessage }) }) as unknown as Window);
  const push = (data: CanvasMessage) => act(() => windowHost.dispatchEvent(new MessageEvent('message', { data })));
  return { ...render(<App bridge={bridge} />), postMessage, push };
}

function mouse(target: Element | Document | Window, type: string, init: MouseEventInit) {
  const event = new MouseEvent(type, { bubbles: true, cancelable: true, ...init });
  Object.defineProperty(event, 'view', { value: document.defaultView });
  fireEvent(target, event);
}

it('initializes and updates the theme through the bridge and sends toolbar actions in both languages', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
  const windowHost = new EventTarget();
  const postMessage = vi.fn();
  const bridge = new HostBridge(Object.assign(windowHost, { acquireVsCodeApi: () => ({ postMessage }) }) as unknown as Window);
  const push = (data: CanvasMessage) => act(() => windowHost.dispatchEvent(new MessageEvent('message', { data })));
  const { container } = render(<App bridge={bridge} />);
  const root = container.querySelector('.stitch-workbench');
  const { state } = acceptanceState([], false, []);
  push({ type: 'state', state, theme: 'light' });
  expect(root?.getAttribute('data-theme')).toBe('light');
  expect(screen.getByRole('button', { name: 'Smart Connect' })).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Switch to dark theme' }));
  expect(root?.getAttribute('data-theme')).toBe('dark');
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'toggleTheme', theme: 'dark' });
  push({ type: 'themeChanged', theme: 'light' });
  expect(root?.getAttribute('data-theme')).toBe('light');
  fireEvent.click(screen.getByRole('button', { name: 'Open YAML' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'openYaml' });
  push({ type: 'cursorChanged', fileKind: 'verilog', line: 18 });
  expect(screen.getByRole('status').textContent).toContain('Synced · RTL Line 18');
  const language = screen.getByRole('button', { name: 'Switch language' });
  expect(language.textContent).toBe('EN/中文');
  fireEvent.click(language);
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'toggleLanguage', language: 'zh' });
  expect(screen.getByRole('button', { name: '智能连线' })).toBeTruthy();
  expect(screen.getByRole('button', { name: '打开 YAML' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Verilator' })).toBeTruthy();
  expect(screen.getByRole('status').textContent).toContain('已同步 · RTL 第 18 行');
  push({ type: 'cursorChanged', fileKind: 'yaml', line: 3 });
  expect(screen.getByRole('status').textContent).toContain('已同步 · YAML 第 3 行');
});

it('reveals verilog line first on clicks and falls back to yaml only when verilogLine is missing', async () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal('DOMMatrixReadOnly', class { m22 = 1; });
  const windowHost = new EventTarget();
  const postMessage = vi.fn();
  const bridge = new HostBridge(Object.assign(windowHost, { acquireVsCodeApi: () => ({ postMessage }) }) as unknown as Window);
  const push = (data: CanvasMessage) => act(() => windowHost.dispatchEvent(new MessageEvent('message', { data })));
  const { container } = render(<App bridge={bridge} />);
  const apbOnly = acceptanceNodes().filter((node) => node.id === 'u_apb');
  const { state } = acceptanceState([], false, apbOnly);
  const apb = state.nodes[0];
  apb.verilogLine = 42;
  apb.yamlLine = 11;
  apb.busGroups[0].pins[0].verilogLine = null;
  apb.busGroups[0].pins[0].yamlLine = 15;
  push({ type: 'state', state, bundleBuses: false });
  const headerButton = await waitFor(() => {
    const button = container.querySelector<HTMLButtonElement>('button.ip-heading');
    expect(button).toBeTruthy();
    return button!;
  });
  fireEvent.click(headerButton);
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'revealSource', file: 'verilog', line: 42 });
  const pclkButton = container.querySelector<HTMLButtonElement>('button.pin-reveal[title="u_apb.pclk"]')!;
  fireEvent.click(pclkButton);
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'revealSource', file: 'yaml', line: 15 });
});

it('filters the rendered preview wires by legend kind and restores the full set', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), true);
  push({ type: 'state', state });
  await waitFor(() => expect(container.querySelectorAll('.bus-edge')).toHaveLength(state.edges.length));
  const paths = [...container.querySelectorAll('.bus-edge')];
  const clock = screen.getByRole('button', { name: /^Clock / });
  const clockIds = paths.filter((path) => path.classList.contains('signal-clock')).map((path) => path.id);
  fireEvent.click(clock);
  await waitFor(() => expect([...container.querySelectorAll('.bus-edge.filtered-match')].map((path) => path.id)).toEqual(clockIds));
  expect(container.querySelectorAll('.bus-edge.dimmed')).toHaveLength(paths.length - clockIds.length);
  expect(container.querySelector('.edge-badge.dimmed')).toBeTruthy();
  fireEvent.click(clock);
  await waitFor(() => expect(container.querySelectorAll('.bus-edge')).toHaveLength(paths.length));
  expect(container.querySelector('.bus-edge.dimmed, .bus-edge.filtered-match')).toBeNull();
  const legend = within(screen.getByRole('region', { name: 'Signal Legend' }));
  postMessage.mockClear();
  fireEvent.click(clock);
  fireEvent.click(legend.getByRole('button', { name: 'Collapse Signal Legend' }));
  fireEvent.click(legend.getByRole('button', { name: 'Expand Signal Legend' }));
  expect(postMessage.mock.calls).toEqual([]);
});

it.each([
  { mode: 'inspect', language: 'en', original: 'Original RTL', diff: 'Preview Diff', hunks: '2 patch hunks',
    protection: 'Handwritten RTL · Surgical Patch Protected' },
  { mode: 'existing', language: 'zh', original: '打开原 RTL', diff: '预览补丁 Diff', hunks: '2 处补丁',
    protection: '含手写逻辑·无损补丁保护' },
] as const)('exposes RTL source and patch actions in $mode mode without widening TopToolbar', ({ mode, language, original, diff, hunks, protection }) => {
  const { container, postMessage, push } = connectedCanvas();
  const { state } = acceptanceState([], true, []);
  push({ type: 'state', mode, language, state });
  const toolbar = within(screen.getByRole('toolbar'));
  expect(screen.queryByRole('button', { name: original })).toBeNull();
  expect(screen.queryByRole('button', { name: diff })).toBeNull();
  const originalRtlPath = '/project/apb_wdt_asild.v';
  push({ type: 'state', mode, language, state: { ...state, originalRtlPath, partialImport: true, patchHunkCount: 2 } });
  const bar = within(container.querySelector<HTMLElement>('.smart-open-bar')!);
  expect(bar.getByRole('status').textContent).toBe(protection);
  expect(toolbar.queryByRole('button', { name: original })).toBeNull();
  expect(toolbar.queryByRole('status')).toBeNull();
  const open = bar.getByRole('button', { name: original });
  expect(open.getAttribute('title')).toBe(originalRtlPath);
  fireEvent.click(open);
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'openOriginalRtl' });
  fireEvent.click(bar.getByRole('button', { name: `${diff} (${hunks})` }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'previewRtlChanges' });
  expect(container.querySelector('.smart-open-bar .rtl-diff-count')?.textContent).toBe('2');
  push({ type: 'state', mode, language, state: { ...state, originalRtlPath, partialImport: false, patchHunkCount: 0 } });
  const updatedBar = within(container.querySelector<HTMLElement>('.smart-open-bar')!);
  expect(updatedBar.getByRole('button', { name: diff })).toBeTruthy();
  expect(updatedBar.queryByRole('status')).toBeNull();
  expect(container.querySelector('.rtl-diff-count')).toBeNull();
});

it('sends original-RTL source keys for boundary titles, pins, and wires', async () => {
  const { container, postMessage, push } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), false);
  const top = state.nodes.find((node) => node.kind === 'top_inputs')!;
  const pin = top.busGroups[0].pins[0];
  push({ type: 'state', state: { ...state, originalRtlPath: '/project/top.v' }, mode: 'inspect', bundleBuses: false });
  const rail = await waitFor(() => {
    const element = container.querySelector(`.react-flow__node[data-id="${top.id}"]`);
    expect(element).toBeTruthy();
    return element!;
  });
  fireEvent.click(rail.querySelector('.boundary-title')!);
  expect(postMessage).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'revealSource', file: 'verilog', key: top.id }));
  const pinRow = rail.querySelector(`[data-pin-endpoint="${pin.endpoint}"] button`)
    ?? (fireEvent.click(rail.querySelector('.boundary-bus button')!), rail.querySelector(`[data-pin-endpoint="${pin.endpoint}"] button`));
  fireEvent.click(pinRow!);
  expect(postMessage).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'revealSource', file: 'verilog', key: pin.endpoint }));
  const edge = await waitFor(() => {
    const element = container.querySelector('.react-flow__edge');
    expect(element).toBeTruthy();
    return element!;
  });
  fireEvent.doubleClick(edge);
  expect(postMessage).toHaveBeenLastCalledWith(expect.objectContaining({
    type: 'revealSource', file: 'verilog', key: edge.getAttribute('data-id'),
  }));
});

it('reattaches wires on each side when a group toggles individually or from the toolbar', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), true);
  const top = state.nodes.find(({ kind }) => kind === 'top_inputs')!;
  const ip = state.nodes.find(({ id }) => id === 'u_apb')!;
  const apb = top.busGroups.find(({ label }) => label === 'APB')!;
  const apbIp = ip.busGroups.find(({ label }) => label === 'APB_S')!;
  const clk = top.busGroups.find(({ label }) => label === 'CLK/RST')!;
  const open = new Set<string>();
  const handle = (node: string, id: string) => container.querySelector(
    `.react-flow__node[data-id="${node}"] [data-handleid="${id}"]`,
  );
  const assertWires = async (groups: OpenGroups) => {
    const edges = visibleEdges(state.nodes, expandBundles(state, state.edges, groups), groups);
    await waitFor(() => {
      expect([...container.querySelectorAll('.bus-edge')].map(({ id }) => id).sort()).toEqual(edges.map(({ id }) => id).sort());
      for (const { sourceNode, sourceHandle, targetNode, targetHandle } of edges) {
        expect(handle(sourceNode, sourceHandle)).toBeTruthy();
        expect(handle(targetNode, targetHandle)).toBeTruthy();
      }
    });
    return edges;
  };

  push({ type: 'state', state, bundleBuses: true });
  await assertWires(open);
  expect(handle(top.id, apb.id)).toBeTruthy();
  expect(handle(ip.id, apbIp.id)).toBeTruthy();

  fireEvent.click(screen.getByRole('button', { name: 'Expand CLK/RST (2)' }));
  fireEvent.click(screen.getByRole('button', { name: 'Expand APB (3)' }));
  open.add(groupKey(top, clk));
  open.add(groupKey(top, apb));
  const boundaryEdges = await assertWires(open);
  expect(handle(top.id, apb.id)).toBeNull();
  expect(handle(top.id, clk.id)).toBeNull();
  for (const { endpoint } of apb.pins) {
    expect(boundaryEdges).toContainEqual(expect.objectContaining({ sourceHandle: endpoint, targetHandle: apbIp.id }));
  }
  for (const { endpoint } of clk.pins) {
    const wires = boundaryEdges.filter(({ sourceEndpoint }) => sourceEndpoint === endpoint);
    expect(wires.length).toBeGreaterThan(0);
    expect(wires.every(({ sourceHandle }) => sourceHandle === endpoint)).toBe(true);
  }

  fireEvent.click(screen.getByRole('button', { name: 'Collapse APB (3)' }));
  fireEvent.click(screen.getByRole('button', { name: 'Expand APB_S' }));
  open.delete(groupKey(top, apb));
  open.add(groupKey(ip, apbIp));
  const ipEdges = await assertWires(open);
  for (const socket of sockets(ip, apbIp)) expect(handle(ip.id, socket.id)).toBeNull();
  for (const { endpoint, direction } of apbIp.pins) {
    const expected = direction === 'INPUT' ? { sourceHandle: apb.id, targetHandle: endpoint } : { sourceHandle: endpoint };
    expect(ipEdges).toContainEqual(expect.objectContaining(expected));
  }

  fireEvent.click(screen.getByRole('button', { name: 'Unfold Buses' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'toggleBundle', bundleBuses: false });
  const unfolded = await assertWires(allGroups(state.nodes));
  for (const card of state.nodes) for (const group of card.busGroups) {
    if (!group.protocol) continue;
    for (const socket of sockets(card, group)) expect(handle(card.id, socket.id)).toBeNull();
    for (const { endpoint } of group.pins) expect(handle(card.id, endpoint)).toBeTruthy();
  }
  for (const edge of unfolded) {
    expect(edge.sourceHandle).toBe(edge.sourceEndpoint);
    expect(edge.targetHandle).toBe(edge.targetEndpoint);
  }
  fireEvent.click(screen.getByRole('button', { name: 'Fold Buses' }));
  await assertWires(new Set());
  expect(handle(top.id, apb.id)).toBeTruthy();
  expect(handle(ip.id, apbIp.id)).toBeTruthy();
});

it('groups selected IPs, redirects external wires on collapse, and saves ungrouping', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const ctx = { sessionId: 'regions', revision: 1, instancePath: [] };
  const { state } = acceptanceState(acceptanceEdges(), true);
  const card = (id: string) => container.querySelector<HTMLElement>(`.react-flow__node[data-id="${id}"]`);
  const header = (id: string) => card(id)!.querySelector('.ip-header')!;
  push({ type: 'state', state, ctx });
  await waitFor(() => expect(card('u_fifo')).toBeTruthy());
  fireEvent.click(header('u_fifo'));
  fireEvent.keyDown(window, { key: 'Control', ctrlKey: true });
  fireEvent.click(header('u_sram_ctrl'), { ctrlKey: true });
  fireEvent.keyUp(window, { key: 'Control' });
  expect(card('u_fifo')?.classList.contains('selected')).toBe(true);
  expect(card('u_sram_ctrl')?.classList.contains('selected')).toBe(true);
  fireEvent.contextMenu(header('u_fifo'), { clientX: 315, clientY: 180 });
  fireEvent.click(screen.getByRole('button', { name: 'Group into Subsystem Region' }));
  fireEvent.change(screen.getByRole('textbox', { name: 'Subsystem name' }), { target: { value: 'Memory Subsys' } });
  fireEvent.click(screen.getByRole('button', { name: 'Group into Subsystem Region' }));
  const save = postMessage.mock.lastCall?.[0];
  expect(save).toMatchObject({ type: 'saveRegions', ctx,
    regions: [{ id: expect.any(String), label: 'Memory Subsys', nodeIds: expect.arrayContaining(['u_sram_ctrl', 'u_fifo']) }] });
  expect(save.regions[0].nodeIds).toHaveLength(2);
  push({ type: 'operationResult', requestId: save.requestId, ctx, ok: true, issues: [] });

  const fifoPosition = card('u_fifo')?.style.transform;
  fireEvent.click(screen.getByRole('button', { name: 'Collapse Memory Subsys' }));
  expect(card('u_fifo')).toBeNull();
  expect(card('u_sram_ctrl')).toBeNull();
  const region = screen.getByRole('region', { name: 'Memory Subsys' });
  expect(region.querySelectorAll('[data-handleid]').length).toBeGreaterThan(0);
  const wire = state.edges.find(({ sourceEndpoint, targetEndpoint }) => sourceEndpoint === 'u_fifo.dout' && targetEndpoint === 'TOP:debug_status')!;
  await waitFor(() => expect([...container.querySelectorAll('.bus-edge')].map((path) => path.id)).toContain(wire.id));
  fireEvent.click(screen.getByRole('button', { name: 'Expand Memory Subsys' }));
  expect(card('u_fifo')?.style.transform).toBe(fifoPosition);
  fireEvent.contextMenu(region.querySelector('.region-header')!);
  fireEvent.click(screen.getByRole('button', { name: 'Ungroup Subsystem Region' }));
  const ungroup = postMessage.mock.lastCall?.[0];
  expect(ungroup).toMatchObject({ type: 'saveRegions', regions: [], ctx });
  push({ type: 'operationResult', requestId: ungroup.requestId, ctx, ok: true, issues: [] });
  expect(screen.queryByRole('region', { name: 'Memory Subsys' })).toBeNull();
});

it('requests a scoped Sync Diff and applies the checked rename through the toolbar drawer', async () => {
  const { push, postMessage } = connectedCanvas();
  const { state } = acceptanceState([], true, []);
  const ctx = { sessionId: 'sync', revision: 1, instancePath: [] };
  push({ type: 'state', state, ctx });
  fireEvent.click(screen.getByRole('button', { name: 'Sync Diff' }));
  const request = postMessage.mock.lastCall?.[0];
  expect(request).toMatchObject({ type: 'requestSyncDiff', ctx, requestId: expect.any(String) });
  const rename: [string, string] = ['u_fifo.wr_en', 'u_fifo.wr_enable'];
  const diff = { hasChanges: true, modules: [], affectedConnections: [], suggestedRenames: [rename] };
  push({ type: 'syncDiffResult', ctx: { ...ctx, instancePath: ['sub'] }, requestId: request.requestId, diff });
  expect(screen.queryByRole('checkbox')).toBeNull();
  push({ type: 'syncDiffResult', ctx, requestId: request.requestId, diff });
  fireEvent.click(await screen.findByRole('checkbox', { name: 'u_fifo.wr_en → u_fifo.wr_enable' }));
  fireEvent.click(screen.getByRole('button', { name: 'Apply Sync' }));
  const apply = postMessage.mock.lastCall?.[0];
  expect(apply).toMatchObject({ type: 'applySyncDiff', ctx, acceptRenames: [rename] });
  push({ type: 'operationResult', ctx, requestId: apply.requestId, ok: true, issues: [] });
  expect(screen.queryByRole('dialog', { name: 'IP Upgrade Sync Diff' })).toBeNull();
});

it('connects two bus group sockets in a single drag', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const { state } = acceptanceState([], true);
  push({ type: 'state', state, bundleBuses: true });
  const sourceGroup = state.nodes.find((node) => node.id === 'top_inputs')!.busGroups.find((group) => group.protocol === 'APB')!;
  const targetGroup = state.nodes.find((node) => node.id === 'u_apb')!.busGroups.find((group) => group.protocol === 'APB')!;
  const socket = (id: string) => container.querySelector<HTMLElement>(`[data-handleid="${id}"]`)!;
  await waitFor(() => expect(socket(targetGroup.id)).toBeTruthy());
  await waitFor(() => expect(socket(sourceGroup.id).closest('.react-flow__node')?.getAttribute('style')).not.toContain('visibility: hidden'));
  const elementFromPoint = vi.fn(() => socket(targetGroup.id));
  Object.defineProperty(document, 'elementFromPoint', { configurable: true, value: elementFromPoint });
  try {
    mouse(socket(sourceGroup.id), 'mousedown', { clientX: 100, clientY: 100, buttons: 1 });
    mouse(document, 'mousemove', { clientX: 300, clientY: 100, buttons: 1 });
    mouse(document, 'mouseup', { clientX: 300, clientY: 100 });
    expect(postMessage).toHaveBeenLastCalledWith({ type: 'connectBus', sourceGroup: sourceGroup.id, targetGroup: targetGroup.id });
    expect(postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'connect' }));
  } finally {
    Reflect.deleteProperty(document, 'elementFromPoint');
  }
});

it('opens wire actions, traces fanout and deletes a multi-selection with one message', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), false);
  push({ type: 'state', state, bundleBuses: false });
  const wire = state.edges.find((edge) => edge.sourceEndpoint === 'u_clk_gen.clk_out')!;
  const other = state.edges.find((edge) => edge.sourceEndpoint === 'TOP:paddr')!;
  const path = (id: string) => container.querySelector(`[data-testid="rf__edge-${id}"] .bus-edge`)!;
  await waitFor(() => expect(path(wire.id)).toBeTruthy());
  fireEvent.click(path(wire.id), { clientX: 330, clientY: 245 });
  const menu = screen.getByRole('dialog', { name: wire.netName });
  fireEvent.click(within(menu).getByRole('button', { name: '~ Invert' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'toggleInvert', connId: wire.connIds[0], invert: true });
  fireEvent.click(within(menu).getByRole('button', { name: 'Rename Net' }));
  const name = within(menu).getByRole('textbox');
  fireEvent.change(name, { target: { value: 'core_clock' } });
  fireEvent.keyDown(name, { key: 'Backspace' });
  expect(postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'disconnect' }));
  fireEvent.click(within(menu).getByRole('button', { name: 'Apply' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'renameNet', netId: wire.netId, newName: 'core_clock' });
  fireEvent.click(within(menu).getByRole('button', { name: 'Trace Path' }));
  const fanout = state.edges.filter((edge) => edge.sourceEndpoint === wire.sourceEndpoint);
  expect(fanout.every((edge) => path(edge.id).classList.contains('filtered-match'))).toBe(true);
  expect(path(other.id).classList.contains('dimmed')).toBe(true);
  expect(container.querySelectorAll('.ip-card[data-highlighted="true"]').length).toBeGreaterThan(1);
  expect(container.querySelector('.pin-row[data-highlighted="true"]')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Clear Trace' }));
  expect(path(other.id).classList.contains('dimmed')).toBe(false);

  fireEvent.click(path(other.id), { metaKey: true });
  fireEvent.keyDown(window, { key: 'Delete' });
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'disconnect', connIds: [...wire.connIds, ...other.connIds] });
  fireEvent.click(path(other.id), { altKey: true });
  expect(screen.getByRole('button', { name: 'Clear Trace' })).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Clear Trace' }));
  fireEvent.click(container.querySelector('button.pin-reveal[title="u_apb.paddr"]')!, { altKey: true });
  expect(path(other.id).classList.contains('filtered-match')).toBe(true);
  expect(path(wire.id).classList.contains('dimmed')).toBe(true);
});

it('opens search from keyboard and host commands, reveals a folded pin, and toggles the minimap', async () => {
  const { container, push } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), true);
  push({ type: 'state', state, bundleBuses: true, theme: 'dark' });
  expect(fireEvent.keyDown(window, { key: 'f', metaKey: true })).toBe(false);
  const input = screen.getByRole('combobox');
  fireEvent.change(input, { target: { value: 'u_apb.paddr' } });
  fireEvent.keyDown(input, { key: 'Enter' });
  await waitFor(() => expect(container.querySelector('button.pin-reveal[title="u_apb.paddr"]')
    ?.closest('.pin-row')?.getAttribute('data-highlighted')).toBe('true'));
  expect(screen.queryByRole('combobox')).toBeNull();
  expect(container.querySelector('.react-flow__minimap')).toBeNull();
  const minimap = screen.getByRole('button', { name: 'Minimap' });
  fireEvent.click(minimap);
  const map = container.querySelector<HTMLElement>('.react-flow__minimap')!;
  const mapSvg = map.querySelector('svg')!;
  expect(map.style.width).toBe(`${mapSvg.getAttribute('width')}px`);
  expect(map.style.height).toBe(`${mapSvg.getAttribute('height')}px`);
  expect(minimap.getAttribute('aria-pressed')).toBe('true');
  fireEvent.click(minimap);
  expect(container.querySelector('.react-flow__minimap')).toBeNull();

  push({ type: 'languageChanged', language: 'zh' });
  push({ type: 'openSearch' });
  const chineseInput = screen.getByRole('combobox', { name: '搜索 IP、端口或信号名…' });
  const wire = state.edges.find((edge) => !edge.isBus && edge.netName === 'clk_out')!;
  fireEvent.change(chineseInput, { target: { value: wire.netName } });
  fireEvent.click(screen.getAllByRole('option').find((option) => option.textContent?.startsWith('NET'))!);
  await waitFor(() => expect(container.querySelector(`[data-testid="rf__edge-${wire.id}"] .bus-edge.active`)).toBeTruthy());
  expect(screen.getByRole('button', { name: '缩略图' })).toBeTruthy();
});

it('edits, duplicates and removes instances through the editor and submits ordered concat drivers', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges().filter((edge) => edge.targetEndpoint !== 'TOP:debug_status'), false);
  push({ type: 'state', state, bundleBuses: false });
  const apb = () => within(container.querySelector<HTMLElement>('.react-flow__node[data-id="u_apb"]')!);
  const edit = () => {
    fireEvent.click(apb().getByRole('button', { name: 'Edit Instance' }));
    return within(screen.getByRole('dialog', { name: 'Edit Instance apb_slave' }));
  };
  await waitFor(() => expect(apb().getByRole('button', { name: 'Edit Instance' })).toBeTruthy());
  let editor = edit();
  fireEvent.change(editor.getByRole('textbox', { name: 'Instance Name' }), { target: { value: 'u_peripheral' } });
  fireEvent.change(editor.getByRole('textbox', { name: 'ADDR_WIDTH Override' }), { target: { value: '16' } });
  fireEvent.click(editor.getByRole('button', { name: 'Apply' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'updateInstance', instanceName: 'u_apb', newName: 'u_peripheral',
    params: { ADDR_WIDTH: '16' } });
  editor = edit();
  fireEvent.click(editor.getByRole('button', { name: 'Duplicate' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'duplicateInstance', instanceName: 'u_apb' });
  editor = edit();
  fireEvent.click(editor.getByRole('button', { name: 'Delete' }));
  fireEvent.click(editor.getByRole('button', { name: 'Confirm Delete?' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'removeInstance', instanceName: 'u_apb' });

  const pin = screen.getByRole('button', { name: /^debug_status/ }).closest<HTMLElement>('.boundary-pin')!;
  fireEvent.click(within(pin).getByRole('button', { name: 'Concat' }));
  const builder = within(screen.getByRole('dialog', { name: 'Concatenate Signals TOP:debug_status' }));
  const sources = ['TOP:pwrite', 'u_gpio.gpio_irq'];
  for (const value of sources) {
    fireEvent.change(builder.getByRole('combobox'), { target: { value } });
    fireEvent.click(builder.getByRole('button', { name: 'Add' }));
  }
  fireEvent.click(builder.getByRole('button', { name: 'Apply' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'setConcat', target: 'TOP:debug_status', sources });
});

it('keeps saved coordinates across refresh, saves on drag end, clears layout and handles undo/redo', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const { state } = acceptanceState([], false, acceptanceNodes().filter((node) => node.id === 'u_apb'));
  state.savedPositions = { u_apb: { x: 123, y: 456 } };
  push({ type: 'state', state });
  const node = () => container.querySelector<HTMLElement>('.react-flow__node[data-id="u_apb"]')!;
  await waitFor(() => expect(node()?.style.transform).toBe('translate(123px,456px)'));
  const updated = acceptanceState([], false, acceptanceNodes().filter((item) => item.id === 'u_apb' || item.id === 'u_gpio')).state;
  push({ type: 'state', state: { ...updated, savedPositions: state.savedPositions } });
  await waitFor(() => expect(container.querySelector('.react-flow__node[data-id="u_gpio"]')).toBeTruthy());
  expect(node().style.transform).toBe('translate(123px,456px)');
  mouse(node().querySelector('.ip-header')!, 'mousedown', { clientX: 150, clientY: 480, buttons: 1 });
  mouse(window, 'mousemove', { clientX: 155, clientY: 485, buttons: 1 });
  mouse(window, 'mousemove', { clientX: 185, clientY: 505, buttons: 1 });
  expect(postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'saveLayout' }));
  mouse(window, 'mouseup', { clientX: 185, clientY: 505 });
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'saveLayout', positions: { u_apb: { x: 153, y: 476 } } });
  // d3 suppresses the synthetic click immediately following a drag.
  await new Promise<void>((resolve) => window.setTimeout(resolve, 0));
  fireEvent.click(screen.getByRole('button', { name: 'Auto Layout' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'clearLayout' });
  await waitFor(() => expect(node().style.transform).not.toBe('translate(153px,476px)'));
  fireEvent.keyDown(window, { key: 'z', metaKey: true });
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'undo' });
  fireEvent.keyDown(window, { key: 'Z', metaKey: true, shiftKey: true });
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'redo' });
  fireEvent.keyDown(window, { key: 'z', ctrlKey: true });
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'undo' });
  fireEvent.keyDown(window, { key: 'y', ctrlKey: true });
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'redo' });
});

it('preserves unrelated node coordinates and edge paths across a versioned drag save and host echo', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const ctx = { sessionId: 'drag', revision: 1, instancePath: [] };
  const { state } = acceptanceState(acceptanceEdges(), true);
  push({ type: 'state', state, ctx });
  const positions = () => new Map([...container.querySelectorAll<HTMLElement>('.react-flow__node')]
    .map((item) => [item.dataset.id, item.style.transform]));
  const paths = () => new Map([...container.querySelectorAll<SVGPathElement>('.bus-edge')].map((path) => [path.id, path.getAttribute('d')]));
  await waitFor(() => expect(paths().size).toBe(state.edges.length));
  const beforePositions = positions();
  const beforePaths = paths();
  const moved = 'u_fifo';
  const wire = state.edges.find(({ sourceEndpoint, targetEndpoint }) => sourceEndpoint === 'u_fifo.dout' && targetEndpoint === 'TOP:debug_status')!;
  const node = container.querySelector(`.react-flow__node[data-id="${moved}"] .ip-header`)!;
  mouse(node, 'mousedown', { clientX: 150, clientY: 480, buttons: 1 });
  mouse(window, 'mousemove', { clientX: 155, clientY: 485, buttons: 1 });
  mouse(window, 'mousemove', { clientX: 185, clientY: 505, buttons: 1 });
  mouse(window, 'mouseup', { clientX: 185, clientY: 505 });
  const save = postMessage.mock.lastCall?.[0];
  expect(save).toMatchObject({ type: 'saveLayout', ctx, positions: { [moved]: { x: expect.any(Number), y: expect.any(Number) } } });
  const nextContext = { ...ctx, revision: 2 };
  push({ type: 'state', state: { ...state, savedPositions: save.positions }, ctx: nextContext });
  push({ type: 'operationResult', requestId: save.requestId, ctx: nextContext, ok: true, issues: [] });
  const afterPositions = positions();
  const afterPaths = paths();
  expect(afterPositions.get(moved)).not.toBe(beforePositions.get(moved));
  expect(afterPaths.get(wire.id)).not.toBe(beforePaths.get(wire.id));
  for (const [id, position] of beforePositions) if (id !== moved) expect(afterPositions.get(id)).toBe(position);
  for (const edge of state.edges) {
    if (edge.sourceNode !== moved && edge.targetNode !== moved) expect(afterPaths.get(edge.id)).toBe(beforePaths.get(edge.id));
  }
  await new Promise<void>((resolve) => window.setTimeout(resolve, 0));
});

it('exports a standalone SVG from both the toolbar and the extension command', async () => {
  const { push, postMessage } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), true);
  push({ type: 'state', state, theme: 'light' });
  const exportButton = screen.getByRole<HTMLButtonElement>('button', { name: 'Export SVG' });
  await waitFor(() => expect(exportButton.disabled).toBe(false));
  fireEvent.click(exportButton);
  const exported = { type: 'exportDiagram', format: 'svg', suggestedName: 'acceptance_top.svg',
    content: expect.stringMatching(/<svg[^>]+xmlns="http:\/\/www\.w3\.org\/2000\/svg"[\s\S]*<title>acceptance_top<\/title>/) };
  await waitFor(() => expect(postMessage).toHaveBeenLastCalledWith(exported));
  postMessage.mockClear();
  push({ type: 'requestExportDiagram', format: 'svg' });
  await waitFor(() => expect(postMessage).toHaveBeenLastCalledWith(exported));
});

it('emits exportReviewPack with live non-dashed SVG from toolbar and host command', async () => {
  const { push, postMessage } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), true);
  push({ type: 'state', state, theme: 'light', language: 'zh' });
  const reviewButton = screen.getByRole<HTMLButtonElement>('button', { name: '导出设计评审包' });
  await waitFor(() => expect(reviewButton.disabled).toBe(false));
  fireEvent.click(reviewButton);
  await waitFor(() => expect(postMessage).toHaveBeenLastCalledWith({
    type: 'exportReviewPack',
    payload: {
      lang: 'zh',
      canvasSvg: expect.stringMatching(/<svg[^>]+xmlns="http:\/\/www\.w3\.org\/2000\/svg"[\s\S]*<title>acceptance_top<\/title>/),
    },
  }));
  const firstCall = postMessage.mock.calls.at(-1)?.[0] as { type: string; payload: { canvasSvg: string; lang: string } };
  expect(firstCall.payload.canvasSvg).not.toContain('stroke-dasharray');

  postMessage.mockClear();
  push({ type: 'requestExportReviewPack', lang: 'en' });
  await waitFor(() => expect(postMessage).toHaveBeenLastCalledWith({
    type: 'exportReviewPack',
    payload: {
      lang: 'en',
      canvasSvg: expect.stringMatching(/<svg[^>]+xmlns="http:\/\/www\.w3\.org\/2000\/svg"/),
    },
  }));
  const secondCall = postMessage.mock.calls.at(-1)?.[0] as { type: string; payload: { canvasSvg: string; lang: string } };
  expect(secondCall.payload.canvasSvg).not.toContain('stroke-dasharray');
});

it('keeps navigation and inspection interactive while blocking edits in read-only RTL', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const hierarchyContext: HierarchyContext = {
    breadcrumb: [
      { instance: 'acceptance_top', module: 'acceptance_top' },
      { instance: 'u_cluster', module: 'cluster' },
      { instance: 'u_peri', module: 'peripherals' },
    ], mode: 'readonly_rtl', canPromoteEditable: true,
  };
  const { state } = acceptanceState(acceptanceEdges(), false, acceptanceNodes(), hierarchyContext);
  push({ type: 'state', state, bundleBuses: false });
  expect(screen.queryByRole('button', { name: 'Smart Connect' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'Verilator' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'Open YAML' })).toBeNull();
  expect(screen.getByRole('button', { name: 'Auto Layout' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Switch language' })).toBeTruthy();
  expect(screen.getByRole('region', { name: 'Signal Legend' })).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Fold Buses' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'toggleBundle', bundleBuses: true });
  await waitFor(() => expect(container.querySelector('.bus-edge')).toBeTruthy());
  expect(container.querySelectorAll('.react-flow__handle').length).toBeGreaterThan(0);
  expect(container.querySelector('.react-flow__handle.connectable, .promote-pin, .boundary-actions')).toBeNull();

  fireEvent.contextMenu(container.querySelector('.bus-edge')!);
  expect(screen.getByRole('button', { name: 'Trace Path' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Delete' })).toBeNull();
  const edge = container.querySelector('.bus-edge')!;
  fireEvent.click(edge);
  expect(postMessage).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'revealSource', file: 'verilog' }));
  fireEvent.keyDown(edge, { key: 'Delete' });
  expect(postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'disconnect' }));

  fireEvent.click(await screen.findByRole('button', { name: '↳ Enter' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'drillDown', instance: 'u_gpio', module: 'gpio_ctrl' });
  fireEvent.click(screen.getByRole('button', { name: 'Make Editable' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'promoteSubProject' });
  fireEvent.keyDown(document.body, { key: 'Escape' });
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'navigateBreadcrumb', depth: 1 });
  fireEvent.keyDown(screen.getByRole('button', { name: 'Auto Layout' }), { key: 'ArrowLeft', altKey: true });
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'navigateBreadcrumb', depth: 1 });

  push({ type: 'state', state: { ...state, hierarchyContext: { ...hierarchyContext, mode: 'editable' } } });
  expect(screen.getByText('Editable Sub-Canvas')).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Smart Connect' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Verilator' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Open YAML' })).toBeTruthy();
  push({ type: 'widthMismatch', prompt: { source: 'TOP:gpio_oe', target: 'u_gpio.oe', sourceWidth: 6,
    targetWidth: 8, allowedMappings: ['EXTEND_CUSTOM'], screenX: 0, screenY: 0 } });
  postMessage.mockClear();
  const input = screen.getByRole('textbox', { name: 'Pad Bits' });
  input.focus();
  fireEvent.keyDown(input, { key: 'ArrowLeft', altKey: true });
  fireEvent.keyDown(input, { key: 'Escape' });
  expect(postMessage).not.toHaveBeenCalled();
  expect(screen.queryByRole('dialog')).toBeNull();
});

it('opens a tie-off editor from the pin and emits tie-off and NC edits without revealing source', async () => {
  const { push, postMessage } = connectedCanvas();
  const pins = acceptanceNodes().filter((node) => node.id === 'u_gpio' || node.id === 'u_fifo');
  const { state } = acceptanceState([], false, pins);
  push({ type: 'state', state, bundleBuses: false });
  const row = (pin: HTMLElement) => within(pin.closest<HTMLElement>('.pin-row')!);
  const input = await screen.findByRole('button', { name: /^IN irq_enable/ });
  fireEvent.click(row(input).getByRole('button', { name: '⊥ Tie' }), { clientX: 120, clientY: 80 });
  const dialog = screen.getByRole('dialog', { name: 'Tie-Off Value · irq_enable' });
  fireEvent.click(within(dialog).getByRole('button', { name: "Zero 1'b0" }));
  fireEvent.click(within(dialog).getByRole('button', { name: 'Apply Tie-Off' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'setTieOff', endpoint: 'u_gpio.irq_enable', value: "1'b0" });
  expect(screen.queryByRole('dialog')).toBeNull();

  const tied = row(await screen.findByRole('button', { name: /^IN wr_en/ }));
  fireEvent.click(tied.getByRole('button', { name: "⊥ 1'b0" }));
  const editor = screen.getByRole('dialog', { name: 'Tie-Off Value · wr_en' });
  expect(within(editor).getByRole<HTMLInputElement>('textbox').value).toBe("1'b0");
  fireEvent.click(within(editor).getByRole('button', { name: 'Clear' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'setTieOff', endpoint: 'u_fifo.wr_en', value: '' });

  const free = row(await screen.findByRole('button', { name: /^OUT full/ }));
  fireEvent.click(free.getByRole('button', { name: '⊘ NC' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'setFloating', endpoint: 'u_fifo.full', floating: true });
  const floating = row(await screen.findByRole('button', { name: /^OUT empty/ }));
  fireEvent.click(floating.getByRole('button', { name: '⊘ NC' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'setFloating', endpoint: 'u_fifo.empty', floating: false });
  expect(postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'revealSource' }));
});

it('opens the existing edge mapping with saved values and only replaces that connection on submit', async () => {
  const { push, postMessage, container } = connectedCanvas();
  const edges = acceptanceEdges().filter((wire) => Boolean(wire.mappingLabel));
  const { state } = acceptanceState(edges, false);
  push({ type: 'state', state, bundleBuses: false });
  const badge = await screen.findByRole('button', { name: 'PART_SELECT[3:2]' });
  expect(badge.getAttribute('title')).toBe('Click to edit width mapping');
  fireEvent.click(badge, { clientX: 220, clientY: 160 });
  const dialog = screen.getByRole('dialog', { name: 'Width Mapping (32b → 2b)' });
  const msb = within(dialog).getByRole<HTMLInputElement>('spinbutton', { name: 'MSB' });
  const lsb = within(dialog).getByRole<HTMLInputElement>('spinbutton', { name: 'LSB' });
  expect(msb.value).toBe('3');
  expect(lsb.value).toBe('2');
  fireEvent.change(msb, { target: { value: '5' } });
  fireEvent.change(lsb, { target: { value: '4' } });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Apply & Sync Code' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'connect', source: 'u_fifo.dout', target: 'TOP:debug_status',
    widthMapping: 'PART_SELECT', msb: 5, lsb: 4, replaceExisting: true });
  expect(postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'revealSource' }));
  expect(container.querySelector('.bus-edge[stroke-dasharray]')).toBeNull();
  const extension = await screen.findByRole('button', { name: "EXTEND_CUSTOM[2'b10]" });
  fireEvent.click(extension);
  expect(screen.getByRole<HTMLInputElement>('textbox', { name: 'Pad Bits' }).value).toBe("2'b10");
});

it('maps Smart Connect mismatches individually and clears the banner after the last pair', () => {
  const { push, postMessage } = connectedCanvas();
  const { state } = acceptanceState([], false, []);
  push({ type: 'state', state });
  fireEvent.click(screen.getByRole('button', { name: 'Smart Connect' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'smartConnect' });
  const widthMismatches: SmartConnectMismatch[] = [
    { source: 'a.out', target: 'b.in', sourceWidth: 8, targetWidth: 4, allowedMappings: ['TRUNCATE'],
      rule: 'WIDTH_MISMATCH', reason: 'Different widths.' },
    { source: 'c.out', target: 'd.in', sourceWidth: 4, targetWidth: 8, allowedMappings: ['EXTEND_SIGN'],
      rule: 'WIDTH_MISMATCH', reason: 'Different widths.' },
  ];
  const message = { type: 'smartConnectResult', applied: 3, skipped: 5, widthMismatches } as const;
  push(message);
  const banner = screen.getByRole('region', { name: 'Smart Connect: 3 connected, 2 skipped due to width mismatch' });
  fireEvent.click(within(banner).getAllByRole('button', { name: 'Map Width' })[0]);
  let dialog = screen.getByRole('dialog', { name: 'Width Mapping (8b → 4b)' });
  fireEvent.keyDown(dialog, { key: 'Escape' });
  expect(within(banner).getAllByRole('button', { name: 'Map Width' })).toHaveLength(2);

  fireEvent.click(within(banner).getAllByRole('button', { name: 'Map Width' })[0]);
  dialog = screen.getByRole('dialog', { name: 'Width Mapping (8b → 4b)' });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Apply & Sync Code' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'connect', source: 'a.out', target: 'b.in', widthMapping: 'TRUNCATE' });
  expect(screen.getByRole('region', { name: 'Smart Connect: 3 connected, 1 skipped due to width mismatch' })).toBe(banner);

  fireEvent.click(within(banner).getByRole('button', { name: 'Map Width' }));
  dialog = screen.getByRole('dialog', { name: 'Width Mapping (4b → 8b)' });
  fireEvent.click(within(dialog).getByRole('button', { name: 'Apply & Sync Code' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'connect', source: 'c.out', target: 'd.in', widthMapping: 'EXTEND_SIGN' });
  expect(screen.queryByRole('region', { name: /^Smart Connect:/ })).toBeNull();
  push(message);
  fireEvent.click(within(screen.getByRole('region', { name: /^Smart Connect:/ })).getByRole('button', { name: 'Close' }));
  expect(screen.queryByRole('region', { name: /^Smart Connect:/ })).toBeNull();
});

it('supports v2.1 SmartOpenBar, StitchReview, Quick Add context menu, rollback on error, stale Verilator clearing, and concat wires', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const ctx = { sessionId: 'sess-1', revision: 1, instancePath: [] };
  const baseEdges = acceptanceEdges().filter((edge) => edge.targetEndpoint !== 'TOP:debug_status');
  const { state } = acceptanceState(baseEdges, true, undefined, undefined, {
    'TOP:debug_status': ['TOP:pwrite', 'u_gpio.gpio_irq'],
  });
  state.issues = [{ code: 'PARTIAL', severity: 'warning', message: 'Blackbox u_phy', path: 'rtl/top.sv', line: 12 }];
  state.ipTree = [{
    kind: 'ip_package', id: 'pkg_uart', label: 'UART Core', topModule: 'uart_top',
    sourcePath: 'rtl/uart.sv', inCanvas: false, instanceNames: [], hierarchy: [],
  }];

  // 1. Open progress & cancelOpen
  push({ type: 'openProgress', scanId: 'scan-9', phase: 'walk', done: 2, total: 5 });
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'cancelOpen', scanId: 'scan-9' });

  // 2. Root-level draft bar + Save as .chip.yaml + visible solid concat node/wires
  push({ type: 'state', state, ctx, mode: 'draft', fingerprint: 'fp-1', bundleBuses: true });
  expect(screen.getByText('Draft (Unsaved)')).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Import Notes (1)' })).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Save as .chip.yaml' }));
  const saveCall = postMessage.mock.calls.at(-1)?.[0];
  expect(saveCall).toMatchObject({ type: 'saveDraft', ctx });
  push({ type: 'operationResult', ctx, requestId: saveCall.requestId, ok: true, issues: [] });

  await waitFor(() => expect(container.querySelector('.concat-badge')).toBeTruthy());
  expect(container.querySelectorAll('.bus-edge.concat-wire')).toHaveLength(3);
  expect(container.querySelector('.bus-edge.concat-wire[stroke-dasharray]')).toBeNull();
  fireEvent.click(container.querySelector('.concat-badge')!);
  expect(screen.getByRole('dialog', { name: 'Concatenate Signals TOP:debug_status' })).toBeTruthy();
  fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });

  // 3. Smart Connect with v2.1 ctx opens StitchReview and sends planStitch -> applyStitch
  fireEvent.click(screen.getByRole('button', { name: 'Smart Connect' }));
  const planCall = postMessage.mock.calls.at(-1)?.[0];
  expect(planCall).toMatchObject({ type: 'planStitch', ctx, scope: { mode: 'auto', owners: [] } });
  push({
    type: 'stitchPlan', ctx, requestId: planCall.requestId,
    plan: {
      planId: 'plan-42', fingerprint: 'fp-1', planned: 1, skipped: 0, unmatched: [], issues: [],
      rows: [{
        id: 'row-1', source: 'u_clk_gen.clk_out', target: 'u_apb.pclk', rule: 'clk-rst',
        reason: 'Unique clock', status: 'ready', confidence: 'high', checked: true,
        sourceWidth: 1, targetWidth: 1, allowedMappings: [],
      }],
    },
  });
  const reviewDialog = screen.getByRole('dialog', { name: 'Smart Connect Review' });
  fireEvent.click(within(reviewDialog).getByRole('button', { name: 'Apply Selected (1)' }));
  const applyCall = postMessage.mock.calls.at(-1)?.[0];
  expect(applyCall).toMatchObject({ type: 'applyStitch', ctx, planId: 'plan-42', selected: [{ id: 'row-1' }] });
  push({ type: 'operationResult', ctx, requestId: applyCall.requestId, ok: true, issues: [], applied: 1 });
  expect(screen.queryByRole('dialog', { name: 'Smart Connect Review' })).toBeNull();

  // 4. Right-click empty canvas -> Quick Add IP -> error keeps dialog open
  fireEvent.contextMenu(container.querySelector('.react-flow__pane')!, { clientX: 200, clientY: 160 });
  fireEvent.click(screen.getByRole('button', { name: 'Quick Add IP…' }));
  fireEvent.change(screen.getByRole('textbox', { name: 'Search IP library…' }), { target: { value: 'uart' } });
  fireEvent.click(screen.getByRole('button', { name: /UART Core/ }));
  const addCall = postMessage.mock.calls.at(-1)?.[0];
  expect(addCall).toMatchObject({ type: 'quickAdd', ctx, packageId: 'pkg_uart', position: expect.objectContaining({ x: expect.any(Number), y: expect.any(Number) }) });
  push({ type: 'operationResult', ctx, requestId: addCall.requestId, ok: false,
    issues: [{ code: 'ERR', severity: 'error', message: 'Duplicate module' }] });
  expect(screen.getByRole('alert').textContent).toBe('Duplicate module');
  expect(screen.getByRole<HTMLInputElement>('textbox', { name: 'Search IP library…' }).value).toBe('uart');
  fireEvent.keyDown(screen.getByRole('textbox', { name: 'Search IP library…' }), { key: 'Escape' });

  // 5. Stale Verilator PASS clears automatically when state revision/fingerprint changes
  fireEvent.click(screen.getByRole('button', { name: 'Verilator' }));
  push({ type: 'verilatorResult', ctx, fingerprint: 'fp-1', passed: true, walltimeMs: 12, message: 'OK' });
  expect(screen.getByRole('button', { name: /Verilator PASS/ })).toBeTruthy();
  push({ type: 'state', state, ctx: { ...ctx, revision: 2 }, mode: 'draft', fingerprint: 'fp-2', bundleBuses: true });
  expect(screen.queryByRole('button', { name: /Verilator PASS/ })).toBeNull();
  expect(screen.getByRole('button', { name: 'Verilator' })).toBeTruthy();

  // 6. Unfold 2nd member of folded bus and rename it using its real netId
  const apbBundle = state.edges.find((edge) => edge.isBus && edge.label.startsWith('APB'))!;
  const secondMember = apbBundle.members![1];
  const bundlePath = container.querySelector(`[data-testid="rf__edge-${apbBundle.id}"] .bus-edge`)!;
  fireEvent.click(bundlePath, { clientX: 300, clientY: 200 });
  fireEvent.change(screen.getByRole('combobox', { name: 'Open signal' }), {
    target: { value: 'connId' in secondMember ? secondMember.connId : '' },
  });
  const memberMenu = await screen.findByRole('dialog', { name: 'connId' in secondMember ? secondMember.netName : '' });
  fireEvent.click(within(memberMenu).getByRole('button', { name: 'Rename Net' }));
  fireEvent.change(within(memberMenu).getByRole('textbox', { name: 'Rename Net' }), { target: { value: 'pwrite_bus' } });
  fireEvent.click(within(memberMenu).getByRole('button', { name: 'Apply' }));
  expect(postMessage).toHaveBeenLastCalledWith(expect.objectContaining({
    type: 'renameNet',
    netId: 'connId' in secondMember ? secondMember.netId : '',
    newName: 'pwrite_bus',
  }));
});

it('collapses TopToolbar secondary actions into More menu on narrow viewports (< 680px)', async () => {
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(600);
  const { container, push } = connectedCanvas();
  const { state } = acceptanceState([], false, []);
  push({ type: 'state', state });
  const summary = await waitFor(() => {
    const el = container.querySelector<HTMLElement>('.toolbar-more summary');
    expect(el).toBeTruthy();
    return el!;
  });
  expect(summary.getAttribute('aria-label')).toBe('More actions');
  expect(container.querySelector('.toolbar-utilities')).toBeNull();
});

it('switches color overlays, isolates domains, and exports solid CDC and RDC in the active mode', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const preview = createPreviewState();
  const { state } = acceptanceState(preview.connections, false, preview.nodes);
  push({ type: 'state', state, theme: 'light', bundleBuses: false });
  await screen.findByText('CDC ✓ · async_fifo');
  expect(screen.getByText('CDC · clk_core → clk_peri').parentElement?.textContent).toBe('⚠ CDC · clk_core → clk_peri');
  expect(screen.getByText('⚠ RDC · rst_mem_n → rst_peri_n')).toBeTruthy();
  expect(container.querySelectorAll('.cdc-halo')).toHaveLength(2);
  expect(container.querySelectorAll('.rdc-halo')).toHaveLength(1);
  const wire = (id: string) => container.querySelector<SVGPathElement>(`path[id="${id}"]`)!;
  expect(wire('demo_planned').style.stroke).toBe('#087852');
  expect(wire('demo_unplanned').style.stroke).toBe('#bc2547');

  fireEvent.click(screen.getByRole('button', { name: 'Clock' }));
  const clockLegend = screen.getByRole('region', { name: 'Clock Domains' });
  expect(wire('demo_wr_clk').style.stroke).not.toBe(wire('demo_rd_clk').style.stroke);
  const socket = container.querySelector<HTMLElement>('[data-handleid="u_cdc_fifo.wr_clk"]');
  expect(socket?.style.backgroundColor).toBe('rgb(0, 127, 134)');
  expect(screen.getAllByText('clk_core · clk_peri').length).toBeGreaterThan(0);
  expect(screen.getByText('CDC Sync · async_fifo')).toBeTruthy();
  fireEvent.click(within(clockLegend).getByRole('button', { name: /^clk_core \d+$/ }));
  expect(wire('demo_wr_clk').classList.contains('filtered-match')).toBe(true);
  expect(wire('demo_rd_clk').classList.contains('dimmed')).toBe(true);
  expect(wire('demo_unplanned').classList.contains('filtered-match')).toBe(true);

  fireEvent.click(screen.getByRole('button', { name: 'Reset' }));
  const resetLegend = screen.getByRole('region', { name: 'Reset Domains' });
  expect(resetLegend.querySelector('.signal-legend-row[aria-pressed="true"]')).toBeNull();
  fireEvent.click(within(resetLegend).getByRole('button', { name: /^rst_mem_n \d+$/ }));
  expect(wire('demo_rdc').classList.contains('filtered-match')).toBe(true);
  expect(wire('demo_rdc').style.stroke).toBe('#aa246e');
  for (const path of container.querySelectorAll<SVGPathElement>('.bus-edge, .cdc-halo, .rdc-halo, .signal-swatch')) {
    expect(path.getAttribute('stroke-dasharray') ?? path.style.strokeDasharray).toBe('none');
  }
  fireEvent.click(screen.getByRole('button', { name: 'Export SVG' }));
  await waitFor(() => expect(postMessage).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'exportDiagram' })));
  const { content } = postMessage.mock.lastCall![0];
  expect(content).toContain('Chip Composer');
  expect(content).toContain('Reset Domains');
  expect(content).toContain('#aa246e');
  expect(content).toContain('#be750e');
  expect(content).not.toContain('stroke-dasharray');

  fireEvent.click(screen.getByRole('button', { name: 'Switch language' }));
  expect(screen.getByRole('button', { name: '复位域' }).getAttribute('aria-pressed')).toBe('true');
  expect(screen.getByRole('region', { name: '复位域图例' })).toBeTruthy();
  expect(container.querySelector('.port-stub-tie')?.getAttribute('title')).toContain('Tie 值');
  expect(container.querySelector('.port-stub-float')?.textContent).toBe('⊘ NC');
  expect(container.textContent).not.toContain('绑值');
});

it('remembers an independently panned and zoomed viewport at each hierarchy level', async () => {
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(1500);
  vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(900);
  const { container, push, postMessage } = connectedCanvas();
  const parent = { instance: 'acceptance_top', module: 'acceptance_top' };
  const child = { instance: 'u_gpio', module: 'gpio_ctrl' };
  const ctx = { sessionId: 'viewports', revision: 1, instancePath: [] };
  const root = acceptanceState([], false, acceptanceNodes().filter(({ id }) => id === 'u_gpio'),
    { mode: 'editable', canPromoteEditable: false, breadcrumb: [parent] }).state;
  const sub = previewSubCanvas(child.module);
  const nested = acceptanceState(sub.edges, false, sub.nodes,
    { mode: 'readonly_rtl', canPromoteEditable: false, breadcrumb: [parent, child] }).state;
  const showRoot = () => push({ type: 'state', state: root, ctx, bundleBuses: false });
  const showChild = () => push({ type: 'state', state: nested, ctx: { ...ctx, instancePath: [child.instance] }, bundleBuses: false });
  const transform = () => container.querySelector<HTMLElement>('.react-flow__viewport')!.style.transform;
  const changeView = async (x: number, y: number, zoom: number) => {
    const pane = container.querySelector('.react-flow__pane')!;
    const before = transform();
    fireEvent.wheel(pane, { clientX: 330, clientY: 270, deltaY: zoom });
    await waitFor(() => expect(transform()).not.toBe(before));
    const scaled = transform();
    mouse(pane, 'mousedown', { clientX: 330, clientY: 270, button: 0, buttons: 1 });
    mouse(window, 'mousemove', { clientX: x, clientY: y, button: 0, buttons: 1 });
    mouse(window, 'mouseup', { clientX: x, clientY: y, button: 0 });
    await waitFor(() => expect(transform()).not.toBe(scaled));
    return transform();
  };

  showRoot();
  await screen.findByRole('button', { name: '↳ Enter' });
  await waitFor(() => expect(transform()).not.toBe('translate(0px,0px) scale(1)'));
  const rootViewport = await changeView(369, 287, -80);
  fireEvent.click(screen.getByRole('button', { name: '↳ Enter' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'drillDown', instance: 'u_gpio', module: 'gpio_ctrl' });
  showChild();
  await waitFor(() => expect(transform()).not.toBe(rootViewport));
  const childViewport = await changeView(415, 312, -170);

  fireEvent.click(screen.getByRole('button', { name: 'acceptance_top' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'navigateBreadcrumb', depth: 0 });
  showRoot();
  await waitFor(() => expect(transform()).toBe(rootViewport));
  fireEvent.click(screen.getByRole('button', { name: '↳ Enter' }));
  showChild();
  await waitFor(() => expect(transform()).toBe(childViewport));

  fireEvent.keyDown(document.body, { key: 'Escape' });
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'navigateBreadcrumb', depth: 0 });
  showRoot();
  await waitFor(() => expect(transform()).toBe(rootViewport));
});

it('opens backend FSM data with a reset state, solid transitions and a static lint checklist', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const preview = createPreviewState();
  const { state } = acceptanceState(preview.connections, true, preview.nodes);
  const adaptedNodes = state.nodes.map(({ fsms, ...node }) => ({ ...node, fsms: fsms?.map(({ fsmName, stateVar, resetState, ...info }) =>
    ({ ...info, fsm_name: fsmName, state_var: stateVar, reset_state: resetState, source_file: '/rtl/gpio_ctrl.sv',
      transitions: info.transitions.map((transition, index) => ({ ...transition, line: 96 + index })) })) }));
  push({ type: 'state', state: { ...state, nodes: adaptedNodes } });
  const button = await screen.findByRole('button', { name: 'FSM 2' });
  expect(button.dataset.status).toBe('error');
  button.focus();
  fireEvent.click(button);
  const drawer = await screen.findByRole('dialog', { name: 'State Machines' });
  expect(within(drawer).getByText('GPIO event controller')).toBeTruthy();
  expect(within(drawer).getByText('FSM_UNREACHABLE_STATE')).toBeTruthy();
  expect(within(drawer).getByText('FSM_DEADLOCK_STATE')).toBeTruthy();
  expect(container.querySelectorAll('[data-state="IDLE"] circle')).toHaveLength(2);
  expect(container.querySelector('[data-state="DIAG"]')?.getAttribute('data-unreachable')).toBe('true');
  expect(container.querySelector('[data-state="DIAG"]')?.getAttribute('data-deadlock')).toBe('true');
  expect(drawer.querySelectorAll('.fsm-transition path[stroke-dasharray="none"][marker-end]')).toHaveLength(4);
  fireEvent.click(within(drawer).getByRole('button', { name: 'L96' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'revealSource', file: 'rtl', path: '/rtl/gpio_ctrl.sv', line: 96 });
  fireEvent.keyDown(within(drawer).getByRole('tab', { name: 'event_state' }), { key: 'ArrowRight' });
  expect(within(drawer).getByRole('tab', { name: 'sample_state' }).getAttribute('aria-selected')).toBe('true');
  expect(within(drawer).getByText('✓ 0 FSM Issues')).toBeTruthy();
  fireEvent.keyDown(drawer, { key: 'Escape' });
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(document.activeElement).toBe(button);
  expect(postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'navigateBreadcrumb' }));
});

it('posts v3.1 commands from crossing badges, slice badges, and pin context menus', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const preview = createPreviewState();
  const hierarchy: HierarchyContext = { mode: 'editable', canPromoteEditable: false,
    breadcrumb: [{ instance: 'chip', module: 'chip' }, { instance: 'u_sub', module: 'sub' }] };
  const { state } = acceptanceState(preview.connections, false, preview.nodes, hierarchy);
  push({ type: 'state', state, language: 'zh', bundleBuses: false });

  const cdc = await screen.findByRole('button', { name: 'CDC · clk_core → clk_peri' });
  expect(cdc.getAttribute('title')).toBe('点击一键插入同步器');
  fireEvent.click(cdc);
  fireEvent.click(within(screen.getByRole('dialog', { name: '一键插入同步器' })).getByRole('button', { name: /2-FF 同步器/ }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'insertSynchronizer',
    payload: { netName: 'pslverr', dstEndpoint: 'u_gpio.apb_fault', syncKind: '2ff_sync' } });

  const badge = screen.getByRole('button', { name: '[7:0]' });
  fireEvent.click(badge);
  const slice = await screen.findByRole('dialog', { name: 'Bit-Slice 抽位编辑' });
  fireEvent.change(within(slice).getByRole('textbox', { name: /源位段/ }), { target: { value: '[15:8]' } });
  fireEvent.click(within(slice).getByRole('button', { name: '应用' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'updateBitSlice',
    payload: { netName: 'sample_data', srcEndpoint: 'u_sram_ctrl.sample_data', dstEndpoint: 'u_gpio.sample_low', srcSlice: '[15:8]',
      originalConnId: 'demo_slice_low', replaceExisting: true } });

  const pin = container.querySelector('[data-pin-endpoint="u_sram_ctrl.sample_data"] button.pin-reveal')!;
  fireEvent.contextMenu(pin);
  const pinMenu = screen.getByRole('dialog', { name: 'u_sram_ctrl.sample_data' });
  fireEvent.click(within(pinMenu).getByRole('button', { name: 'Bit-Slice 抽位连接' }));
  const connect = screen.getByRole('dialog', { name: 'Bit-Slice 抽位连接' });
  expect(within(connect).getByRole('combobox', { name: '目标引脚' })).toBeTruthy();
  fireEvent.click(within(connect).getByRole('button', { name: '关闭' }));

  fireEvent.contextMenu(pin);
  fireEvent.click(screen.getByRole('button', { name: '跨层追踪' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'traceCrossHierarchy',
    payload: { endpointOrNet: 'u_sram_ctrl.sample_data', levelPath: ['u_sub'], direction: 'both' } });
  const source = { file: 'rtl' as const, path: 'sram.sv', line: 9 };
  push({ type: 'crossHierarchyTraceResult', payload: { endpointOrNet: 'u_sram_ctrl.sample_data', levelPath: ['u_sub'],
    fanin: [], fanout: [{ endpoint: 'u_gpio.sample_low', levelPath: ['u_sub'], clockDomain: 'clk_peri', source }] } });
  const trace = screen.getByRole('dialog', { name: '跨层信号追踪' });
  fireEvent.click(within(trace).getByRole('button', { name: /u_gpio.sample_low/ }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'revealSource', ...source });
  fireEvent.contextMenu(pin);
  fireEvent.click(screen.getByRole('button', { name: '一路引出到顶层' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'bubbleUpToTop',
    payload: { instancePath: ['u_sub', 'u_sram_ctrl'], portName: 'sample_data' } });
  push({ type: 'bubbleUpResult', payload: { ok: true, topPortName: 'sample_data' } });
  expect(screen.getByText('已引出为顶层端口 sample_data。')).toBeTruthy();
});

it('shows the four package sides, filters pinmux entries, exports the pad wrapper and focuses a packed top port', async () => {
  const { container, postMessage, push } = connectedCanvas();
  const preview = createPreviewState();
  const { state } = acceptanceState(preview.connections, true, preview.nodes);
  push({ type: 'state', state: { ...state, ioPadRing: preview.ioPadRing } });
  expect(screen.queryByRole('button', { name: 'IO Pad Ring' })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Views' }));
  fireEvent.click(screen.getByRole('button', { name: 'IO Pad Ring' }));
  const dialog = await screen.findByRole('dialog', { name: 'IO Pad Ring' });
  const svg = within(dialog).getByRole('group', { name: 'Package pin diagram · QFN48' });
  for (const side of ['NORTH', 'SOUTH', 'EAST', 'WEST']) expect(within(svg).getByText(side)).toBeTruthy();
  expect(within(svg).getByText(state.topModule)).toBeTruthy();
  expect(svg.querySelectorAll('.pad-ring-pin rect')).toHaveLength(preview.ioPadRing.entries.length);
  expect(svg.querySelector('[stroke-dasharray]:not([stroke-dasharray="none"])')).toBeNull();
  expect(within(dialog).getByText('PAD_UNMAPPED_PORT')).toBeTruthy();

  const table = within(dialog).getByRole('table');
  fireEvent.change(within(dialog).getByRole('combobox', { name: 'Side' }), { target: { value: 'SOUTH' } });
  fireEvent.change(within(dialog).getByRole('searchbox'), { target: { value: 'uart0_tx' } });
  expect(within(table).getAllByRole('row')).toHaveLength(2);
  expect(within(table).getByText('SPI0_MOSI, UART0_TX')).toBeTruthy();
  fireEvent.click(within(dialog).getByRole('button', { name: 'Export Pad Wrapper' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'exportPadWrapper' });
  fireEvent.click(within(table).getByRole('button', { name: 'gpio[0]' }));
  expect(screen.getByRole('dialog', { name: 'IO Pad Ring' })).toBe(dialog);
  await waitFor(() => expect(container.querySelector('.canvas-node-focus[data-id="top_inouts"]')).toBeTruthy());
});

it('filters active diagnostics and pans to the exact wire and IP with a temporary focus pulse', async () => {
  const { container, push } = connectedCanvas();
  const preview = createPreviewState();
  const { state } = acceptanceState(preview.connections, false, preview.nodes);
  const cdc = state.edges.find(({ targetEndpoint }) => targetEndpoint === 'u_gpio.apb_fault')!;
  const activeDrc = { ruleId: 'DRC_NET', description: 'APB fault requires review', severity: 'WARNING' as const,
    instance: cdc.targetNode, port: 'apb_fault', endpoint: cdc.targetEndpoint, net: cdc.netName, rtlFile: '', rtlLine: 0,
    yamlLine: 0, verilogLine: 0, waived: false, quickFixes: [] };
  push({ type: 'state', state: { ...state, ioPadRing: preview.ioPadRing,
    drcFindings: [activeDrc, { ...activeDrc, ruleId: 'WAIVED', waived: true }] }, bundleBuses: false });
  const pill = () => screen.getByRole('button', { name: /⛔.*⚠.*DRC 1.*CDC.*RDC.*PWR.*FSM.*PAD 1/ });
  const path = () => container.querySelector(`[data-testid="rf__edge-${cdc.id}"] .bus-edge`);
  await waitFor(() => expect(path()).toBeTruthy());
  fireEvent.click(pill());
  const dialog = () => screen.getByRole('dialog', { name: 'Diagnostics' });
  expect(within(dialog()).queryByText('WAIVED')).toBeNull();
  fireEvent.change(within(dialog()).getByRole('combobox', { name: 'Filter diagnostics' }), { target: { value: 'DRC' } });
  expect(within(dialog()).queryByText('FSM_UNREACHABLE_STATE')).toBeNull();
  const viewport = () => container.querySelector<HTMLElement>('.react-flow__viewport')!.style.transform;
  const before = viewport();
  fireEvent.click(within(dialog()).getByRole('button', { name: /APB fault requires review/ }));
  await waitFor(() => expect(path()?.parentElement?.querySelector('.canvas-wire-focus[stroke-dasharray="none"]')).toBeTruthy());
  await waitFor(() => expect(viewport()).not.toBe(before));
  expect(within(dialog()).getByRole('combobox', { name: 'Filter diagnostics' })).toBeTruthy();
  fireEvent.change(within(dialog()).getByRole('combobox', { name: 'Filter diagnostics' }), { target: { value: 'FSM' } });
  fireEvent.click(within(dialog()).getByRole('button', { name: /FSM_UNREACHABLE_STATE/ }));
  expect(container.querySelector('.canvas-node-focus[data-id="u_gpio"]')).toBeTruthy();
  await waitFor(() => expect(container.querySelector('.canvas-node-focus')).toBeNull(), { timeout: 2500 });
});

it('uses keyboard overlays and fit, guards editor focus, and deletes selected IPs with successive host revisions', async () => {
  const { container, postMessage, push } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), false);
  const ctx = { sessionId: 'shortcuts', revision: 1, instancePath: [] };
  push({ type: 'state', state, ctx, bundleBuses: false });
  const toolbar = screen.getByRole('toolbar');
  for (const [key, overlay] of [['2', 'Clock'], ['3', 'Reset'], ['4', 'Power'], ['1', 'Semantic']]) {
    fireEvent.keyDown(window, { key });
    fireEvent.keyUp(window, { key });
    expect(within(toolbar).getByRole('button', { name: overlay }).getAttribute('aria-pressed')).toBe('true');
  }
  const first = () => container.querySelector('.react-flow__node[data-id="u_fifo"] .ip-header')!;
  const second = () => container.querySelector('.react-flow__node[data-id="u_apb"] .ip-header')!;
  await waitFor(() => expect(first()).toBeTruthy());
  const canvas = container.querySelector('.canvas-area')!;
  Object.defineProperties(canvas, { clientWidth: { value: 1000 }, clientHeight: { value: 700 } });
  const viewport = () => container.querySelector<HTMLElement>('.react-flow__viewport')!.style.transform;
  const before = viewport();
  fireEvent.keyDown(window, { key: 'F' });
  fireEvent.keyUp(window, { key: 'F' });
  await waitFor(() => expect(viewport()).not.toBe(before));

  fireEvent.click(first());
  fireEvent.keyDown(window, { key: 'Control', ctrlKey: true });
  fireEvent.click(second(), { ctrlKey: true });
  fireEvent.keyUp(window, { key: 'Control' });
  expect(container.querySelectorAll('.react-flow__node.selected')).toHaveLength(2);
  const editors = render(<div><input /><textarea /><select /><div contentEditable suppressContentEditableWarning><span>RTL</span></div></div>);
  for (const editor of editors.container.querySelectorAll<HTMLElement>('input, textarea, select, [contenteditable]')) {
    editor.focus();
    for (const key of ['2', '3', '4', 'f', 'Backspace', 'Delete', 'Escape']) expect(fireEvent.keyDown(window, { key })).toBe(true);
    expect(within(toolbar).getByRole('button', { name: 'Semantic' }).getAttribute('aria-pressed')).toBe('true');
  }
  expect(postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'removeInstance' }));
  editors.unmount();
  fireEvent.keyDown(window, { key: 'Backspace' });
  const sent = postMessage.mock.calls.at(-1)![0];
  expect(sent).toMatchObject({ type: 'removeInstance', instanceName: 'u_apb', ctx });
  expect(postMessage.mock.calls.filter(([message]) => message.type === 'removeInstance')).toHaveLength(1);
  const nextCtx = { ...ctx, revision: 2 };
  push({ type: 'state', state: { ...state, nodes: state.nodes.filter(({ id }) => id !== 'u_apb') }, ctx: nextCtx });
  push({ type: 'operationResult', requestId: sent.requestId, ctx: nextCtx, ok: true, issues: [] });
  expect(postMessage).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'removeInstance', instanceName: 'u_fifo', ctx: nextCtx }));
});

it('opens a folded bus to pulse the specific member of an active crossing', async () => {
  const { container, push } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), true);
  const bus = state.edges.find((wire) => wire.isBus && structuredMembers(wire).some((member) => member.targetEndpoint === 'u_apb.pwrite'))!;
  const member = structuredMembers(bus).find((wire) => wire.targetEndpoint === 'u_apb.pwrite')!;
  member.cdcCrossing = { sourceDomain: 'clk_core', targetDomain: 'clk_peri' };
  member.cdcClassification = 'unplanned';
  push({ type: 'state', state, bundleBuses: true });
  await waitFor(() => expect(container.querySelector(`[data-testid="rf__edge-${bus.id}"]`)).toBeTruthy());
  fireEvent.click(screen.getByRole('button', { name: /⚠.*CDC/ }));
  fireEvent.click(within(screen.getByRole('dialog', { name: 'Diagnostics' })).getByRole('button', { name: /clk_core.*clk_peri/ }));
  const memberEdge = `${bus.id}/${member.connId}`;
  await waitFor(() => expect(container.querySelector(`[data-testid="rf__edge-${memberEdge}"] .canvas-wire-focus`)).toBeTruthy());
  expect(container.querySelectorAll('.canvas-wire-focus')).toHaveLength(1);
});

it('views a named port on a folded bus and reveals only its groups, pin, and solid wire', async () => {
  const { container, push } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), true);
  const bus = state.edges.find((wire) => wire.isBus && structuredMembers(wire).some((member) => member.targetEndpoint === 'u_apb.pwrite'))!;
  const member = structuredMembers(bus).find((wire) => wire.targetEndpoint === 'u_apb.pwrite')!;
  member.netName = 'write_strobe';
  const boundaryGroup = state.nodes.find(({ id }) => id === bus.sourceNode)!.busGroups.find(({ label }) => label === 'APB')!;
  const ipGroup = state.nodes.find(({ id }) => id === bus.targetNode)!.busGroups.find(({ label }) => label === 'APB_S')!;
  const handle = (id: string) => container.querySelector(`[data-handleid="${id}"]`);
  push({ type: 'state', state, bundleBuses: true, language: 'zh' });
  await waitFor(() => expect(handle(boundaryGroup.id)).toBeTruthy());
  expect(handle(ipGroup.id)).toBeTruthy();
  expect(container.querySelector('[data-pin-endpoint="u_apb.pwrite"]')).toBeNull();

  push({ type: 'viewSymbol', payload: { symbol: 'pwrite', kind: 'port', instanceName: 'u_apb',
    portName: 'pwrite', netName: 'write_strobe' } });
  const label = '正在查看：u_apb.pwrite · write_strobe';
  expect(screen.getByText(label)).toBeTruthy();
  await waitFor(() => expect([...container.querySelectorAll('.bus-edge.spotlight-match')].map(({ id }) => id))
    .toEqual([`${bus.id}/${member.connId}`]));
  expect(container.querySelector('[data-pin-endpoint="u_apb.pwrite"][data-highlighted="true"]')).toBeTruthy();
  expect(container.querySelector('[data-pin-endpoint="TOP:pwrite"][data-highlighted="true"]')).toBeTruthy();
  expect(container.querySelector('[data-id="u_apb"] .ip-card[data-highlighted="true"]')).toBeTruthy();
  expect(container.querySelector('.bus-edge.spotlight-dimmed')).toBeTruthy();
  expect(handle(ipGroup.id)).toBeNull();
  expect(handle(boundaryGroup.id)).toBeNull();
  expect(handle('u_apb.pwrite')).toBeTruthy();
  expect(handle('TOP:pwrite')).toBeTruthy();
  const unrelatedGroup = state.nodes.find(({ kind }) => kind === 'top_inputs')!.busGroups.find(({ label }) => label === 'CLK/RST')!;
  expect(handle(unrelatedGroup.id)).toBeTruthy();
  expect([...container.querySelectorAll<SVGPathElement>('.bus-edge')].every((path) => path.style.strokeDasharray === 'none')).toBe(true);

  fireEvent.keyDown(window, { key: 'Escape' });
  expect(screen.queryByText(label)).toBeNull();
  expect(container.querySelector('.spotlight-match, .spotlight-dimmed')).toBeNull();
  expect(container.querySelector('[data-highlighted="true"]')).toBeNull();
});

it('spotlights every exact net branch, frames the selection, and hands off to Trace', async () => {
  const { container, push } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), true);
  push({ type: 'state', state, bundleBuses: true });
  await waitFor(() => expect(container.querySelector('.bus-edge')).toBeTruthy());
  const transform = () => container.querySelector<HTMLElement>('.react-flow__viewport')!.style.transform;
  const before = transform();
  const matching = state.edges.filter(({ netName }) => netName === 'clk_out').map(({ id }) => id).sort();
  expect(matching.length).toBeGreaterThan(1);
  push({ type: 'viewSymbol', payload: { symbol: 'clk_out', kind: 'net', instanceName: 'u_gpio', portName: 'clk' } });
  expect(screen.getByText('Viewing: u_gpio.clk · clk_out')).toBeTruthy();
  await waitFor(() => expect([...container.querySelectorAll('.bus-edge.spotlight-match')].map(({ id }) => id).sort()).toEqual(matching));
  await waitFor(() => expect(transform()).not.toBe(before));
  fireEvent.click(screen.getByRole('button', { name: 'Trace' }));
  expect(screen.queryByText('Viewing: u_gpio.clk · clk_out')).toBeNull();
  expect(screen.getByRole('button', { name: 'Clear Trace' })).toBeTruthy();
});

it('views an instance and an unconnected top port, and reports a symbol missing from this level', async () => {
  const { container, push } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), true);
  push({ type: 'state', state, bundleBuses: true });
  push({ type: 'viewSymbol', payload: { symbol: 'u_gpio', kind: 'instance' } });
  await waitFor(() => expect(container.querySelector('[data-id="u_gpio"] .ip-card[data-highlighted="true"]')).toBeTruthy());
  expect(container.querySelector('.bus-edge.spotlight-match')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Dismiss signal focus' }));
  expect(screen.queryByText('Viewing: u_gpio')).toBeNull();

  push({ type: 'viewSymbol', payload: { symbol: 'fifo_dout', kind: 'topPort' } });
  await waitFor(() => expect(container.querySelector('[data-pin-endpoint="TOP:fifo_dout"][data-highlighted="true"]')).toBeTruthy());
  push({ type: 'viewSymbol', payload: { symbol: 'no_matching_symbol' } });
  expect(screen.getByText('Signal not found on this canvas: no_matching_symbol')).toBeTruthy();
  expect(container.querySelector('.symbol-focus')).toBeNull();
});

it('tries the requested line index before a partial name match', async () => {
  const { container, push } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), true);
  state.lineIndex.yaml['300'] = ['u_apb'];
  push({ type: 'state', state });
  push({ type: 'viewSymbol', payload: { symbol: 'U_GPIO', line: 300, fileKind: 'yaml', filePath: state.yamlPath } });
  await waitFor(() => expect(container.querySelector('[data-id="u_apb"] .ip-card[data-highlighted="true"]')).toBeTruthy());
  expect(container.querySelector('[data-id="u_gpio"] .ip-card[data-highlighted="true"]')).toBeNull();
  push({ type: 'viewSymbol', payload: { symbol: 'U_GP' } });
  await waitFor(() => expect(container.querySelector('[data-id="u_gpio"] .ip-card[data-highlighted="true"]')).toBeTruthy());
});

it('closes the Views menu and Arch Diff drawer before exiting the overlay and leaving the hierarchy', async () => {
  const { postMessage, push } = connectedCanvas();
  const hierarchy: HierarchyContext = { mode: 'editable', canPromoteEditable: false, breadcrumb: [
    { instance: 'acceptance_top', module: 'acceptance_top' }, { instance: 'u_cluster', module: 'cluster' },
  ] };
  push({ type: 'state', state: acceptanceState([], false, [], hierarchy).state });
  const escape = () => fireEvent.keyDown(window, { key: 'Escape' });
  const views = screen.getByRole('button', { name: 'Views' });
  fireEvent.click(views);
  escape();
  expect(views.getAttribute('aria-expanded')).toBe('false');
  expect(postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'navigateBreadcrumb' }));
  fireEvent.click(views);
  fireEvent.click(screen.getByRole('button', { name: 'Arch Diff (Git)' }));
  push({ type: 'archDiffResult', payload: createPreviewArchDiff() });
  expect(await screen.findByRole('dialog')).toBeTruthy();
  escape();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.getByRole('button', { name: 'Exit Diff' })).toBeTruthy();
  escape();
  expect(screen.queryByRole('button', { name: 'Exit Diff' })).toBeNull();
  expect(postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'navigateBreadcrumb' }));
  escape();
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'navigateBreadcrumb', depth: 0 });
});

it('keeps tape-out IPC actions in the localized Views menu and renders host results', () => {
  const { postMessage, push } = connectedCanvas();
  push({ type: 'state', language: 'zh', state: acceptanceState([], false, []).state });
  const openViews = () => fireEvent.click(screen.getByRole('button', { name: 'IC 视图' }));
  expect(screen.getByRole('button', { name: '✓ 0' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: '运行 Smoke 仿真' })).toBeNull();
  openViews();
  fireEvent.click(screen.getByRole('button', { name: '导出 SDC / UPF' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'exportSdcUpf' });
  push({ type: 'sdcUpfResult', payload: { summary: '约束已导出', issueCount: 1, sdcPath: 'top.sdc', upfPath: 'top.upf' } });
  expect(screen.getByText('top.sdc')).toBeTruthy();
  expect(screen.getByText('top.upf')).toBeTruthy();
  openViews();
  fireEvent.click(screen.getByRole('button', { name: '运行 Smoke 仿真' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'runSmokeSim' });
  expect(screen.getByText('正在运行 Smoke 仿真…')).toBeTruthy();
  const result: SmokeSimResult = { passed: false, exitCode: 1, topModule: 'acceptance_top', cyclesRun: 16,
    clocksDriven: ['clk_in'], resetsDriven: ['arst_n'], outputsChecked: 2, summary: '输出检查失败', stdout: '',
    stderr: '%Error: X on gpio_irq', durationMs: 245 };
  push({ type: 'smokeSimResult', payload: result });
  const dialog = screen.getByRole('dialog', { name: 'Smoke 仿真' });
  for (const text of ['FAIL', '16', 'clk_in', 'arst_n', '245 ms', 'Verilator 日志摘录']) {
    expect(within(dialog).getByText(text)).toBeTruthy();
  }
  expect(dialog.querySelector('details')?.open).toBe(false);
  fireEvent.click(within(dialog).getByText('Verilator 日志摘录'));
  expect(dialog.querySelector('details')?.open).toBe(true);
  expect(within(dialog).getByText('%Error: X on gpio_irq')).toBeTruthy();
  fireEvent.keyDown(dialog, { key: 'Escape' });
  expect(screen.queryByRole('dialog', { name: 'Smoke 仿真' })).toBeNull();
});

it('keeps a surgical project editable and posts the opt-in patch action', () => {
  const { push, postMessage } = connectedCanvas();
  const { state } = acceptanceState([], false, []);
  const source = { ...state, originalRtlPath: '/design/top.sv', partialImport: true, sourceHasChanges: true };
  push({ type: 'state', state: source, mode: 'existing', editMode: 'surgical' });
  expect(screen.getByRole('button', { name: 'Smart Connect' })).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Apply Patch to Original RTL' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'applySurgicalPatch' });
  push({ type: 'state', state: source, mode: 'inspect', editMode: 'readonly', canSaveDraft: false });
  expect(screen.queryByRole('button', { name: 'Smart Connect' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'Apply Patch to Original RTL' })).toBeNull();
});

it('v3.5.1 keeps pointerEvents all on read-only nodes, supports View FSM in context menu, and hides Save As in sub-hierarchy', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const { state } = acceptanceState([], false);
  const ip = state.nodes.find((node) => node.kind === 'ip')!;
  ip.hasChildren = true;
  ip.childCount = 3;
  ip.fsms = [{
    fsmName: 'ctrl_fsm',
    stateVar: 'state_q',
    resetState: 'IDLE',
    sourceFile: '/design/ctrl.v',
    line: 20,
    states: ['IDLE', 'RUN'],
    transitions: [{ src: 'IDLE', dst: 'RUN', condition: 'go', line: 28 }],
    issues: [],
  }];
  push({
    type: 'state',
    state,
    ctx: { sessionId: 's-ro', revision: 1, instancePath: [] },
    mode: 'inspect',
    editMode: 'readonly',
    language: 'zh',
    canSaveDraft: true,
  });

  await waitFor(() => expect(container.querySelectorAll('.react-flow__node').length).toBeGreaterThan(0));
  for (const nodeEl of container.querySelectorAll<HTMLElement>('.react-flow__node')) {
    expect(nodeEl.style.pointerEvents).toBe('all');
  }

  // Right-clicking IP card in read-only inspect mode shows 查看状态机 and opens FsmDrawer
  const ipNodeEl = container.querySelector<HTMLElement>(`.react-flow__node[data-id="${ip.id}"]`)!;
  fireEvent.contextMenu(ipNodeEl, { clientX: 120, clientY: 120 });
  const fsmMenuBtn = await screen.findByRole('button', { name: '查看状态机' });
  fireEvent.click(fsmMenuBtn);
  expect(await screen.findByRole('heading', { name: '状态机 FSM' })).toBeTruthy();

  // Clicking enter button in read-only inspect mode posts drillDown
  fireEvent.click(screen.getByRole('button', { name: '关闭' }));
  fireEvent.click(ipNodeEl.querySelector('.ip-enter')!);
  expect(postMessage).toHaveBeenCalledWith({ type: 'drillDown', instance: ip.id, module: ip.subtitle });

  // Drilled-down readonly_rtl sub-hierarchy hides greyed-out 另存为 .chip.yaml in SmartOpenBar
  push({
    type: 'state',
    state: {
      ...state,
      hierarchyContext: {
        mode: 'readonly_rtl',
        canPromoteEditable: true,
        rtlFile: '/design/ctrl.v',
        breadcrumb: [
          { instance: 'top', module: 'top', sourceFile: '/design/top.v', specPath: '/design/top.chip.yaml' },
          { instance: ip.id, module: ip.subtitle, sourceFile: '/design/ctrl.v', specPath: '' },
        ],
      },
    },
    ctx: { sessionId: 's-ro', revision: 2, instancePath: [ip.id] },
    mode: 'inspect',
    editMode: 'readonly',
    language: 'zh',
    canSaveDraft: false,
  });
  expect(screen.queryByRole('button', { name: '另存为 .chip.yaml' })).toBeNull();
  expect(screen.getByRole('navigation', { name: '画布层级' })).toBeTruthy();
});
