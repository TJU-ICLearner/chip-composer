import { useId, useLayoutEffect, useRef, useState } from 'react';
import { strings } from '../i18n';
import type { CanvasFsmInfo, CanvasFsmState, CanvasNode, Language } from '../types';

const nodeRadius = 28;
const diagramWidth = 560;
const diagramHeight = 400;

function pointOnCircle(angle: number, radius: number) {
  return { x: Math.cos(angle) * radius, y: Math.sin(angle) * radius };
}

function transitionPaths(fsm: CanvasFsmInfo, positions: Map<string, { x: number; y: number; angle: number }>) {
  const seen = new Map<string, number>();
  return fsm.transitions.flatMap((transition) => {
    const { condition } = transition;
    const [fromState, toState] = 'src' in transition ? [transition.src, transition.dst] : [transition.fromState, transition.toState];
    const start = positions.get(fromState);
    const end = positions.get(toState);
    if (!start || !end) return [];
    const pair = JSON.stringify([fromState, toState]);
    const index = seen.get(pair) ?? 0;
    seen.set(pair, index + 1);
    if (start === end) {
      const first = pointOnCircle(start.angle - 0.62, nodeRadius + 3);
      const last = pointOnCircle(start.angle + 0.62, nodeRadius + 5);
      const outer = nodeRadius + 33 + index * 11;
      const a = pointOnCircle(start.angle - 0.56, outer);
      const b = pointOnCircle(start.angle + 0.56, outer);
      const label = pointOnCircle(start.angle, outer * 0.75 + 9);
      return [{ key: `${pair}/${index}`, condition, labelX: start.x + label.x, labelY: start.y + label.y,
        path: `M ${start.x + first.x} ${start.y + first.y} C ${start.x + a.x} ${start.y + a.y}, ${start.x + b.x} ${start.y + b.y}, ${start.x + last.x} ${start.y + last.y}` }];
    }
    const dx = end.x - start.x;
    const dy = end.y - start.y;
    const distance = Math.hypot(dx, dy);
    const curve = Math.min(27 + index * 25, distance * 0.65);
    const cx = (start.x + end.x) / 2 - dy / distance * curve;
    const cy = (start.y + end.y) / 2 + dx / distance * curve;
    const startInset = pointOnCircle(Math.atan2(cy - start.y, cx - start.x), nodeRadius + 3);
    const endInset = pointOnCircle(Math.atan2(cy - end.y, cx - end.x), nodeRadius + 5);
    const x1 = start.x + startInset.x;
    const y1 = start.y + startInset.y;
    const x2 = end.x + endInset.x;
    const y2 = end.y + endInset.y;
    return [{ key: `${pair}/${index}`, condition, labelX: (x1 + 2 * cx + x2) / 4, labelY: (y1 + 2 * cy + y2) / 4,
      path: `M ${x1} ${y1} Q ${cx} ${cy} ${x2} ${y2}` }];
  });
}

function stateIssue(fsm: CanvasFsmInfo, state: string, code: string) {
  return fsm.issues.some((issue) => issue.code === code && (issue.state === state ||
    (!issue.state && issue.message?.split(/[^\w$]+/).includes(state))));
}

function FsmDiagram({ fsm, language }: { fsm: CanvasFsmInfo; language: Language }) {
  const copy = strings(language);
  const arrowId = useId();
  const states = new Map<string, CanvasFsmState>(fsm.states.map((state) =>
    typeof state === 'string' ? [state, { name: state }] : [state.name, state]));
  const uniqueStates = [...states.keys()];
  const radius = uniqueStates.length === 1 ? 0 : Math.max(108, uniqueStates.length * 12);
  const width = Math.max(diagramWidth, radius * 2 + 220);
  const height = Math.max(diagramHeight, radius * 2 + 170);
  const positions = new Map(uniqueStates.map((state, index) => {
    const angle = index * 2 * Math.PI / uniqueStates.length - Math.PI / 2;
    const point = pointOnCircle(angle, radius);
    return [state, { x: width / 2 + point.x, y: height / 2 + point.y, angle }];
  }));
  if (!uniqueStates.length) return <p className="fsm-empty">{copy.fsmNoStates}</p>;
  return <svg className="fsm-diagram" role="img" aria-label={copy.fsmDiagram} viewBox={`0 0 ${width} ${height}`}>
    <defs>
      <marker id={arrowId} viewBox="0 0 10 10" refX="10" refY="5" markerWidth="9" markerHeight="9"
        markerUnits="userSpaceOnUse" orient="auto">
        <path d="M0 0 L10 5 L0 10 Z" fill="currentColor" />
      </marker>
    </defs>
    {transitionPaths(fsm, positions).map(({ key, condition, path, labelX, labelY }) => <g key={key} className="fsm-transition">
      <path d={path} fill="none" stroke="currentColor" strokeWidth="1.5" strokeDasharray="none" markerEnd={`url(#${arrowId})`} />
      {condition && <text x={labelX} y={labelY} dy="-4" textAnchor="middle">
        <title>{condition}</title>{condition.length > 20 ? `${condition.slice(0, 19)}…` : condition}
      </text>}
    </g>)}
    {[...positions].map(([state, { x, y }]) => {
      const flags = states.get(state);
      const reset = state === fsm.resetState || Boolean(flags?.isReset ?? flags?.is_reset);
      const unreachable = (flags?.isReachable ?? flags?.is_reachable) === false || stateIssue(fsm, state, 'FSM_UNREACHABLE_STATE');
      const deadlock = Boolean(flags?.isDeadlock ?? flags?.is_deadlock) || stateIssue(fsm, state, 'FSM_DEADLOCK_STATE');
      return <g key={state} className="fsm-state" data-state={state} data-unreachable={unreachable} data-deadlock={deadlock}
        data-reset={reset} transform={`translate(${x}, ${y})`}>
        <title>{[state, reset && copy.resetState, unreachable && copy.fsmUnreachable, deadlock && copy.fsmDeadlock].filter(Boolean).join(' · ')}</title>
        <circle r={nodeRadius} />{reset && <circle r={nodeRadius - 5} />}
        <text textAnchor="middle" dominantBaseline="central">{state.length > 13 ? `${state.slice(0, 11)}…` : state}</text>
      </g>;
    })}
  </svg>;
}

