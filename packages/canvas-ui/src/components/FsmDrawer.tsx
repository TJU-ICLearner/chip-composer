import { useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { strings } from '../i18n';
import type { CanvasFsmInfo, CanvasFsmState, CanvasFsmTransition, CanvasNode, Language } from '../types';

import { layoutFsm, stateRadius, transitionStates } from './fsmLayout';

type LabelMode = 'index' | 'condition';
type TransitionInteraction = {
  highlighted: number | undefined;
  selected: number | undefined;
  onHover: (index: number | undefined) => void;
  onSelect: (index: number) => void;
};

function transitionId(index: number) {
  return `T${index + 1}`;
}

function localCondition(transition: CanvasFsmTransition, always: string) {
  return transition.condition && transition.condition !== 'always' ? transition.condition : always;
}

function conditionLabel(condition: string) {
  const characters = [...condition];
  return characters.length > 56 ? `${characters.slice(0, 33).join('')}…${characters.slice(-22).join('')}` : condition;
}

function stateIssue(fsm: CanvasFsmInfo, state: string, code: string) {
  return fsm.issues.some((issue) => issue.code === code && (issue.state === state ||
    (!issue.state && issue.message?.split(/[^\w$]+/).includes(state))));
}

function FsmDiagram({ fsm, language, mode, interaction, onRevealSource }: {
  fsm: CanvasFsmInfo; language: Language; mode: LabelMode; interaction: TransitionInteraction; onRevealSource: RevealSource;
}) {
  const copy = strings(language);
  const arrowId = useId();
  const { states, layout } = useMemo(() => {
    const states = new Map<string, CanvasFsmState>(fsm.states.map((state) =>
      typeof state === 'string' ? [state, { name: state }] : [state.name, state]));
    const layout = layoutFsm([...states.keys()], fsm.transitions.map((transition, index) => ({
      states: transitionStates(transition),
      label: mode === 'index' ? transitionId(index) : conditionLabel(localCondition(transition, copy.fsmAlways)),
    })));
    return { states, layout };
  }, [fsm, mode, copy.fsmAlways]);
  const { positions, edges, width, height } = layout;
  const { highlighted, selected, onHover, onSelect } = interaction;

  if (!states.size) return <p className="fsm-empty">{copy.fsmNoStates}</p>;
  return <svg className="fsm-diagram" role="group" aria-label={copy.fsmDiagram} viewBox={`0 0 ${width} ${height}`}
    data-highlighting={highlighted !== undefined}>
    <defs>
      {['normal', 'highlight', 'dim'].map((tone) => <marker key={tone} id={`${arrowId}-${tone}`}
        viewBox="0 0 10 10" refX="10" refY="5" markerWidth="9" markerHeight="9"
        markerUnits="userSpaceOnUse" orient="auto" className="fsm-arrow-marker" data-tone={tone}>
        <path d="M0 0 L10 5 L0 10 Z" fill="currentColor" />
      </marker>)}
    </defs>
    {edges.map(({ index, path, position }) => {
      const active = highlighted === index;
      const tone = active ? 'highlight' : highlighted === undefined ? 'normal' : 'dim';
      const displaced = Math.hypot(position.x - path.anchor.x, position.y - path.anchor.y) > 20;
      return <g key={index} className="fsm-transition" data-transition={transitionId(index)} data-highlighted={active}
        onMouseEnter={() => onHover(index)} onMouseLeave={() => onHover(undefined)} onClick={() => onSelect(index)}>
        {displaced && <line className="fsm-leader" x1={path.midpoint.x} y1={path.midpoint.y} x2={position.x} y2={position.y} />}
        <path className="fsm-arrow" d={path.d} fill="none" stroke="currentColor" strokeDasharray="none"
          markerEnd={`url(#${arrowId}-${tone})`} />
        <path className="fsm-arrow-target" d={path.d} fill="none" stroke="transparent" strokeWidth="14" />
      </g>;
    })}
    {[...positions].map(([state, { x, y }]) => {
      const flags = states.get(state);
      const reset = state === fsm.resetState || Boolean(flags?.isReset ?? flags?.is_reset);
      const unreachable = (flags?.isReachable ?? flags?.is_reachable) === false || stateIssue(fsm, state, 'FSM_UNREACHABLE_STATE');
      const deadlock = Boolean(flags?.isDeadlock ?? flags?.is_deadlock) || stateIssue(fsm, state, 'FSM_DEADLOCK_STATE');
      const line = flags?.line ?? fsm.issues.find((issue) => issue.state === state)?.line ?? fsm.line;
      const source = fsm.sourceFile;
      const reveal = source && line ? () => onRevealSource(source, line) : undefined;
      return <g key={state} role={reveal ? 'button' : undefined} tabIndex={reveal ? 0 : undefined}
        aria-label={reveal ? `${state} · ${copy.jumpRtl}` : undefined} onClick={reveal}
        onKeyDown={reveal ? (event) => {
          if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); reveal(); }
        } : undefined} className="fsm-state" data-state={state} data-unreachable={unreachable} data-deadlock={deadlock}
        data-reset={reset} transform={`translate(${x}, ${y})`}>
        <title>{[state, reset && copy.resetState, unreachable && copy.fsmUnreachable, deadlock && copy.fsmDeadlock].filter(Boolean).join(' · ')}</title>
        <circle r={stateRadius} />{reset && <circle r={stateRadius - 5} />}
        <text textAnchor="middle" dominantBaseline="central">{state.length > 10 ? `${state.slice(0, 9)}…` : state}</text>
      </g>;
    })}
    {edges.map(({ index, label, position }) => {
      const transition = fsm.transitions[index];
      const [from, to] = transitionStates(transition);
      const condition = localCondition(transition, copy.fsmAlways);
      return <g key={index} className="fsm-transition-pill" data-transition={transitionId(index)}
        data-highlighted={highlighted === index} role="button" tabIndex={0} aria-pressed={selected === index}
        aria-label={`${transitionId(index)} · ${from} → ${to} · ${condition}`}
        onMouseEnter={() => onHover(index)} onMouseLeave={() => onHover(undefined)} onClick={() => onSelect(index)}
        onKeyDown={(event) => {
          if (event.key !== 'Enter' && event.key !== ' ') return;
          event.preventDefault();
          onSelect(index);
        }}>
        <title>{transition.fullCondition || condition}</title>
        <rect x={position.x - position.halfWidth} y={position.y - position.halfHeight}
          width={position.halfWidth * 2} height={position.halfHeight * 2} rx={position.halfHeight} />
        <text x={position.x} y={position.y} textAnchor="middle" dominantBaseline="central">{label}</text>
      </g>;
    })}
  </svg>;
}

