/// <reference types="vite/client" />

import { Position, ReactFlowProvider, type EdgeProps } from '@xyflow/react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import pkg from '../../package.json';
import { App } from '../App';
import { HostBridge } from '../bridge';
import { applyPortOrder, reorderNodePorts } from '../graph';
import { strings } from '../i18n';
import { acceptanceEdges, acceptanceNodes, acceptanceState } from '../preview/fixture';
import { createPreviewHost } from '../preview/host';
import { createPreviewArchDiff, createPreviewState, previewGitRefs } from '../standalone/previewState';
import stylesheet from '../styles.css?raw';
import type { CanvasMessage } from '../types';
import { AlignBar, computeAlignedPositions } from './AlignBar';
import { ArchDiffDrawer } from './ArchDiffDrawer';
import { buildOrthogonalWaypointRoute, BusEdge, type BusFlowEdge } from './BusEdge';
import { TopToolbar } from './TopToolbar';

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
    if (this.matches('.react-flow, .react-flow__renderer')) return new DOMRect(0, 0, 1200, 800);
    if (this.matches('.ip-card')) return new DOMRect(10, 10, 254, 200);
    if (this.matches('.ip-header')) return new DOMRect(10, 10, 254, 59);
    if (this.matches('.group-row, .pin-row')) return new DOMRect(10, 70, 254, 28);
    if (this.matches('.pin-name, .group-reveal strong, .ip-heading-text strong')) return new DOMRect(20, 74, 120, 16);
    return getRect.call(this);
  });
  const windowHost = new EventTarget();
  const postMessage = vi.fn();
  const bridge = new HostBridge(Object.assign(windowHost, { acquireVsCodeApi: () => ({ postMessage }) }) as unknown as Window);
  const push = (data: CanvasMessage) => act(() => windowHost.dispatchEvent(new MessageEvent('message', { data })));
  return { ...render(<App bridge={bridge} />), postMessage, push };
}

it('reorders IP bus groups and standalone pins via portOrder, persists via saveLayout, and keeps SVG export in sync', async () => {
  expect(pkg.version).toBe('3.5.1');
  const gpio = acceptanceNodes().find((n) => n.id === 'u_gpio')!;
  const initialIds = gpio.busGroups.map((g) => g.id);
  expect(initialIds).toEqual(['u_gpio::bus:0', 'u_gpio::bus:1', 'u_gpio.irq_enable', 'u_gpio.gpio_irq']);

  const movedUp = reorderNodePorts(gpio, undefined, 'u_gpio.gpio_irq', 'up');
  const reordered = applyPortOrder(gpio, movedUp);
  expect(reordered.busGroups.map((g) => g.id)).toEqual(['u_gpio::bus:0', 'u_gpio::bus:1', 'u_gpio.gpio_irq', 'u_gpio.irq_enable']);

  const { container, push, postMessage } = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), true);
  push({ type: 'state', state, theme: 'light', bundleBuses: true });
  await screen.findByText('u_gpio', undefined, { timeout: 5000 });

  const gpioCard = container.querySelector<HTMLElement>('.react-flow__node[data-id="u_gpio"] .ip-card')!;
  const moveUpBtn = within(gpioCard).getByRole('button', { name: 'Move gpio_irq up' });
  fireEvent.click(moveUpBtn);

  expect(postMessage).toHaveBeenCalledWith(expect.objectContaining({
    type: 'saveLayout',
    portOrder: expect.objectContaining({
      u_gpio: expect.arrayContaining(['u_gpio.gpio_irq', 'u_gpio.irq_enable']),
    }),
  }));
  const sentOrder = postMessage.mock.calls.find(([m]) => m.type === 'saveLayout')![0].portOrder.u_gpio as string[];
  expect(sentOrder.indexOf('u_gpio.gpio_irq')).toBeLessThan(sentOrder.indexOf('u_gpio.irq_enable'));

  const pinNames = [...gpioCard.querySelectorAll('.pin-row .pin-name')].map((el) => el.textContent);
  expect(pinNames.indexOf('gpio_irq')).toBeLessThan(pinNames.indexOf('irq_enable'));

  fireEvent.click(screen.getByRole('button', { name: 'Export SVG' }));
  await waitFor(() => expect(postMessage).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'exportDiagram' })));
  const svg = postMessage.mock.lastCall![0].content as string;
  expect(svg).not.toContain('stroke-dasharray');
  expect(svg.indexOf('gpio_irq')).toBeLessThan(svg.indexOf('irq_enable'));

  for (const row of container.querySelectorAll('.group-row[data-expanded="true"]')) {
    expect(row.querySelector('.react-flow__handle:not(.proxy-socket)')).toBeNull();
  }
});

