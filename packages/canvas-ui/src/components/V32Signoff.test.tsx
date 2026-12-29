/// <reference types="vite/client" />

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { App } from '../App';
import { HostBridge } from '../bridge';
import { strings } from '../i18n';
import { acceptanceState } from '../preview/fixture';
import { createPreviewHost } from '../preview/host';
import { createPreviewState } from '../standalone/previewState';
import stylesheet from '../styles.css?raw';
import type { CanvasMessage } from '../types';
import { AddressMapDrawer, formatAddress } from './AddressMapDrawer';
import { ClockResetTreeDrawer } from './ClockResetTreeDrawer';
import { DftBroadcastModal } from './DftBroadcastModal';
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
    return this.matches('.react-flow, .react-flow__renderer') ? new DOMRect(0, 0, 1000, 700) : getRect.call(this);
  });
  const windowHost = new EventTarget();
  const postMessage = vi.fn();
  const bridge = new HostBridge(Object.assign(windowHost, { acquireVsCodeApi: () => ({ postMessage }) }) as unknown as Window);
  const push = (data: CanvasMessage) => act(() => windowHost.dispatchEvent(new MessageEvent('message', { data })));
  return { ...render(<App bridge={bridge} />), postMessage, push };
}

it('renders ClockResetTreeDrawer hierarchy, polarity pills, mismatch alert, and click-to-focus IP', () => {
  const { clockResetTrees } = createPreviewState();
  const onFocusIp = vi.fn();
  const onClose = vi.fn();
  render(<ClockResetTreeDrawer report={clockResetTrees} language="en" onFocusIp={onFocusIp} onClose={onClose} />);
  const drawer = screen.getByRole('dialog', { name: 'Clock / Reset Trees' });
  expect(within(drawer).getByRole('tab', { name: 'Clock Tree' }).getAttribute('aria-selected')).toBe('true');
  const apbClock = within(drawer).getByRole('button', { name: 'u_apb.pclk' });
  fireEvent.click(apbClock);
  expect(onFocusIp).toHaveBeenCalledWith('u_apb', 'u_apb.pclk');

  fireEvent.click(within(drawer).getByRole('tab', { name: 'Reset Tree' }));
  const alert = within(drawer).getByRole('alert');
  expect(alert.textContent).toContain('RESET_POLARITY_MISMATCH');
  expect(within(drawer).getAllByText('active_low').length).toBeGreaterThan(0);
  expect(within(drawer).getAllByText('active_high').length).toBeGreaterThan(0);
  fireEvent.click(within(drawer).getByRole('button', { name: 'u_fifo64.rst_n' }));
  expect(onFocusIp).toHaveBeenLastCalledWith('u_fifo64', 'u_fifo64.rst_n');
  fireEvent.keyDown(drawer, { key: 'Escape' });
  expect(onClose).toHaveBeenCalledOnce();
});

it('renders AddressMapDrawer hex table, proportional bar, overlap alerts, and Bus Matrix grid', () => {
  const { addressMap } = createPreviewState();
  expect(formatAddress(0x40000000n)).toBe('0x4000_0000');
  render(<AddressMapDrawer report={addressMap} language="en" onClose={vi.fn()} />);
  const drawer = screen.getByRole('dialog', { name: 'Address Map & Matrix' });
  const alert = within(drawer).getByRole('alert');
  expect(alert.textContent).toContain('ADDR_OVERLAP');
  expect(within(drawer).getByText('0x4000_0000 – 0x4000_0FFF')).toBeTruthy();
  expect(within(drawer).getByText('0x4000_0800 – 0x4000_17FF')).toBeTruthy();
  const overlappingRows = drawer.querySelectorAll('tbody tr[data-overlap="true"]');
  expect(overlappingRows).toHaveLength(2);
  expect(drawer.querySelectorAll('.address-space-track > span[data-overlap="true"]')).toHaveLength(2);

  fireEvent.click(within(drawer).getByRole('tab', { name: 'Bus Matrix' }));
  const matrix = within(drawer).getByRole('table', { name: 'Bus Matrix' });
  expect(within(matrix).getByRole('rowheader', { name: 'u_apb' })).toBeTruthy();
  expect(within(matrix).getByRole('columnheader', { name: 'u_gpio' })).toBeTruthy();
  expect(within(matrix).getByText('APB')).toBeTruthy();
  expect(within(matrix).getByText('SRAM')).toBeTruthy();
});

