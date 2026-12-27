import { strings } from '../i18n';
import type { ArchitectureDiffReport, DiffStatus, GitRefOption, Language } from '../types';
import { SignoffPanel } from './SignoffPanel';

interface Props {
  language: Language;
  diff?: ArchitectureDiffReport;
  gitRefs: GitRefOption[];
  selectedRef: string;
  pending?: boolean;
  error?: string;
  onSelectRef: (gitRef: string) => void;
  onCompare: (gitRef: string) => void;
  onExitDiff: () => void;
  onFocusNode: (nodeId: string, endpoint?: string) => void;
  onFocusEdge: (edgeId?: string, netName?: string) => void;
  onClose: () => void;
}

const defaultRefs: GitRefOption[] = [
  { ref: 'HEAD', label: 'HEAD' },
  { ref: 'HEAD~1', label: 'HEAD~1' },
  { ref: 'main', label: 'main' },
];

const statusLabel: Record<DiffStatus, string> = {
  added: 'NEW',
  removed: 'DEL',
  modified: 'MOD',
  unchanged: 'EQ',
};

function formatCrossingPill(status: string, kind: string, language: Language) {
  const tag = kind.toUpperCase();
  if (status === 'resolved' || status === 'removed') return language === 'zh' ? `${tag} ✓ 已解决` : `${tag} ✓ Resolved`;
  if (status === 'new' || status === 'added') return language === 'zh' ? `⚠ 新增 ${tag}` : `⚠ New ${tag}`;
  return `${tag} · ${status}`;
}

