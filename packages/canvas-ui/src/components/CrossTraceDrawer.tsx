import { useId, useLayoutEffect, useRef } from 'react';
import { strings } from '../i18n';
import type { CrossHierarchyHop, CrossHierarchyTrace, Language } from '../types';

function Hops({ title, hops, onJump, empty }: {
  title: string; hops: CrossHierarchyHop[]; onJump: (hop: CrossHierarchyHop) => void; empty: string;
}) {
  const id = useId();
  const groups = new Map<string, CrossHierarchyHop[]>();
  for (const hop of hops) {
    const key = ['root', ...hop.levelPath].join(' / ');
    const group = groups.get(key) ?? [];
    if (!group.some((item) => item.endpoint === hop.endpoint && item.netName === hop.netName)) group.push(hop);
    groups.set(key, group);
  }
  return <section className="cross-trace-lane" aria-labelledby={id}>
    <h3 id={id}>{title}</h3>
    {!groups.size && <p>{empty}</p>}
    {[...groups].map(([path, group]) => <div className="cross-trace-group" key={path}>
      <h4>{path}</h4>
      <ul>{group.map((hop) => <li key={JSON.stringify([hop.endpoint, hop.netName])}>
        <button type="button" onClick={() => onJump(hop)}>
          <span><strong>{hop.endpoint}</strong>{hop.netName && hop.netName !== hop.endpoint && <small>{hop.netName}</small>}</span>
          {hop.clockDomain && <span className="cross-trace-clock">{hop.clockDomain}</span>}
          <span aria-hidden="true" className="cross-trace-jump">↗</span>
        </button>
      </li>)}</ul>
    </div>)}
  </section>;
}

export function CrossTraceDrawer({ endpointOrNet, trace, language, onJump, onClose }: {
  endpointOrNet: string; trace?: CrossHierarchyTrace; language: Language;
  onJump: (hop: CrossHierarchyHop) => void; onClose: () => void;
}) {
  const id = useId();
  const close = useRef<HTMLButtonElement>(null);
  const copy = strings(language);
  useLayoutEffect(() => {
    const previous = close.current?.ownerDocument.activeElement;
    close.current?.focus({ preventScroll: true });
    return () => { if (previous instanceof HTMLElement && previous.isConnected) previous.focus({ preventScroll: true }); };
  }, []);

  return <aside role="dialog" aria-labelledby={id} className="cross-trace-drawer nodrag nopan"
    onKeyDown={(event) => {
      if (event.key === 'Escape') { event.stopPropagation(); onClose(); }
    }}>
    <header className="fsm-drawer-header">
      <div><h2 id={id}>{copy.crossTrace}</h2><p>{endpointOrNet}</p></div>
      <button ref={close} className="popover-close" type="button" aria-label={copy.close} onClick={onClose}>×</button>
    </header>
    <div className="cross-trace-body" aria-busy={!trace}>
      {!trace ? <p role="status">{copy.crossTraceLoading}</p> : trace.error ? <p role="alert">{trace.error}</p> : <>
        <Hops title={copy.traceFanin} hops={trace.fanin} onJump={onJump} empty={copy.traceEmpty} />
        <Hops title={copy.traceOrigin} hops={trace.origin ? [trace.origin] : []} onJump={onJump} empty={copy.traceEmpty} />
        <Hops title={copy.traceFanout} hops={trace.fanout} onJump={onJump} empty={copy.traceEmpty} />
      </>}
    </div>
  </aside>;
}
