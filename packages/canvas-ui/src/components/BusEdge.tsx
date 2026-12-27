import { BaseEdge, EdgeLabelRenderer, getSmoothStepPath, type Edge, type EdgeProps } from '@xyflow/react';
import type { CSSProperties, MouseEvent } from 'react';
import { cdcStatus, crossingColors, type DomainMode } from '../domains';
import { inferSignalKind, structuredMembers } from '../graph';
import { strings } from '../i18n';
import type { Point } from '../layout/geometry';
import type { CanvasEdge, Language, PowerCrossing, SignalKind, Theme } from '../types';
import type { Crossing } from './SyncInsertPopover';

export type BusFlowEdge = Edge<{
  wire: CanvasEdge;
  protocol: string;
  active: boolean;
  route?: Point[];
  activeSignalFilter?: SignalKind | null;
  domain?: { mode: DomainMode; color: string; matches?: boolean };
  clockEndpoints?: [string, string];
  theme?: Theme;
  traced?: boolean;
  sliceLabelFraction?: number;
  markerPrefix: string;
  language?: Language;
  readOnly?: boolean;
  onEditMapping?: (wire: CanvasEdge, screenX: number, screenY: number) => void;
  onInsertSync?: (wire: CanvasEdge, crossing: Crossing, anchor: Point) => void;
  onEditSlice?: (wire: CanvasEdge) => void;
  onWireContext?: (wire: CanvasEdge, anchor: Point) => void;
}, 'bus'>;

function markerId(prefix: string, kind: SignalKind, color?: string) {
  return `${prefix}-${kind}${color ? `-${color.replace(/[^a-z0-9]+/gi, '-')}` : ''}`;
}

export function signalMarkerProps(kind: SignalKind, prefix: string, color?: string) {
  if (kind !== 'irq' && kind !== 'inout') return {};
  const marker = `url(#${markerId(prefix, kind, color)})`;
  return { markerEnd: marker, markerStart: kind === 'inout' ? marker : undefined };
}

export function SignalMarkers({ prefix, theme = 'dark', domainColors = [] }: { prefix: string; theme?: Theme; domainColors?: string[] }) {
  const colors = [undefined, ...new Set([
    ...domainColors, crossingColors.planned[theme], crossingColors.unplanned[theme], crossingColors.rdc[theme],
  ])];
  return (
    <svg className="signal-markers" width="0" height="0" aria-hidden="true">
      <defs>
        {(['irq', 'inout'] as const).flatMap((kind) => colors.map((color) => {
          const id = markerId(prefix, kind, color);
          return <marker key={id} id={id} className={`signal-${kind}`} style={color ? { fill: color } : undefined}
            orient="auto-start-reverse" viewBox="0 0 12 10" refX="12" refY="5" markerWidth="12" markerHeight="10"
            markerUnits="userSpaceOnUse"><path d="M 0 1 L 8 5 L 0 9 Z" /></marker>;
        }))}
      </defs>
    </svg>
  );
}

function moveToward(from: Point, to: Point, radius: number) {
  const length = Math.hypot(from.x - to.x, from.y - to.y);
  const scale = length === 0 ? 0 : Math.min(radius / length, 0.5);
  return `${from.x + (to.x - from.x) * scale},${from.y + (to.y - from.y) * scale}`;
}

function powerCrossingBadges(wire: CanvasEdge) {
  const crossings = new Map<string, PowerCrossing>();
  for (const crossing of [wire.powerCrossing, ...structuredMembers(wire).map((member) => member.powerCrossing)]) {
    if (crossing) crossings.set(JSON.stringify(crossing), crossing);
  }
  return [...crossings];
}

function routedPath(points: Point[], sliceLabelFraction?: number) {
  let path = `M${points[0].x},${points[0].y}`;
  let labelX = 0;
  let labelY = 0;
  let longest = -1;
  for (let index = 1; index < points.length; index++) {
    const previous = points[index - 1];
    const corner = points[index];
    const next = points[index + 1];
    const length = Math.hypot(corner.x - previous.x, corner.y - previous.y);
    if (previous.y === corner.y && length > longest) {
      longest = length;
      labelX = (previous.x + corner.x) / 2;
      labelY = corner.y;
    }
    path += next
      ? ` L${moveToward(corner, previous, 8)} Q${corner.x},${corner.y} ${moveToward(corner, next, 8)}`
      : ` L${corner.x},${corner.y}`;
  }
  if (sliceLabelFraction !== undefined) {
    for (let index = points.length - 1; index > 0; index--) {
      const [from, to] = [points[index - 1], points[index]];
      if (from.y === to.y && Math.abs(from.x - to.x) >= 72) {
        return [path, from.x + (to.x - from.x) * sliceLabelFraction, to.y] as const;
      }
    }
  }
  const center = points[Math.floor(points.length / 2)];
  return longest >= 0 ? [path, labelX, labelY] as const : [path, center.x, center.y] as const;
}

