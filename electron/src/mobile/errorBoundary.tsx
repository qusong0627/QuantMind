/** 移动端专用 ErrorBoundary：不引 antd，纯 Tailwind，保证单个 Tab 崩了不白屏。 */

import React from 'react';

interface Props {
  children: React.ReactNode;
  title?: string;
}

interface State {
  error: Error | null;
}

export class MobileErrorBoundary extends React.Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error): void {
    // 控制台留痕，便于排查；不上报（移动端无上报通道）
    console.error('[mobile] render error:', error);
  }

  render(): React.ReactNode {
    if (!this.state.error) return this.props.children;
    return (
      <div className="m-page">
        <div className="m-card px-4 py-6 text-center">
          <div className="text-[15px] font-bold text-slate-800">
            {this.props.title ?? '这个页面出错了'}
          </div>
          <div className="mt-2 text-[12px] leading-relaxed text-slate-500">
            {this.state.error.message || '未知错误'}
          </div>
          <button
            type="button"
            onClick={() => this.setState({ error: null })}
            className="m-hit mx-auto mt-4 justify-center rounded-full border border-slate-200 px-4 text-[13px] font-semibold text-slate-700"
          >
            重试
          </button>
        </div>
      </div>
    );
  }
}
