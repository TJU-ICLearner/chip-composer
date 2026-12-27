import { useId, useLayoutEffect, useRef, useState } from 'react';
import { bitWidth, connectionSlice, formatBitRange, intersects, pinBitRange, rangeCoverage, sameSliceConnection, sliceInRange,
  type BitRange, type SliceConnection } from '../bitSlices';
import { strings } from '../i18n';
import type { BitSliceUpdate, Language, PinPort } from '../types';

type SlicePin = Pick<PinPort, 'endpoint' | 'range' | 'width' | 'tieOff'>;
export type BitSlicePrompt = { source?: string; destination?: string; wire?: SliceConnection };

function RangeBar({ full, ranges, label, language }: { full: BitRange; ranges: BitRange[]; label: string; language: Language }) {
  const copy = strings(language);
  const labels = { mapped: copy.sliceMapped, overlap: copy.sliceOverlap, gap: copy.sliceGap };
  return <div className="bit-range">
    <div className="bit-range-scale" aria-hidden="true"><span>{full.first}</span><span>{full.last}</span></div>
    <div className="bit-range-bar" role="group" aria-label={label}>
      {rangeCoverage(full, ranges).map(({ range, status }) => {
        const text = `${formatBitRange(range)} · ${labels[status]}`;
        return <span key={range.first} data-status={status} role="img" aria-label={text} title={text}
          style={{ flexGrow: bitWidth(range) }}>{bitWidth(range) / bitWidth(full) >= 0.18 && formatBitRange(range)}</span>;
      })}
    </div>
  </div>;
}

