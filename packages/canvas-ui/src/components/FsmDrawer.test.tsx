import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type { CanvasFsmInfo, CanvasNode } from '../types';
import { FsmDrawer } from './FsmDrawer';

afterEach(cleanup);

const sourceFile = '/rtl/watchdog.v';
const commonGuard = '!dcls_trip && en_i';
const machine: CanvasFsmInfo = {
  fsmName: 'state_r', stateVar: 'state_r', resetState: 'IDLE', sourceFile, commonGuard,
  states: ['IDLE', 'COUNT', 'GRACE', 'RST'], issues: [],
  transitions: [
    { src: 'IDLE', dst: 'COUNT', condition: 'always', fullCondition: commonGuard, line: 85 },
    { src: 'COUNT', dst: 'RST', condition: 'kick && (primary_count > win_low) && win_viol_rst', line: 96 },
    { src: 'COUNT', dst: 'GRACE', condition: '!kick && (primary_count == 0)', line: 109 },
    { src: 'GRACE', dst: 'COUNT', condition: 'kick', fullCondition: `${commonGuard} && kick`, line: 121 },
    { src: 'GRACE', dst: 'RST', condition: '!kick && (grace_count == 0) && rst_en', line: 126 },
    { src: 'GRACE', dst: 'COUNT', condition: '!kick && (grace_count == 0) && !rst_en', line: 130 },
  ],
};

function open(fsm = machine, language: 'en' | 'zh' = 'en') {
  const card: CanvasNode = {
    id: 'u_core', kind: 'ip', title: 'u_core', subtitle: 'watchdog', params: {}, sourceFile, sourceLine: 1,
    yamlLine: null, verilogLine: null, hasError: false, hasWarning: false, busGroups: [], fsms: [fsm],
  };
  const onRevealSource = vi.fn();
  const { container } = render(<FsmDrawer card={card} language={language} onClose={vi.fn()} onRevealSource={onRevealSource} />);
  const labels = () => [...container.querySelectorAll('.fsm-transition-pill text')].map((text) => text.textContent);
  const edge = (id: string) => container.querySelector(`.fsm-transition[data-transition="${id}"]`)!;
  const pill = (id: string) => container.querySelector(`.fsm-transition-pill[data-transition="${id}"]`)!;
  return { container, labels, edge, pill, onRevealSource };
}

type Box = { left: number; top: number; right: number; bottom: number };

function intersects(a: Box, b: Box) {
  return a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
}

function expectClearDiagram(container: HTMLElement, transitionCount: number) {
  // jsdom leaves SVG geometry APIs unimplemented. Check the actual rendered SVG attributes.
  const svg = container.querySelector('.fsm-diagram')!;
  const [, , width, height] = svg.getAttribute('viewBox')!.split(' ').map(Number);
  const pills = [...svg.querySelectorAll('.fsm-transition-pill rect')].map((pill) => {
    const [left, top, w, h] = ['x', 'y', 'width', 'height'].map((attr) => Number(pill.getAttribute(attr)));
    expect(Number(pill.getAttribute('rx'))).toBeGreaterThan(0);
    return { left, top, right: left + w, bottom: top + h };
  });
  const states = [...svg.querySelectorAll('.fsm-state')].map((state) => {
    const [x, y] = state.getAttribute('transform')!.slice('translate('.length, -1).split(',').map(Number);
    const radius = Number(state.querySelector('circle')!.getAttribute('r'));
    return { left: x - radius, top: y - radius, right: x + radius, bottom: y + radius };
  });
  expect(pills).toHaveLength(transitionCount);
  for (const [index, pill] of pills.entries()) {
    expect(pill.left).toBeGreaterThan(0);
    expect(pill.top).toBeGreaterThan(0);
    expect(pill.right).toBeLessThan(width);
    expect(pill.bottom).toBeLessThan(height);
    expect(pills.slice(index + 1).some((other) => intersects(pill, other))).toBe(false);
    expect(states.some((state) => intersects(pill, state))).toBe(false);
  }
}

