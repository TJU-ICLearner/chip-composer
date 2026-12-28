import { useId, useMemo, useState } from 'react';
import { strings } from '../i18n';
import type { IoPadEntry, IoPadRingReport, Language, PadIoType, PadSide } from '../types';
import { SignoffPanel } from './SignoffPanel';

const sides = ['NORTH', 'SOUTH', 'EAST', 'WEST'] as const;
const padColors: Record<PadIoType, string> = {
  IN: '#10b981', OUT: '#f59e0b', INOUT: '#a78bfa', PWR: '#ef4444', GND: '#64748b', ANALOG: '#06b6d4',
};

function PackageDiagram({ entries, topModule, packageName, label, onFocusFor }: {
  entries: IoPadEntry[]; topModule: string; packageName: string; label: string;
  onFocusFor: (corePort: string) => (() => void) | undefined;
}) {
  const titleId = useId();
  const bySide = Object.fromEntries(sides.map((side) => [side, entries.filter((entry) => entry.side === side)])) as Record<PadSide, IoPadEntry[]>;
  const left = 65;
  const top = 54;
  const width = Math.max(280, Math.max(bySide.NORTH.length, bySide.SOUTH.length) * 36);
  const height = Math.max(150, Math.max(bySide.EAST.length, bySide.WEST.length) * 29);
  return <figure className="pad-ring-figure">
    <div className="pad-ring-svg-scroll">
      <svg role="group" aria-labelledby={titleId} className="pad-ring-svg" style={{ minWidth: width + 2 * left }}
        viewBox={`0 0 ${width + 2 * left} ${height + 2 * top}`}>
        <title id={titleId}>{label} · {packageName}</title>
        <rect className="pad-ring-package" x={left} y={top} width={width} height={height} rx="10" />
        <rect className="pad-ring-die" x={left + 24} y={top + 24} width={width - 48} height={height - 48} rx="7" />
        <text className="pad-ring-module" x={left + width / 2} y={top + height / 2 - 5}>{topModule}</text>
        <text className="pad-ring-package-name" x={left + width / 2} y={top + height / 2 + 16}>{packageName}</text>
        <g className="pad-ring-orientation">
          <text x={left + width / 2} y="18">NORTH</text>
          <text x={left + width / 2} y={height + 2 * top - 10}>SOUTH</text>
          <text transform={`translate(14 ${top + height / 2}) rotate(-90)`}>WEST</text>
          <text transform={`translate(${width + 2 * left - 12} ${top + height / 2}) rotate(90)`}>EAST</text>
        </g>
        {sides.flatMap((side) => bySide[side].map((entry, index) => {
          const position = (index + 0.5) / bySide[side].length;
          const across = side === 'NORTH' || side === 'EAST' ? 1 - position : position;
          const horizontal = side === 'NORTH' || side === 'SOUTH';
          const x = horizontal ? left + across * width : side === 'WEST' ? left : left + width;
          const y = horizontal ? side === 'NORTH' ? top : top + height : top + across * height;
          const description = [entry.pinNumber, entry.padName, entry.portName, entry.padCell, ...(entry.altFuncs ?? [])]
            .filter(Boolean).join(' · ');
          const focus = entry.portName ? onFocusFor(entry.portName) : undefined;
          return <g key={`${side}-${index}`} className="pad-ring-pin" transform={`translate(${x} ${y})`}
            role={focus ? 'button' : 'img'} tabIndex={focus ? 0 : undefined} aria-label={description}
            onClick={focus} onKeyDown={focus ? (event) => {
              if (event.key !== 'Enter' && event.key !== ' ') return;
              event.preventDefault();
              focus();
            } : undefined}>
            <title>{description}</title>
            <rect x="-7" y="-7" width="14" height="14" rx="2" fill={padColors[entry.ioType]} />
            <text x={horizontal ? 0 : side === 'WEST' ? -24 : 24} y={horizontal ? side === 'NORTH' ? -15 : 24 : 4}>
              {entry.pinNumber}
            </text>
          </g>;
        }))}
      </svg>
    </div>
    <figcaption className="pad-ring-legend">
      {Object.entries(padColors).map(([type, color]) => <span key={type}><i style={{ background: color }} />{type}</span>)}
    </figcaption>
  </figure>;
}

