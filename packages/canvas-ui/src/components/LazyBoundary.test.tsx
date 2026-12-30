import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { LazyBoundary } from './LazyBoundary';

afterEach(cleanup);

function Bomb({ explode }: { explode: boolean }) {
  if (explode) throw new Error('Chunk load failed');
  return <p>Loaded view</p>;
}

it('catches lazy drawer crashes, renders localized recovery UI, and supports retry and close', () => {
  const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
  const onClose = vi.fn();
  try {
    const { rerender } = render(
      <LazyBoundary language="zh" resetKey="fsm" onClose={onClose}>
        <Bomb explode />
      </LazyBoundary>,
    );
    expect(screen.getByRole('alert')).toBeTruthy();
    expect(screen.getByText('视图加载失败')).toBeTruthy();
    expect(screen.getByText('Chunk load failed')).toBeTruthy();

    rerender(
      <LazyBoundary language="zh" resetKey="fsm" onClose={onClose}>
        <Bomb explode={false} />
      </LazyBoundary>,
    );
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(screen.getByText('Loaded view')).toBeTruthy();

    rerender(
      <LazyBoundary language="en" resetKey="fsm2" onClose={onClose}>
        <Bomb explode />
      </LazyBoundary>,
    );
    expect(screen.getByText('Could not load view')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    expect(onClose).toHaveBeenCalledOnce();
  } finally {
    errorSpy.mockRestore();
  }
});
