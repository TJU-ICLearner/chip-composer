import { expect, it } from 'vitest';
import { acceptanceEdges, acceptanceState } from './preview/fixture';
import { resolveSymbolFocus } from './symbolFocus';

it('scopes line fallback to the active RTL and highlights a unique child source', () => {
  const { state } = acceptanceState(acceptanceEdges(), false);
  state.yamlPath = '/project/design.chip.yaml';
  state.wrapperPath = '/project/top.sv';
  state.lineIndex.verilog[999] = ['u_gpio'];
  const child = state.nodes.find(({ id }) => id === 'u_apb')!;
  child.sourceFile = '/project/ip/child.sv';
  const target = { symbol: 'unindexed_symbol', kind: 'auto' as const, line: 999 };
  expect(resolveSymbolFocus(state, { ...target, filePath: '/project/top.sv' })?.nodeIds).toEqual(new Set(['u_gpio']));
  expect(resolveSymbolFocus(state, { ...target, filePath: '/project/ip/child.sv' })?.nodeIds).toEqual(new Set(['u_apb']));
  expect(resolveSymbolFocus(state, { ...target, filePath: '/project/ip/another.sv' })).toBeUndefined();
  expect(resolveSymbolFocus(state, target)).toBeUndefined();
});
