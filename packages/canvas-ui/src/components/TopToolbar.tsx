import { useImperativeHandle, useLayoutEffect, useRef, useState, type ReactNode, type Ref } from 'react';
import { busToggleLabel, strings } from '../i18n';
import type { ColorMode, DiagramFormat, FileKind, Language, Theme, VerilatorResult } from '../types';

const colorModes = ['semantic', 'clock', 'reset', 'power'] as const;
export type SignoffView = 'clockResetTrees' | 'addressMapMatrix' | 'dftBroadcast' | 'archDiff' | 'ioPadRing';
const signoffViews = ['clockResetTrees', 'addressMapMatrix', 'dftBroadcast', 'archDiff', 'ioPadRing'] as const;
export type ToolbarHandle = { dismissMenu: () => boolean };

interface Props {
  language: Language;
  colorMode: ColorMode;
  onColorMode: (mode: ColorMode) => void;
  onOpenView: (view: SignoffView) => void;
  onExportSdcUpf?: () => void;
  onRunSmokeSim?: () => void;
  smokeRunning?: boolean;
  ref?: Ref<ToolbarHandle>;
  theme: Theme;
  folded: boolean;
  cursor?: { fileKind: FileKind; line: number };
  running: boolean;
  result?: VerilatorResult;
  onSmartConnect?: () => void;
  onFold: () => void;
  onLayout: () => void;
  searchOpen: boolean;
  minimapOpen: boolean;
  canExport: boolean;
  onSearch: () => void;
  onSyncDiff?: () => void;
  syncDiffOpen?: boolean;
  onMinimap: () => void;
  onExport: (format: DiagramFormat) => void;
  onExportReviewPack?: () => void;
  onVerilator?: () => void;
  onLanguage: (language: Language) => void;
  onTheme: (theme: Theme) => void;
  onOpenYaml?: () => void;
  children?: ReactNode;
}

