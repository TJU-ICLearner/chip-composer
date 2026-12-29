import { expect, it } from 'vitest';
import { pinBitRange, sliceInRange } from './bitSlices';

it('uses declared bit indices and their direction before calculating a fallback from width', () => {
  expect(pinBitRange({ width: 8, range: '[15:8]' })).toEqual({ first: 15, last: 8 });
  const ascending = pinBitRange({ width: 8, range: '[0:7]' })!;
  expect(sliceInRange('[2:4]', ascending)).toEqual({ first: 2, last: 4 });
  expect(sliceInRange('[4:2]', ascending)).toBeUndefined();
  expect(pinBitRange({ width: 8, range: 'opaque' })).toEqual({ first: 7, last: 0 });
});
