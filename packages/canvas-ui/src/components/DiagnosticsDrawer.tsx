import { useState } from 'react';
import { diagnosticCategories, type Diagnostic, type DiagnosticCategory, type DiagnosticTarget } from '../diagnostics';
import { strings } from '../i18n';
import type { Language } from '../types';
import { SignoffPanel } from './SignoffPanel';

type DiagnosticProps = { issues: Diagnostic[]; language: Language };

function countByCategory(issues: Diagnostic[]) {
  const counts = new Map<DiagnosticCategory, number>();
  for (const { category } of issues) counts.set(category, (counts.get(category) ?? 0) + 1);
  return counts;
}

export function DiagnosticsPill({ issues, language, open, aboveMinimap, onClick }: DiagnosticProps & {
  open: boolean; aboveMinimap: boolean; onClick: () => void;
}) {
  const copy = strings(language);
  const counts = countByCategory(issues);
  return <button type="button" className="diagnostics-pill" data-clean={!issues.length} data-raised={aboveMinimap}
    aria-haspopup="dialog" aria-expanded={open} title={copy.diagnostics} onClick={onClick}>
    <span className="diagnostics-total"><span aria-hidden="true">{issues.length ? '⚠' : '✓'}</span> {copy.diagnosticCount(issues.length)}</span>
    {!!issues.length && <span className="diagnostics-counts">
      {diagnosticCategories.filter((category) => counts.has(category)).map((category) =>
        <span key={category}>{category} {counts.get(category)}</span>)}
    </span>}
  </button>;
}

export function DiagnosticsDrawer({ issues, language, onClose, onFocus }: DiagnosticProps & {
  onClose: () => void; onFocus: (target: DiagnosticTarget) => void;
}) {
  const copy = strings(language);
  const [filter, setFilter] = useState<DiagnosticCategory | ''>('');
  const counts = countByCategory(issues);
  const groups = diagnosticCategories.filter((category) => (filter === '' || filter === category) && counts.has(category));
  return <SignoffPanel title={copy.diagnostics} language={language} onClose={onClose} className="diagnostics-drawer">
    <div className="signoff-body">
      <select aria-label={copy.diagnosticFilter} value={filter}
        onChange={(event) => setFilter(event.target.value as DiagnosticCategory | '')}>
        <option value="">{copy.allSignals} · {issues.length}</option>
        {diagnosticCategories.map((category) => <option value={category} key={category}>
          {copy.diagnosticCategories[category]} · {counts.get(category) ?? 0}
        </option>)}
      </select>
      {!groups.length && <p className="signoff-empty">{copy.diagnosticEmpty}</p>}
      {groups.map((category) => <section className="diagnostics-group" key={category}>
        <h3>{copy.diagnosticCategories[category]} <span>{counts.get(category)}</span></h3>
        <ul>{issues.filter((issue) => issue.category === category).map(({ code, message, target, severity }, index) => {
          const content = <><span className="diagnostic-code" data-severity={severity}>{code}</span><span>{message}</span></>;
          return <li key={index}>{target ? <button type="button" onClick={() => onFocus(target)}>{content}</button> :
            <div title={copy.diagnosticNoTarget}>{content}</div>}</li>;
        })}</ul>
      </section>)}
    </div>
  </SignoffPanel>;
}
