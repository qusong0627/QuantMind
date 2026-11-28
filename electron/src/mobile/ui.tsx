/** 移动端 UI kit —— 页面只允许用这里的组件，不在页面里裸写视觉细节。
 *  改视觉只改这一个文件（配合 tokens.css 的 CSS 变量）。 */

import React, { useEffect, useRef } from 'react';
import { clsx } from 'clsx';

export const Card: React.FC<{
  title?: React.ReactNode;
  extra?: React.ReactNode;
  children: React.ReactNode;
  onClick?: () => void;
  className?: string;
  padded?: boolean;
}> = ({ title, extra, children, onClick, className, padded = true }) => {
  const interactive = typeof onClick === 'function';
  return (
    <section
      className={clsx('m-card', interactive && 'cursor-pointer active:opacity-90', className)}
      onClick={onClick}
      role={interactive ? 'button' : undefined}
      tabIndex={interactive ? 0 : undefined}
      onKeyDown={
        interactive
          ? (e) => {
              if (e.key === 'Enter' || e.key === ' ') onClick();
            }
          : undefined
      }
    >
      {(title || extra) && (
        <header className="flex items-center justify-between gap-2 px-4 pt-3">
          <span className="min-w-0 shrink truncate text-[13px] font-bold text-slate-800">{title}</span>
          {extra ? <span className="min-w-0 shrink-[2] truncate text-right text-[11px] text-slate-500">{extra}</span> : null}
        </header>
      )}
      <div className={clsx(padded && 'px-4 py-3')}>{children}</div>
    </section>
  );
};

export const SectionHeader: React.FC<{ title: string; extra?: React.ReactNode }> = ({ title, extra }) => (
  <div className="flex items-baseline justify-between gap-2 px-1 pt-1">
    <h2 className="shrink-0 whitespace-nowrap text-[12px] font-bold uppercase tracking-[0.08em] text-slate-500">
      {title}
    </h2>
    {extra ? <span className="min-w-0 truncate text-right text-[11px] text-slate-500">{extra}</span> : null}
  </div>
);

export type Tone = 'neutral' | 'up' | 'down' | 'warn' | 'accent';

const toneClass: Record<Tone, string> = {
  neutral: 'text-slate-900',
  up: 'm-up',
  down: 'm-down',
  warn: 'text-amber-600',
  accent: 'text-indigo-600',
};

export const StatTile: React.FC<{
  label: string;
  value: React.ReactNode;
  sub?: React.ReactNode;
  tone?: Tone;
  size?: 'sm' | 'md' | 'lg';
}> = ({ label, value, sub, tone = 'neutral', size = 'md' }) => (
  <div className="min-w-0">
    <div className="text-[11px] font-medium text-slate-500">{label}</div>
    <div
      className={clsx(
        'm-num font-black leading-tight',
        size === 'lg' ? 'text-[30px]' : size === 'sm' ? 'text-[16px]' : 'text-[22px]',
        toneClass[tone],
      )}
    >
      {value}
    </div>
    {sub ? <div className="mt-0.5 text-[11px] text-slate-500">{sub}</div> : null}
  </div>
);

/** A 股口径：涨红跌绿；既非涨跌也非状态的中性数值用 neutral 不染色 */
export const Numeric: React.FC<{ value: number | null | undefined; digits?: number; suffix?: string; pct?: boolean }> = ({
  value,
  digits = 2,
  suffix = '',
  pct = false,
}) => {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return <span className="m-num m-flat">—</span>;
  }
  const v = pct ? value * 100 : value;
  const tone = value > 0 ? 'm-up' : value < 0 ? 'm-down' : 'm-flat';
  const sign = value > 0 ? '+' : value < 0 ? '−' : '';
  return (
    <span className={clsx('m-num', tone)}>
      {sign}
      {Math.abs(v).toFixed(digits)}
      {pct ? '%' : suffix}
    </span>
  );
};

export const ListRow: React.FC<{
  title: React.ReactNode;
  sub?: React.ReactNode;
  right?: React.ReactNode;
  badge?: React.ReactNode;
  onClick?: () => void;
}> = ({ title, sub, right, badge, onClick }) => (
  <div
    className={clsx('m-hit flex items-center gap-3 border-b border-slate-100 px-4 py-3 last:border-0', onClick && 'cursor-pointer active:bg-slate-50')}
    onClick={onClick}
    role={onClick ? 'button' : undefined}
    tabIndex={onClick ? 0 : undefined}
    onKeyDown={
      onClick
        ? (e) => {
            if (e.key === 'Enter' || e.key === ' ') onClick();
          }
        : undefined
    }
  >
    <div className="min-w-0 flex-1">
      <div className="flex min-w-0 items-center gap-1.5">
        <span className="min-w-0 flex-1 truncate text-[14px] font-semibold text-slate-800">{title}</span>
        {badge ? <span className="shrink-0 whitespace-nowrap">{badge}</span> : null}
      </div>
      {sub ? <div className="mt-0.5 truncate text-[12px] text-slate-500">{sub}</div> : null}
    </div>
    {right ? <div className="shrink-0 text-right text-[12px] text-slate-600">{right}</div> : null}
  </div>
);