export function ArchDiffDrawer({
  language, diff, gitRefs, selectedRef, pending, error,
  onSelectRef, onCompare, onExitDiff, onFocusNode, onFocusEdge, onClose,
}: Props) {
  const copy = strings(language);
  const refs = gitRefs.length ? gitRefs : defaultRefs;
  const effectiveRef = selectedRef || refs[0].ref;
  const options = refs.some((item) => item.ref === effectiveRef)
    ? refs
    : [{ ref: effectiveRef, label: effectiveRef }, ...refs];
  const summary = diff?.summary;
  const netCount = summary ? summary.addedNets + summary.removedNets + summary.modifiedNets : 0;
  const resolvedCrossings = summary?.resolvedCrossings ?? 0;
  const newCrossings = summary?.newCrossings ?? 0;
  const hasAnyDiff = Boolean(
    diff && (
      diff.instanceDiffs.length || diff.netDiffs.length || diff.topPortDiffs.length ||
      diff.tieOffDiffs.length || diff.crossingDiffs.length
    ),
  );

  return (
    <SignoffPanel title={copy.archDiffTitle} language={language} onClose={onClose}>
      <div className="arch-diff-controls">
        <label className="arch-diff-ref-field">
          <span>{copy.diffBaseRef}</span>
          <select aria-label={copy.diffBaseRef} value={effectiveRef} disabled={pending}
            onChange={(event) => onSelectRef(event.target.value)}>
            {options.map((option) => <option key={option.ref} value={option.ref}>{option.label}</option>)}
          </select>
        </label>
        <button type="button" className="signoff-primary" disabled={pending || !effectiveRef}
          onClick={() => onCompare(effectiveRef)}>
          {pending ? copy.diffComparing : copy.diffCompare}
        </button>
      </div>
      <div className="signoff-body arch-diff-body">
        {(error || diff?.error) && <p className="signoff-alert" role="alert">{error || diff?.error}</p>}
        {!diff && !error && <p className="signoff-empty">{copy.diffPrompt}</p>}
        {diff && summary && <>
          <div className="arch-diff-header-meta">
            <code>{diff.baseLabel} → {diff.headLabel}</code>
          </div>
          <div className="arch-diff-summary" aria-label={copy.archDiffTitle}>
            <span className="diff-summary-pill" data-diff="added">+{summary.addedInstances} IP</span>
            <span className="diff-summary-pill" data-diff="removed">-{summary.removedInstances} IP</span>
            {summary.modifiedInstances > 0 && <span className="diff-summary-pill" data-diff="modified">~{summary.modifiedInstances} IP</span>}
            <span className="diff-summary-pill" data-diff="modified">{copy.diffNetSummary(netCount)}</span>
            {resolvedCrossings > 0 && <span className="diff-summary-pill" data-diff="added">{copy.diffResolvedCdc(resolvedCrossings)}</span>}
            {newCrossings > 0 && <span className="diff-summary-pill" data-diff="removed">{copy.diffNewCdc(newCrossings)}</span>}
          </div>
          {!hasAnyDiff && <p className="signoff-empty">{copy.diffEmpty}</p>}
          {diff.instanceDiffs.length > 0 && <section className="arch-diff-section">
            <h3>{copy.diffInstances} ({diff.instanceDiffs.length})</h3>
            <ul className="arch-diff-list">
              {diff.instanceDiffs.map((item) => <li key={`${item.status}:${item.name}`}>
                <button type="button" className="arch-diff-item" onClick={() => onFocusNode(item.name)}>
                  <span className="diff-status-pill" data-diff={item.status}>{statusLabel[item.status]}</span>
                  <span className="arch-diff-item-main">
                    <strong>{item.name}</strong>
                    {(item.detail || item.module) && <small>{item.detail ?? item.module}</small>}
                  </span>
                </button>
              </li>)}
            </ul>
          </section>}
          {diff.netDiffs.length > 0 && <section className="arch-diff-section">
            <h3>{copy.diffNets} ({diff.netDiffs.length})</h3>
            <ul className="arch-diff-list">
              {diff.netDiffs.map((item, idx) => <li key={`${item.status}:${item.edgeId ?? item.netName}:${idx}`}>
                <button type="button" className="arch-diff-item" onClick={() => onFocusEdge(item.edgeId, item.netName)}>
                  <span className="diff-status-pill" data-diff={item.status}>{statusLabel[item.status]}</span>
                  <span className="arch-diff-item-main">
                    <strong>{item.netName}</strong>
                    {(item.detail || item.source || item.target) && <small>
                      {item.detail ?? [item.source, item.target].filter(Boolean).join(' → ')}
                    </small>}
                  </span>
                </button>
              </li>)}
            </ul>
          </section>}
          {diff.topPortDiffs.length > 0 && <section className="arch-diff-section">
            <h3>{copy.diffTopPorts} ({diff.topPortDiffs.length})</h3>
            <ul className="arch-diff-list">
              {diff.topPortDiffs.map((item) => <li key={`${item.status}:${item.name}`}>
                <button type="button" className="arch-diff-item" onClick={() => onFocusNode('', `TOP:${item.name}`)}>
                  <span className="diff-status-pill" data-diff={item.status}>{statusLabel[item.status]}</span>
                  <span className="arch-diff-item-main">
                    <strong>TOP:{item.name}</strong>
                    {(item.detail || item.direction) && <small>
                      {item.detail ?? [item.direction, item.newWidth != null ? `${item.newWidth}b` : ''].filter(Boolean).join(' · ')}
                    </small>}
                  </span>
                </button>
              </li>)}
            </ul>
          </section>}
          {diff.tieOffDiffs.length > 0 && <section className="arch-diff-section">
            <h3>{copy.diffTieOffs} ({diff.tieOffDiffs.length})</h3>
            <ul className="arch-diff-list">
              {diff.tieOffDiffs.map((item) => <li key={`${item.status}:${item.endpoint}`}>
                <button type="button" className="arch-diff-item"
                  onClick={() => onFocusNode(item.endpoint.split('.')[0], item.endpoint)}>
                  <span className="diff-status-pill" data-diff={item.status}>{statusLabel[item.status]}</span>
                  <span className="arch-diff-item-main">
                    <strong>{item.endpoint}</strong>
                    <small>{item.detail ?? `${item.oldValue ?? '—'} → ${item.newValue ?? '—'}`}</small>
                  </span>
                </button>
              </li>)}
            </ul>
          </section>}
          {diff.crossingDiffs.length > 0 && <section className="arch-diff-section">
            <h3>{copy.diffCrossings} ({diff.crossingDiffs.length})</h3>
            <ul className="arch-diff-list">
              {diff.crossingDiffs.map((item, idx) => {
                const diffKind = item.status === 'resolved' || item.status === 'removed' ? 'added' : 'removed';
                return <li key={`${item.kind}:${item.netName}:${idx}`}>
                  <button type="button" className="arch-diff-item" onClick={() => onFocusEdge(item.edgeId, item.netName)}>
                    <span className="diff-status-pill" data-diff={diffKind}>
                      {formatCrossingPill(item.status, item.kind, language)}
                    </span>
                    <span className="arch-diff-item-main">
                      <strong>{item.netName}</strong>
                      {(item.detail || item.sourceDomain) && <small>
                        {item.detail ?? `${item.sourceDomain ?? '?'} → ${item.targetDomain ?? '?'}`}
                      </small>}
                    </span>
                  </button>
                </li>;
              })}
            </ul>
          </section>}
        </>}
      </div>
      {diff && <footer className="signoff-footer">
        <button type="button" className="arch-diff-exit" onClick={onExitDiff}>{copy.diffExit}</button>
      </footer>}
    </SignoffPanel>
  );
}