export function BitSliceModal({ prompt, sources, destinations, wires, language, pending, error, onApply, onClose }: {
  prompt: BitSlicePrompt; sources: SlicePin[]; destinations: SlicePin[]; wires: SliceConnection[];
  language: Language; pending?: boolean; error?: string; onApply: (payload: BitSliceUpdate) => void; onClose: () => void;
}) {
  const id = useId();
  const copy = strings(language);
  const dialog = useRef<HTMLDialogElement>(null);
  const [source, setSource] = useState(prompt.source ?? '');
  const [destination, setDestination] = useState(prompt.destination ?? '');
  const sourcePin = sources.find(({ endpoint }) => endpoint === source);
  const destinationPin = destinations.find(({ endpoint }) => endpoint === destination);
  const sourceFull = sourcePin && pinBitRange(sourcePin);
  const destinationFull = destinationPin && pinBitRange(destinationPin);
  const wire = prompt.wire;
  const [sourceText, setSourceText] = useState(() => wire && sourceFull ? connectionSlice(wire, 'source', sourceFull) ?? '' : '');
  const [destinationText, setDestinationText] = useState(() => wire && destinationFull ? connectionSlice(wire, 'destination', destinationFull) ?? '' : '');
  const originalConnId = wire?.connIds?.[0];
  const payload: BitSliceUpdate = { srcEndpoint: source, dstEndpoint: destination, replaceExisting: Boolean(wire),
    ...(wire?.netName && { netName: wire.netName }), ...(originalConnId && { originalConnId }) };
  const src = sourceFull && sliceInRange(sourceText, sourceFull);
  const dst = destinationFull && sliceInRange(destinationText, destinationFull);
  const sourceWidth = src && bitWidth(src);
  const destinationWidth = dst && bitWidth(dst);
  const widthMismatch = sourceWidth !== undefined && destinationWidth !== undefined && sourceWidth !== destinationWidth;
  const sourceInvalid = Boolean(sourceFull && !src);
  const destinationInvalid = Boolean(destinationFull && !dst);
  const otherWires = wires.filter((item) => originalConnId ? (item.connIds?.[0] ?? item.connId) !== originalConnId :
    !wire || !sameSliceConnection(item, payload) || item.dstSlice !== wire.dstSlice);
  const assigned = (side: 'source' | 'destination', endpoint: string, full: BitRange | undefined) => full
    ? otherWires.flatMap((item) => {
      if ((side === 'source' ? item.sourceEndpoint : item.targetEndpoint) !== endpoint) return [];
      const range = sliceInRange(connectionSlice(item, side, full), full);
      return range ? [range] : [];
    }) : [];
  const sourceMapped = assigned('source', source, sourceFull);
  const destinationMapped = assigned('destination', destination, destinationFull);
  const repeats = src && sourceMapped.some((range) => intersects(range, src));
  const conflict = dst && (destinationPin?.tieOff || destinationMapped.some((range) => intersects(range, dst)));
  const valid = source !== destination && src && dst && !widthMismatch && !conflict;

  useLayoutEffect(() => {
    const element = dialog.current!;
    const previous = element.ownerDocument.activeElement;
    if (typeof element.showModal === 'function') element.showModal();
    else element.setAttribute('open', '');
    element.querySelector<HTMLElement>('select, input')?.focus();
    return () => {
      if (typeof element.close === 'function') element.close();
      else element.removeAttribute('open');
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus({ preventScroll: true });
    };
  }, []);

  function choose(side: 'source' | 'destination', value: string) {
    if (side === 'source') { setSource(value); setSourceText(''); }
    else { setDestination(value); setDestinationText(''); }
  }

  return <dialog ref={dialog} className="fsm-drawer bit-slice-modal nodrag nopan" aria-labelledby={id} aria-modal="true"
    onCancel={(event) => { event.preventDefault(); onClose(); }}
    onKeyDown={(event) => {
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); onClose(); }
    }}>
    <form onSubmit={(event) => {
      event.preventDefault();
      if (valid && !pending) onApply({ ...payload, ...(sourceText.trim() && { srcSlice: formatBitRange(src) }),
        ...(destinationText.trim() && { dstSlice: formatBitRange(dst) }) });
    }}>
      <header className="fsm-drawer-header">
        <h2 id={id}>{wire ? copy.editBitSlice : copy.connectBitSlice}</h2>
        <button className="popover-close" type="button" aria-label={copy.close} onClick={onClose}>×</button>
      </header>
      <div className="bit-slice-body">
        <div className="bit-slice-fields">
          {([
            { side: 'source', pinLabel: copy.sourcePin, label: copy.sourceSlice, pin: sourcePin, peers: sources,
              fixed: prompt.source, exclude: destination, full: sourceFull, value: sourceText, update: setSourceText,
              range: src, mapped: sourceMapped, invalid: sourceInvalid },
            { side: 'destination', pinLabel: copy.destinationPin, label: copy.destinationSlice, pin: destinationPin, peers: destinations,
              fixed: prompt.destination, exclude: source, full: destinationFull, value: destinationText, update: setDestinationText,
              range: dst, mapped: destinationMapped, invalid: destinationInvalid },
          ] as const).map(({ side, pinLabel, label, pin, peers, fixed, exclude, full, value, update, range, mapped, invalid }) =>
            <div className="bit-slice-field" key={side}>
              {fixed ? <div className="bit-slice-pin"><span>{pinLabel}</span><strong>{fixed}</strong></div> :
                <label>{pinLabel}
                  <select value={pin?.endpoint ?? ''} disabled={pending} onChange={(event) => choose(side, event.target.value)}>
                    <option value="">{copy.selectPin}</option>
                    {peers.filter(({ endpoint }) => endpoint !== exclude).map(({ endpoint }) =>
                      <option key={endpoint} value={endpoint}>{endpoint}</option>)}
                  </select>
                </label>}
              {full && <><label>{label}
                <span className="bit-slice-input">
                  <input value={value} placeholder={formatBitRange(full)} spellCheck={false} autoComplete="off" disabled={pending}
                    aria-invalid={invalid || widthMismatch || (side === 'destination' && Boolean(conflict))}
                    onChange={(event) => update(event.target.value)} />
                  {range && <span>{copy.bitWidth(bitWidth(range))}</span>}
                </span>
              </label>
              <RangeBar full={full} ranges={range && sourcePin && destinationPin ? [...mapped, range] : mapped}
                label={label} language={language} /></>}
            </div>)}
        </div>
        <div className="bit-slice-legend">
          <span data-status="mapped">{copy.sliceMapped}</span><span data-status="overlap">{copy.sliceOverlap}</span>
          <span data-status="gap">{copy.sliceGap}</span>
        </div>
        <div aria-live="polite">
          {(sourceInvalid || destinationInvalid) && <p className="mapping-error">{copy.sliceSyntax}</p>}
          {widthMismatch && <p className="mapping-error">{copy.sliceWidth(sourceWidth, destinationWidth)}</p>}
          {conflict ? <p className="mapping-error">{copy.destinationOverlap}</p> :
            repeats && <p className="bit-slice-warning">{copy.sourceOverlap}</p>}
        </div>
        {error && <p className="mapping-error" role="alert">{error}</p>}
        <button className="mapping-apply" type="submit" disabled={!valid || pending}>{copy.applySlice}</button>
      </div>
    </form>
  </dialog>;
}