export const SegmentedTabs = <T extends string>({
  items,
  value,
  onChange,
}: {
  items: Array<{ id: T; label: string }>;
  value: T;
  onChange: (v: T) => void;
}) => (
  <div className="flex rounded-xl bg-slate-100 p-1" role="tablist">
    {items.map((it) => (
      <button
        key={it.id}
        type="button"
        role="tab"
        aria-selected={value === it.id}
        onClick={() => onChange(it.id)}
        className={clsx(
          'm-hit flex-1 justify-center rounded-lg px-3 text-[13px] font-semibold transition-colors duration-[var(--m-dur)]',
          value === it.id ? 'bg-white text-slate-900 shadow-sm' : 'text-slate-500',
        )}
      >
        {it.label}
      </button>
    ))}
  </div>
);

export const Chip: React.FC<{ active?: boolean; children: React.ReactNode; onClick?: () => void }> = ({
  active,
  children,
  onClick,
}) => (
  <button
    type="button"
    onClick={onClick}
    className={clsx(
      'm-hit shrink-0 justify-center rounded-full border px-3 text-[12px] font-semibold transition-colors',
      active
        ? 'border-indigo-200 bg-indigo-50 text-indigo-700'
        : 'border-slate-200 bg-white text-slate-600',
    )}
  >
    {children}
  </button>
);

export const EmptyState: React.FC<{ title: string; hint?: string; action?: React.ReactNode }> = ({
  title,
  hint,
  action,
}) => (
  <div className="flex flex-col items-center gap-2 px-6 py-10 text-center">
    <div className="text-[14px] font-semibold text-slate-700">{title}</div>
    {hint ? <div className="text-[12px] leading-relaxed text-slate-500">{hint}</div> : null}
    {action}
  </div>
);

export const ErrorState: React.FC<{ message: string; onRetry?: () => void }> = ({ message, onRetry }) => (
  <div className="flex flex-col items-center gap-2 px-6 py-8 text-center">
    <div className="text-[13px] font-semibold text-rose-600">加载失败</div>
    <div className="text-[12px] leading-relaxed text-slate-500">{message}</div>
    {onRetry ? (
      <button
        type="button"
        onClick={onRetry}
        className="m-hit rounded-full border border-slate-200 px-3 text-[12px] font-semibold text-slate-700"
      >
        重试
      </button>
    ) : null}
  </div>
);

export const SkeletonBlock: React.FC<{ h?: number; className?: string }> = ({ h = 16, className }) => (
  <div
    className={clsx('animate-pulse rounded-lg bg-slate-100', className)}
    style={{ blockSize: h }}
    aria-hidden
  />
);

export const ActionBar: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <div
    className="fixed inset-x-0 bottom-0 z-30 border-t border-slate-200/70 bg-white/95 px-4 py-3 backdrop-blur"
    style={{ paddingBlockEnd: 'calc(12px + var(--m-safe-b))' }}
  >
    {children}
  </div>
);

export const PrimaryButton: React.FC<{
  children: React.ReactNode;
  onClick?: () => void;
  disabled?: boolean;
  loading?: boolean;
  tone?: 'primary' | 'neutral' | 'danger';
}> = ({ children, onClick, disabled, loading, tone = 'primary' }) => (
  <button
    type="button"
    onClick={onClick}
    disabled={disabled || loading}
    className={clsx(
      'm-hit w-full justify-center rounded-xl px-4 text-[15px] font-bold transition-opacity',
      tone === 'primary' && 'bg-indigo-600 text-white active:opacity-90',
      tone === 'neutral' && 'border border-slate-200 bg-white text-slate-700',
      tone === 'danger' && 'bg-rose-600 text-white',
      (disabled || loading) && 'opacity-50',
    )}
  >
    {loading ? '处理中…' : children}
  </button>
);

/** 底部抽屉：用原生 <dialog>，移动端滑上来，平板居中；full=全屏（内容重的确认页用） */
export const BottomSheet: React.FC<{
  open: boolean;
  title?: React.ReactNode;
  onClose: () => void;
  children: React.ReactNode;
  footer?: React.ReactNode;
  full?: boolean;
}> = ({ open, title, onClose, children, footer, full = false }) => {
  const ref = useRef<HTMLDialogElement | null>(null);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (open && !el.open) el.showModal();
    if (!open && el.open) el.close();
  }, [open]);

  return (
    <dialog
      ref={ref}
      className={clsx('m-sheet', full && 'm-sheet--full')}
      onClose={onClose}
      onCancel={onClose}
    >
      <div className={clsx('flex flex-col', full ? 'h-[100dvh]' : 'max-h-[82dvh]')}>
        <header className="flex items-center justify-between gap-2 border-b border-slate-100 px-4 py-3">
          <span className="text-[14px] font-bold text-slate-800">{title}</span>
          <button
            type="button"
            className="m-hit w-9 justify-center rounded-lg text-[18px] text-slate-500"
            onClick={onClose}
            aria-label="关闭"
          >
            ×
          </button>
        </header>
        <div className={clsx('min-h-0 flex-1 overflow-y-auto px-4 py-3', full && 'flex flex-col')}>
          {children}
        </div>
        {footer ? (
          <footer className="border-t border-slate-100 px-4 py-3" style={{ paddingBlockEnd: 'calc(12px + var(--m-safe-b))' }}>
            {footer}
          </footer>
        ) : null}
      </div>
    </dialog>
  );
};
