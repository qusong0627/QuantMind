import React, { useEffect, useState } from 'react';
import { Switch } from 'antd';
import { AlertTriangle, CheckCircle2, ChevronRight, History, Info, Loader2, RefreshCw, Scissors, ShieldAlert, ShieldCheck, X, Zap, type LucideIcon } from 'lucide-react';
import { REGIME_LABEL } from '../regime';
import type { Decision, PlanEvaluation, RegimeState } from '../types';
import { ActionButton, DECISION_META, TAG, fmtRatio } from './ui';

interface DecisionOverviewProps {
    regime: RegimeState | null;
    evaluation: PlanEvaluation | null;
    loading: boolean;
    /** 当前计算无调仓时的注释文案（非故障状态） */
    planNotice?: string | null;
    /** 当前展示的上一次决策记录时间 */
    planNoticeAt?: string | null;
    autoEnabled: boolean;
    autoLine: string;
    onToggleAuto: () => void;
    onRefresh: () => void;
    onOpenRecords: () => void;
    onOpenGates: () => void;
}

const HERO_TONE: Record<Decision, { icon: LucideIcon; className: string; card: string }> = {
    EXECUTE: { icon: CheckCircle2, className: 'border-emerald-100 bg-emerald-50 text-emerald-600', card: 'border-emerald-100 bg-emerald-50/40' },
    REVIEW: { icon: AlertTriangle, className: 'border-amber-100 bg-amber-50 text-amber-600', card: 'border-amber-100 bg-amber-50/40' },
    HOLD: { icon: ShieldAlert, className: 'border-red-100 bg-red-50 text-red-600', card: 'border-red-100 bg-red-50/40' },
};

/** 判定栏注释只保留结论要点，完整说明放在 title 与计划闸门页签里 */
export function shortenHeadline(raw: string): string {
    const text = raw.trim();
    let match = text.match(/^预测日\s*\S+\s*落后应有数据日\s*\S+\s*(\d+)\s*个交易日$/);
    if (match) return `预测日落后 ${match[1]} 个交易日`;
    match = text.match(/^(\S+)\s*最新\s*\S+，落后\s*(\d+)\s*个交易日$/);
    if (match) return `行情落后 ${match[2]} 个交易日`;
    match = text.match(/^(?:策略原始)?预案后仓位\s*([\d.]+%)，超过目标\s*([\d.]+%)\s*\+\s*容差\s*([\d.]+%)/);
    if (match) return `原始预案 ${match[1]} 超过目标 ${match[2]}+${match[3]}`;
    match = text.match(/^账户回撤\s*([\d.]+%).*$/);
    if (match) return `回撤 ${match[1]} 触发熔断`;
    if (/防守环境新开仓需人工确认/.test(text)) return '防守环境新开仓需人工确认';
    if (/^策略未产生委托/.test(text)) return '本期无委托';
    return text.length > 22 ? `${text.slice(0, 21)}…` : text;
}

const ExposureRow: React.FC<{ label: string; value: number; tone?: string; marker?: number; over?: boolean; title?: string }> = ({ label, value, tone = 'bg-slate-400', marker, over = false, title }) => (
    <div className="flex items-center gap-2.5">
        <span className="w-[76px] shrink-0 whitespace-nowrap text-xs font-medium leading-4 text-slate-500" title={title}>{label}</span>
        <div className="relative h-2 min-w-0 flex-1 rounded-full bg-slate-200/70 shadow-[inset_0_1px_2px_rgba(15,23,42,0.06)]">
            <div
                className={`absolute inset-y-0 left-0 rounded-full ${tone}`}
                style={{ width: `${Math.min(100, Math.max(0, value * 100))}%` }}
            />
            {marker !== undefined && (
                <span
                    className="absolute -top-1 h-4 w-[2px] rounded-full bg-indigo-600 shadow-[0_0_0_2px_rgba(255,255,255,0.9)]"
                    style={{ left: `${Math.min(100, Math.max(0, marker * 100))}%` }}
                    title={`目标 ${fmtRatio(marker, 0)}`}
                />
            )}
        </div>
        <span className={`w-[54px] shrink-0 whitespace-nowrap text-right font-mono sd-mono text-[12px] font-bold leading-4 tabular-nums ${over ? 'text-red-600' : 'text-slate-800'}`}>{fmtRatio(value, 1)}</span>
    </div>
);