it('shows the common guard and defaults to localized index labels, with separated solid arrows and clear pills in both modes', () => {
  const { container, labels, edge } = open(machine, 'zh');
  expect(container.querySelector('.fsm-guard')?.textContent).toBe(`公共守卫${commonGuard}`);
  const index = screen.getByRole('button', { name: '编号 (T1..Tn)' });
  const condition = screen.getByRole('button', { name: '精简条件' });
  expect(index.getAttribute('aria-pressed')).toBe('true');
  expect(labels()).toEqual(['T1', 'T2', 'T3', 'T4', 'T5', 'T6']);
  const paired = ['T3', 'T4', 'T6'].map((id) => edge(id).querySelector('.fsm-arrow')!);
  expect(new Set(paired.map((path) => path.getAttribute('d'))).size).toBe(3);
  expect(container.querySelectorAll('.fsm-arrow[stroke-dasharray="none"]')).toHaveLength(6);
  expectClearDiagram(container, 6);

  fireEvent.click(condition);
  expect(condition.getAttribute('aria-pressed')).toBe('true');
  expect(labels()).toContain('kick');
  expect(labels()).toContain('始终');
  expectClearDiagram(container, 6);
  fireEvent.click(index);
  expect(labels()[5]).toBe('T6');
});

it('defaults small machines to condition labels unless a local condition exceeds 24 characters', () => {
  const simple = { ...machine, commonGuard: '', transitions: machine.transitions.slice(3, 4) };
  const opened = open(simple);
  expect(screen.queryByText('Common Guard')).toBeNull();
  expect(screen.getByRole('button', { name: 'Condition' }).getAttribute('aria-pressed')).toBe('true');
  expect(opened.labels()).toEqual(['kick']);
  cleanup();

  const long = { ...simple, transitions: machine.transitions.slice(1, 2) };
  expect(open(long).labels()).toEqual(['T1']);
  expect(screen.getByRole('button', { name: 'Index (T1..Tn)' }).getAttribute('aria-pressed')).toBe('true');
});

it('keeps clustered labels clear for 16 states, including parallel arrows and loops', () => {
  const states = Array.from({ length: 16 }, (_, index) => `S${index}`);
  const transitions = Array.from({ length: 36 }, (_, index) => ({
    src: 'S0', dst: index < 4 ? 'S0' : index < 16 ? 'S1' : `S${1 + index % 15}`,
    condition: `counter_value == ${index} && ready_to_switch`,
  }));
  const { container } = open({ ...machine, states, transitions });
  expectClearDiagram(container, transitions.length);
  fireEvent.click(screen.getByRole('button', { name: 'Condition' }));
  expectClearDiagram(container, transitions.length);
});

it('links SVG hover and selection with the table and reveals the original RTL line', () => {
  const { edge, pill, onRevealSource } = open();
  const table = screen.getByRole('table', { name: 'Transitions' });
  const row = within(table).getByRole('row', { name: /T4/ });
  const other = within(table).getByRole('row', { name: /T3/ });
  expect(within(row).getByText('kick').closest('td')?.title).toBe(`${commonGuard} && kick`);

  fireEvent.mouseEnter(row);
  expect(edge('T4').getAttribute('data-highlighted')).toBe('true');
  expect(pill('T4').getAttribute('data-highlighted')).toBe('true');
  expect(edge('T3').getAttribute('data-highlighted')).toBe('false');
  fireEvent.click(row);
  fireEvent.mouseLeave(row);
  expect(edge('T4').getAttribute('data-highlighted')).toBe('true');

  fireEvent.mouseEnter(pill('T3'));
  expect(other.dataset.highlighted).toBe('true');
  fireEvent.mouseLeave(pill('T3'));
  expect(row.dataset.highlighted).toBe('true');
  fireEvent.click(edge('T3'));
  expect(other.dataset.highlighted).toBe('true');
  expect(row.dataset.highlighted).toBe('false');

  fireEvent.click(within(row).getByRole('button', { name: 'L121' }));
  expect(onRevealSource).toHaveBeenCalledWith(sourceFile, 121);
  expect(other.dataset.highlighted).toBe('true');
});

it('prefers localized lint and reveals RTL from state circles and lint items', () => {
  const { onRevealSource } = open({
    ...machine, states: [{ name: 'IDLE', line: 40 }, 'GRACE'], transitions: [],
    issues: [{ code: 'FSM_UNREACHABLE_STATE', message: 'Backend English', state: 'GRACE', line: 82 }],
  }, 'zh');
  expect(screen.queryByText('Backend English')).toBeNull();
  expect(screen.getByText(/不可达.*GRACE/)).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'IDLE · 跳转到 RTL' }));
  fireEvent.click(screen.getByRole('button', { name: 'L82' }));
  expect(onRevealSource.mock.calls).toEqual([[sourceFile, 40], [sourceFile, 82]]);
});