export function TopToolbar(props: Props) {
  const { language, theme, folded, cursor, running, result } = props;
  const copy = strings(language);
  const elapsed = result?.walltimeMs === undefined ? '' : ` · ${result.walltimeMs}ms`;
  const verilator = result ? `Verilator ${result.passed ? 'PASS' : 'FAIL'}${elapsed}` : 'Verilator';
  const themeLabel = theme === 'light' ? copy.switchDark : copy.switchLight;
  const more = language === 'zh' ? '更多操作' : 'More actions';
  const menu = useRef<HTMLDetailsElement>(null);
  const views = useRef<HTMLDivElement>(null);
  const viewsButton = useRef<HTMLButtonElement>(null);
  const [viewsOpen, setViewsOpen] = useState(false);
  const toolbar = useRef<HTMLDivElement>(null);
  const row = useRef<HTMLDivElement>(null);
  const probe = useRef<HTMLDivElement>(null);
  const [narrow, setNarrow] = useState(false);
  useImperativeHandle(props.ref, () => ({
    dismissMenu() {
      if (viewsOpen) {
        setViewsOpen(false);
        viewsButton.current?.focus();
        return true;
      }
      if (menu.current?.open) {
        menu.current.open = false;
        menu.current.querySelector('summary')?.focus();
        return true;
      }
      return false;
    },
  }), [viewsOpen]);
  useLayoutEffect(() => {
    const area = toolbar.current;
    const content = row.current;
    if (!area || !content) return;
    const update = () => {
      if (!area.clientWidth) return;
      if (!narrow) {
        setNarrow(area.clientWidth < 680 || content.scrollWidth > content.clientWidth);
        return;
      }
      const fullWidth = [...content.children].reduce((width, item) =>
        item === menu.current ? width : width + (item as HTMLElement).offsetWidth, 24);
      if (Math.max(702, fullWidth + 22) < area.clientWidth) setNarrow(false);
    };
    update();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(update);
    for (const element of [area, content, probe.current]) if (element) observer.observe(element);
    return () => observer.disconnect();
  });
  useLayoutEffect(() => {
    if (!viewsOpen) return;
    const element = views.current;
    if (!element) return;
    function dismiss(event: PointerEvent) {
      if (event.target instanceof Node && !element?.contains(event.target)) setViewsOpen(false);
    }
    element.ownerDocument.addEventListener('pointerdown', dismiss);
    return () => element.ownerDocument.removeEventListener('pointerdown', dismiss);
  }, [viewsOpen]);
  function chooseView(action: () => void) {
    setViewsOpen(false);
    viewsButton.current?.focus();
    action();
  }
  const secondaryActions = <>
    {props.onSyncDiff && <button type="button" aria-expanded={Boolean(props.syncDiffOpen)}
      onClick={props.onSyncDiff}>{copy.syncDiff}</button>}
    <button type="button" onClick={props.onLayout}><span className="toolbar-glyph" aria-hidden="true">⊞</span> {copy.autoLayout}</button>
    {props.onVerilator && <button type="button" onClick={props.onVerilator} disabled={running} title={result?.message}
      data-result={result && (result.passed ? 'pass' : 'fail')}>
      <span className="toolbar-glyph" aria-hidden="true">{result ? '▷' : '▶'}</span> {running ? copy.verilatorRunning : verilator}
    </button>}
    <button type="button" className="icon-tool" title={copy.minimap} aria-label={copy.minimap}
      aria-pressed={props.minimapOpen} onClick={props.onMinimap}><span aria-hidden="true">🗺</span></button>
    <button type="button" title={copy.exportSvg} aria-label={copy.exportSvg} disabled={!props.canExport}
      onClick={() => props.onExport('svg')}><span className="toolbar-glyph" aria-hidden="true">⬇</span> SVG</button>
    <button type="button" title={copy.exportPng} aria-label={copy.exportPng} disabled={!props.canExport}
      onClick={() => props.onExport('png')}>PNG</button>
    {props.onExportReviewPack && <button type="button" title={copy.exportReviewPack} aria-label={copy.exportReviewPack}
      disabled={!props.canExport} onClick={props.onExportReviewPack}>
      <span className="toolbar-glyph" aria-hidden="true">📋</span> {copy.reviewPack}
    </button>}
    {props.onOpenYaml && <button type="button" className="yaml-button" onClick={props.onOpenYaml}
      title={copy.openYaml} aria-label={copy.openYaml}><span className="toolbar-glyph" aria-hidden="true">{'</>'}</span> YAML</button>}
    <button type="button" className="theme-toggle" title={themeLabel} aria-label={themeLabel}
      onClick={() => props.onTheme(theme === 'light' ? 'dark' : 'light')}>
      <span aria-hidden="true" data-current={theme === 'light'}>☀</span><span aria-hidden="true">/</span>
      <span aria-hidden="true" data-current={theme === 'dark'}>☾</span>
    </button>
    <button type="button" className="language-toggle" title={copy.language}
      aria-label={copy.language} onClick={() => props.onLanguage(language === 'en' ? 'zh' : 'en')}>
      <span data-current={language === 'en'}>EN</span><span aria-hidden="true">/</span><span data-current={language === 'zh'}>中文</span>
    </button>
  </>;
  return (
    <div className="toolbar-area" ref={toolbar}>
      <div className="canvas-controls">
        <div className="canvas-toolbar" ref={row} role="toolbar" aria-label={copy.canvas}>
          {props.onSmartConnect && <button type="button" onClick={props.onSmartConnect}>
            <span className="toolbar-glyph" aria-hidden="true">✨</span> {copy.smartConnect}
          </button>}
          <button type="button" aria-pressed={folded} onClick={props.onFold}>
            <span className="toolbar-glyph" aria-hidden="true">▤</span> {busToggleLabel(language, folded)}
          </button>
          <button type="button" className="icon-tool" title={copy.search} aria-label={copy.search}
            aria-pressed={props.searchOpen} onClick={props.onSearch}><span aria-hidden="true">🔍</span></button>
          <div className="color-switcher" role="group" aria-label={copy.colorMode}>
            {colorModes.map((mode) => <button key={mode} type="button" aria-pressed={props.colorMode === mode}
              aria-label={copy.colorModes[mode]} title={copy.colorModes[mode]} onClick={() => props.onColorMode(mode)}>
              {copy.compactColorModes[mode]}
            </button>)}
          </div>
          <div ref={views} className="toolbar-views" onKeyDown={(event) => {
            if (event.key !== 'Escape' || !viewsOpen) return;
            event.stopPropagation();
            setViewsOpen(false);
            viewsButton.current?.focus();
          }} onBlur={(event) => {
            if (event.relatedTarget instanceof Node && !event.currentTarget.contains(event.relatedTarget)) setViewsOpen(false);
          }}>
            <button ref={viewsButton} type="button" className="toolbar-views-trigger" aria-expanded={viewsOpen}
              onClick={() => setViewsOpen((open) => !open)}>
              {copy.views} <span aria-hidden="true">▾</span>
            </button>
            {viewsOpen && <div className="toolbar-more-items">
              {signoffViews.map((view) => <button key={view} type="button" aria-haspopup="dialog"
                onClick={() => chooseView(() => props.onOpenView(view))}>{copy[view]}</button>)}
              {props.onExportSdcUpf && <button type="button" onClick={() => chooseView(props.onExportSdcUpf!)}>{copy.exportSdcUpf}</button>}
              {props.onRunSmokeSim && <button type="button" aria-haspopup="dialog" disabled={props.smokeRunning}
                onClick={() => chooseView(props.onRunSmokeSim!)}>{copy.runSmokeSim}</button>}
            </div>}
          </div>
          {narrow ? <><div ref={probe} className="toolbar-measure" inert aria-hidden="true">{secondaryActions}</div><details ref={menu} className="toolbar-more" onKeyDown={(event) => {
            if (event.key === 'Escape') {
              event.stopPropagation();
              if (menu.current) menu.current.open = false;
              menu.current?.querySelector('summary')?.focus();
            }
          }}>
            <summary aria-label={more} title={more}>⋯</summary>
            <div className="toolbar-more-items" onClick={() => { if (menu.current) menu.current.open = false; }}>
              {secondaryActions}
            </div>
          </details></> : <div className="toolbar-utilities">{secondaryActions}</div>}
        </div>
      </div>
      {props.children}
      {cursor && <span className="sync-pill" role="status">⇄ {copy.syncedLine(cursor.fileKind, cursor.line)}</span>}
    </div>
  );
}