type RevealSource = (path: string, line: number) => void;

function FsmPanel({ fsm, language, mode, onRevealSource }: {
  fsm: CanvasFsmInfo; language: Language; mode: LabelMode; onRevealSource: RevealSource;
}) {
  const copy = strings(language);
  const tableTitle = useId();
  const [hovered, setHovered] = useState<number>();
  const [selected, setSelected] = useState<number>();
  const interaction: TransitionInteraction = {
    highlighted: hovered ?? selected,
    selected,
    onHover: setHovered,
    onSelect: (index) => setSelected((current) => current === index ? undefined : index),
  };
  const messageByCode = new Map([
    ['FSM_MISSING_RESET', copy.fsmMissingReset], ['FSM_UNREACHABLE_STATE', copy.fsmUnreachable],
    ['FSM_DEADLOCK_STATE', copy.fsmDeadlock],
  ]);

  return <>
    {fsm.fsmName !== fsm.stateVar && <h3>{fsm.fsmName}</h3>}
    <dl className="fsm-metadata"><div><dt>{copy.stateVariable}</dt><dd>{fsm.stateVar}</dd></div>
      <div><dt>{copy.resetState}</dt><dd>{fsm.resetState ?? '—'}</dd></div></dl>
    <FsmDiagram fsm={fsm} language={language} mode={mode} interaction={interaction} onRevealSource={onRevealSource} />
    <section className="fsm-transitions">
      <h3 id={tableTitle}>{copy.fsmTransitions}</h3>
      {fsm.transitions.length ? <div className="fsm-table-scroll">
        <table aria-labelledby={tableTitle}>
          <thead><tr>{[copy.fsmTransitionIndex, copy.fsmTransition, copy.fsmLocalCondition, copy.fsmLine].map((heading) =>
            <th key={heading} scope="col">{heading}</th>)}</tr></thead>
          <tbody>{fsm.transitions.map((transition, index) => {
            const [from, to] = transitionStates(transition);
            const condition = localCondition(transition, copy.fsmAlways);
            const { line } = transition;
            const { sourceFile } = fsm;
            return <tr key={index} data-transition={transitionId(index)} data-highlighted={interaction.highlighted === index}
              onMouseEnter={() => interaction.onHover(index)} onMouseLeave={() => interaction.onHover(undefined)}
              onClick={() => interaction.onSelect(index)}>
              <th scope="row"><button type="button" className="fsm-index" aria-pressed={selected === index}>
                {transitionId(index)}
              </button></th>
              <td className="fsm-table-states"><code>{from}</code><span aria-hidden="true"> → </span><code>{to}</code></td>
              <td title={transition.fullCondition || condition}><code>{condition}</code></td>
              <td>{line && sourceFile ? <button type="button" className="fsm-source-line" onClick={(event) => {
                event.stopPropagation();
                onRevealSource(sourceFile, line);
              }}>L{line}</button> : line ? `L${line}` : '—'}</td>
            </tr>;
          })}</tbody>
        </table>
      </div> : <p className="fsm-empty">{copy.fsmNoTransitions}</p>}
    </section>
    <section className="fsm-lint"><h3>{copy.fsmLint}</h3>
      {fsm.issues.length ? <ul>{fsm.issues.map((issue, index) => {
        const localized = messageByCode.get(issue.code);
        const message = (language === 'zh' && localized) || issue.message || localized;
        const line = issue.line ?? fsm.line;
        return <li key={`${issue.code}/${index}`} data-severity={issue.severity?.toLowerCase() ?? 'warning'}>
          <code>{issue.code}</code><span>{message}{issue.state && ` · ${issue.state}`}</span>
          {line && fsm.sourceFile && <button type="button" className="fsm-source-line"
            onClick={() => onRevealSource(fsm.sourceFile!, line)}>L{line}</button>}
        </li>;
      })}</ul> : <p className="fsm-clean">✓ {copy.fsmClean}</p>}
    </section>
  </>;
}