export function IoPadRingDrawer({ report, topModule, language, onClose, onExport, onFocusFor }: {
  report?: IoPadRingReport; topModule: string; language: Language; onClose: () => void;
  onExport: () => void; onFocusFor: (corePort: string) => (() => void) | undefined;
}) {
  const copy = strings(language);
  const [query, setQuery] = useState('');
  const [side, setSide] = useState('');
  const [ioType, setIoType] = useState('');
  const entries = useMemo(() => [...(report?.entries ?? [])].sort((a, b) => a.pinNumber - b.pinNumber), [report?.entries]);
  const needle = query.trim().toLowerCase();
  const filtered = entries.filter((entry) => (!side || entry.side === side) && (!ioType || entry.ioType === ioType) &&
    [entry.pinNumber, entry.padName, entry.portName, entry.padCell, ...(entry.altFuncs ?? [])]
      .some((value) => String(value ?? '').toLowerCase().includes(needle)));
  return <SignoffPanel title={copy.ioPadRing} language={language} onClose={onClose} className="pad-ring-drawer">
    <div className="signoff-body">
      {report ? <>
        <PackageDiagram entries={entries} topModule={topModule} packageName={report.packageName}
          label={copy.packageDiagram} onFocusFor={onFocusFor} />
        {!!report.issues.length && <details className="pad-ring-validation" open>
          <summary>{copy.padValidation} · {copy.diagnosticCount(report.issues.length)}</summary>
          <ul>{report.issues.map((issue, index) => <li key={index}>
            <span className="diagnostic-code" data-severity={issue.severity?.toLowerCase()}>{issue.code}</span>{issue.message}
          </li>)}</ul>
        </details>}
        <div className="pad-ring-filters">
          <input type="search" aria-label={copy.findPads} placeholder={copy.findPads} value={query}
            onChange={(event) => setQuery(event.target.value)} />
          <select aria-label={copy.padSide} value={side} onChange={(event) => setSide(event.target.value)}>
            <option value="">{copy.padSide}</option>
            {sides.map((item) => <option key={item}>{item}</option>)}
          </select>
          <select aria-label={copy.padType} value={ioType} onChange={(event) => setIoType(event.target.value)}>
            <option value="">{copy.padType}</option>
            {Object.keys(padColors).map((type) => <option key={type}>{type}</option>)}
          </select>
        </div>
        <div className="pad-ring-table-scroll">
          <table className="pad-ring-table">
            <thead><tr>{[copy.pinNumber, copy.padSide, copy.padName, copy.corePort, copy.padCell, copy.padDrive, copy.padFunctions]
              .map((name) => <th key={name} scope="col">{name}</th>)}</tr></thead>
            <tbody>{filtered.map((entry, index) => {
              const focus = entry.portName ? onFocusFor(entry.portName) : undefined;
              return <tr key={index}>
                <td><i style={{ background: padColors[entry.ioType] }} title={entry.ioType} />{entry.pinNumber}</td>
                <td>{entry.side}</td><td>{entry.padName}</td>
                <td>{focus ? <button type="button" onClick={focus}>{entry.portName}</button> : entry.portName || '—'}</td>
                <td>{entry.padCell || '—'}</td><td>{entry.driveMa == null ? '—' : `${entry.driveMa} mA`}</td>
                <td>{entry.altFuncs?.join(', ') || '—'}</td>
              </tr>;
            })}</tbody>
          </table>
        </div>
        {!filtered.length && <p className="signoff-empty">{copy.searchEmpty}</p>}
      </> : <p className="signoff-empty">{copy.noPadRing}</p>}
    </div>
    {report && <footer className="signoff-footer">
      <button type="button" className="signoff-primary" onClick={onExport}>{copy.exportPadWrapper}</button>
    </footer>}
  </SignoffPanel>;
}