const GateSummary: React.FC<{ block: number; warn: number; pass: number }> = ({ block, warn, pass }) => {
    const items = [
        { label: '拦截', count: block, dot: block > 0 ? 'bg-red-500' : 'bg-slate-300', tone: block > 0 ? 'text-red-600' : 'text-slate-500' },
        { label: '提醒', count: warn, dot: warn > 0 ? 'bg-amber-500' : 'bg-slate-300', tone: warn > 0 ? 'text-amber-700' : 'text-slate-500' },
        { label: '通过', count: pass, dot: pass > 0 ? 'bg-emerald-500' : 'bg-slate-300', tone: pass > 0 ? 'text-emerald-700' : 'text-slate-500' },
    ];
    return (
        <>
            {items.map((item) => (
                <span key={item.label} className="inline-flex items-center gap-1 text-[11px] font-medium leading-4 text-slate-500">
                    <span className={`h-1.5 w-1.5 rounded-full ${item.dot}`} />
                    {item.label}
                    <span className={`font-mono sd-mono font-bold ${item.tone}`}>{item.count}</span>
                </span>
            ))}
        </>
    );
};

/** 左侧常驻判定栏：决策结论 / 仓位与资金 / 计划闸门入口 */
export const DecisionOverview: React.FC<DecisionOverviewProps> = ({
    regime,
    evaluation,
    loading,
    planNotice = null,
    planNoticeAt = null,
    autoEnabled,
    autoLine,
    onToggleAuto,
    onRefresh,
    onOpenRecords,
    onOpenGates,
}) => {
    // 整手约束提示可手动关闭；预案哈希变化（重新评估出新预案）后重新展示
    const [lotTipClosed, setLotTipClosed] = useState(false);
    useEffect(() => {
        setLotTipClosed(false);
    }, [evaluation?.previewHash]);

    let heroTitle = '等待预案';
    let heroDesc = '';
    let heroDescFull = '';
    if (!regime && !evaluation) {
        heroTitle = planNotice ? '暂不调仓' : loading ? '正在判断市场环境' : '等待行情数据';
    } else if (!evaluation) {
        heroTitle = planNotice ? '暂不调仓' : loading ? '正在生成预案' : '等待预案';
    } else {
        const sep = evaluation.headline.indexOf('：');
        if (sep > 0) {
            heroTitle = evaluation.headline.slice(0, sep);
            heroDescFull = evaluation.headline.slice(sep + 1);
        } else {
            heroTitle = DECISION_META[evaluation.decision].label;
            heroDescFull = evaluation.headline;
        }
        heroDesc = shortenHeadline(heroDescFull);
    }

    const noticeTone = { icon: ShieldCheck, className: 'border-slate-200 bg-slate-50 text-slate-500', card: 'border-slate-200 bg-slate-50/60' };
    const hero = evaluation ? HERO_TONE[evaluation.decision] : planNotice ? noticeTone : { icon: Loader2, className: 'border-slate-100 bg-slate-100 text-slate-400', card: 'border-slate-100 bg-slate-50/60' };
    const HeroIcon = hero.icon;
    const spinning = !evaluation && loading && !planNotice;
    const noticeTime = planNoticeAt ? new Date(planNoticeAt) : null;
    const noticeTimeText = noticeTime && !Number.isNaN(noticeTime.getTime())
        ? noticeTime.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
        : '';
    const checks = evaluation?.checks || [];
    const blockCount = checks.filter((c) => c.status === 'block').length;
    const warnCount = checks.filter((c) => c.status === 'warn').length;
    const passCount = checks.filter((c) => c.status === 'pass').length;
    const exposure = evaluation?.exposure;
    const rawPost = exposure?.rawPost ?? exposure?.post ?? 0;
    const scaled = !!exposure?.scaled && !!exposure && rawPost > exposure.post + 0.0005;
    const postOver = !!exposure && evaluation.totals.buyCount > 0 && exposure.post > exposure.target + exposure.tolerance;

    return (
        <aside className="flex h-full min-h-0 w-[368px] shrink-0 flex-col overflow-hidden 2xl:w-[391px]">
            <div className="flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto p-0.5">
                {/* 决策判定（独立区块） */}
                <section className="shrink-0 rounded-2xl border border-slate-200/80 bg-white p-4 shadow-xs">
                    <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                            <span className={TAG}>DECISION</span>
                            <h3 className="text-sm font-bold leading-5 text-slate-800">决策判定</h3>
                        </div>
                        {regime && (
                            <span className="inline-flex shrink-0 items-center gap-1 rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[11px] font-bold leading-4 text-slate-500" title="市场环境综合评分">
                                评分 <b className="font-mono sd-mono text-slate-800">{regime.score >= 0 ? '+' : ''}{regime.score.toFixed(2)}</b>
                            </span>
                        )}
                    </div>
                    <div className={`mt-3 flex items-center gap-3.5 rounded-2xl border px-4 py-4 ${hero.card}`}>
                        <div className={`flex h-12 w-12 shrink-0 items-center justify-center rounded-xl border ${hero.className}`}>
                            <HeroIcon size={23} strokeWidth={2.2} className={spinning ? 'animate-spin' : ''} />
                        </div>
                        <div className="min-w-0 flex-1">
                            <div className="flex min-w-0 items-center gap-2">
                                <h2 className="truncate text-[19px] font-bold leading-6 tracking-tight text-slate-900" title={heroTitle}>{heroTitle}</h2>

                            </div>
                            {heroDesc && <p className="mt-1 truncate text-xs leading-4 text-slate-500" title={heroDescFull}>{heroDesc}</p>}
                        </div>
                    </div>
                    {planNotice && (
                        <div
                            title={evaluation ? '当前计算未产生可执行委托，以下展示已执行决策，新预案生成后自动刷新' : '当前计算未产生可执行委托，新预案生成后自动刷新'}
                            className="mt-3 flex items-start gap-2 rounded-xl border border-slate-200/80 bg-slate-50/80 px-3 py-2 text-xs leading-4 text-slate-600"
                        >
                            <Info size={13} className="mt-0.5 shrink-0 text-slate-400" />
                            <div className="min-w-0">
                                <div className="font-bold text-slate-700">{planNotice}</div>
                                <div className="mt-0.5 text-[11px] leading-4 text-slate-400">
                                    {evaluation
                                        ? `已执行决策${noticeTimeText ? `（${noticeTimeText}）` : ''}，新预案生成后自动刷新`
                                        : '新预案生成后自动刷新'}
                                </div>
                            </div>
                        </div>
                    )}
                    <div
                        title={autoLine}
                        className={`${planNotice ? 'mt-2' : 'mt-2.5'} flex h-9 items-center justify-between gap-2 rounded-xl border px-3 ${
                            autoEnabled
                                ? 'border-indigo-300 bg-indigo-100/75 text-indigo-800 shadow-xs'
                                : 'border-indigo-200 bg-indigo-50/80 text-indigo-700'
                        }`}
                    >
                        <span className="inline-flex items-center gap-1.5 text-xs font-bold">
                            <Zap size={13} strokeWidth={2.4} className={autoEnabled ? 'text-indigo-600' : 'text-indigo-500'} />
                            自动执行
                        </span>
                        <Switch size="small" checked={autoEnabled} onChange={onToggleAuto} aria-label="自动执行" />
                    </div>
                </section>

                {/* 仓位与资金（独立区块） */}
                {evaluation && exposure ? (
                    <section className="flex min-h-fit flex-1 flex-col rounded-2xl border border-slate-200/80 bg-white p-4 shadow-xs">
                        <div className="flex items-center justify-between gap-1.5">
                            <div className="flex shrink-0 items-center gap-2">
                                <span className={TAG}>EXPOSURE</span>
                                <h3 className="shrink-0 text-sm font-bold leading-5 text-slate-800">决策仓位</h3>
                            </div>
                            <div className="flex shrink-0 items-center gap-1.5">
                                <span className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-full border border-indigo-100 bg-indigo-50/80 px-2 py-0.5 text-[11px] font-bold leading-4 text-indigo-700" title={`${regime ? REGIME_LABEL[regime.regime] : ''}环境目标仓位 ${fmtRatio(exposure.target, 0)}`}>
                                    <span className="h-1.5 w-1.5 rounded-full bg-indigo-500" />
                                    目标 {fmtRatio(exposure.target, 0)}
                                </span>
                                {scaled && !postOver && (
                                    <span
                                        className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-full border border-emerald-200 bg-emerald-50/80 px-2 py-0.5 text-[11px] font-bold leading-4 text-emerald-700"
                                        title={`策略原始预案后仓位 ${fmtRatio(rawPost, 1)}，已按环境目标 ${fmtRatio(exposure.target, 0)} 自动调仓至 ${fmtRatio(exposure.post, 1)}（低配持仓加仓、卖出优先降仓、买入按分数优先）`}
                                    >
                                        <Scissors size={11} strokeWidth={2.4} />
                                        已调仓
                                    </span>
                                )}
                                {postOver && (
                                    <span
                                        className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-full border border-red-200 bg-red-50 px-2 py-0.5 text-[11px] font-bold leading-4 text-red-600"
                                        title={scaled
                                            ? `按目标 ${fmtRatio(exposure.target, 0)} 调仓后仓位仍为 ${fmtRatio(exposure.post, 1)}（原始预案 ${fmtRatio(rawPost, 1)}），超过目标 + 容差，已触发风控拦截，不可执行`
                                            : `策略原始预案后仓位 ${fmtRatio(exposure.post, 1)}，超出目标 ${fmtRatio(exposure.target, 0)} 共 ${fmtRatio(exposure.post - exposure.target, 0)}（容差 ${fmtRatio(exposure.tolerance, 0)}），已触发风控拦截，不可执行`}
                                    >
                                        <AlertTriangle size={11} strokeWidth={2.4} />
                                        {scaled ? '仍超限' : '超限'} {fmtRatio(exposure.post - exposure.target, 0)}
                                    </span>
                                )}
                            </div>
                        </div>
                        {/* 仓位标尺：0% · 目标 · 100% */}
                        <div className="mt-2.5 rounded-xl border border-slate-200/80 bg-gradient-to-b from-slate-50/90 to-white px-3.5 pb-3 pt-2.5">
                            <div className="relative mb-2.5 h-3.5 text-[10px] font-medium leading-3.5 text-slate-400">
                                <span className="absolute left-0 top-0">0%</span>
                                {exposure.target > 0.05 && exposure.target < 0.95 && (
                                    <span
                                        className="absolute top-0 -translate-x-1/2 font-mono sd-mono font-bold text-indigo-500"
                                        style={{ left: `${Math.min(92, Math.max(8, exposure.target * 100))}%` }}
                                    >
                                        {fmtRatio(exposure.target, 0)}
                                    </span>
                                )}
                                <span className="absolute right-0 top-0">100%</span>
                            </div>
                            <div className="space-y-3">
                                <ExposureRow label="当前仓位" value={exposure.now} tone="bg-slate-400" />
                                <ExposureRow
                                    label="决策计划"
                                    value={exposure.post}
                                    tone={postOver ? 'bg-red-500' : 'bg-indigo-500'}
                                    marker={exposure.target}
                                    over={postOver}
                                    title={scaled
                                        ? `策略原始预案后仓位 ${fmtRatio(rawPost, 1)}，已按环境目标 ${fmtRatio(exposure.target, 0)} 自动调仓至 ${fmtRatio(exposure.post, 1)}`
                                        : '所选策略生成的计划后仓位，未按环境目标自动缩放；超出「目标 + 容差」时会被仓位目标闸门拦截'}
                                />
                            </div>
                        </div>

                        {exposure.lotLimited && !postOver && !lotTipClosed && (
                            <div className="relative mt-2.5 flex items-start gap-1.5 rounded-xl border border-amber-200 bg-amber-50/80 py-2 pl-2.5 pr-7 text-[11px] leading-4 text-amber-700">
                                <AlertTriangle size={12} className="mt-0.5 shrink-0" />
                                <span>整手约束（100 股）：按目标调仓后实际仓位仍差目标 {fmtRatio(exposure.targetGap, 2)}，未完全达到目标仓位。</span>
                                <button
                                    type="button"
                                    onClick={() => setLotTipClosed(true)}
                                    aria-label="关闭整手约束提示"
                                    title="关闭提示"
                                    className="absolute right-1.5 top-1.5 inline-flex h-4 w-4 items-center justify-center rounded-md text-amber-500 transition-colors hover:bg-amber-100 hover:text-amber-700"
                                >
                                    <X size={11} strokeWidth={2.6} />
                                </button>
                            </div>
                        )}

                        <div className="mt-3 grid grid-cols-2 gap-2">
                            <ActionButton onClick={onRefresh} disabled={loading} title="重新评估（忽略缓存，强制重新生成预案）">
                                <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />重新评估
                            </ActionButton>
                            <ActionButton onClick={onOpenRecords}>
                                <History size={14} />执行记录
                            </ActionButton>
                        </div>

                        <div className="mt-auto pt-3">
                            <button
                                type="button"
                                onClick={onOpenGates}
                                title="查看计划级闸门"
                                className="group flex h-9 w-full shrink-0 items-center justify-between gap-2 whitespace-nowrap rounded-xl border border-slate-200 bg-slate-50/50 px-3 text-xs font-bold text-slate-700 transition-colors hover:border-indigo-200 hover:bg-indigo-50/40 hover:text-indigo-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-100"
                            >
                                <span className="inline-flex shrink-0 items-center gap-1.5">
                                    <ShieldCheck size={14} className="text-slate-400 group-hover:text-indigo-500" />
                                    计划闸门
                                </span>
                                <span className="inline-flex shrink-0 items-center gap-1.5">
                                    <GateSummary block={blockCount} warn={warnCount} pass={passCount} />
                                    <ChevronRight size={14} className="-mr-0.5 text-slate-300 group-hover:text-indigo-400" />
                                </span>
                            </button>
                        </div>
                    </section>
                ) : (
                    <section className="flex min-h-fit flex-1 flex-col rounded-2xl border border-slate-200/80 bg-white p-4 shadow-xs">
                        <div className="flex items-center justify-between gap-1.5">
                            <div className="flex shrink-0 items-center gap-2">
                                <span className={TAG}>EXPOSURE</span>
                                <h3 className="shrink-0 text-sm font-bold leading-5 text-slate-800">决策仓位</h3>
                            </div>
                            <span className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[11px] font-bold leading-4 text-slate-400">
                                {planNotice ? '暂不调仓' : '待生成'}
                            </span>
                        </div>
                        <div className="mt-2.5 flex flex-1 flex-col items-center justify-center gap-2 rounded-xl border border-dashed border-slate-200 bg-slate-50/40 px-4 py-8 text-center">
                            {loading ? (
                                <Loader2 size={20} className="animate-spin text-indigo-500" />
                            ) : (
                                <ShieldCheck size={22} className="text-slate-300" strokeWidth={1.8} />
                            )}
                            <span className="text-xs font-bold text-slate-500">
                                {loading ? '正在生成预案…' : (planNotice || '暂无裁决方案')}
                            </span>
                            <span className="max-w-[240px] text-[11px] leading-4 text-slate-400">
                                {loading
                                    ? '正在结合最新行情与推理批次计算仓位方案，请稍候'
                                    : planNotice
                                        ? `${planNotice}，出现新预案后将自动刷新`
                                        : '尚未生成可评估的调仓预案：请确认已完成最新推理并选择了可用策略，或点击下方重新评估'}
                            </span>
                        </div>
                        <div className="mt-3 grid grid-cols-2 gap-2">
                            <ActionButton onClick={onRefresh} disabled={loading} title="重新评估（忽略缓存，强制重新生成预案）">
                                <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />重新评估
                            </ActionButton>
                            <ActionButton onClick={onOpenRecords}>
                                <History size={14} />执行记录
                            </ActionButton>
                        </div>
                        <div className="mt-auto pt-3">
                            <button
                                type="button"
                                onClick={onOpenGates}
                                disabled={!evaluation}
                                title={evaluation ? '查看计划级闸门' : '暂无裁决方案，计划闸门待生成'}
                                className="group flex h-9 w-full shrink-0 items-center justify-between gap-2 whitespace-nowrap rounded-xl border border-slate-200 bg-slate-50/50 px-3 text-xs font-bold text-slate-400 transition-colors disabled:cursor-not-allowed disabled:opacity-70"
                            >
                                <span className="inline-flex shrink-0 items-center gap-1.5">
                                    <ShieldCheck size={14} className="text-slate-300" />
                                    计划闸门
                                </span>
                                <span className="inline-flex shrink-0 items-center gap-1.5 text-slate-400">
                                    待生成
                                    <ChevronRight size={14} className="-mr-0.5 text-slate-300" />
                                </span>
                            </button>
                        </div>
                    </section>
                )}
            </div>
        </aside>
    );
};
