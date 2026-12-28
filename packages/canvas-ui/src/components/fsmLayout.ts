import type { CanvasFsmTransition } from '../types';

type Point = { x: number; y: number };
type Box = Point & { halfWidth: number; halfHeight: number };
type StatePosition = Point & { angle: number };
type Path = { d: string; midpoint: Point; anchor: Point };

const width = 860;
const baseHeight = 480;
const margin = 12;
const gap = 5;
const pillHeight = 24;
export const stateRadius = 31;

export function transitionStates(transition: CanvasFsmTransition): [string, string] {
  return 'src' in transition ? [transition.src, transition.dst] : [transition.fromState, transition.toState];
}

function pointAt(origin: Point, angle: number, radius: number): Point {
  return { x: origin.x + Math.cos(angle) * radius, y: origin.y + Math.sin(angle) * radius };
}

function svgPoint({ x, y }: Point) {
  return `${x} ${y}`;
}

function room(point: Point, direction: Point, inset: number) {
  const horizontal = direction.x >= 0 ? width - inset - point.x : inset - point.x;
  const vertical = direction.y >= 0 ? baseHeight - inset - point.y : inset - point.y;
  return Math.min(direction.x === 0 ? Infinity : horizontal / direction.x,
    direction.y === 0 ? Infinity : vertical / direction.y);
}

function loopPath(state: StatePosition, lane: number, count: number): Path {
  const { angle } = state;
  const outward = { x: Math.cos(angle), y: Math.sin(angle) };
  const reach = Math.min(120, room(state, outward, 6));
  const spread = 0.53 + (0.27 * lane) / count;
  const loopRadius = 53 + (reach - 53) * (lane + 1) / (count + 1);
  const from = pointAt(state, angle - spread, stateRadius + 2);
  const to = pointAt(state, angle + spread, stateRadius + 3);
  const left = pointAt(state, angle - spread, loopRadius);
  const right = pointAt(state, angle + spread, loopRadius);
  const midpoint = { x: (from.x + 3 * left.x + 3 * right.x + to.x) / 8,
    y: (from.y + 3 * left.y + 3 * right.y + to.y) / 8 };
  return { d: `M ${svgPoint(from)} C ${svgPoint(left)} ${svgPoint(right)} ${svgPoint(to)}`, midpoint,
    anchor: pointAt(midpoint, angle, 14) };
}

function edgePath(start: StatePosition, end: StatePosition, lane: number, count: number, bidirectional: boolean): Path {
  const dx = end.x - start.x;
  const dy = end.y - start.y;
  const distance = Math.hypot(dx, dy);
  const normal = { x: -dy / distance, y: dx / distance };
  const center = { x: (start.x + end.x) / 2, y: (start.y + end.y) / 2 };
  const limit = Math.min(distance * 0.9, room(center, normal, margin));
  const reverseLimit = bidirectional ? room(center, { x: -normal.x, y: -normal.y }, margin) : limit;
  const bend = Math.min(bidirectional || count > 1 ? 49 : 20, Math.min(limit, reverseLimit) * 0.65);
  const spacing = Math.min(52, (limit - bend) / Math.max(1, count - 1));
  const curve = bend + lane * spacing;
  const control = { x: center.x + normal.x * curve, y: center.y + normal.y * curve };
  const from = pointAt(start, Math.atan2(control.y - start.y, control.x - start.x), stateRadius + 2);
  const to = pointAt(end, Math.atan2(control.y - end.y, control.x - end.x), stateRadius + 3);
  const midpoint = { x: (from.x + 2 * control.x + to.x) / 4, y: (from.y + 2 * control.y + to.y) / 4 };
  return { d: `M ${svgPoint(from)} Q ${svgPoint(control)} ${svgPoint(to)}`, midpoint,
    anchor: { x: midpoint.x + normal.x * 14, y: midpoint.y + normal.y * 14 } };
}

function intersects(a: Box, b: Box) {
  return Math.abs(a.x - b.x) < a.halfWidth + b.halfWidth + gap &&
    Math.abs(a.y - b.y) < a.halfHeight + b.halfHeight + gap;
}