it('groups DFT pins, uses Tie 值 in Chinese, validates port names, and broadcasts via IPC and standalone host', () => {
  const { dftPins } = createPreviewState();
  const onBroadcast = vi.fn();
  render(<DftBroadcastModal pins={dftPins} language="zh" onClose={vi.fn()} onBroadcast={onBroadcast} />);
  const dialog = screen.getByRole('dialog', { name: 'DFT 广播' });
  expect(dialog.textContent).not.toContain('\u7ed1值');
  fireEvent.click(within(dialog).getByRole('button', { name: /^scan_en/ }));
  expect(within(dialog).getByText("Tie 值 1'b0")).toBeTruthy();
  const input = within(dialog).getByRole('textbox', { name: '顶层端口名称' });
  fireEvent.change(input, { target: { value: '123bad' } });
  expect(within(dialog).getByRole('alert').textContent).toContain('Verilog');
  const submit = within(dialog).getByRole('button', { name: '广播' }) as HTMLButtonElement;
  expect(submit.disabled).toBe(true);
  fireEvent.change(input, { target: { value: 'chip_scan_en' } });
  const checkboxes = within(dialog).getAllByRole('checkbox');
  fireEvent.click(checkboxes[1]);
  fireEvent.click(submit);
  expect(onBroadcast).toHaveBeenCalledWith({
    signalKind: 'scan_en', topPortName: 'chip_scan_en',
    targets: ['u_fifo64.scan_en', 'u_cdc_fifo.scan_en'],
  });

  const messages: CanvasMessage[] = [];
  const host = createPreviewHost((message) => messages.push(message));
  host.receive({ type: 'ready', api: 1 });
  const before = [...messages].reverse().find((m) => m.type === 'state')!;
  expect(before.type === 'state' && before.state.dftPins?.length).toBeGreaterThan(0);
  host.receive({ type: 'broadcastDft', payload: { signalKind: 'scan_en', topPortName: 'chip_scan_en', targets: ['u_apb.scan_en', 'u_fifo64.scan_en'] } });
  const after = [...messages].reverse().find((m) => m.type === 'state')!;
  expect(after.type).toBe('state');
  if (after.type === 'state') {
    expect(after.state.edges.some((edge) => edge.sourceEndpoint === 'TOP:chip_scan_en' && edge.targetEndpoint === 'u_apb.scan_en')).toBe(true);
    expect(after.state.dftPins?.find((p) => p.endpoint === 'u_apb.scan_en')?.connected).toBe(true);
    expect(after.state.dftPins?.find((p) => p.endpoint === 'u_fifo64.scan_en')?.tieOff).toBeNull();
  }
});

