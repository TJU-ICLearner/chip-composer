import { useId, useLayoutEffect, useRef, type ReactNode } from 'react';
import { strings } from '../i18n';
import type { Language } from '../types';

export function SignoffPanel({ title, language, onClose, modal, className = '', children }: {
  title: string; language: Language; onClose: () => void; modal?: boolean; className?: string; children: ReactNode;
}) {
  const id = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    const previous = close.current?.ownerDocument.activeElement;
    const element = dialog.current;
    if (element?.showModal) element.showModal();
    else element?.setAttribute('open', '');
    close.current?.focus({ preventScroll: true });
    return () => {
      if (element?.close) element.close();
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus({ preventScroll: true });
    };
  }, []);

  const content = <>
    <header className="signoff-header">
      <h2 id={id}>{title}</h2>
      <button className="popover-close" ref={close} type="button" aria-label={strings(language).close} onClick={onClose}>×</button>
    </header>
    {children}
  </>;
  function handleEscape(event: React.KeyboardEvent) {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    event.stopPropagation();
    onClose();
  }
  return modal ? <dialog className={`signoff-panel signoff-modal nodrag nopan ${className}`} ref={dialog} aria-labelledby={id}
    onKeyDown={handleEscape}
    onCancel={(event) => { event.preventDefault(); onClose(); }}>{content}</dialog> :
    <aside className={`signoff-panel signoff-drawer nodrag nopan ${className}`} role="dialog" aria-labelledby={id}
      onKeyDown={handleEscape}>{content}</aside>;
}

export function SignoffTabs({ labels, selected, onSelect, children, title }: {
  labels: [string, string]; selected: 0 | 1; onSelect: (tab: 0 | 1) => void; children: ReactNode; title: string;
}) {
  const id = useId();
  return <>
    <div className="signoff-tabs" role="tablist" aria-label={title} onKeyDown={(event) => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const tab = event.key === 'Home' ? 0 : event.key === 'End' ? 1 : selected === 0 ? 1 : 0;
      onSelect(tab);
      event.currentTarget.querySelectorAll('button')[tab].focus();
    }}>
      {labels.map((label, index) => <button key={label} type="button" id={`${id}-${index}`} role="tab"
        aria-controls={`${id}-panel`} aria-selected={selected === index} tabIndex={selected === index ? 0 : -1}
        onClick={() => onSelect(index === 0 ? 0 : 1)}>{label}</button>)}
    </div>
    <div className="signoff-body" role="tabpanel" tabIndex={0} id={`${id}-panel`} aria-labelledby={`${id}-${selected}`}>
      {children}
    </div>
  </>;
}