it('routes custom wire waypoints orthogonally with zero dashes, supports handle drag and EdgeActionMenu reset', async () => {
  const poly = buildOrthogonalWaypointRoute({ x: 0, y: 50 }, { x: 240, y: 140 }, Position.Right, Position.Left, [{ x: 120, y: 20 }]);
  expect(poly.length).toBeGreaterThanOrEqual(4);
  for (let i = 1; i < poly.length; i++) {
    expect(poly[i].x === poly[i - 1].x || poly[i].y === poly[i - 1].y).toBe(true);
  }
  expect(poly).toContainEqual({ x: 120, y: 20 });

  const wire = acceptanceEdges()[0];
  const onUpdateWaypoints = vi.fn();
  const baseProps: EdgeProps<BusFlowEdge> = {
    id: wire.id, source: wire.sourceNode, target: wire.targetNode,
    sourceX: 0, sourceY: 40, targetX: 200, targetY: 40,
    sourcePosition: Position.Right, targetPosition: Position.Left,
    selected: true,
    data: { wire, protocol: 'CLOCK', active: false, markerPrefix: 'v33', waypoints: [{ x: 100, y: 10 }], onUpdateWaypoints },
  };
  const { container } = render(
    <ReactFlowProvider>
      <div className="react-flow__edgelabel-renderer" />
      <svg><BusEdge {...baseProps} /></svg>
    </ReactFlowProvider>,
  );
  const edgePath = container.querySelector<SVGPathElement>('.bus-edge')!;
  expect(edgePath.style.strokeDasharray).toBe('none');
  expect(edgePath.getAttribute('stroke-dasharray')).toBeNull();

  // Integration with App: waypoint drag persists edgeWaypoints via saveLayout and Reset Route clears it
  cleanup();
  const canvas = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), false);
  const targetWire = state.edges[0];
  state.edgeWaypoints = { [targetWire.id]: [{ x: 160, y: 30 }] };
  canvas.push({ type: 'state', state, theme: 'light', bundleBuses: false });
  await screen.findByText('u_apb', undefined, { timeout: 5000 });

  const edgeEl = await waitFor(() => {
    const found = canvas.container.querySelector<HTMLElement>(`.react-flow__edge[data-id="${targetWire.id}"]`);
    expect(found).toBeTruthy();
    return found!;
  });
  fireEvent.click(edgeEl, { clientX: 200, clientY: 160 });

  const handle = canvas.container.querySelector<HTMLButtonElement>(`.edge-waypoint-handle[data-edge-id="${targetWire.id}"]`)!;
  expect(handle).toBeTruthy();
  fireEvent.pointerDown(handle, { clientX: 160, clientY: 30 });
  fireEvent.pointerMove(window, { clientX: 185, clientY: 55 });
  fireEvent.pointerUp(window, { clientX: 185, clientY: 55 });
  expect(canvas.postMessage).toHaveBeenCalledWith(expect.objectContaining({
    type: 'saveLayout',
    edgeWaypoints: { [targetWire.id]: [{ x: 185, y: 55 }] },
  }));

  fireEvent.click(edgeEl, { clientX: 200, clientY: 160 });
  const menu = await screen.findByRole('dialog', { name: targetWire.netName });
  fireEvent.click(within(menu).getByRole('button', { name: 'Reset Route' }));
  expect(canvas.postMessage).toHaveBeenLastCalledWith(expect.objectContaining({
    type: 'saveLayout',
    edgeWaypoints: {},
  }));

  for (const path of canvas.container.querySelectorAll<SVGPathElement>('.bus-edge')) {
    expect(path.style.strokeDasharray).toBe('none');
    expect(path.getAttribute('stroke-dasharray')).toBeNull();
  }
});