it('supports 4-mode color overlay with Power Domains, solid badges, Views dropdown, and all v3.2 visual invariants', async () => {
  const { container, push, postMessage } = connectedCanvas();
  const preview = createPreviewState();
  const { state } = acceptanceState(preview.connections, false, preview.nodes);
  Object.assign(state, {
    clockResetTrees: preview.clockResetTrees,
    addressMap: preview.addressMap,
    powerSummary: preview.powerSummary,
    dftPins: preview.dftPins,
  });
  push({ type: 'state', state, theme: 'light', bundleBuses: false });
  await screen.findByText('CDC ✓ · async_fifo', undefined, { timeout: 5000 });

  const switcher = screen.getByRole('group', { name: 'Wire color' });
  expect(within(switcher).getAllByRole('button').map((btn) => btn.textContent)).toEqual(['Signal', 'Clk', 'Rst', 'Pwr']);
  const viewsBtn = screen.getByRole('button', { name: /Views/ });
  expect(viewsBtn.getAttribute('aria-expanded')).toBe('false');
  expect(screen.queryByRole('button', { name: 'Clock / Reset Trees' })).toBeNull();

  for (const modeName of ['Semantic', 'Clock', 'Reset', 'Power']) {
    fireEvent.click(within(switcher).getByRole('button', { name: modeName }));
    for (const path of container.querySelectorAll<SVGPathElement>('.bus-edge, .cdc-halo, .rdc-halo, .signal-swatch')) {
      expect(path.getAttribute('stroke-dasharray') ?? path.style.strokeDasharray).toBe('none');
    }
  }

  const powerLegend = screen.getByRole('region', { name: 'Power Domains' });
  expect(within(powerLegend).getByRole('button', { name: /PD_CORE · 0\.75V/ })).toBeTruthy();
  expect(within(powerLegend).getByRole('button', { name: /PD_AON · 0\.85V/ })).toBeTruthy();
  expect(within(powerLegend).getByText(/2 unprotected crossings/)).toBeTruthy();
  expect(screen.getByText('⚠ ISO+LS · PD_CORE → PD_IO')).toBeTruthy();
  expect(screen.getByText('⚠ ISO · PD_CORE → PD_IO')).toBeTruthy();
  expect(screen.getByText('ISO+LS ✓')).toBeTruthy();
  expect(screen.getAllByText('PD_CORE').length).toBeGreaterThan(0);

  fireEvent.click(within(powerLegend).getByRole('button', { name: /PD_AON · 0\.85V/ }));
  expect(container.querySelector('.ip-card[data-power-match="true"]')).toBeTruthy();
  expect(container.querySelector('.ip-card[data-power-match="false"]')).toBeTruthy();
  fireEvent.click(within(powerLegend).getByRole('button', { name: 'All' }));

  fireEvent.click(screen.getByRole('button', { name: 'Export SVG' }));
  await waitFor(() => expect(postMessage).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'exportDiagram' })));
  const svgContent = postMessage.mock.lastCall![0].content as string;
  expect(svgContent).toContain('Power Domains');
  expect(svgContent).not.toContain('stroke-dasharray');

  for (const row of container.querySelectorAll('.group-row[data-expanded="true"]')) {
    expect(row.querySelector('.react-flow__handle:not(.proxy-socket)')).toBeNull();
  }

  fireEvent.click(viewsBtn);
  fireEvent.click(screen.getByRole('button', { name: 'Clock / Reset Trees' }));
  const treeDrawer = await screen.findByRole('dialog', { name: 'Clock / Reset Trees' });
  fireEvent.click(within(treeDrawer).getByRole('button', { name: 'u_apb.pclk' }));
  expect(container.querySelector('.react-flow__node[data-id="u_apb"] .ip-card')?.getAttribute('data-selected')).toBe('true');

  fireEvent.click(viewsBtn);
  fireEvent.click(screen.getByRole('button', { name: 'Address Map & Matrix' }));
  expect(await screen.findByRole('dialog', { name: 'Address Map & Matrix' })).toBeTruthy();

  fireEvent.click(viewsBtn);
  fireEvent.click(screen.getByRole('button', { name: 'DFT Broadcast' }));
  const dftModal = await screen.findByRole('dialog', { name: 'DFT Broadcast' });
  fireEvent.click(within(dftModal).getByRole('button', { name: 'Broadcast' }));
  expect(postMessage).toHaveBeenLastCalledWith({ type: 'broadcastDft', payload: expect.objectContaining({ signalKind: 'mbist_en' }) });
});

it('keeps TopToolbar on one horizontal row in EN and ZH and keeps Tie 值 terminology', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(1344);
  for (const lang of ['en', 'zh'] as const) {
    cleanup();
    const onOpenView = vi.fn();
    const { container } = render(<TopToolbar language={lang} colorMode="power" onColorMode={vi.fn()} onOpenView={onOpenView}
      theme="light" folded={false} running={false} searchOpen={false} minimapOpen={false} canExport
      onSmartConnect={vi.fn()} onFold={vi.fn()} onLayout={vi.fn()} onSearch={vi.fn()} onSyncDiff={vi.fn()}
      onMinimap={vi.fn()} onExport={vi.fn()} onExportReviewPack={vi.fn()} onVerilator={vi.fn()}
      onLanguage={vi.fn()} onTheme={vi.fn()} onOpenYaml={vi.fn()} onExportSdcUpf={vi.fn()} onRunSmokeSim={vi.fn()} />);
    expect(container.querySelector('.toolbar-more')).toBeNull();
    expect(container.querySelectorAll('.toolbar-views-trigger')).toHaveLength(1);
    const trigger = screen.getByRole('button', { name: lang === 'zh' ? /IC 视图/ : /Views/ });
    fireEvent.click(trigger);
    expect(container.querySelectorAll('.toolbar-views .toolbar-more-items button')).toHaveLength(7);
  }
  expect(stylesheet).toMatch(/\.canvas-toolbar\s*\{[^}]*flex-wrap:\s*nowrap/);
  expect([...stylesheet.matchAll(/stroke-dasharray:\s*([^;]+);/g)].map((m) => m[1])).toEqual(['none', 'none']);
  expect(JSON.stringify(strings('zh'))).not.toContain('\u7ed1值');
});
