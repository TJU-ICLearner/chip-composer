import { strings } from '../i18n';
import type { Language, SmokeSimResult } from '../types';
import { SignoffPanel } from './SignoffPanel';

export function SmokeSimModal({ result, language, onClose }: { result: SmokeSimResult; language: Language; onClose: () => void }) {
  const copy = strings(language);
  const lines = [result.stdout.trim(), result.stderr.trim()].filter(Boolean).join('\n\n').split('\n');
  const log = lines.slice(-100).join('\n').slice(-8000);
  const metrics = [
    [copy.smokeCycles, result.cyclesRun], [copy.smokeDuration, `${result.durationMs} ms`],
    [copy.smokeClocks, result.clocksDriven.join(', ') || '—'], [copy.smokeResets, result.resetsDriven.join(', ') || '—'],
    [copy.smokeOutputs, result.outputsChecked], [copy.smokeExit, result.exitCode ?? '—'],
  ];
  return <SignoffPanel title={copy.smokeResult} language={language} onClose={onClose} modal>
    <div className="signoff-body smoke-result">
      <p className="smoke-result-title"><strong data-passed={result.passed}>{result.passed ? 'PASS' : 'FAIL'}</strong>
        <code>{result.topModule}</code></p>
      <p>{result.summary}</p>
      <dl>{metrics.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
      {log && <details><summary>{copy.smokeLog}</summary><pre>{log}</pre></details>}
    </div>
  </SignoffPanel>;
}
