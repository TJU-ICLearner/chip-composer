import { Component, Suspense, type ReactNode } from 'react';
import type { Language } from '../types';

interface Props {
  language: Language;
  resetKey?: string | number;
  onClose?: () => void;
  children: ReactNode;
}

interface State {
  error?: Error;
}

export class LazyBoundary extends Component<Props, State> {
  state: State = {};

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidUpdate(previous: Props) {
    if (this.state.error && previous.resetKey !== this.props.resetKey) {
      this.setState({ error: undefined });
    }
  }

  render() {
    if (this.state.error) {
      const zh = this.props.language === 'zh';
      return <aside role="alert" className="mapping-popover lazy-error-fallback">
        <header>
          <h2>{zh ? '视图加载失败' : 'Could not load view'}</h2>
          {this.props.onClose && <button type="button" className="popover-close"
            aria-label={zh ? '关闭' : 'Close'} onClick={() => {
              this.setState({ error: undefined });
              this.props.onClose?.();
            }}>×</button>}
        </header>
        <p className="mapping-error">{this.state.error.message || (zh ? '请重试或重新打开画布。' : 'Retry or reopen the canvas.')}</p>
        <button type="button" className="mapping-apply" onClick={() => this.setState({ error: undefined })}>
          {zh ? '重试' : 'Retry'}
        </button>
      </aside>;
    }
    return <Suspense fallback={null}>{this.props.children}</Suspense>;
  }
}
