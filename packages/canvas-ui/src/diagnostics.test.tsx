import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { DiagnosticsDrawer, DiagnosticsPill } from './components/DiagnosticsDrawer';
import { collectDiagnostics } from './diagnostics';
import { acceptanceEdges, acceptanceState } from './preview/fixture';

afterEach(cleanup);

it('counts a DRC crossing once, includes signoff issues, and jumps to the exact source', () => {
  const { state } = acceptanceState(acceptanceEdges(), false);
  const edge = state.edges.find(({ isBus }) => !isBus)!;
  edge.cdcCrossing = { sourceDomain: 'a', targetDomain: 'b' };
  edge.cdcClassification = 'unplanned';
  edge.rdcCrossing = { srcResetDomain: 'r1', dstResetDomain: 'r2', classification: 'unplanned' } as typeof edge.rdcCrossing;
  state.edges = [edge];
  state.nodes = [];
  state.ioPadRing = undefined;
  state.drcFindings = [];
  state.drcIssues = [
    { code: 'CDC_CROSSING', severity: 'error', message: 'Unsafe CDC', endpoint: edge.targetEndpoint + '[0]',
      net: edge.netName, rtlFile: 'top.sv', rtlLine: 62 },
    { code: 'RDC_CROSSING', severity: 'warning', message: 'Unsafe reset crossing', endpoint: edge.targetEndpoint,
      net: edge.netName },
  ];
  state.clockResetTrees = { clockTrees: [], resetTrees: [], issues: [{ code: 'BAD_RESET', message: 'Reset mismatch' }] };
  state.addressMap = { regions: [], issues: [{ code: 'OVERLAP', message: 'Address overlap' }] };
  const issues = collectDiagnostics(state, 'zh');
  expect(issues.map(({ category }) => category)).toEqual(['CDC', 'RDC', 'CLK/RST', 'ADDR']);
  const reveal = vi.fn();
  render(<><DiagnosticsPill issues={issues} language="zh" open aboveMinimap={false} onClick={vi.fn()} />
    <DiagnosticsDrawer issues={issues} language="zh" onClose={vi.fn()} onFocus={vi.fn()} onReveal={reveal} /></>);
  expect(screen.getByText('⛔ 1 · ⚠ 3')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: /Unsafe CDC/ }));
  expect(reveal).toHaveBeenCalledWith('top.sv', 62);
});
