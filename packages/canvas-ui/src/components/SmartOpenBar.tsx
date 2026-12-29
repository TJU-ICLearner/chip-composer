import { useState } from 'react';
import { strings } from '../i18n';
import type { EditMode, Issue, Language, OpenProgress, SessionMode } from '../types';

export interface RtlSourceActions {
  path: string;
  hunkCount?: number;
  partialImport?: boolean;
  onOpen: () => void;
  onPreviewDiff: () => void;
  onApplyPatch?: () => void;
  patchDisabled?: boolean;
}

const labels = {
  en: {
    draft: 'Draft (Unsaved)', inspect: 'Inspect · Read-only', save: 'Save as .chip.yaml',
    issues: (count: number) => `Import Notes (${count})`,
    noYaml: 'This import has no project YAML to save.', applyPatch: 'Apply Patch to Original RTL',
    rtlChanged: 'RTL Changed · Reload', refresh: 'Refresh RTL', unmapped: 'Unmapped RTL', info: 'Import details',
    phases: ['Scanning files', 'Parsing units', 'Building hierarchy'], cancel: 'Cancel', cancelling: 'Cancelling…',
  },
  zh: {
    draft: '草稿（未保存）', inspect: '只读透视', save: '另存为 .chip.yaml',
    issues: (count: number) => `导入说明 (${count})`,
    noYaml: '本次导入没有可保存的项目 YAML。', applyPatch: '应用补丁到原 RTL',
    rtlChanged: 'RTL 已更新 · 重新加载', refresh: '刷新 RTL', unmapped: '未映射的 RTL', info: '导入详情',
    phases: ['扫描文件', '解析单元', '建立层次'], cancel: '取消', cancelling: '正在取消…',
  },
};

export function SmartOpenBar({ progress, mode, issues = [], language, onCancel, onSave, pending, error, rtlSource, editMode, canSaveDraft, rtlChanged, onReload, onReveal }: {
  progress?: OpenProgress; mode?: SessionMode; issues?: Issue[]; language: Language;
  onCancel: (scanId: string) => void; onSave?: () => void; pending?: boolean; error?: string;
  rtlSource?: RtlSourceActions; editMode?: EditMode; canSaveDraft?: boolean; rtlChanged?: boolean;
  onReload?: () => void; onReveal?: (path: string, line: number) => void;
}) {
  const [cancelledScan, setCancelledScan] = useState<string>();
  const [showIssues, setShowIssues] = useState(false);
  const copy = labels[language];
  const i18n = strings(language);
  const phase = progress ? Math.max(0, ['walk', 'parse', 'elaborate'].indexOf(progress.phase)) : -1;
  const canSave = mode === 'draft' || mode === 'inspect';
  const hunkCount = rtlSource?.hunkCount ?? 0;
  if (!progress && !canSave && !rtlSource && !issues.length && !error && !rtlChanged) return null;

  return <div className="smart-open-bar">
    {progress && <section className="smart-open-progress" aria-label={copy.phases[phase]}>
      <ol>{copy.phases.map((label, index) => <li key={label} data-done={index < phase}
        aria-current={index === phase ? 'step' : undefined}>{label}</li>)}</ol>
      <progress aria-label={copy.phases[phase]} max={progress.total && progress.total > 0 ? progress.total : undefined}
        value={progress.total && progress.total > 0 ? progress.done : undefined} />
      <button type="button" disabled={cancelledScan === progress.scanId} onClick={() => {
        setCancelledScan(progress.scanId);
        onCancel(progress.scanId);
      }}>{cancelledScan === progress.scanId ? copy.cancelling : copy.cancel}</button>
    </section>}
    {rtlChanged && <button type="button" className="rtl-reload" onClick={onReload}>{copy.rtlChanged}</button>}
    {(canSave || rtlSource || issues.length > 0) && <div className="smart-open-status">
      {canSave && <><span>{copy[mode]}</span>
        <button type="button" disabled={pending || !onSave || canSaveDraft === false}
          title={canSaveDraft === false ? copy.noYaml : undefined} onClick={onSave}>{copy.save}</button></>}
      {!rtlChanged && onReload && (canSave || rtlSource) && <button type="button" onClick={onReload}>{copy.refresh}</button>}
      {rtlSource && <>
        <button type="button" onClick={rtlSource.onOpen} title={rtlSource.path}>{i18n.originalRtl}</button>
        <button type="button" onClick={rtlSource.onPreviewDiff}
          aria-label={hunkCount > 0 ? `${i18n.previewRtlDiff} (${i18n.patchHunks(hunkCount)})` : undefined}>
          {i18n.previewRtlDiff}{hunkCount > 0 && <span className="rtl-diff-count" aria-hidden="true">{hunkCount}</span>}
        </button>
        {editMode && editMode !== 'readonly' && rtlSource.onApplyPatch &&
          <button type="button" disabled={rtlSource.patchDisabled} onClick={rtlSource.onApplyPatch}>{copy.applyPatch}</button>}
        {rtlSource.partialImport && <span className="rtl-protection" role="status">{i18n.surgicalPatchProtection}</span>}
      </>}
      {issues.length > 0 && <button type="button" className="issue-count" aria-expanded={showIssues}
        onClick={() => setShowIssues(!showIssues)}>{copy.issues(issues.length)}</button>}
    </div>}
    {showIssues && [true, false].map((unmapped) => {
      const notes = issues.filter(({ code }) => (code.toLowerCase() === 'unmapped_rtl') === unmapped);
      return notes.length ? <section key={String(unmapped)} className="import-notes">
        <h3>{unmapped ? copy.unmapped : copy.info}</h3><IssueList issues={notes} onReveal={onReveal} />
      </section> : null;
    })}
    {error && <p role="alert" className="mapping-error">{error}</p>}
  </div>;
}

export function IssueList({ issues, onReveal }: { issues: Issue[]; onReveal?: (path: string, line: number) => void }) {
  return <ul className="issue-list">{issues.map(({ code, severity, message, path, line, rtlFile, rtlLine, expression }, index) => {
    const source = rtlFile || path;
    const location = rtlLine || line;
    const label = source && `${source}${location ? `:${location}` : ''}`;
    return <li key={`${code}-${index}`} data-severity={severity}>
      {message}{expression && <code> {expression}</code>}
      {label && <small>{onReveal && location ? <button type="button" onClick={() => onReveal(source!, location)}>
        {label}
      </button> : label}</small>}
    </li>;
  })}</ul>;
}