export function FsmDrawer({ card, language, onClose }: { card: CanvasNode; language: Language; onClose: () => void }) {
  const copy = strings(language);
  const id = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  const [active, setActive] = useState(0);
  const machines = card.fsms ?? [];
  const selected = Math.min(active, machines.length - 1);
  const fsm = machines[selected];
  const messageByCode = new Map([
    ['FSM_MISSING_RESET', copy.fsmMissingReset], ['FSM_UNREACHABLE_STATE', copy.fsmUnreachable],
    ['FSM_DEADLOCK_STATE', copy.fsmDeadlock],
  ]);

  useLayoutEffect(() => {
    const element = dialog.current;
    if (!element) return;
    const previous = element.ownerDocument.activeElement;
    if (typeof element.showModal === 'function') element.showModal();
    else element.setAttribute('open', '');
    close.current?.focus();
    return () => {
      if (typeof element.close === 'function') element.close();
      else element.removeAttribute('open');
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus();
    };
  }, []);

  return <dialog ref={dialog} className="fsm-drawer" aria-labelledby={`${id}-title`} aria-modal="true" onCancel={(event) => {
    event.preventDefault();
    onClose();
  }} onKeyDown={(event) => {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    event.stopPropagation();
    onClose();
  }}>
    <header className="fsm-drawer-header">
      <div><h2 id={`${id}-title`}>{copy.fsmTitle}</h2><p>{card.title} · {card.subtitle}</p></div>
      <button ref={close} type="button" className="fsm-close" aria-label={copy.close} onClick={onClose}>×</button>
    </header>
    {machines.length > 1 && <div className="fsm-tabs" role="tablist" aria-label={copy.fsmTitle}>
      {machines.map((machine, index) => <button key={`${machine.fsmName}/${index}`} type="button" role="tab" id={`${id}-tab-${index}`}
        aria-controls={`${id}-panel`} aria-selected={index === selected} tabIndex={index === selected ? 0 : -1}
        onClick={() => setActive(index)} onKeyDown={(event) => {
          const next = event.key === 'Home' ? 0 : event.key === 'End' ? machines.length - 1 :
            event.key === 'ArrowRight' ? (index + 1) % machines.length :
            event.key === 'ArrowLeft' ? (index + machines.length - 1) % machines.length : undefined;
          if (next === undefined) return;
          event.preventDefault();
          setActive(next);
          dialog.current?.ownerDocument.getElementById(`${id}-tab-${next}`)?.focus();
        }}>{machine.stateVar || machine.fsmName}</button>)}
    </div>}
    {fsm && <section id={`${id}-panel`} className="fsm-panel" role={machines.length > 1 ? 'tabpanel' : undefined}
      aria-labelledby={machines.length > 1 ? `${id}-tab-${selected}` : undefined} tabIndex={machines.length > 1 ? 0 : undefined}>
      <h3>{fsm.fsmName}</h3>
      <dl className="fsm-metadata"><div><dt>{copy.stateVariable}</dt><dd>{fsm.stateVar}</dd></div>
        <div><dt>{copy.resetState}</dt><dd>{fsm.resetState ?? '—'}</dd></div></dl>
      <FsmDiagram fsm={fsm} language={language} />
      <section className="fsm-lint"><h3>{copy.fsmLint}</h3>
        {fsm.issues.length ? <ul>{fsm.issues.map((issue, index) => <li key={`${issue.code}/${index}`} data-severity={issue.severity?.toLowerCase() ?? 'warning'}>
          <code>{issue.code}</code><span>{issue.message || messageByCode.get(issue.code)}{issue.state && ` · ${issue.state}`}</span>
        </li>)}</ul> : <p className="fsm-clean">✓ {copy.fsmClean}</p>}
      </section>
    </section>}
  </dialog>;
}