it('computes batch align & distribute math and emits saveLayout from AlignBar', async () => {
  const boxes = [
    { id: 'a', x: 100, y: 40, width: 254, height: 100 },
    { id: 'b', x: 300, y: 120, width: 254, height: 200 },
    { id: 'c', x: 700, y: 500, width: 254, height: 100 },
  ];
  expect(computeAlignedPositions(boxes, 'left')).toEqual({
    a: { x: 100, y: 40 }, b: { x: 100, y: 120 }, c: { x: 100, y: 500 },
  });
  expect(computeAlignedPositions(boxes, 'center')).toEqual({
    a: { x: 400, y: 40 }, b: { x: 400, y: 120 }, c: { x: 400, y: 500 },
  });
  expect(computeAlignedPositions(boxes, 'top')).toEqual({
    a: { x: 100, y: 40 }, b: { x: 300, y: 40 }, c: { x: 700, y: 40 },
  });
  expect(computeAlignedPositions(boxes, 'distributeH')).toEqual({
    a: { x: 100, y: 40 }, b: { x: 400, y: 120 }, c: { x: 700, y: 500 },
  });
  expect(computeAlignedPositions(boxes, 'distributeV')).toEqual({
    a: { x: 100, y: 40 }, b: { x: 300, y: 220 }, c: { x: 700, y: 500 },
  });

  const onAction = vi.fn();
  const { rerender } = render(<AlignBar count={1} language="en" onAction={onAction} />);
  expect(screen.queryByRole('toolbar', { name: 'Align & Distribute' })).toBeNull();

  rerender(<AlignBar count={2} language="en" onAction={onAction} />);
  const bar2 = screen.getByRole('toolbar', { name: 'Align & Distribute' });
  expect(within(bar2).getByRole('button', { name: /Align Left/ })).toBeTruthy();
  expect(within(bar2).queryByRole('button', { name: /Distribute H/ })).toBeNull();

  rerender(<AlignBar count={3} language="zh" onAction={onAction} />);
  const bar3 = screen.getByRole('toolbar', { name: '批量对齐与均分' });
  fireEvent.click(within(bar3).getByRole('button', { name: /水平均分/ }));
  expect(onAction).toHaveBeenCalledWith('distributeH');
  cleanup();

  const canvas = connectedCanvas();
  const { state } = acceptanceState(acceptanceEdges(), true);
  state.savedPositions = { u_apb: { x: 120, y: 40 }, u_fifo: { x: 360, y: 180 }, u_gpio: { x: 640, y: 300 } };
  canvas.push({ type: 'state', state, theme: 'light', bundleBuses: true });
  await screen.findByText('u_apb');

  const header = (id: string) => canvas.container.querySelector<HTMLElement>(`.react-flow__node[data-id="${id}"] .ip-header`)!;
  fireEvent.click(header('u_apb'));
  fireEvent.keyDown(window, { key: 'Control', ctrlKey: true });
  fireEvent.click(header('u_fifo'), { ctrlKey: true });
  fireEvent.click(header('u_gpio'), { ctrlKey: true });
  fireEvent.keyUp(window, { key: 'Control' });

  const toolbar = await screen.findByRole('toolbar', { name: 'Align & Distribute' });
  fireEvent.click(within(toolbar).getByRole('button', { name: /Align Left/ }));
  expect(canvas.postMessage).toHaveBeenLastCalledWith({
    type: 'saveLayout',
    positions: {
      u_apb: { x: 120, y: 40 },
      u_fifo: { x: 120, y: 180 },
      u_gpio: { x: 120, y: 300 },
    },
  });
});

