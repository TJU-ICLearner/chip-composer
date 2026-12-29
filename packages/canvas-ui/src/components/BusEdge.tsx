import { BaseEdge, EdgeLabelRenderer, getSmoothStepPath, Position, useStore, type Edge, type EdgeProps } from '@xyflow/react';
import { useEffect, useRef, useState, type CSSProperties, type KeyboardEvent, type MouseEvent, type PointerEvent as ReactPointerEvent } from 'react';
import { cdcStatus, crossingColors, type DomainMode } from '../domains';
import { inferSignalKind, structuredMembers } from '../graph';
import { strings } from '../i18n';
import type { Point } from '../layout/geometry';
import type { CanvasEdge, DiffStatus, Language, PowerCrossing, SignalKind, Theme } from '../types';
import type { Crossing } from './SyncInsertPopover';

export const diffColors: Record<'added' | 'removed' | 'modified', Record<Theme, string>> = {
  added: { light: '#059669', dark: '#10b981' },
  removed: { light: '#e11d48', dark: '#f43f5e' },
  modified: { light: '#d97706', dark: '#f59e0b' },
};

const diffLabels: Record<'added' | 'removed' | 'modified', string> = {
  added: 'NEW',
  removed: 'DEL',
  modified: 'MOD',
};

export type BusFlowEdge = Edge<{
  wire: CanvasEdge;
  protocol: string;
  active: boolean;
  focused?: boolean;
  spotlight?: boolean;
  spotlightLabel?: string;
  route?: Point[];
  waypoints?: Point[];
  diffStatus?: DiffStatus;
  diffActive?: boolean;
  activeSignalFilter?: SignalKind | null;
  domain?: { mode: DomainMode; color: string; matches?: boolean };
  clockEndpoints?: [string, string];
  theme?: Theme;
  traced?: boolean;
  sliceLabelFraction?: number;
  markerPrefix: string;
  language?: Language;
  readOnly?: boolean;
  screenToFlow?: (point: Point) => Point;
  onUpdateWaypoints?: (wire: CanvasEdge, waypoints: Point[]) => void;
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
    diffColors.added[theme], diffColors.removed[theme], diffColors.modified[theme], 'var(--cyan)',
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

function stubPoint(origin: Point, position: Position, offset = 22): Point {
  switch (position) {
    case Position.Left: return { x: origin.x - offset, y: origin.y };
    case Position.Right: return { x: origin.x + offset, y: origin.y };
    case Position.Top: return { x: origin.x, y: origin.y - offset };
    case Position.Bottom: return { x: origin.x, y: origin.y + offset };
  }
}

export function buildOrthogonalWaypointRoute(
  source: Point,
  target: Point,
  sourcePosition: Position,
  targetPosition: Position,
  waypoints: Point[],
): Point[] {
  const sOut = stubPoint(source, sourcePosition);
  const tOut = stubPoint(target, targetPosition);
  const raw: Point[] = [source, sOut];
  const pushOrthogonal = (next: Point, preferVerticalFirst = false) => {
    const prev = raw[raw.length - 1];
    if (prev.x !== next.x && prev.y !== next.y) {
      raw.push(preferVerticalFirst ? { x: prev.x, y: next.y } : { x: next.x, y: prev.y });
    }
    raw.push(next);
  };
  waypoints.forEach((wp, index) => {
    const backwardFromSource = index === 0 && (
      (sourcePosition === Position.Right && wp.x < sOut.x) ||
      (sourcePosition === Position.Left && wp.x > sOut.x)
    );
    pushOrthogonal(wp, backwardFromSource);
  });
  pushOrthogonal(tOut, false);
  raw.push(target);
  const deduped: Point[] = [];
  for (const pt of raw) {
    const prev = deduped[deduped.length - 1];
    if (prev && prev.x === pt.x && prev.y === pt.y) continue;
    if (deduped.length >= 2) {
      const a = deduped[deduped.length - 2];
      const b = deduped[deduped.length - 1];
      if ((a.x === b.x && b.x === pt.x) || (a.y === b.y && b.y === pt.y)) {
        deduped[deduped.length - 1] = pt;
        continue;
      }
    }
    deduped.push(pt);
  }
  return deduped;
}

function SpotlightWireLabel({ x, y, name }: Point & { name: string }) {
  const scale = useStore(({ transform }) => Math.max(1, 1 / transform[2]));
  return <EdgeLabelRenderer>
    <span className="spotlight-wire-label" aria-hidden="true"
      style={{ transform: `translate(${x}px, ${y}px) translate(-50%, -50%) scale(${scale})` }}>{name}</span>
  </EdgeLabelRenderer>;
}

export function BusEdge(props: EdgeProps<BusFlowEdge>) {
  const { data, selected } = props;
  const [dragWaypoints, setDragWaypoints] = useState<Point[] | undefined>();
  const cleanupDrag = useRef<(() => void) | undefined>(undefined);
  useEffect(() => () => cleanupDrag.current?.(), []);
  if (!data) return null;
  const { wire, active, route, protocol, activeSignalFilter, traced, markerPrefix, onEditMapping, domain, theme = 'dark' } = data;
  const activeWaypoints = dragWaypoints ?? (data.waypoints?.length ? data.waypoints : undefined);
  const waypointRoute = activeWaypoints
    ? buildOrthogonalWaypointRoute(
      { x: props.sourceX, y: props.sourceY },
      { x: props.targetX, y: props.targetY },
      props.sourcePosition,
      props.targetPosition,
      activeWaypoints,
    )
    : undefined;
  const effectiveRoute = waypointRoute ?? (route && route.length > 1 ? route : undefined);
  const [path, centerX, centerY] = effectiveRoute
    ? routedPath(effectiveRoute, data.sliceLabelFraction)
    : getSmoothStepPath({ ...props, borderRadius: 8, offset: 22 });
  const useTargetLeg = !effectiveRoute && data.sliceLabelFraction !== undefined &&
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
  const diffKind = data.diffStatus === 'added' || data.diffStatus === 'removed' || data.diffStatus === 'modified'
    ? data.diffStatus : undefined;
  const stroke = data.spotlight ? 'var(--cyan)'
    : diffKind ? diffColors[diffKind][theme] : crossing && !powerMode ? crossingColors[crossing][theme] : domain?.color;
  const health = wire.hasError ? 'error' : wire.hasWarning || wire.isStale ? 'warning' : '';
  const matches = domain?.matches ?? (activeSignalFilter ? activeSignalFilter === kind : undefined);
  const visible = traced ?? matches ?? (data.diffActive ? Boolean(diffKind || selected) : undefined);
  const filterClass = data.spotlight === false ? 'spotlight-dimmed' : data.spotlight ? 'spotlight-match'
    : visible === undefined ? '' : visible ? 'filtered-match' : 'dimmed';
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
  const showWaypointHandles = Boolean(selected && !data.readOnly && !wire.concatTarget && data.onUpdateWaypoints);
  const handlePoints = activeWaypoints ?? [{ x: Math.round(centerX), y: Math.round(centerY) }];

  function startWaypointDrag(event: ReactPointerEvent<HTMLButtonElement>, index: number, initial: Point) {
    event.stopPropagation();
    event.preventDefault();
    cleanupDrag.current?.();
    const startClient = { x: event.clientX, y: event.clientY };
    const basePoints = activeWaypoints ? [...activeWaypoints] : [initial];
    let latest = basePoints;
    const ownerWindow = event.currentTarget.ownerDocument.defaultView ?? window;
    const projectDelta = (clientX: number, clientY: number): Point => {
      if (data?.screenToFlow) {
        const startFlow = data.screenToFlow(startClient);
        const currentFlow = data.screenToFlow({ x: clientX, y: clientY });
        return {
          x: Math.round(initial.x + (currentFlow.x - startFlow.x)),
          y: Math.round(initial.y + (currentFlow.y - startFlow.y)),
        };
      }
      return {
        x: Math.round(initial.x + (clientX - startClient.x)),
        y: Math.round(initial.y + (clientY - startClient.y)),
      };
    };
    const onMove = (moveEvent: PointerEvent) => {
      const nextPoint = projectDelta(moveEvent.clientX, moveEvent.clientY);
      latest = basePoints.map((pt, idx) => (idx === index ? nextPoint : pt));
      setDragWaypoints(latest);
    };
    const finish = (commit: boolean) => {
      ownerWindow.removeEventListener('pointermove', onMove);
      ownerWindow.removeEventListener('pointerup', onUp);
      ownerWindow.removeEventListener('pointercancel', onCancel);
      cleanupDrag.current = undefined;
      setDragWaypoints(undefined);
      if (commit) data?.onUpdateWaypoints?.(wire, latest);
    };
    const onUp = (upEvent: PointerEvent) => {
      const nextPoint = projectDelta(upEvent.clientX, upEvent.clientY);
      latest = basePoints.map((pt, idx) => (idx === index ? nextPoint : pt));
      finish(true);
    };
    const onCancel = () => finish(false);
    ownerWindow.addEventListener('pointermove', onMove);
    ownerWindow.addEventListener('pointerup', onUp);
    ownerWindow.addEventListener('pointercancel', onCancel);
    cleanupDrag.current = () => {
      ownerWindow.removeEventListener('pointermove', onMove);
      ownerWindow.removeEventListener('pointerup', onUp);
      ownerWindow.removeEventListener('pointercancel', onCancel);
    };
  }

  function nudgeWaypoint(event: KeyboardEvent<HTMLButtonElement>, index: number, initial: Point) {
    const step = event.shiftKey ? 32 : 16;
    const deltas: Record<string, Point> = {
      ArrowLeft: { x: -step, y: 0 },
      ArrowRight: { x: step, y: 0 },
      ArrowUp: { x: 0, y: -step },
      ArrowDown: { x: 0, y: step },
    };
    const delta = deltas[event.key];
    if (!delta) return;
    event.preventDefault();
    event.stopPropagation();
    const basePoints = activeWaypoints ? [...activeWaypoints] : [initial];
    const next = basePoints.map((pt, idx) => (idx === index ? { x: pt.x + delta.x, y: pt.y + delta.y } : pt));
    data?.onUpdateWaypoints?.(wire, next);
  }

  function quickInsert(event: MouseEvent<HTMLButtonElement>, crossing: Crossing) {
    event.stopPropagation();
    const rect = event.currentTarget.getBoundingClientRect();
    data?.onInsertSync?.(wire, crossing, { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 });
  }
  const content = <>{wire.invert && <span className="edge-invert" role="img" aria-label={copy.inverted} title={copy.inverted}>~</span>}
    {label && wire.invert ? ` ${label}` : label}</>;
  const hasBadges = Boolean(label || wire.invert || isInterface || (!powerMode && (status || rdc)) || slice || powerBadges.length > 0 || diffKind);
  return (
    <>
      <g className="wire-interaction">
        {data.focused && <path d={path} className="canvas-wire-focus" fill="none" strokeDasharray="none" aria-hidden="true" />}
        {!data.spotlight && !powerMode && !diffKind && status === 'unplanned' && <>
          <path d={path} className={`cdc-halo cdc-outer-halo ${colorClass}`} fill="none" strokeDasharray="none" aria-hidden="true"
            stroke={crossingColors.cdcHalo[theme]} />
          <path d={path} className={`cdc-halo cdc-inner-halo ${colorClass}`} fill="none" strokeDasharray="none" aria-hidden="true"
            stroke={crossingColors.unplanned[theme]} />
        </>}
        {!data.spotlight && !powerMode && !diffKind && rdc && <path d={path} className={`rdc-halo ${colorClass}`} fill="none" strokeDasharray="none" aria-hidden="true"
          stroke={crossingColors.rdc[theme]} />}
        <title>{[`${wire.sourceEndpoint} → ${wire.targetEndpoint}`,
          wire.sourceWidth != null && (wire.targetWidth == null || wire.sourceWidth === wire.targetWidth
            ? `${wire.sourceWidth} bit` : `${wire.sourceWidth} → ${wire.targetWidth} bit`),
          cdc ? `${cdc.sourceDomain} → ${cdc.targetDomain}` : wire.clockDomain,
          rdc ? `${rdc.srcResetDomain} → ${rdc.dstResetDomain}` : wire.resetDomain,
          wire.powerCrossing ? `${wire.powerCrossing.srcDomain} → ${wire.powerCrossing.dstDomain}` : wire.powerDomain,
        ].filter(Boolean).join(' · ')}</title>
        <BaseEdge id={props.id} path={path} interactionWidth={18}
          style={{ strokeDasharray: 'none', stroke, '--signal-color': stroke } as CSSProperties}
          {...signalMarkerProps(kind, markerPrefix, stroke)}
          className={['bus-edge', `signal-${kind}`, wire.concatTarget && 'concat-wire', health, filterClass,
            domain && 'domain-wire', diffKind && `diff-wire diff-${diffKind}`, !powerMode && status && `cdc-crossing cdc-${status}`,
            !powerMode && rdc && 'rdc-crossing', (active || selected) && 'active'].filter(Boolean).join(' ')} />
      </g>
      {data.spotlightLabel && <SpotlightWireLabel x={centerX} y={centerY} name={data.spotlightLabel} />}
      {(hasBadges || showWaypointHandles) && <EdgeLabelRenderer>
        {hasBadges && <div className={`edge-label-stack ${data.spotlight === false ? 'spotlight-dimmed' : ''}`}
          style={{ transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)` }}
          onContextMenu={(event) => {
            if (!data.onWireContext) return;
            event.preventDefault();
            event.stopPropagation();
            data.onWireContext(wire, { x: event.clientX, y: event.clientY });
          }}>
          {diffKind && <span className="edge-badge diff-badge" data-diff={diffKind}>{diffLabels[diffKind]}</span>}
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
        </div>}
        {showWaypointHandles && handlePoints.map((pt, index) => (
          <button key={`${wire.id}-wp-${index}`} type="button"
            className="edge-waypoint-handle nodrag nopan"
            data-edge-id={wire.id}
            data-waypoint-index={index}
            aria-label={copy.dragWaypoint}
            title={copy.dragWaypoint}
            style={{ transform: `translate(-50%, -50%) translate(${pt.x}px, ${pt.y}px)` }}
            onPointerDown={(event) => startWaypointDrag(event, index, pt)}
            onKeyDown={(event) => nudgeWaypoint(event, index, pt)}
            onClick={(event) => event.stopPropagation()}
          >●</button>
        ))}
      </EdgeLabelRenderer>}
    </>
  );
}