export function BusEdge(props: EdgeProps<BusFlowEdge>) {
  const { data, selected } = props;
  if (!data) return null;
  const { wire, active, route, protocol, activeSignalFilter, traced, markerPrefix, onEditMapping, domain, theme = 'dark' } = data;
  const [path, centerX, centerY] = route && route.length > 1
    ? routedPath(route, data.sliceLabelFraction)
    : getSmoothStepPath({ ...props, borderRadius: 8, offset: 22 });
  const useTargetLeg = (!route || route.length < 2) && data.sliceLabelFraction !== undefined &&
    Math.abs(props.targetX - centerX) >= 72;
  const labelX = useTargetLeg ? centerX + (props.targetX - centerX) * data.sliceLabelFraction! : centerX;
  const labelY = useTargetLeg ? props.targetY : centerY;
  const kind = inferSignalKind(wire, protocol);
  const isInterface = kind === 'sv_interface';
  const cdc = wire.cdcCrossing;
  const status = cdcStatus(wire);
  const rdc = wire.rdcCrossing?.waived ? undefined : wire.rdcCrossing;
  const [fromClock, toClock] = cdc ? [cdc.sourceDomain, cdc.targetDomain] : data.clockEndpoints ?? [wire.clockDomain ?? '?', '?'];
  const crossing = rdc && (domain?.mode === 'reset' || !status) ? 'rdc' : status;
  const powerMode = domain?.mode === 'power';
  const powerBadges = powerMode ? powerCrossingBadges(wire) : [];
  const stroke = crossing && !powerMode ? crossingColors[crossing][theme] : domain?.color;
  const health = wire.hasError ? 'error' : wire.hasWarning || wire.isStale ? 'warning' : '';
  const matches = domain?.matches ?? (activeSignalFilter ? activeSignalFilter === kind : undefined);
  const visible = traced ?? matches;
  const filterClass = visible === undefined ? '' : visible ? 'filtered-match' : 'dimmed';
  const mappingLabel = wire.invert ? wire.mappingLabel.replace(/^~\s*/, '') : wire.mappingLabel;
  const label = mappingLabel || (!isInterface && wire.isBus ? wire.label : '');
  const editable = mappingLabel && !wire.isBus && !data.readOnly && onEditMapping && wire.allowedMappings?.length &&
    wire.sourceWidth != null && wire.targetWidth != null && wire.sourceWidth !== wire.targetWidth;
  const badge = {
    'data-health': health || undefined,
    'data-mapping': Boolean(mappingLabel),
  };
  const colorClass = [`signal-${kind}`, filterClass].filter(Boolean).join(' ');
  const copy = strings(data.language ?? 'en');
  const slice = [wire.srcSlice, wire.dstSlice !== wire.srcSlice && wire.dstSlice].filter(Boolean).join(' → ');
  const syncEditable = !data.readOnly && (!wire.isBus || structuredMembers(wire).length > 0) && wire.netName && data.onInsertSync;
  const cdcLabel = <><span aria-hidden="true">⚠ </span>
    <span title={syncEditable ? undefined : cdc?.suggestion}>{`CDC · ${fromClock} → ${toClock}`}</span></>;
  const rdcLabel = rdc && `${rdc.classification === 'planned' ? 'RDC ✓' : '⚠ RDC'} · ${rdc.srcResetDomain} → ${rdc.dstResetDomain}`;
  function quickInsert(event: MouseEvent<HTMLButtonElement>, crossing: Crossing) {
    event.stopPropagation();
    const rect = event.currentTarget.getBoundingClientRect();
    data?.onInsertSync?.(wire, crossing, { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 });
  }
  const content = <>{wire.invert && <span className="edge-invert" role="img" aria-label={copy.inverted} title={copy.inverted}>~</span>}
    {label && wire.invert ? ` ${label}` : label}</>;
  return (
    <>
      {!powerMode && status === 'unplanned' && <>
        <path d={path} className={`cdc-halo cdc-outer-halo ${colorClass}`} fill="none" strokeDasharray="none" aria-hidden="true"
          stroke={crossingColors.cdcHalo[theme]} />
        <path d={path} className={`cdc-halo cdc-inner-halo ${colorClass}`} fill="none" strokeDasharray="none" aria-hidden="true"
          stroke={crossingColors.unplanned[theme]} />
      </>}
      {!powerMode && rdc && <path d={path} className={`rdc-halo ${colorClass}`} fill="none" strokeDasharray="none" aria-hidden="true"
        stroke={crossingColors.rdc[theme]} />}
      <BaseEdge id={props.id} path={path} interactionWidth={18}
        style={{ strokeDasharray: 'none', stroke, '--signal-color': stroke } as CSSProperties}
        {...signalMarkerProps(kind, markerPrefix, stroke)}
        className={['bus-edge', `signal-${kind}`, wire.concatTarget && 'concat-wire', health, filterClass,
          domain && 'domain-wire', !powerMode && status && `cdc-crossing cdc-${status}`, !powerMode && rdc && 'rdc-crossing',
          (active || selected) && 'active'].filter(Boolean).join(' ')} />
      {(label || wire.invert || isInterface || (!powerMode && (status || rdc)) || slice || powerBadges.length > 0) && <EdgeLabelRenderer>
        <div className="edge-label-stack" style={{ transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)` }}
          onContextMenu={(event) => {
            if (!data.onWireContext) return;
            event.preventDefault();
            event.stopPropagation();
            data.onWireContext(wire, { x: event.clientX, y: event.clientY });
          }}>
          {isInterface && <span className={`edge-badge interface-badge ${colorClass}`}>IF{wire.interfaceType && ` · ${wire.interfaceType}`}</span>}
          {powerBadges.map(([key, power]) => {
            const route = `${power.srcDomain} → ${power.dstDomain}`;
            const protection = [power.needsIso && 'ISO', power.needsLs && 'LS'].filter(Boolean).join('+');
            const protectedWire = power.classification === 'protected';
            const label = protection || (protectedWire && /level|\bls\b/i.test(power.protectedKind ?? '') ? 'LS' : 'ISO');
            return <span key={key} className={`edge-badge power-crossing-badge ${colorClass}`} data-protection={power.classification}
              title={[protectedWire ? copy.protectedCrossing : copy.unprotectedCrossing, route, power.protectedKind].filter(Boolean).join(' · ')}>
              {protectedWire ? `${label} ✓` : `⚠ ${label} · ${route}`}
            </span>;
          })}
          {!powerMode && status === 'planned' && <span className={`edge-badge cdc-badge planned ${colorClass}`} title={copy.plannedCdc}>
            CDC ✓{wire.cdcKind && ` · ${wire.cdcKind}`}
          </span>}
          {!powerMode && status === 'unplanned' && (syncEditable ? <button type="button" aria-haspopup="dialog" title={copy.quickSyncHint}
            className={`edge-badge cdc-badge unplanned edge-command nodrag nopan ${colorClass}`}
            onClick={(event) => quickInsert(event, 'cdc')}>{cdcLabel}</button> :
            <span className={`edge-badge cdc-badge unplanned ${colorClass}`} title={copy.unplannedCdc}>{cdcLabel}</span>)}
          {!powerMode && rdc && (syncEditable && rdc.classification !== 'planned' ? <button type="button" aria-haspopup="dialog" title={copy.quickSyncHint}
            className={`edge-badge rdc-badge edge-command nodrag nopan ${colorClass}`}
            onClick={(event) => quickInsert(event, 'rdc')}>{rdcLabel}</button> :
            <span className={`edge-badge rdc-badge ${colorClass}`} title={copy.rdc}>{rdcLabel}</span>)}
          {slice && (!data.readOnly && !wire.isBus && data.onEditSlice ? <button type="button" title={copy.editBitSlice} aria-haspopup="dialog"
            className={`edge-badge slice-badge edge-command nodrag nopan ${colorClass}`}
            onClick={(event) => { event.stopPropagation(); data.onEditSlice?.(wire); }}>{slice}</button> :
            <span className={`edge-badge slice-badge ${colorClass}`}>{slice}</span>)}
          {(label || wire.invert) && (editable ? <button type="button" className={`edge-badge mapping-editable nodrag nopan ${colorClass}`} {...badge}
            title={copy.editMapping}
            onClick={(event) => { event.stopPropagation(); onEditMapping(wire, event.clientX, event.clientY); }}>{content}</button> :
            <span className={`edge-badge ${colorClass}`} {...badge}>{content}</span>)}
        </div>
      </EdgeLabelRenderer>}
    </>
  );
}
