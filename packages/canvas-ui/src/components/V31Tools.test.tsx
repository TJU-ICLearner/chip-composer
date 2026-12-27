import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { acceptanceEdges } from '../preview/fixture';
import { BitSliceModal } from './BitSliceModal';
import { CrossTraceDrawer } from './CrossTraceDrawer';
import { SyncInsertPopover } from './SyncInsertPopover';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it.each([
  ['cdc', 1, '2-FF 同步器', '2ff_sync'],
  ['cdc', 16, '异步 FIFO', 'async_fifo'],
  ['rdc', 1, '复位同步器', 'reset_sync'],
] as const)('offers all sync kinds and recommends one for %s width %i', (crossing, width, selection, kind) => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
  const wire = { ...acceptanceEdges()[0], sourceWidth: width, targetWidth: width };
  const onInsert = vi.fn();
  const onClose = vi.fn();
  render(<SyncInsertPopover wire={wire} crossing={crossing} language="zh" x={100} y={50} onInsert={onInsert} onClose={onClose} />);
  const popover = screen.getByRole('dialog', { name: '一键插入同步器' });
  expect(within(popover).getAllByRole('button')).toHaveLength(5);
  expect(within(popover).getByText('握手同步器')).toBeTruthy();
  const recommended = within(popover).getByText('推荐').closest('button')!;
  expect(recommended.textContent).toContain(selection);
  fireEvent.click(recommended);
  expect(onInsert).toHaveBeenCalledWith(kind);
  fireEvent.keyDown(popover, { key: 'Escape' });
  expect(onClose).toHaveBeenCalledOnce();
});

it('shows mapped ranges, gaps and overlap, and blocks width and destination conflicts', () => {
  const editable = { ...acceptanceEdges()[0], netName: 'samples', sourceEndpoint: 'ip.data', targetEndpoint: 'sink.data',
    srcSlice: '[3:0]', dstSlice: '[3:0]' };
  const other = { ...editable, connIds: ['other'], sourceEndpoint: 'ip.other', dstSlice: '[7:4]' };
  const fanout = { ...editable, connIds: ['fanout'], targetEndpoint: 'another.data', srcSlice: '[9:6]' };
  const source = { endpoint: 'ip.data', width: 16, range: '[15:0]', tieOff: '' };
  const destination = { endpoint: 'sink.data', width: 16, range: '[15:0]', tieOff: '' };
  const onApply = vi.fn();
  render(<BitSliceModal prompt={{ source: source.endpoint, destination: destination.endpoint, wire: editable }}
    sources={[source]} destinations={[destination]} wires={[editable, other, fanout]} language="en" onApply={onApply} onClose={vi.fn()} />);
  const apply = screen.getByRole('button', { name: 'Apply' }) as HTMLButtonElement;
  const sourceEditor = screen.getByRole('textbox', { name: /Source Slice/ });
  const destEditor = screen.getByRole('textbox', { name: /Destination Slice/ });
  expect(screen.getAllByRole('img', { name: '[3:0] · Mapped' })).toHaveLength(1);
  expect(screen.getAllByRole('img', { name: /Unmapped/ }).length).toBeGreaterThan(0);
  expect(apply.disabled).toBe(false);
  fireEvent.change(sourceEditor, { target: { value: '[9:5]' } });
  expect(screen.getByText('Slice widths differ (5 → 4 bits).')).toBeTruthy();
  expect(screen.getByRole('img', { name: '[9:6] · Overlap' })).toBeTruthy();
  expect(apply.disabled).toBe(true);
  fireEvent.change(sourceEditor, { target: { value: '[9:6]' } });
  fireEvent.change(destEditor, { target: { value: '[6:3]' } });
  expect(screen.getByText('Destination slice overlaps an existing driver.')).toBeTruthy();
  expect(screen.getByRole('img', { name: '[6:4] · Overlap' })).toBeTruthy();
  expect(apply.disabled).toBe(true);
  fireEvent.change(destEditor, { target: { value: '[11:8]' } });
  expect(screen.getByText('Some source bits feed more than one connection.')).toBeTruthy();
  fireEvent.click(apply);
  expect(onApply).toHaveBeenCalledWith({ netName: 'samples', srcEndpoint: 'ip.data', dstEndpoint: 'sink.data',
    srcSlice: '[9:6]', dstSlice: '[11:8]', originalConnId: editable.connIds[0], replaceExisting: true });
  fireEvent.change(destEditor, { target: { value: '[16:13]' } });
  expect(screen.getByText('Use [MSB:LSB] or [bit] within the pin range.')).toBeTruthy();
  expect(apply.disabled).toBe(true);
});

it('loads and groups trace hops by direction and hierarchy, and jumps to the selected hop', () => {
  const origin = { endpoint: 'u_dma.data', levelPath: [], clockDomain: 'clk_bus' };
  const hop = { endpoint: 'u_engine.data', levelPath: ['u_dma'], clockDomain: 'clk_core',
    source: { file: 'rtl' as const, path: 'dma.sv', line: 18 } };
  const onJump = vi.fn();
  const onClose = vi.fn();
  const { rerender } = render(<CrossTraceDrawer endpointOrNet={origin.endpoint} language="en" onJump={onJump} onClose={onClose} />);
  expect(screen.getByRole('status').textContent).toBe('Tracing through the hierarchy…');
  rerender(<CrossTraceDrawer endpointOrNet={origin.endpoint} language="en" onJump={onJump} onClose={onClose}
    trace={{ origin, levelPath: [], fanin: [hop], fanout: [{ endpoint: 'TOP:data', levelPath: [] }] }} />);
  const fanin = screen.getByRole('region', { name: '← Fanin' });
  expect(within(fanin).getByText('root / u_dma')).toBeTruthy();
  const button = within(fanin).getByRole('button', { name: /u_engine.data.*clk_core/ });
  fireEvent.click(button);
  expect(onJump).toHaveBeenCalledWith(hop);
  fireEvent.keyDown(button, { key: 'Escape' });
  expect(onClose).toHaveBeenCalledOnce();
});

it('inserts the selected member of a folded crossing bundle', () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
  const first = { ...acceptanceEdges()[0], connId: 'a', netName: 'first', targetEndpoint: 'target.first', signalKind: 'signal' as const,
    sourceWidth: 1, targetWidth: 1, invert: false };
  const second = { ...first, connId: 'b', netName: 'second', targetEndpoint: 'target.second', sourceWidth: 8, targetWidth: 8 };
  const onInsert = vi.fn();
  render(<SyncInsertPopover wire={{ ...first, isBus: true, members: [first, second] }} crossing="cdc"
    language="en" x={10} y={10} onInsert={onInsert} onClose={vi.fn()} />);
  fireEvent.change(screen.getByRole('combobox', { name: 'Destination pin' }), { target: { value: 'b' } });
  fireEvent.click(screen.getByRole('button', { name: /Async FIFO.*Recommended/ }));
  expect(onInsert).toHaveBeenCalledWith('async_fifo', { netName: 'second', dstEndpoint: 'target.second' });
});