export function FsmDrawer({ card, language, onClose, onRevealSource }: {
  card: CanvasNode; language: Language; onClose: () => void; onRevealSource: RevealSource;
}) {
  const copy = strings(language);
  const id = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  const [active, setActive] = useState(0);
  const machines = card.fsms ?? [];
  const selected = Math.min(active, machines.length - 1);
  const machine = machines[selected];
  const fsm = machine && { ...machine, sourceFile: machine.sourceFile || card.sourceFile, line: machine.line ?? card.sourceLine };
  const [labelModes, setLabelModes] = useState<Partial<Record<number, LabelMode>>>({});
  const preferIndex = fsm && (fsm.transitions.length >= 5 ||
    fsm.transitions.some(({ condition }) => (condition?.length ?? 0) > 24));
  const mode = labelModes[selected] ?? (preferIndex ? 'index' : 'condition');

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
      <div className="fsm-header-actions">
        {fsm && <div className="fsm-label-modes" role="group" aria-label={copy.fsmLabelMode}>
          {(['index', 'condition'] as const).map((value) => <button key={value} type="button" aria-pressed={mode === value}
            onClick={() => setLabelModes((current) => ({ ...current, [selected]: value }))}>
            {value === 'index' ? copy.fsmIndexMode : copy.fsmConditionMode}
          </button>)}
        </div>}
        <button ref={close} type="button" className="fsm-close" aria-label={copy.close} onClick={onClose}>×</button>
      </div>
    </header>
    {fsm?.commonGuard && <div className="fsm-guard"><span>{copy.fsmCommonGuard}</span><code>{fsm.commonGuard}</code></div>}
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
      <FsmPanel key={selected} fsm={fsm} language={language} mode={mode} onRevealSource={onRevealSource} />
    </section>}
  </dialog>;
}
