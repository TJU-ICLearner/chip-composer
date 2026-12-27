import { useId, useState, type FormEvent } from 'react';
import { strings } from '../i18n';
import type { DftBroadcast, DftPinMatch, Language } from '../types';
import { SignoffPanel } from './SignoffPanel';

export function DftBroadcastModal({ pins = [], language, pending, error, readOnly, onClose, onBroadcast }: {
  pins?: DftPinMatch[]; language: Language; pending?: boolean; error?: string; readOnly?: boolean;
  onClose: () => void; onBroadcast: (payload: DftBroadcast) => void;
}) {
  const id = useId();
  const copy = strings(language);
  const [selection, setSelection] = useState<string>();
  const [names, setNames] = useState<Record<string, string>>({});
  const [choices, setChoices] = useState<Record<string, ReadonlySet<string>>>({});
  const groups = new Map<string, DftPinMatch[]>();
  for (const pin of pins) {
    if (!groups.has(pin.signalKind)) groups.set(pin.signalKind, []);
    groups.get(pin.signalKind)!.push(pin);
  }
  const kinds = [...groups.keys()].sort();
  const signalKind = selection && groups.has(selection) ? selection : kinds[0];
  const matches = groups.get(signalKind) ?? [];
  const eligible = matches.filter(({ connected }) => !connected).map(({ endpoint }) => endpoint);
  const checked = choices[signalKind] ?? new Set(eligible);
  const targets = eligible.filter((endpoint) => checked.has(endpoint));
  const name = names[signalKind] ?? signalKind ?? '';
  const topPortName = name.trim();
  const badName = Boolean(topPortName && !/^[a-zA-Z_][\w$]*$/.test(topPortName));

  function chooseTargets(next: string[]) {
    setChoices((previous) => ({ ...previous, [signalKind]: new Set(next) }));
  }

  function broadcast(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!signalKind || !targets.length || badName || pending || readOnly) return;
    onBroadcast({ signalKind, ...(topPortName && { topPortName }), targets });
  }

  return <SignoffPanel modal title={copy.dftBroadcast} language={language} onClose={onClose}>
    {!kinds.length ? <p className="signoff-body signoff-empty">{copy.noDftPins}</p> :
      <form className="dft-form" onSubmit={broadcast}>
        <div className="signoff-body">
          <div className="dft-kinds" role="group" aria-label={copy.dftBroadcast}>
            {kinds.map((kind) => <button key={kind} type="button" disabled={pending} aria-pressed={kind === signalKind}
              onClick={() => setSelection(kind)}>{kind} <small>{groups.get(kind)?.length}</small></button>)}
          </div>
          <label className="dft-name" htmlFor={`${id}-top-port`}>{copy.dftTopPort}
            <input id={`${id}-top-port`} value={name} placeholder={signalKind} autoComplete="off" spellCheck={false}
              aria-invalid={badName} aria-describedby={badName ? `${id}-name-error` : undefined}
              disabled={readOnly || pending} onChange={(event) => {
                const value = event.target.value;
                setNames((previous) => ({ ...previous, [signalKind]: value }));
              }} />
          </label>
          {badName && <p id={`${id}-name-error`} className="signoff-alert" role="alert">{copy.dftNameInvalid}</p>}
          <fieldset className="dft-targets" disabled={readOnly || pending}>
            <legend>{copy.dftTargets} · {targets.length}/{matches.length}</legend>
            {eligible.length > 1 && <label className="dft-select-all">
              <input type="checkbox" checked={targets.length === eligible.length}
                onChange={({ target }) => chooseTargets(target.checked ? eligible : [])} /> {copy.dftAllTargets}
            </label>}
            {matches.map((pin) => <label className="dft-target" key={pin.endpoint}>
              <input type="checkbox" disabled={pin.connected} checked={!pin.connected && checked.has(pin.endpoint)}
                onChange={({ target }) => chooseTargets(target.checked ? [...targets, pin.endpoint] : targets.filter((endpoint) => endpoint !== pin.endpoint))} />
              <code>{pin.endpoint}</code>
              <span className="signoff-pill" data-status={pin.connected ? 'connected' : pin.tieOff ? 'tied' : undefined}>
                {pin.connected ? copy.dftConnected : pin.tieOff ? copy.dftTied(pin.tieOff) : copy.dftUnconnected}
              </span>
            </label>)}
          </fieldset>
          {readOnly && <p className="signoff-empty">{copy.dftReadOnly}</p>}
          {error && <p className="signoff-alert" role="alert">{error}</p>}
        </div>
        <footer className="signoff-footer">
          <button type="submit" className="signoff-primary" disabled={!targets.length || badName || pending || readOnly}>
            {copy.dftBroadcastAction}{pending ? '…' : ''}
          </button>
        </footer>
      </form>}
  </SignoffPanel>;
}
