import { useId, useRef, useState } from 'react';
import { structuredMembers } from '../graph';
import { strings } from '../i18n';
import type { CanvasEdge, Language, SyncKind } from '../types';
import { useCanvasPopover } from './useCanvasPopover';

export type Crossing = 'cdc' | 'rdc';
type SyncTarget = { netName: string; dstEndpoint: string };
const syncKinds: SyncKind[] = ['2ff_sync', 'async_fifo', 'reset_sync', 'handshake'];

export function SyncInsertPopover({ wire, crossing, language, x, y, pending, error, onInsert, onClose }: {
  wire: CanvasEdge; crossing: Crossing; language: Language; x: number; y: number;
  pending?: boolean; error?: string; onInsert: (kind: SyncKind, target?: SyncTarget) => void; onClose: () => void;
}) {
  const form = useRef<HTMLFormElement>(null);
  const id = useId();
  const copy = strings(language);
  const [connId, setConnId] = useState('');
  const members = wire.isBus ? structuredMembers(wire) : [];
  const member = members.find((item) => item.connId === connId) ?? members[0];
  const signal = member ?? wire;
  const width = Math.max(signal.sourceWidth ?? 0, signal.targetWidth ?? 0);
  const recommended: SyncKind = crossing === 'rdc' ? 'reset_sync' :
    width > 1 || (!width && signal.signalKind === 'bus_data') ? 'async_fifo' : '2ff_sync';
  const rdc = signal.rdcCrossing ?? wire.rdcCrossing;
  const cdc = signal.cdcCrossing ?? wire.cdcCrossing;
  const domains = crossing === 'rdc' && rdc ? [rdc.srcResetDomain, rdc.dstResetDomain] : cdc && [cdc.sourceDomain, cdc.targetDomain];
  useCanvasPopover(form, x, y);
  return <form className="mapping-popover sync-insert-popover nodrag nopan" role="dialog" aria-labelledby={id}
    ref={form} tabIndex={-1} onSubmit={(event) => event.preventDefault()}
    onKeyDown={(event) => {
      if (event.key === 'Escape') { event.stopPropagation(); onClose(); }
    }}>
    <header>
      <h2 id={id}>{copy.quickSync}</h2>
      <button className="popover-close" type="button" aria-label={copy.close} onClick={onClose}>×</button>
    </header>
    <p className="sync-insert-net"><strong>{signal.netName}</strong>{domains && <span>{domains.join(' → ')}</span>}</p>
    {member && <label className="sync-member">{copy.destinationPin}
      <select value={member.connId} disabled={pending} onChange={(event) => setConnId(event.target.value)}>
        {members.map((item) => <option key={item.connId} value={item.connId}>{item.targetEndpoint}</option>)}
      </select>
    </label>}
    <div className="sync-insert-options">
      {syncKinds.map((kind) => <button key={kind} type="button" disabled={pending}
        onClick={() => member ? onInsert(kind, { netName: member.netName, dstEndpoint: member.targetEndpoint }) : onInsert(kind)}>
        <span><strong>{copy.syncKinds[kind]}</strong><small>{copy.syncUse[kind]}</small></span>
        {recommended === kind && <span className="sync-recommended">{copy.recommended}</span>}
      </button>)}
    </div>
    {error && <p className="mapping-error" role="alert">{error}</p>}
  </form>;
}
