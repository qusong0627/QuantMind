import React from 'react';
import { clsx } from 'clsx';

export interface PageHeaderProps {
  /** 左上角英文眉题（如 MARKET ANALYSIS / BACKTEST CENTER） */
  eyebrow: string;
  /** 可选市场标识（如 CN / HK / US），显示在眉题短横线后 */
  market?: string;
  /** 中文主标题 */
  title: string;
  /** 标题右侧可选胶囊标签 */
  badge?: React.ReactNode;
  /** 可选一行简短副标题 / 说明（放在标题下方） */
  subtitle?: React.ReactNode;
  /** 可选居中插槽（如搜索框、分段切换），提供后自动切换为三栏严格居中布局 */
  center?: React.ReactNode;
  /** 右侧状态胶囊或操作按钮 */
  right?: React.ReactNode;
  className?: string;
}

/**
 * 全站统一页面顶栏（对齐模拟交易仪表盘纯文字眉题风格 + 浅色 slate/indigo 规范）。
 * 不渲染左上角图标块，保证各页面左上角视觉重心与字阶完全一致。
 */
export const PageHeader: React.FC<PageHeaderProps> = ({
  eyebrow,
  market,
  title,
  badge,
  subtitle,
  center,
  right,
  className,
}) => {
  const leftBlock = (
    <div className={clsx('min-w-0', center ? 'justify-self-start' : '')}>
      <div className="mb-0.5 flex items-center gap-2 text-[12px] font-extrabold uppercase tracking-[0.24em] text-slate-400">
        <span className="whitespace-nowrap">{eyebrow}</span>
        {market && (
          <>
            <span className="h-px w-6 bg-slate-200" />
            <span className="whitespace-nowrap">{market}</span>
          </>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-2.5 min-w-0">
        <h1 className="m-0 whitespace-nowrap text-xl font-black tracking-tight text-slate-900">
          {title}
        </h1>
        {badge}
      </div>
      {subtitle && (
        <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
          {subtitle}
        </div>
      )}
    </div>
  );

  if (center) {
    return (
      <header
        className={clsx(
          'relative z-10 grid shrink-0 grid-cols-[1fr_auto_1fr] items-center gap-4 border-b border-slate-200/70 bg-white px-6 pb-4 pt-4',
          className,
        )}
      >
        {leftBlock}
        <div className="min-w-0 justify-self-center">{center}</div>
        <div className="flex min-w-0 items-center justify-end gap-2 justify-self-end">
          {right}
        </div>
      </header>
    );
  }

  return (
    <header
      className={clsx(
        'relative z-10 flex shrink-0 items-center justify-between gap-4 border-b border-slate-200/70 bg-white px-6 pb-4 pt-4',
        className,
      )}
    >
      {leftBlock}
      {right && <div className="flex shrink-0 items-center gap-2.5">{right}</div>}
    </header>
  );
};

export default PageHeader;
