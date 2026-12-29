import type { BitSliceUpdate, CanvasEdge, CanvasNode, PinPort } from './types';

export type BitRange = { first: number; last: number };
type Coverage = 'gap' | 'mapped' | 'overlap';

export function parseBitRange(text: string): BitRange | undefined {
  const value = text.trim();
  if (value.startsWith('[') !== value.endsWith(']')) return;
  const match = /^\s*(\d+)\s*(?::\s*(\d+)\s*)?$/.exec(value.replace(/^\[|\]$/g, ''));
  if (!match) return;
  const first = Number(match[1]);
  const last = Number(match[2] ?? match[1]);
  if (Number.isSafeInteger(first) && Number.isSafeInteger(last)) return { first, last };
}

export const bitWidth = ({ first, last }: BitRange) => Math.abs(first - last) + 1;
export const formatBitRange = ({ first, last }: BitRange) => first === last ? `[${first}]` : `[${first}:${last}]`;
const low = (range: BitRange) => Math.min(range.first, range.last);
const high = (range: BitRange) => Math.max(range.first, range.last);
export const intersects = (a: BitRange, b: BitRange) => low(a) <= high(b) && low(b) <= high(a);

export function pinBitRange(pin: Pick<PinPort, 'width' | 'range'>): BitRange | undefined {
  const declared = pin.range && parseBitRange(pin.range);
  if (declared) return declared;
  if (!pin.width || !Number.isSafeInteger(pin.width) || pin.width < 1) return;
  return { first: pin.width - 1, last: 0 };
}

export function sliceInRange(value: string | undefined, full: BitRange) {
  if (!value?.trim()) return full;
  const range = parseBitRange(value);
  if (range && low(range) >= low(full) && high(range) <= high(full) &&
    (range.first === range.last || Math.sign(range.first - range.last) === Math.sign(full.first - full.last))) return range;
}

export function pinCanDrive(kind: CanvasNode['kind'], pin: PinPort) {
  return kind === 'top_inputs' || (kind === 'ip' && pin.direction === 'OUTPUT');
}

export function pinCanReceive(kind: CanvasNode['kind'], pin: PinPort) {
  return kind === 'top_outputs' || (kind === 'ip' && pin.direction === 'INPUT');
}

export type SliceConnection = Pick<CanvasEdge, 'sourceEndpoint' | 'targetEndpoint' | 'netName' | 'srcSlice' | 'dstSlice' |
  'widthMapping' | 'mappingMsb' | 'mappingLsb' | 'targetWidth'> & { connIds?: string[]; connId?: string };

export function sameSliceConnection(wire: SliceConnection, { srcEndpoint, dstEndpoint, netName }: BitSliceUpdate) {
  return wire.sourceEndpoint === srcEndpoint && wire.targetEndpoint === dstEndpoint && (!netName || wire.netName === netName);
}

export function connectionSlice(wire: SliceConnection, side: 'source' | 'destination', full: BitRange) {
  const explicit = side === 'source' ? wire.srcSlice : wire.dstSlice;
  if (explicit !== undefined) return explicit;
  if (side === 'source' && wire.mappingLsb != null && ['PART_SELECT', 'BIT_SELECT'].includes(wire.widthMapping)) {
    return formatBitRange({ first: wire.mappingMsb ?? wire.mappingLsb, last: wire.mappingLsb });
  }
  if (side === 'source' && wire.widthMapping === 'TRUNCATE' && wire.targetWidth) {
    return formatBitRange({ first: full.last + (wire.targetWidth - 1) * Math.sign(full.first - full.last), last: full.last });
  }
}

export function rangeCoverage(full: BitRange, ranges: BitRange[]) {
  const changes = new Map<number, number>([[low(full), 0], [high(full) + 1, 0]]);
  for (const range of ranges) {
    const start = Math.max(low(full), low(range));
    const end = Math.min(high(full), high(range));
    if (start > end) continue;
    changes.set(start, (changes.get(start) ?? 0) + 1);
    changes.set(end + 1, (changes.get(end + 1) ?? 0) - 1);
  }
  const boundaries = [...changes.keys()].sort((a, b) => a - b);
  const segments: { range: BitRange; status: Coverage }[] = [];
  const ascending = full.first < full.last;
  let count = 0;
  for (let index = 0; index < boundaries.length - 1; index++) {
    const start = boundaries[index];
    const end = boundaries[index + 1] - 1;
    count += changes.get(start) ?? 0;
    const status = count > 1 ? 'overlap' : count ? 'mapped' : 'gap';
    const previous = segments.at(-1);
    if (previous?.status === status) {
      if (ascending) previous.range.last = end;
      else previous.range.first = end;
    } else {
      segments.push({ range: ascending ? { first: start, last: end } : { first: end, last: start }, status });
    }
  }
  return ascending ? segments : segments.reverse();
}
