import React from 'react';
import type { CheckStatus, Decision, RegimeKey } from '../types';

/** 下拉选项（决策上下文：模型 / 推理批次 / 策略） */
export interface SelectOption {
    value: string;
    label: string;
    title?: string;
}

export const REGIME_BADGE: Record<RegimeKey, string> = {
    attack: 'border-emerald-200 bg-emerald-50 text-emerald-700',
    shock: 'border-slate-200 bg-slate-100 text-slate-600',
    defense: 'border-amber-200 bg-amber-50 text-amber-700',
    crisis: 'border-red-200 bg-red-50 text-red-700',
};

export const REGIME_TEXT: Record<RegimeKey, string> = {
    attack: 'text-emerald-700',
    shock: 'text-slate-700',
    defense: 'text-amber-700',
    crisis: 'text-red-700',
};

export const REGIME_DOT: Record<RegimeKey, string> = {
    attack: 'bg-emerald-500',
    shock: 'bg-slate-400',
    defense: 'bg-amber-500',
    crisis: 'bg-red-500',
};

export const REGIME_HEX: Record<RegimeKey, string> = {
    attack: '#10b981',
    shock: '#94a3b8',
    defense: '#f59e0b',
    crisis: '#ef4444',
};

export const DECISION_META: Record<Decision, { label: string; className: string }> = {
    EXECUTE: { label: '自动执行', className: 'border-emerald-200 bg-emerald-50 text-emerald-700' },
    REVIEW: { label: '人工复核', className: 'border-amber-200 bg-amber-50 text-amber-700' },
    HOLD: { label: '暂缓', className: 'border-red-200 bg-red-50 text-red-700' },
};

export const CHECK_META: Record<CheckStatus, { label: string; className: string }> = {
    pass: { label: '通过', className: 'border-emerald-200 bg-emerald-50 text-emerald-700' },
    warn: { label: '提醒', className: 'border-amber-200 bg-amber-50 text-amber-700' },
    block: { label: '拦截', className: 'border-red-200 bg-red-50 text-red-700' },
    skipped: { label: '未生成委托', className: 'border-slate-200 bg-slate-100 text-slate-500' },
};

/** 主卡片（对齐系统 TopologyConsole：rounded-2xl + slate-200/80 + shadow-xs） */
export const CARD = 'rounded-2xl border border-slate-200/80 bg-white shadow-xs';
/** 卡片标题左侧的英文标签（对齐系统 INPUT / RUNTIME / RECORDS） */
export const TAG = 'inline-flex shrink-0 items-center rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-black uppercase leading-4 tracking-widest text-indigo-500';
export const TAG_MUTED = 'inline-flex shrink-0 items-center rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-black uppercase leading-4 tracking-widest text-slate-500';
/** 状态胶囊（对齐系统 rounded-full border font-black） */
export const PILL = 'inline-flex h-7 shrink-0 items-center gap-1.5 rounded-full border px-2.5 text-xs font-black leading-4';
export const PILL_SM = 'inline-flex shrink-0 items-center justify-center rounded-full border px-2 py-0.5 text-[11px] font-black leading-4';

/** 控件与系统交易页保持一致：按钮 / 输入框 rounded-xl，高度对齐 36px */
export const BTN_PRIMARY = 'inline-flex h-9 shrink-0 items-center justify-center gap-1.5 rounded-xl bg-indigo-600 px-3 text-xs font-bold text-white transition-colors hover:bg-indigo-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-200 disabled:cursor-not-allowed disabled:bg-slate-300';
export const BTN_SECONDARY = 'inline-flex h-9 shrink-0 items-center justify-center gap-1.5 rounded-xl border border-slate-200 bg-slate-50 px-3 text-xs font-bold text-slate-700 transition-colors hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-100 disabled:cursor-not-allowed disabled:opacity-50';
export const BTN_GHOST = 'inline-flex h-8 shrink-0 items-center justify-center gap-1 rounded-lg px-2.5 text-xs font-bold text-slate-500 transition-colors hover:bg-slate-100 hover:text-slate-800 disabled:cursor-not-allowed disabled:opacity-50';
/** 顶栏紧凑按钮：高度对齐 32px（与顶栏开关组同高） */
export const BTN_PRIMARY_SM = 'inline-flex h-8 shrink-0 items-center justify-center gap-1.5 rounded-xl bg-indigo-600 px-2.5 text-xs font-bold text-white transition-colors hover:bg-indigo-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-200 disabled:cursor-not-allowed disabled:bg-slate-300';
export const BTN_SECONDARY_SM = 'inline-flex h-8 shrink-0 items-center justify-center gap-1.5 rounded-xl border border-slate-200 bg-slate-50 px-2.5 text-xs font-bold text-slate-700 transition-colors hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-100 disabled:cursor-not-allowed disabled:opacity-50';
export const INPUT_CLASS = 'h-9 w-full rounded-xl border border-slate-200 bg-white px-3 font-mono sd-mono text-xs font-semibold text-slate-700 outline-none transition-colors focus:border-indigo-400 focus:ring-2 focus:ring-indigo-100';

export const CheckTag: React.FC<{ status: CheckStatus; className?: string }> = ({ status, className = '' }) => (
    <span className={`${PILL_SM} ${CHECK_META[status].className} ${className}`}>
        {CHECK_META[status].label}
    </span>
);

export const ActionButton: React.FC<React.ButtonHTMLAttributes<HTMLButtonElement> & { variant?: 'primary' | 'secondary' | 'ghost'; size?: 'md' | 'sm' }> = ({ variant = 'secondary', size = 'md', className = '', children, ...rest }) => (
    <button
        type="button"
        {...rest}
        className={`${
            variant === 'primary'
                ? (size === 'sm' ? BTN_PRIMARY_SM : BTN_PRIMARY)
                : variant === 'ghost'
                    ? BTN_GHOST
                    : (size === 'sm' ? BTN_SECONDARY_SM : BTN_SECONDARY)
        } ${className}`}
    >
        {children}
    </button>
);

/** 零轴居中的正负分条（环境分项使用） */
export const TrendBar: React.FC<{ score: number }> = ({ score }) => {
    const width = Math.min(50, Math.abs(score) * 50);
    const positive = score >= 0;
    return (
        <div className="relative h-1.5 rounded-full bg-slate-200/70">
            <div className="absolute left-1/2 top-0 h-full w-px bg-slate-300/80" />
            <div
                className={`absolute top-0 h-full rounded-full ${positive ? 'bg-indigo-500' : 'bg-slate-400'}`}
                style={positive ? { left: '50%', width: `${width}%` } : { right: '50%', width: `${width}%` }}
            />
        </div>
    );
};

export const fmtPct = (ratio: number | null | undefined, digits = 2) => {
    if (ratio === null || ratio === undefined || !Number.isFinite(ratio)) return '--';
    return `${ratio >= 0 ? '+' : ''}${(ratio * 100).toFixed(digits)}%`;
};

export const fmtRatio = (ratio: number | null | undefined, digits = 1) => {
    if (ratio === null || ratio === undefined || !Number.isFinite(ratio)) return '--';
    return `${(ratio * 100).toFixed(digits)}%`;
};