it('opens ArchDiffDrawer from Views menu, overlays solid-wire Added/Removed/Modified diff, and exits cleanly', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const preview = createPreviewState();
  const { state } = acceptanceState(preview.connections, false, preview.nodes);
  state.gitRefs = previewGitRefs;
  push({ type: 'state', state, theme: 'light', bundleBuses: false });
  await screen.findByText('u_cdc_fifo');

  const viewsBtn = screen.getByRole('button', { name: /Views/ });
  fireEvent.click(viewsBtn);
  fireEvent.click(screen.getByRole('button', { name: 'Arch Diff (Git)' }));

  const drawer = await screen.findByRole('dialog', { name: 'Git Architecture Diff' });
  const select = within(drawer).getByRole('combobox', { name: 'Base Git Ref' });
  fireEvent.change(select, { target: { value: 'HEAD~1' } });
  fireEvent.click(within(drawer).getByRole('button', { name: 'Compare' }));
  expect(postMessage).toHaveBeenCalledWith({ type: 'computeArchDiff', payload: { gitRef: 'HEAD~1' } });

  const previewDiff = createPreviewArchDiff('HEAD~1');
  push({ type: 'archDiffResult', payload: previewDiff });

  expect(within(drawer).getByText('+1 IP')).toBeTruthy();
  expect(within(drawer).getByText('-1 IP')).toBeTruthy();
  expect(within(drawer).getByText('~3 Net')).toBeTruthy();
  expect(within(drawer).getByText('CDC ✓ 1 Resolved')).toBeTruthy();
  expect(within(drawer).getByText('⚠ 1 New CDC')).toBeTruthy();

  await waitFor(() => {
    expect(container.querySelector('.react-flow__node[data-id="u_cdc_fifo"] .ip-card')?.getAttribute('data-diff-status')).toBe('added');
    expect(container.querySelector('.react-flow__node[data-id="u_apb"] .ip-card')?.getAttribute('data-diff-status')).toBe('modified');
    expect(container.querySelector('.react-flow__node[data-id="u_legacy_uart"] .ip-card')?.getAttribute('data-diff-status')).toBe('removed');
  });

  expect(container.querySelector('.diff-wire.diff-added')).toBeTruthy();
  expect(container.querySelector('.diff-wire.diff-modified')).toBeTruthy();
  expect(container.querySelector('.diff-wire.diff-removed')).toBeTruthy();
  expect(container.querySelector('.edge-badge.diff-badge[data-diff="added"]')?.textContent).toBe('NEW');
  expect(container.querySelector('.edge-badge.diff-badge[data-diff="modified"]')?.textContent).toBe('MOD');
  expect(container.querySelector('.edge-badge.diff-badge[data-diff="removed"]')?.textContent).toBe('DEL');

  for (const path of container.querySelectorAll<SVGPathElement>('.bus-edge, .diff-wire')) {
    expect(path.style.strokeDasharray).toBe('none');
    expect(path.getAttribute('stroke-dasharray')).toBeNull();
  }

  fireEvent.click(screen.getByRole('button', { name: 'Export SVG' }));
  await waitFor(() => expect(postMessage).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'exportDiagram' })));
  expect(postMessage.mock.lastCall![0].content as string).not.toContain('stroke-dasharray');

  fireEvent.click(within(drawer).getByRole('button', { name: 'Exit Diff' }));
  expect(screen.queryByRole('dialog', { name: 'Git Architecture Diff' })).toBeNull();
  expect(container.querySelector('[data-diff-status]')).toBeNull();
  expect(container.querySelector('.diff-wire')).toBeNull();
  expect(container.querySelector('.react-flow__node[data-id="u_legacy_uart"]')).toBeNull();
});