function axisCandidates(anchor: number, halfSize: number, extent: number, boundaries: number[]) {
  const min = margin + halfSize;
  const max = extent - min;
  return [...new Set([anchor, min, max, ...boundaries].filter((value) => value >= min && value <= max))]
    .sort((a, b) => Math.abs(a - anchor) - Math.abs(b - anchor));
}

function repelPill(pill: Box, occupied: Box[]): Box | undefined {
  if (pill.x - pill.halfWidth >= margin && pill.x + pill.halfWidth <= width - margin &&
      pill.y - pill.halfHeight >= margin && pill.y + pill.halfHeight <= baseHeight - margin &&
      !occupied.some((box) => intersects(pill, box))) return pill;

  // The closest free center lies on an obstacle boundary or a diagram margin
  // on each blocked axis. Check those translations in order of displacement.
  const xs = axisCandidates(pill.x, pill.halfWidth, width, occupied.flatMap((box) => {
    const offset = box.halfWidth + pill.halfWidth + gap + 1;
    return [box.x - offset, box.x + offset];
  }));
  const ys = axisCandidates(pill.y, pill.halfHeight, baseHeight, occupied.flatMap((box) => {
    const offset = box.halfHeight + pill.halfHeight + gap + 1;
    return [box.y - offset, box.y + offset];
  }));
  let nearest: Box | undefined;
  let bestDistance = Infinity;
  for (const x of xs) {
    const dx = (x - pill.x) ** 2;
    if (dx >= bestDistance) break;
    for (const y of ys) {
      const distance = dx + (y - pill.y) ** 2;
      if (distance >= bestDistance) break;
      const candidate = { ...pill, x, y };
      if (!occupied.some((box) => intersects(candidate, box))) {
        nearest = candidate;
        bestDistance = distance;
        break;
      }
    }
  }
  return nearest;
}

export function layoutFsm(names: string[], transitions: { states: [string, string]; label: string }[]) {
  const density = Math.max(0, Math.min(1, (names.length - 2) / 14));
  const rx = 245 + 99 * density;
  const ry = 144 + 25 * density;
  const rotation = names.length === 2 ? Math.PI : Math.PI / 2;
  const positions = new Map(names.map((state, index) => {
    const angle = index * 2 * Math.PI / names.length - rotation;
    const x = width / 2 + Math.cos(angle) * rx;
    const y = baseHeight / 2 + Math.sin(angle) * ry;
    return [state, names.length === 1 ? { x: width / 2, y: baseHeight / 2, angle } : { x, y, angle }];
  }));
  const occupied: Box[] = [...positions.values()].map((point) => ({
    ...point, halfWidth: stateRadius + 1, halfHeight: stateRadius + 1,
  }));
  const lanes = new Map<string, number[]>();
  transitions.forEach(({ states }, index) => {
    const key = JSON.stringify(states);
    const indices = lanes.get(key) ?? [];
    indices.push(index);
    lanes.set(key, indices);
  });

  let shelfX = margin;
  let shelfY = baseHeight + pillHeight / 2;
  let height = baseHeight;
  const edges = transitions.flatMap(({ states: [from, to], label }, index) => {
    const start = positions.get(from);
    const end = positions.get(to);
    if (!start || !end) return [];
    const indices = lanes.get(JSON.stringify([from, to]))!;
    const lane = indices.indexOf(index);
    const path = start === end ? loopPath(start, lane, indices.length) :
      edgePath(start, end, lane, indices.length, lanes.has(JSON.stringify([to, from])));
    const textWidth = [...label].reduce((size, char) => size + (char.codePointAt(0)! <= 0xff ? 8 : 14), 0);
    const pill = { ...path.anchor, halfWidth: Math.max(19, (textWidth + 16) / 2), halfHeight: pillHeight / 2 };
    let position = repelPill(pill, occupied);
    if (!position) {
      // Extend the viewBox for very dense graphs once the diagram has no free slot.
      if (shelfX + pill.halfWidth * 2 > width - margin) {
        shelfX = margin;
        shelfY += pillHeight + gap;
      }
      position = { ...pill, x: shelfX + pill.halfWidth, y: shelfY };
      shelfX += pill.halfWidth * 2 + gap;
      height = shelfY + pillHeight / 2 + margin;
    }
    occupied.push(position);
    return [{ index, path, position, label }];
  });
  return { positions, edges, width, height };
}
