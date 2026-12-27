import { useId, useState } from 'react';
import type { CSSProperties } from 'react';
import type { DomainMode } from '../domains';
import { signalKinds } from '../graph';
import { strings } from '../i18n';
import type { Language, SignalKind } from '../types';
import { signalMarkerProps } from './BusEdge';

type Props = { language: Language; markerPrefix: string } & ({
  mode?: 'semantic';
  counts: ReadonlyMap<SignalKind, number>;
  activeFilter: SignalKind | null;
  onFilter: (kind: SignalKind | null) => void;
} | {
  mode: DomainMode;
  domains: { domain: string; color: string; count: number }[];
  activeFilter: string | null;
  onFilter: (domain: string | null) => void;
});

export function SignalLegend(props: Props) {
  const [expanded, setExpanded] = useState(true);
  const listId = useId();
  const { language, activeFilter, markerPrefix } = props;
  const copy = strings(language);
  const domainMode = 'domains' in props;
  const title = domainMode ? copy.domainLegends[props.mode] : copy.signalLegend;
  const rows = domainMode ? props.domains.map(({ domain, color, count }) => ({ id: domain, label: domain, color, count,
    kind: undefined, onToggle: () => props.onFilter(activeFilter === domain ? null : domain),
  })) : signalKinds.flatMap((kind) => {
    const count = props.counts.get(kind);
    return count ? [{ id: kind, label: copy.signalLabels[kind], kind, count, color: undefined,
      onToggle: () => props.onFilter(activeFilter === kind ? null : kind) }] : [];
  });

  return (
    <section className="signal-legend" aria-label={title} data-color-mode={props.mode ?? 'semantic'}>
      <header className="signal-legend-header">
        <h2>{title}</h2>
        {activeFilter && <button type="button" className="signal-legend-clear" onClick={() => props.onFilter(null)}>
          {copy.allSignals}
        </button>}
        <button type="button" className="signal-legend-toggle" aria-expanded={expanded} aria-controls={listId}
          aria-label={expanded ? copy.collapse(title) : copy.expand(title)}
          onClick={() => setExpanded(!expanded)}>{expanded ? '▾' : '▸'}</button>
      </header>
      <ul id={listId} className="signal-legend-items" hidden={!expanded}>
        {rows.map(({ id, kind, label, count, color, onToggle }) => (
            <li key={id}>
              <button type="button" className={`signal-legend-row ${kind ? `signal-${kind}` : 'domain-legend-row'}`}
                style={color ? { '--signal-color': color } as CSSProperties : undefined}
                data-domain={domainMode ? id : undefined} aria-pressed={activeFilter === id} aria-label={`${label} ${count}`}
                onClick={onToggle}>
                <svg width="34" height="14" viewBox="0 0 34 14" aria-hidden="true">
                  <path className="signal-swatch" d="M1 7H33" strokeDasharray="none" {...(kind && signalMarkerProps(kind, markerPrefix))} />
                </svg>
                <span className="signal-legend-label">{label}</span>
                <span className="signal-legend-count">{count}</span>
              </button>
            </li>
        ))}
      </ul>
    </section>
  );
}