it('normalizes snake_case archDiffResult in bridge, supports standalone preview host, and upholds single-row toolbar & Tie 值 invariants', () => {
  const hostEventTarget = new EventTarget();
  const bridge = new HostBridge(Object.assign(hostEventTarget, { acquireVsCodeApi: () => ({ postMessage: vi.fn() }) }) as unknown as Window);
  const received: CanvasMessage[] = [];
  bridge.subscribe((msg) => received.push(msg));
  hostEventTarget.dispatchEvent(new MessageEvent('message', {
    data: {
      type: 'archDiffResult',
      payload: {
        diff: {
          base_label: 'HEAD~2',
          head_label: 'Working',
          instance_diffs: [{ instance_name: 'u_dma', status: 'added', module: 'dma_ctrl' }],
          net_diffs: [{ net_name: 'dma_req', edge_id: 'e_dma', status: 'removed' }],
          top_port_diffs: [],
          tie_off_diffs: [{ endpoint: 'u_dma.scan_en', status: 'modified', old_value: null, new_value: "1'b0" }],
          crossing_diffs: [{ kind: 'cdc', net_name: 'dma_req', status: 'resolved' }],
          node_statuses: { u_dma: 'added' },
          edge_statuses: { e_dma: 'removed' },
          summary: { added_instances: 1, removed_instances: 0, modified_instances: 0, added_nets: 0, removed_nets: 1, modified_nets: 0, resolved_crossings: 1, new_crossings: 0 },
        },
        git_refs: [{ ref: 'HEAD~2', label: 'HEAD~2 · DMA' }],
      },
    },
  }));
  expect(received.at(-1)).toMatchObject({
    type: 'archDiffResult',
    payload: {
      gitRefs: [{ ref: 'HEAD~2', label: 'HEAD~2 · DMA' }],
      diff: {
        baseLabel: 'HEAD~2',
        headLabel: 'Working',
        nodeStatuses: { u_dma: 'added' },
        edgeStatuses: { e_dma: 'removed' },
        summary: expect.objectContaining({ addedInstances: 1, removedNets: 1, resolvedCrossings: 1 }),
      },
    },
  });

  const messages: CanvasMessage[] = [];
  const host = createPreviewHost((msg) => messages.push(msg));
  host.receive({ type: 'ready', api: 1 });
  host.receive({ type: 'saveLayout', positions: {}, portOrder: { u_gpio: ['u_gpio.gpio_irq'] }, edgeWaypoints: { demo_planned: [{ x: 50, y: 60 }] } });
  const updated = [...messages].reverse().find((m) => m.type === 'state');
  expect(updated?.type === 'state' && updated.state.portOrder?.u_gpio).toEqual(['u_gpio.gpio_irq']);
  expect(updated?.type === 'state' && updated.state.edgeWaypoints?.demo_planned).toEqual([{ x: 50, y: 60 }]);
  host.receive({ type: 'computeArchDiff', payload: { gitRef: 'HEAD~1' } });
  expect(messages.at(-1)).toMatchObject({ type: 'archDiffResult', payload: { diff: { baseLabel: 'HEAD~1' } } });

  const { diff, gitRefs } = createPreviewArchDiff('HEAD~1');
  render(<ArchDiffDrawer language="zh" diff={diff} gitRefs={gitRefs} selectedRef="HEAD~1"
    onSelectRef={vi.fn()} onCompare={vi.fn()} onExitDiff={vi.fn()} onFocusNode={vi.fn()} onFocusEdge={vi.fn()} onClose={vi.fn()} />);
  const zhDrawer = screen.getByRole('dialog', { name: 'Git 架构对比' });
  expect(zhDrawer.textContent).toContain('Tie 值变更');
  expect(zhDrawer.textContent).not.toContain('\u7ed1值');
  cleanup();

  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(1600);
  for (const lang of ['en', 'zh'] as const) {
    cleanup();
    const { container } = render(<TopToolbar language={lang} colorMode="semantic" onColorMode={vi.fn()} onOpenView={vi.fn()}
      theme="dark" folded running={false} searchOpen={false} minimapOpen={false} canExport
      onSmartConnect={vi.fn()} onFold={vi.fn()} onLayout={vi.fn()} onSearch={vi.fn()} onSyncDiff={vi.fn()}
      onMinimap={vi.fn()} onExport={vi.fn()} onExportReviewPack={vi.fn()} onVerilator={vi.fn()}
      onLanguage={vi.fn()} onTheme={vi.fn()} onOpenYaml={vi.fn()} />);
    expect(container.querySelector('.toolbar-more')).toBeNull();
    expect(container.querySelectorAll('.toolbar-views-trigger')).toHaveLength(1);
    expect(screen.queryByRole('button', { name: /Arch Diff|架构对比/ })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: lang === 'zh' ? /IC 视图/ : /Views/ }));
    expect(screen.getByRole('button', { name: lang === 'zh' ? '架构对比 (Git Diff)' : 'Arch Diff (Git)' })).toBeTruthy();
  }
  expect(stylesheet).toMatch(/\.canvas-toolbar\s*\{[^}]*flex-wrap:\s*nowrap/);
  expect([...stylesheet.matchAll(/stroke-dasharray:\s*([^;]+);/g)].map((m) => m[1])).toEqual(['none', 'none']);
  expect(JSON.stringify(strings('zh'))).not.toContain('\u7ed1值');
});
