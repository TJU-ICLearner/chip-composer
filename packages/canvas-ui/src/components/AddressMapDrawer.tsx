import { useState, type CSSProperties } from 'react';
import { strings } from '../i18n';
import type { AddressMapReport, AddressValue, Language } from '../types';
import { SignoffPanel, SignoffTabs } from './SignoffPanel';

function address(value: AddressValue) {
  if (typeof value === 'number') return Number.isSafeInteger(value) && value >= 0 ? BigInt(value) : undefined;
  const text = value.trim().replaceAll('_', '');
  return /^(?:\d+|0x[0-9a-f]+)$/i.test(text) ? BigInt(text) : undefined;
}

export function formatAddress(value: bigint) {
  const hex = value.toString(16).toUpperCase();
  return `0x${hex.padStart(Math.max(8, Math.ceil(hex.length / 4) * 4), '0').replace(/\B(?=(?:[0-9A-F]{4})+$)/g, '_')}`;
}

function addressSegments(report?: AddressMapReport) {
  const sorted = (report?.regions ?? []).flatMap((region) => {
    const start = address(region.start);
    const end = address(region.end);
    return start !== undefined && end !== undefined && end >= start ? [{ ...region, start, end }] : [];
  }).sort((a, b) => a.start < b.start ? -1 : a.start > b.start ? 1 : a.id.localeCompare(b.id));
  const laneEnds: bigint[] = [];
  const overlapping = new Set(report?.issues?.filter(({ code }) => code === 'ADDR_OVERLAP').flatMap(({ regionIds }) => regionIds ?? []));
  let furthest = sorted[0];
  const segments = sorted.map((region) => {
    if (region !== furthest && region.start <= furthest.end) {
      overlapping.add(furthest.id);
      overlapping.add(region.id);
    }
    if (region.end > furthest.end) furthest = region;
    const freeLane = laneEnds.findIndex((end) => end < region.start);
    const lane = freeLane < 0 ? laneEnds.length : freeLane;
    laneEnds[lane] = region.end;
    return { ...region, lane };
  });
  return { segments, overlapping, lanes: laneEnds.length, start: sorted[0]?.start, end: furthest?.end };
}

function AddressMap({ report, copy }: { report?: AddressMapReport; copy: ReturnType<typeof strings> }) {
  const { segments, lanes, overlapping, start, end } = addressSegments(report);
  const issues = report?.issues?.filter(({ code }) => code === 'ADDR_OVERLAP') ?? [];
  const size = start !== undefined && end !== undefined ? end - start + 1n : 1n;
  const percent = (length: bigint) => `${Number((length * 100_000_000n) / size) / 1_000_000}%`;
  return <>
    {(issues.length > 0 || overlapping.size > 0) && <div className="signoff-alert" role="alert">
      <strong>{copy.addressOverlap} · <code>ADDR_OVERLAP</code></strong>
      {issues.length > 0 && <ul>{issues.map(({ message }, index) => <li key={index}>{message}</li>)}</ul>}
    </div>}
    {start !== undefined && end !== undefined ? <>
      <div className="address-space" aria-label={copy.addressSpace} role="img">
        <div className="address-space-labels"><span>{formatAddress(start)}</span><span>{formatAddress(end)}</span></div>
        <div className="address-space-track" style={{ '--address-lanes': lanes } as CSSProperties}>
          {segments.map((region) => <span key={region.id} data-overlap={overlapping.has(region.id)}
            title={`${region.slave} · ${formatAddress(region.start)} – ${formatAddress(region.end)}`}
            style={{ insetInlineStart: percent(region.start - start), width: percent(region.end - region.start + 1n),
              '--address-lane': region.lane } as CSSProperties} />)}
        </div>
      </div>
      <div className="signoff-table-wrap"><table className="signoff-table" aria-label={copy.addressMap}>
        <thead><tr><th scope="col">{copy.addressRange}</th><th scope="col">{copy.busSlave}</th><th scope="col">{copy.busProtocol}</th></tr></thead>
        <tbody>{segments.map((region) => <tr key={region.id} data-overlap={overlapping.has(region.id)}>
          <td><code>{formatAddress(region.start)} – {formatAddress(region.end)}</code></td><td>{region.slave}</td>
          <td>{region.protocol ? <span className="signoff-pill">{region.protocol}</span> : '—'}</td>
        </tr>)}</tbody>
      </table></div>
    </> : <p className="signoff-empty">{copy.noAddressRegions}</p>}
  </>;
}

function BusMatrix({ matrix, copy }: { matrix?: AddressMapReport['matrix']; copy: ReturnType<typeof strings> }) {
  if (!matrix?.masters.length || !matrix.slaves.length) return <p className="signoff-empty">{copy.noBusMatrix}</p>;
  const cells = new Map<string, Set<string>>();
  for (const { master, slave, protocol } of matrix.links) {
    const id = JSON.stringify([master, slave]);
    if (!cells.has(id)) cells.set(id, new Set());
    cells.get(id)!.add(protocol);
  }
  return <div className="signoff-table-wrap"><table className="signoff-table bus-matrix" aria-label={copy.busMatrix}>
    <thead><tr><th scope="col">{copy.busMaster} × {copy.busSlave}</th>
      {matrix.slaves.map((slave) => <th key={slave} scope="col">{slave}</th>)}
    </tr></thead>
    <tbody>{matrix.masters.map((master) => <tr key={master}><th scope="row">{master}</th>
      {matrix.slaves.map((slave) => {
        const cell = cells.get(JSON.stringify([master, slave]));
        return <td key={slave}>{cell ? [...cell].map((protocol) => <span className="signoff-pill" key={protocol}>{protocol}</span>) :
          <span className="matrix-empty" aria-label={copy.noBusLink}>—</span>}</td>;
      })}
    </tr>)}</tbody>
  </table></div>;
}

export function AddressMapDrawer({ report, language, onClose }: { report?: AddressMapReport; language: Language; onClose: () => void }) {
  const copy = strings(language);
  const [tab, setTab] = useState<0 | 1>(0);
  return <SignoffPanel title={copy.addressMapMatrix} language={language} onClose={onClose}>
    <SignoffTabs title={copy.addressMapMatrix} labels={[copy.addressMap, copy.busMatrix]} selected={tab} onSelect={setTab}>
      {tab === 0 ? <AddressMap report={report} copy={copy} /> : <BusMatrix matrix={report?.matrix} copy={copy} />}
    </SignoffTabs>
  </SignoffPanel>;
}
