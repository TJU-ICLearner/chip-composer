import { strings } from '../i18n';
import type { Point } from '../layout/geometry';
import type { Language } from '../types';

export type AlignAction = 'left' | 'center' | 'top' | 'distributeH' | 'distributeV';

export interface AlignBox {
  id: string;
  x: number;
  y: number;
  width: number;
  height: number;
}

export function computeAlignedPositions(boxes: AlignBox[], action: AlignAction): Record<string, Point> {
  if (boxes.length < 2) return {};
  if (action === 'left') {
    const minX = Math.min(...boxes.map((box) => box.x));
    return Object.fromEntries(boxes.map((box) => [box.id, { x: Math.round(minX), y: Math.round(box.y) }]));
  }
  if (action === 'center') {
    const minX = Math.min(...boxes.map((box) => box.x));
    const maxRight = Math.max(...boxes.map((box) => box.x + box.width));
    const centerX = (minX + maxRight) / 2;
    return Object.fromEntries(boxes.map((box) => [box.id, { x: Math.round(centerX - box.width / 2), y: Math.round(box.y) }]));
  }
  if (action === 'top') {
    const minY = Math.min(...boxes.map((box) => box.y));
    return Object.fromEntries(boxes.map((box) => [box.id, { x: Math.round(box.x), y: Math.round(minY) }]));
  }
  if (boxes.length < 3) return {};
  if (action === 'distributeH') {
    const sorted = [...boxes].sort((a, b) => a.x - b.x || a.y - b.y);
    const first = sorted[0];
    const last = sorted[sorted.length - 1];
    const totalWidth = sorted.reduce((sum, box) => sum + box.width, 0);
    const span = (last.x + last.width) - first.x;
    const gap = (span - totalWidth) / (sorted.length - 1);
    const result: Record<string, Point> = {};
    if (gap >= 0) {
      let cursor = first.x;
      for (const box of sorted) {
        result[box.id] = { x: Math.round(cursor), y: Math.round(box.y) };
        cursor += box.width + gap;
      }
    } else {
      const step = (last.x - first.x) / (sorted.length - 1);
      sorted.forEach((box, index) => {
        result[box.id] = { x: Math.round(first.x + step * index), y: Math.round(box.y) };
      });
    }
    return result;
  }
  const sorted = [...boxes].sort((a, b) => a.y - b.y || a.x - b.x);
  const first = sorted[0];
  const last = sorted[sorted.length - 1];
  const totalHeight = sorted.reduce((sum, box) => sum + box.height, 0);
  const span = (last.y + last.height) - first.y;
  const gap = (span - totalHeight) / (sorted.length - 1);
  const result: Record<string, Point> = {};
  if (gap >= 0) {
    let cursor = first.y;
    for (const box of sorted) {
      result[box.id] = { x: Math.round(box.x), y: Math.round(cursor) };
      cursor += box.height + gap;
    }
  } else {
    const step = (last.y - first.y) / (sorted.length - 1);
    sorted.forEach((box, index) => {
      result[box.id] = { x: Math.round(box.x), y: Math.round(first.y + step * index) };
    });
  }
  return result;
}

interface Props {
  count: number;
  language: Language;
  pending?: boolean;
  raised?: boolean;
  onAction: (action: AlignAction) => void;
}

export function AlignBar({ count, language, pending, raised, onAction }: Props) {
  if (count < 2) return null;
  const copy = strings(language);
  return (
    <div className="align-bar nodrag nopan" role="toolbar" aria-label={copy.alignToolbar} data-raised={raised || undefined}>
      <span className="align-bar-count">{copy.alignSelected(count)}</span>
      <button type="button" disabled={pending} onClick={() => onAction('left')} title={copy.alignLeft}>
        <span aria-hidden="true">⫷</span> {copy.alignLeft}
      </button>
      <button type="button" disabled={pending} onClick={() => onAction('center')} title={copy.alignCenter}>
        <span aria-hidden="true">⫼</span> {copy.alignCenter}
      </button>
      <button type="button" disabled={pending} onClick={() => onAction('top')} title={copy.alignTop}>
        <span aria-hidden="true">⫯</span> {copy.alignTop}
      </button>
      {count >= 3 && <>
        <span className="align-bar-sep" aria-hidden="true" />
        <button type="button" disabled={pending} onClick={() => onAction('distributeH')} title={copy.distributeH}>
          <span aria-hidden="true">⫤</span> {copy.distributeH}
        </button>
        <button type="button" disabled={pending} onClick={() => onAction('distributeV')} title={copy.distributeV}>
          <span aria-hidden="true">⫥</span> {copy.distributeV}
        </button>
      </>}
    </div>
  );
}
