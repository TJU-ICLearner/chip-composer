import { useState } from 'react';
import { strings } from '../i18n';
import type { ClockResetTreeNode, ClockResetTreeReport, Language } from '../types';
import { SignoffPanel, SignoffTabs } from './SignoffPanel';

function Branch({ nodes, reset, focus, onFocusIp }: {
  nodes: ClockResetTreeNode[]; reset: boolean; focus: (label: string) => string; onFocusIp: (id: string, endpoint?: string) => void;
}) {
  return <ul className="signoff-tree">
    {nodes.map(({ label, nodeId, endpoint, polarity, children }, index) => {
      const targetId = nodeId ?? (endpoint && !endpoint.startsWith('TOP:') ? endpoint.split('.')[0] : undefined);
      return <li key={JSON.stringify([label, endpoint, index])}>
        <div className="tree-line">
          <span className="tree-icon" aria-hidden="true">{targetId ? '◇' : reset ? '↻' : '◷'}</span>
          {targetId ? <button type="button" title={focus(targetId)} onClick={() => onFocusIp(targetId, endpoint)}>{label}</button> : <strong>{label}</strong>}
          {polarity && <span className="signoff-pill" data-polarity={polarity}>{polarity}</span>}
        </div>
        {!!children?.length && <Branch nodes={children} reset={reset} focus={focus} onFocusIp={onFocusIp} />}
      </li>;
    })}
  </ul>;
}

export function ClockResetTreeDrawer({ report, language, onFocusIp, onClose }: {
  report?: ClockResetTreeReport; language: Language; onFocusIp: (id: string, endpoint?: string) => void; onClose: () => void;
}) {
  const copy = strings(language);
  const [tab, setTab] = useState<0 | 1>(0);
  const nodes = (tab === 0 ? report?.clockTrees : report?.resetTrees) ?? [];
  const mismatches = report?.issues?.filter(({ code }) => code === 'RESET_POLARITY_MISMATCH') ?? [];
  return <SignoffPanel title={copy.clockResetTrees} language={language} onClose={onClose}>
    <SignoffTabs title={copy.clockResetTrees} labels={[copy.clockTree, copy.resetTree]} selected={tab} onSelect={setTab}>
      {tab === 1 && mismatches.length > 0 && <div className="signoff-alert" role="alert">
        <strong>{copy.resetMismatch} · <code>RESET_POLARITY_MISMATCH</code></strong>
        <ul>{mismatches.map(({ message }, index) => <li key={index}>{message}</li>)}</ul>
      </div>}
      {nodes.length ? <Branch nodes={nodes} reset={tab === 1} focus={copy.focusIp} onFocusIp={onFocusIp} /> :
        <p className="signoff-empty">{copy.treeEmpty}</p>}
    </SignoffTabs>
  </SignoffPanel>;
}
