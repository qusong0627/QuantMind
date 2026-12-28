import React, { useMemo, useRef, useState } from 'react';
import { Loader2 } from 'lucide-react';
import { REGIME_LABEL, REGIME_ORDER } from '../regime';
import type { BreadthSnapshot, FundBackground, RegimeState, RegimeTimelinePoint } from '../types';
import { PILL_SM, REGIME_BADGE, REGIME_DOT, REGIME_HEX, TAG, TrendBar, fmtPct, fmtRatio } from './ui';

interface MarketEnvironmentProps {
    regime: RegimeState | null;
    breadth: BreadthSnapshot | null;
    fundBackground?: FundBackground | null;
    loading: boolean;
    error: string | null;
}

const CHART_W = 960;
const CHART_H = 242;
const PAD = 6;
const STRIP_H = 9;
const PLOT_H = CHART_H - PAD * 2 - STRIP_H - 6;

function buildPath(points: RegimeTimelinePoint[], pick: (p: RegimeTimelinePoint) => number | null, scale: (v: number) => number): string {
    const n = points.length;
    const parts: string[] = [];
    let open = false;
    points.forEach((point, i) => {
        const value = pick(point);
        if (value === null || !Number.isFinite(value)) {
            open = false;
            return;
        }
        const x = PAD + (i * (CHART_W - PAD * 2)) / Math.max(1, n - 1);
        const y = scale(value);
        parts.push(`${open ? 'L' : 'M'}${x.toFixed(1)},${y.toFixed(1)}`);
        open = true;
    });
    return parts.join(' ');
}

const TimelineChart: React.FC<{ points: RegimeTimelinePoint[] }> = ({ points }) => {
    const [hoverIndex, setHoverIndex] = useState<number | null>(null);
    const plotRef = useRef<HTMLDivElement | null>(null);

    const { closePath, areaPath, ma20Path, ma60Path, min, max, xs, closeY, ma20Y, ma60Y } = useMemo(() => {
        const values = points.flatMap((p) => [p.close, p.ma20, p.ma60]).filter((v): v is number => v !== null && Number.isFinite(v));
        const lo = Math.min(...values);
        const hi = Math.max(...values);
        const span = hi - lo || 1;
        const scale = (v: number) => PAD + ((hi - v) / span) * PLOT_H;
        const n = points.length;
        const pointXs = points.map((_, i) => PAD + (i * (CHART_W - PAD * 2)) / Math.max(1, n - 1));
        const baseY = PAD + PLOT_H;
        const lineParts: string[] = [];
        points.forEach((p, i) => {
            if (p.close === null || !Number.isFinite(p.close)) return;
            lineParts.push(`${lineParts.length === 0 ? 'M' : 'L'}${pointXs[i].toFixed(1)},${scale(p.close).toFixed(1)}`);
        });
        const area = lineParts.length > 0 && n > 0
            ? `${lineParts.join(' ')} L${pointXs[n - 1].toFixed(1)},${baseY} L${pointXs[0].toFixed(1)},${baseY} Z`
            : '';
        return {
            closePath: buildPath(points, (p) => p.close, scale),
            areaPath: area,
            ma20Path: buildPath(points, (p) => p.ma20, scale),
            ma60Path: buildPath(points, (p) => p.ma60, scale),
            min: lo,
            max: hi,
            xs: pointXs,
            closeY: points.map((p) => scale(p.close)),
            ma20Y: points.map((p) => (p.ma20 !== null && Number.isFinite(p.ma20) ? scale(p.ma20) : null)),
            ma60Y: points.map((p) => (p.ma60 !== null && Number.isFinite(p.ma60) ? scale(p.ma60) : null)),
        };
    }, [points]);

    const cell = (CHART_W - PAD * 2) / Math.max(1, points.length);
    const stripY = CHART_H - STRIP_H - PAD / 2;

    const handleMove = (event: React.MouseEvent<HTMLDivElement>) => {
        const rect = plotRef.current?.getBoundingClientRect();
        if (!rect || rect.width <= 0 || points.length === 0) return;
        const x = ((event.clientX - rect.left) / rect.width) * CHART_W;
        const ratio = (x - PAD) / (CHART_W - PAD * 2);
        const index = Math.round(ratio * Math.max(0, points.length - 1));
        setHoverIndex(Math.min(points.length - 1, Math.max(0, index)));
    };

    const hoverPoint = hoverIndex !== null && hoverIndex < points.length ? points[hoverIndex] : null;
    const hoverX = hoverPoint ? xs[hoverIndex as number] : null;
    const hoverCloseY = hoverPoint ? closeY[hoverIndex as number] : null;
    const hoverMa20Y = hoverIndex !== null ? ma20Y[hoverIndex] : null;
    const hoverMa60Y = hoverIndex !== null ? ma60Y[hoverIndex] : null;
    const prevClose = hoverIndex !== null && hoverIndex > 0 ? points[hoverIndex - 1]?.close : null;
    const dayPct = hoverPoint && prevClose && prevClose > 0 ? ((hoverPoint.close - prevClose) / prevClose) * 100 : null;
    const xPct = hoverX !== null ? (hoverX / CHART_W) * 100 : 0;
    const yPct = hoverCloseY !== null ? (hoverCloseY / CHART_H) * 100 : 0;
    const tooltipOnLeft = xPct > 58;

    return (
        <div>
            <div className="overflow-hidden rounded-xl border border-slate-200/70 bg-gradient-to-b from-slate-50/90 via-white to-white px-2 py-2.5 shadow-[inset_0_1px_2px_rgba(15,23,42,0.03)]">
                <div
                    ref={plotRef}
                    className="relative cursor-crosshair"
                    onMouseMove={handleMove}
                    onMouseLeave={() => setHoverIndex(null)}
                >
                <svg viewBox={`0 0 ${CHART_W} ${CHART_H}`} preserveAspectRatio="none" className="block h-[224px] w-full">
                    <defs>
                        <linearGradient id="sd-close-area" x1="0" y1="0" x2="0" y2="1">
                            <stop offset="0%" stopColor="#4f46e5" stopOpacity="0.16" />
                            <stop offset="70%" stopColor="#4f46e5" stopOpacity="0.04" />
                            <stop offset="100%" stopColor="#4f46e5" stopOpacity="0" />
                        </linearGradient>
                    </defs>
                    {[0.25, 0.5, 0.75].map((ratio) => (
                        <line
                            key={ratio}
                            x1={PAD}
                            x2={CHART_W - PAD}
                            y1={PAD + PLOT_H * ratio}
                            y2={PAD + PLOT_H * ratio}
                            stroke="#e2e8f0"
                            strokeWidth="1"
                            strokeDasharray="2 4"
                            vectorEffect="non-scaling-stroke"
                        />
                    ))}
                    <path d={areaPath} fill="url(#sd-close-area)" />
                    <path d={ma60Path} fill="none" stroke="#94a3b8" strokeWidth="1.1" strokeDasharray="4 3" strokeLinecap="round" vectorEffect="non-scaling-stroke" />
                    <path d={ma20Path} fill="none" stroke="#0ea5e9" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round" opacity="0.9" vectorEffect="non-scaling-stroke" />
                    <path d={closePath} fill="none" stroke="#4f46e5" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" vectorEffect="non-scaling-stroke" />
                    {points.map((p, i) => (
                        <rect
                            key={p.date}
                            x={PAD + i * cell}
                            y={stripY}
                            width={Math.max(1, cell - 0.4)}
                            height={STRIP_H}
                            rx={STRIP_H / 2}
                            fill={REGIME_HEX[p.regime]}
                            opacity={hoverIndex === null || hoverIndex === i ? 0.95 : 0.35}
                        />
                    ))}
                </svg>
                {hoverPoint && hoverX !== null && hoverCloseY !== null && (
                    <div className="pointer-events-none absolute inset-0">
                        <div
                            className="absolute inset-y-0 w-6 -translate-x-1/2 bg-gradient-to-r from-transparent via-indigo-400/10 to-transparent"
                            style={{ left: `${xPct}%` }}
                        />
                        <div className="absolute inset-y-0 w-px border-l border-dashed border-indigo-400/80" style={{ left: `${xPct}%` }} />
                        <div className="absolute inset-x-0 h-px border-t border-dashed border-indigo-400/60" style={{ top: `${yPct}%` }} />
                        {hoverMa20Y !== null && (
                            <div className="absolute h-1.5 w-1.5 -translate-x-1/2 -translate-y-1/2 rounded-full border border-white bg-sky-500 shadow-[0_0_0_1px_rgba(14,165,233,0.25)]" style={{ left: `${xPct}%`, top: `${(hoverMa20Y / CHART_H) * 100}%` }} />
                        )}
                        {hoverMa60Y !== null && (
                            <div className="absolute h-1.5 w-1.5 -translate-x-1/2 -translate-y-1/2 rounded-full border border-white bg-slate-400 shadow-[0_0_0_1px_rgba(148,163,184,0.3)]" style={{ left: `${xPct}%`, top: `${(hoverMa60Y / CHART_H) * 100}%` }} />
                        )}
                        <div className="absolute h-2.5 w-2.5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white bg-indigo-600 shadow-[0_0_0_1px_rgba(79,70,229,0.35),0_2px_4px_rgba(15,23,42,0.2)]" style={{ left: `${xPct}%`, top: `${yPct}%` }} />
                        <div
                            className={`absolute top-1.5 w-[184px] rounded-xl border border-slate-200/80 bg-white/95 px-3 py-2 text-[11px] leading-4 text-slate-500 shadow-[0_8px_24px_rgba(15,23,42,0.12)] ring-1 ring-slate-900/5 backdrop-blur-sm ${tooltipOnLeft ? '-translate-x-full' : ''}`}
                            style={{ left: `${xPct}%`, marginLeft: tooltipOnLeft ? '-12px' : '12px' }}
                        >
                            <div className="flex items-center justify-between gap-2 border-b border-slate-100 pb-1.5">
                                <span className="font-mono sd-mono text-[11px] font-bold tracking-tight text-slate-800">{hoverPoint.date}</span>
                                <span className={`inline-flex items-center gap-1 rounded-full border px-1.5 py-px text-[10px] font-bold leading-4 ${REGIME_BADGE[hoverPoint.regime]}`}>
                                    <span className={`h-1.5 w-1.5 rounded-full ${REGIME_DOT[hoverPoint.regime]}`} />
                                    {REGIME_LABEL[hoverPoint.regime]}
                                </span>
                            </div>
                            <div className="mt-1.5 space-y-1">
                                <div className="flex items-center justify-between gap-2">
                                    <span className="inline-flex items-center gap-1.5"><span className="h-0.5 w-3 rounded-full bg-indigo-600" />收盘</span>
                                    <span className="font-mono sd-mono font-bold text-slate-800">
                                        {hoverPoint.close.toFixed(2)}
                                        {dayPct !== null && (
                                            <span className={`ml-1.5 ${dayPct >= 0 ? 'text-red-600' : 'text-emerald-600'}`}>
                                                {dayPct >= 0 ? '+' : ''}{dayPct.toFixed(2)}%
                                            </span>
                                        )}
                                    </span>
                                </div>
                                <div className="flex items-center justify-between gap-2">
                                    <span className="inline-flex items-center gap-1.5"><span className="h-0.5 w-3 rounded-full bg-sky-500" />MA20</span>
                                    <span className="font-mono sd-mono text-slate-700">{hoverPoint.ma20 !== null ? hoverPoint.ma20.toFixed(2) : '--'}</span>
                                </div>
                                <div className="flex items-center justify-between gap-2">
                                    <span className="inline-flex items-center gap-1.5"><span className="h-0 w-3 border-t border-dashed border-slate-400" />MA60</span>
                                    <span className="font-mono sd-mono text-slate-700">{hoverPoint.ma60 !== null ? hoverPoint.ma60.toFixed(2) : '--'}</span>
                                </div>
                                <div className="flex items-center justify-between gap-2 border-t border-slate-100 pt-1">
                                    <span>环境评分</span>
                                    <span className={`font-mono sd-mono font-bold ${hoverPoint.score >= 0 ? 'text-indigo-600' : 'text-slate-700'}`}>
                                        {hoverPoint.score >= 0 ? '+' : ''}{hoverPoint.score.toFixed(2)}
                                    </span>
                                </div>
                            </div>
                        </div>
                    </div>
                )}
                </div>
            </div>
            <div className="mt-3.5 flex flex-wrap items-center justify-between gap-x-4 gap-y-1.5 text-[11px] leading-4 text-slate-500">
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
                    <span className="inline-flex items-center gap-1.5"><span className="h-0.5 w-3.5 rounded-full bg-indigo-600" />收盘</span>
                    <span className="inline-flex items-center gap-1.5"><span className="h-0.5 w-3.5 rounded-full bg-sky-500" />MA20</span>
                    <span className="inline-flex items-center gap-1.5"><span className="h-0.5 w-3.5 border-t border-dashed border-slate-400" />MA60</span>
                    <span className="h-3 w-px bg-slate-200" />
                    {REGIME_ORDER.map((key) => (
                        <span key={key} className="inline-flex items-center gap-1">
                            <span className={`h-1.5 w-1.5 rounded-full ${REGIME_DOT[key]}`} />
                            {REGIME_LABEL[key]}
                        </span>
                    ))}
                </div>
                <div className="font-mono sd-mono text-[11px] text-slate-400">{min.toFixed(0)} – {max.toFixed(0)} · {points.length} 日</div>
            </div>
        </div>
    );
};

/** 系统卡片：对齐 RiskControl / PositionMonitor（rounded-2xl + slate-200/70 + p-5 + text-sm 标题） */
const fmtTurnoverShort = (valueYi: number): string =>
    Math.abs(valueYi) >= 10000 ? `${(valueYi / 10000).toFixed(2)} 万亿` : `${valueYi.toFixed(0)} 亿`;

const Panel: React.FC<{ tag: string; title: string; right?: React.ReactNode; children: React.ReactNode }> = ({ tag, title, right, children }) => (
    <section className="flex flex-col rounded-2xl border border-slate-200/70 bg-white p-5">
        <div className="mb-4 flex min-w-0 shrink-0 items-center justify-between gap-3">
            <div className="flex min-w-0 items-center gap-2">
                <h3 className="shrink-0 text-sm font-bold text-slate-800">{title}</h3>
                <span className={TAG}>{tag}</span>
            </div>
            {right ? <div className="flex min-w-0 items-center gap-2 text-xs text-slate-400">{right}</div> : null}
        </div>
        {children}
    </section>
);

/** 市场环境：系统浅灰工作区 + 独立白卡片分组，对齐「风险控制 / 持仓监控」卡片与表格规范 */
export const MarketEnvironment: React.FC<MarketEnvironmentProps> = ({ regime, breadth, fundBackground, loading, error }) => {
    if (loading && !regime) {
        return (
            <div className="flex min-h-0 flex-1 items-center justify-center gap-2 text-xs text-slate-400">
                <Loader2 size={14} className="animate-spin text-indigo-500" />正在读取指数行情…
            </div>
        );
    }
    if (error || !regime) {
        return (
            <div className="min-h-0 flex-1 overflow-y-auto sd-scroll">
                <div className="rounded-2xl border border-red-200 bg-red-50 p-5 text-xs font-bold text-red-700">
                    {error || '指数历史不足，无法判断市场环境'}
                </div>
            </div>
        );
    }

    const breadthMatched = !!breadth && breadth.tradeDate === regime.asOf;
    const total = breadth ? breadth.advance + breadth.decline : 0;
    const advanceRatio = breadth && total > 0 ? breadth.advance / total : null;
    const scoreText = `${regime.score >= 0 ? '+' : ''}${regime.score.toFixed(2)}`;

    return (
        <div className="min-h-0 flex-1 overflow-y-auto sd-scroll">
            <div className="space-y-4">
                {/* 环境概览卡 */}
                <section className="flex flex-wrap items-center justify-between gap-x-5 gap-y-3 rounded-2xl border border-slate-200/70 bg-white px-5 py-4">
                    <div className="flex min-w-0 flex-wrap items-center gap-3.5">
                        <span className={`inline-flex h-8 shrink-0 items-center gap-2 rounded-full border px-3 text-xs font-bold ${REGIME_BADGE[regime.regime]}`}>
                            <span className={`h-2 w-2 rounded-full ${REGIME_DOT[regime.regime]}`} />
                            {REGIME_LABEL[regime.regime]}
                        </span>
                        <span className="inline-flex items-baseline gap-2">
                            <span className="text-xs font-medium text-slate-500">综合评分</span>
                            <span className={`font-mono sd-mono text-xl font-bold ${regime.score >= 0 ? 'text-indigo-600' : 'text-slate-700'}`}>{scoreText}</span>
                        </span>
                        <span className="h-5 w-px bg-slate-200" />
                        <span className="font-mono sd-mono text-xs font-semibold text-slate-600">{regime.indexName || '全市场等权指数'} · {regime.realtime ? '现价' : '收盘'} {regime.latestClose.toFixed(2)}</span>
                        <span className="font-mono sd-mono text-xs text-slate-400">{regime.realtime ? `实时 ${regime.quoteTime?.slice(11, 19) || ''}` : `截至 ${regime.asOf}`}</span>
                        {regime.reference && (
                            <span
                                className="inline-flex items-center gap-1.5 text-[11px] font-medium text-slate-400"
                                title={`参考指数仅作展示，不参与环境评分。${regime.reference.name} ${regime.reference.asOf || regime.reference.quoteTime || ''}`}
                            >
                                <span className="h-3 w-px bg-slate-200" />
                                参考 {regime.reference.name} <span className="font-mono sd-mono font-semibold text-slate-500">{regime.reference.price.toFixed(2)}</span>
                                {regime.reference.pct !== null && (
                                    <span className={`font-mono sd-mono font-bold ${regime.reference.pct >= 0 ? 'text-red-600' : 'text-emerald-600'}`}>
                                        {regime.reference.pct >= 0 ? '+' : ''}{regime.reference.pct.toFixed(2)}%
                                    </span>
                                )}
                            </span>
                        )}
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                        {regime.realtime && (
                            <span className="inline-flex h-7 items-center gap-1.5 rounded-full border border-indigo-200 bg-indigo-50 px-2.5 text-[11px] font-bold text-indigo-700" title={`盘中实时：趋势/动量/波动/回撤取全市场等权合成指数（日线等权链式 + 实时快照中位数拼接），广度/资金取市场结构；参考指数仅展示，不参与评分`}>
                                <span className="h-1.5 w-1.5 rounded-full bg-indigo-500" />盘中实时{regime.indexName ? ` · ${regime.indexName}` : ''}
                            </span>
                        )}
                        {regime.overlayApplied && regime.overlayFlags.length === 0 && (
                            <span className="inline-flex h-7 items-center gap-1.5 rounded-full border border-emerald-200 bg-emerald-50 px-2.5 text-[11px] font-bold text-emerald-700">
                                <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />宽度未触发降档
                            </span>
                        )}
                        {regime.overlayApplied && regime.overlayFlags.length > 0 && (
                            <span className="inline-flex h-7 items-center gap-1.5 rounded-full border border-amber-200 bg-amber-50 px-2.5 text-[11px] font-bold text-amber-700">
                                <span className="h-1.5 w-1.5 rounded-full bg-amber-500" />
                                {regime.regime !== regime.indexRegime
                                    ? `已降档 · ${REGIME_LABEL[regime.indexRegime]} → ${REGIME_LABEL[regime.regime]}`
                                    : `宽度修正 ${regime.overlayFlags.length} 项`}
                            </span>
                        )}
                    </div>
                </section>

                {/* 指数走势卡 */}
                <Panel tag="TREND" title="指数走势" right={<span className="font-mono sd-mono text-[11px]">全市场等权 · 近 {regime.timeline.length} 日</span>}>
                    <TimelineChart points={regime.timeline} />
                </Panel>

                {/* 环境分项 + 市场宽度：并排等高双卡 */}
                <div className="grid grid-cols-1 gap-4 min-[1360px]:grid-cols-2">
                    <Panel tag="SCORE" title="环境分项" right={<span className="font-mono sd-mono text-sm font-bold text-indigo-600">{scoreText}</span>}>
                        <div>
                            <div className="grid grid-cols-[62px_minmax(0,1fr)_52px] items-center gap-2 px-3.5 pb-2 text-[11px] font-semibold text-slate-400">
                                <span>维度</span>
                                <span>分项依据</span>
                                <span className="text-right">评分</span>
                            </div>
                            <div className="space-y-2">
                                {regime.dimensions.map((dim) => (
                                    <div key={dim.key} className="grid grid-cols-[62px_minmax(0,1fr)_52px] items-center gap-2 rounded-xl border border-slate-200/80 bg-white px-3.5 py-2.5 shadow-[0_1px_2px_rgba(15,23,42,0.03)]">
                                        <div className="min-w-0">
                                            <div className="truncate text-xs font-bold leading-4 text-slate-700">{dim.label}</div>
                                            <div className="mt-0.5 font-mono sd-mono text-[10px] leading-4 text-slate-400">{Math.round(dim.weight * 100)}%</div>
                                        </div>
                                        <div className="min-w-0">
                                            <TrendBar score={dim.score} />
                                            <div className="mt-1.5 text-[11px] leading-4 text-slate-500" title={dim.detail ? `${dim.summary} · ${dim.detail}` : dim.summary}>{dim.summary}</div>
                                        </div>
                                        <div className={`text-right font-mono sd-mono text-xs font-bold ${dim.score >= 0 ? 'text-indigo-600' : 'text-slate-600'}`}>
                                            {dim.score >= 0 ? '+' : ''}{dim.score.toFixed(2)}
                                        </div>
                                    </div>
                                ))}
                            </div>
                        </div>
                    </Panel>

                    <Panel tag="BREADTH" title="市场宽度" right={breadthMatched && breadth ? <span className="font-mono sd-mono text-[11px]">{breadth.realtime ? `实时 ${breadth.quoteTime?.slice(11, 19) || ''} · ` : ''}成交 {breadth.turnoverYi.toFixed(0)} 亿</span> : undefined}>
                        {!breadth && (
                            <div className="rounded-xl bg-slate-50 py-7 text-center text-xs text-slate-400">宽度数据暂不可用，仅由指数判断环境</div>
                        )}
                        {breadth && !breadthMatched && (
                            <div className="rounded-xl bg-amber-50 px-4 py-3 text-xs font-bold text-amber-700">
                                宽度日期 {breadth.tradeDate} 与指数 {regime.asOf} 不一致，本次未参与修正
                            </div>
                        )}
                        {breadth && breadthMatched && (() => {
                            const totalAll = breadth.advance + breadth.decline + breadth.flat;
                            const upWidth = totalAll > 0 ? (breadth.advance / totalAll) * 100 : 0;
                            const flatWidth = totalAll > 0 ? (breadth.flat / totalAll) * 100 : 0;
                            const downWidth = totalAll > 0 ? (breadth.decline / totalAll) * 100 : 0;
                            const ratioAlert = advanceRatio !== null && advanceRatio < 0.35;
                            const limitDownAlert = breadth.limitDown >= 30;
                            const brokenAlert = breadth.brokenRatioPct >= 40;
                            const median = breadth.medianChangePct;
                            const medianAlert = median !== undefined && median <= -1.5;
                            const hasRtExtras = breadth.turnoverRatio !== undefined || breadth.medianChangePct !== undefined || breadth.up5PctCount !== undefined || breadth.down5PctCount !== undefined;
                            const flags = regime.overlayFlags;
                            const triggered = flags.length >= 2;
                            const downgraded = triggered && regime.regime !== regime.indexRegime;

                            const dot = (text?: string) => (
                                <span className="inline-block h-1.5 w-1.5 shrink-0 rounded-full bg-amber-400" title={text || '已达警戒线'} />
                            );
                            const unit = (text: string) => <span className="ml-px text-[10px] font-medium leading-none text-slate-400">{text}</span>;
                            const kv = (label: string, value: React.ReactNode, opts?: { title?: string }) => (
                                <div className="flex items-center justify-between gap-2 py-[5px] text-[11px] leading-4 text-slate-500" title={opts?.title}>
                                    <span className="shrink-0">{label}</span>
                                    <span className="flex min-w-0 items-center gap-1 truncate font-mono sd-mono text-[13px] font-semibold leading-4 text-slate-800 tabular-nums">{value}</span>
                                </div>
                            );
                            const fundVal = (v: number) => (
                                <>
                                    <span>{v >= 0 ? '+' : ''}{v.toFixed(1)}</span>
                                    {unit('亿')}
                                </>
                            );

                            const gateActive = flags.length > 0;
                            const gateTone = gateActive ? 'text-amber-700' : 'text-emerald-700';
                            const gateDot = gateActive ? 'bg-amber-500' : 'bg-emerald-500';
                            const gateStatus = flags.length === 0
                                ? '未触发'
                                : triggered
                                    ? downgraded ? '已降档' : '已触发'
                                    : `命中 ${flags.length} 项`;
                            const gateReason = flags.map((flag) => flag.split('，')[0]).join(' · ');
                            const gateLine = flags.length === 0
                                ? `各分项均在阈值内，维持${REGIME_LABEL[regime.regime]}档`
                                : downgraded
                                    ? `${REGIME_LABEL[regime.indexRegime]} → ${REGIME_LABEL[regime.regime]} · ${gateReason}`
                                    : triggered
                                        ? gateReason
                                        : `${gateReason} · 需 2 项触发`;

                            const detailLines: string[] = [];
                            detailLines.push(`涨停 ${breadth.limitUp} 家 · 跌停 ${breadth.limitDown} 家 · 炸板率 ${breadth.brokenRatioPct.toFixed(1)}%`);
                            if (breadth.turnoverRatio !== undefined) {
                                detailLines.push(
                                    `量能比 ${breadth.turnoverRatio.toFixed(2)}x（按时间进度 ${breadth.turnoverProgressPct?.toFixed(0) ?? '-'}% 折算，预估全天成交 ${breadth.projectedTurnoverYi?.toFixed(0) ?? '-'} 亿；上一交易日 ${breadth.prevTradeDate ?? ''} 全天 ${breadth.prevTurnoverYi?.toFixed(0) ?? '-'} 亿）`,
                                );
                            }
                            if (breadth.up5PctCount !== undefined || breadth.down5PctCount !== undefined) {
                                detailLines.push(`大涨≥5% ${breadth.up5PctCount ?? 0} 家 · 大跌≤-5% ${breadth.down5PctCount ?? 0} 家`);
                            }
                            if (breadth.amountUpRatio !== undefined) {
                                detailLines.push(
                                    `上涨股成交额占比 ${breadth.amountUpRatio.toFixed(1)}%${breadth.largeAmountUpRatio !== undefined ? ` · 成交额前 20% 个股上涨占比 ${breadth.largeAmountUpRatio.toFixed(1)}%` : ''}`,
                                );
                            }
                            if (fundBackground) {
                                detailLines.push(
                                    `资金背景（${fundBackground.tradeDate}）：主力净额 ${fundBackground.latestMainNetYi >= 0 ? '+' : ''}${fundBackground.latestMainNetYi.toFixed(1)} 亿 · 净流入家数 ${fundBackground.latestInflowBreadthPct.toFixed(1)}% · 近 ${fundBackground.windowDays} 日 ${fundBackground.mainNet5dYi >= 0 ? '+' : ''}${fundBackground.mainNet5dYi.toFixed(1)} 亿（占成交额 ${fundBackground.mainRatio5dPct >= 0 ? '+' : ''}${fundBackground.mainRatio5dPct.toFixed(2)}%）`,
                                );
                            }
                            const detailTitle = detailLines.join('\n');

                            return (
                                <div className="flex min-h-0 flex-1 flex-col justify-center" title={detailTitle}>
                                    {/* 涨跌分布 */}
                                    <div className="rounded-xl border border-slate-200/80 bg-white p-3.5 shadow-[0_1px_2px_rgba(15,23,42,0.03)]">
                                        <div className="flex items-center justify-between gap-2">
                                            <span className="text-[11px] font-semibold leading-4 text-slate-500">涨跌分布</span>
                                            <span
                                                className="flex items-center gap-1 text-[11px] leading-4 text-slate-500"
                                                title={ratioAlert ? '上涨占比低于 35%，记为降档信号' : '上涨家数 ÷（上涨 + 下跌）'}
                                            >
                                                上涨占比
                                                <span className="font-mono sd-mono font-semibold text-slate-800">{fmtRatio(advanceRatio, 1)}</span>
                                                {ratioAlert && dot('低于 35% 记为降档信号')}
                                            </span>
                                        </div>
                                        <div className="mt-2.5 grid grid-cols-[1fr_auto_1fr] items-end">
                                            <div className="min-w-0">
                                                <div className="flex items-center gap-1.5 text-[11px] leading-4 text-slate-500">
                                                    <span className="h-1.5 w-1.5 rounded-full bg-red-500" />上涨
                                                </div>
                                                <div className="mt-1 font-mono sd-mono text-[24px] font-bold leading-7 tracking-tight text-red-600 tabular-nums">{breadth.advance.toLocaleString()}</div>
                                            </div>
                                            <div className="min-w-0 px-2 text-center">
                                                <div className="flex items-center justify-center gap-1.5 text-[11px] leading-4 text-slate-400">
                                                    <span className="h-1.5 w-1.5 rounded-full bg-slate-300" />平盘
                                                </div>
                                                <div className="mt-1 font-mono sd-mono text-[13px] font-semibold leading-7 text-slate-500 tabular-nums">{breadth.flat.toLocaleString()}</div>
                                            </div>
                                            <div className="min-w-0 text-right">
                                                <div className="flex items-center justify-end gap-1.5 text-[11px] leading-4 text-slate-500">
                                                    下跌<span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                                                </div>
                                                <div className="mt-1 font-mono sd-mono text-[24px] font-bold leading-7 tracking-tight text-emerald-600 tabular-nums">{breadth.decline.toLocaleString()}</div>
                                            </div>
                                        </div>
                                        <div
                                            className="mt-2.5 flex h-1.5 w-full overflow-hidden rounded-full bg-slate-200"
                                            title={`上涨 ${breadth.advance} · 平盘 ${breadth.flat} · 下跌 ${breadth.decline}（按全部 A 股家数）`}
                                        >
                                            {upWidth > 0 && <div className="h-full bg-red-500" style={{ width: `${upWidth}%` }} />}
                                            {flatWidth > 0 && <div className="h-full bg-slate-300" style={{ width: `${flatWidth}%` }} />}
                                            {downWidth > 0 && <div className="h-full bg-emerald-500" style={{ width: `${downWidth}%` }} />}
                                        </div>
                                    </div>

                                    {/* 涨跌停 + 量价 */}
                                    {hasRtExtras ? (
                                        <div className="mt-2 grid grid-cols-2 gap-2">
                                            <div className="min-w-0 rounded-xl border border-slate-200/80 bg-white px-3.5 py-3 shadow-[0_1px_2px_rgba(15,23,42,0.03)]">
                                                <div className="mb-1 flex items-center justify-between">
                                                    <span className="text-[11px] font-semibold leading-4 text-slate-500">涨跌停</span>
                                                    <span className="text-[11px] leading-4 text-slate-400">情绪</span>
                                                </div>
                                                <div className="divide-y divide-slate-100">
                                                    {kv('涨停', breadth.limitUp.toLocaleString(), { title: '涨停封板家数' })}
                                                    {kv('跌停', <>{breadth.limitDown.toLocaleString()}{limitDownAlert && dot('达到 30 家警戒线')}</>, { title: '跌停家数；达到 30 家记为降档信号' })}
                                                    {kv('炸板率', <>{breadth.brokenRatioPct.toFixed(1)}{unit('%')}{brokenAlert && dot('达到 40% 警戒线')}</>, { title: '触板未封 ÷ 触板总数；达到 40% 记为降档信号' })}
                                                </div>
                                            </div>
                                            <div className="min-w-0 rounded-xl border border-slate-200/80 bg-white px-3.5 py-3 shadow-[0_1px_2px_rgba(15,23,42,0.03)]">
                                                <div className="mb-1 flex items-center justify-between">
                                                    <span className="text-[11px] font-semibold leading-4 text-slate-500">量价</span>
                                                    <span className="text-[11px] leading-4 text-slate-400">盘中</span>
                                                </div>
                                                <div className="divide-y divide-slate-100">
                                                    {kv('量能比', <>{breadth.turnoverRatio !== undefined ? breadth.turnoverRatio.toFixed(2) : '--'}{unit('x')}</>, {
                                                        title: breadth.turnoverRatio !== undefined
                                                            ? `按时间进度 ${breadth.turnoverProgressPct?.toFixed(0) ?? '-'}% 折算，预估全天成交 ${breadth.projectedTurnoverYi?.toFixed(0) ?? '-'} 亿；上一交易日 ${breadth.prevTradeDate ?? ''} 全天 ${breadth.prevTurnoverYi?.toFixed(0) ?? '-'} 亿`
                                                            : '量能比仅在盘中实时口径下计算',
                                                    })}
                                                    {kv('中位数', <>{median !== undefined ? <>{median > 0 ? '+' : ''}{median.toFixed(2)}</> : '--'}{unit('%')}{medianAlert && dot('≤ -1.5% 记为降档信号')}</>, {
                                                        title: '全市场个股涨跌幅中位数；≤ -1.5% 记为降档信号',
                                                    })}
                                                    {kv('大涨/大跌', <>{breadth.up5PctCount ?? 0}<span className="mx-0.5 font-normal text-slate-300">/</span>{breadth.down5PctCount ?? 0}</>, { title: '涨幅≥5% 家数 / 跌幅≤-5% 家数' })}
                                                </div>
                                            </div>
                                        </div>
                                    ) : (
                                        <div className="mt-2 rounded-xl border border-slate-200/80 bg-white px-3.5 py-3 shadow-[0_1px_2px_rgba(15,23,42,0.03)]">
                                            <div className="mb-1 flex items-center justify-between">
                                                <span className="text-[11px] font-semibold leading-4 text-slate-500">涨跌停</span>
                                                <span className="text-[11px] leading-4 text-slate-400">日线</span>
                                            </div>
                                            <div className="grid grid-cols-3 gap-2">
                                                <div className="min-w-0">
                                                    <div className="text-[11px] leading-4 text-slate-400">涨停</div>
                                                    <div className="mt-1 font-mono sd-mono text-[14px] font-semibold leading-5 text-slate-800 tabular-nums">{breadth.limitUp.toLocaleString()}</div>
                                                </div>
                                                <div className="min-w-0">
                                                    <div className="flex items-center gap-1 text-[11px] leading-4 text-slate-400">跌停{limitDownAlert && dot('达到 30 家警戒线')}</div>
                                                    <div className="mt-1 font-mono sd-mono text-[14px] font-semibold leading-5 text-slate-800 tabular-nums">{breadth.limitDown.toLocaleString()}</div>
                                                </div>
                                                <div className="min-w-0">
                                                    <div className="flex items-center gap-1 text-[11px] leading-4 text-slate-400">炸板率{brokenAlert && dot('达到 40% 警戒线')}</div>
                                                    <div className="mt-1 font-mono sd-mono text-[14px] font-semibold leading-5 text-slate-800 tabular-nums">{breadth.brokenRatioPct.toFixed(1)}{unit('%')}</div>
                                                </div>
                                            </div>
                                        </div>
                                    )}

                                    {/* 资金背景（日频） */}
                                    {fundBackground && (
                                        <div className="mt-2 rounded-xl border border-slate-200/80 bg-white px-3.5 py-3 shadow-[0_1px_2px_rgba(15,23,42,0.03)]">
                                            <div className="flex items-baseline justify-between gap-2">
                                                <span className="text-[11px] font-semibold leading-4 text-slate-500">资金背景</span>
                                                <span className="font-mono sd-mono text-[11px] leading-4 text-slate-400">{fundBackground.tradeDate} · 日频</span>
                                            </div>
                                            <div className="mt-2 grid grid-cols-3 gap-x-2">
                                                <div className="min-w-0" title={`当日主力净占比 ${fundBackground.latestMainRatioPct >= 0 ? '+' : ''}${fundBackground.latestMainRatioPct.toFixed(2)}%`}>
                                                    <div className="truncate text-[11px] leading-4 text-slate-400">主力净额</div>
                                                    <div className="mt-1 flex items-baseline font-mono sd-mono text-[14px] font-semibold leading-5 text-slate-800 tabular-nums">{fundVal(fundBackground.latestMainNetYi)}</div>
                                                </div>
                                                <div className="min-w-0" title="当日主力净流入个股占比">
                                                    <div className="truncate text-[11px] leading-4 text-slate-400">净流入家数</div>
                                                    <div className="mt-1 flex items-baseline font-mono sd-mono text-[14px] font-semibold leading-5 text-slate-800 tabular-nums">{fundBackground.latestInflowBreadthPct.toFixed(1)}{unit('%')}</div>
                                                </div>
                                                <div className="min-w-0" title={`近 ${fundBackground.windowDays} 日主力净额合计，占成交额 ${fundBackground.mainRatio5dPct >= 0 ? '+' : ''}${fundBackground.mainRatio5dPct.toFixed(2)}%`}>
                                                    <div className="truncate text-[11px] leading-4 text-slate-400">近{fundBackground.windowDays}日主力</div>
                                                    <div className="mt-1 flex items-baseline font-mono sd-mono text-[14px] font-semibold leading-5 text-slate-800 tabular-nums">{fundVal(fundBackground.mainNet5dYi)}</div>
                                                </div>
                                            </div>
                                        </div>
                                    )}

                                    {/* 降档闸门 */}
                                    <div
                                        className={`mt-2 rounded-xl border px-3.5 py-2.5 ${gateActive ? 'border-amber-200 bg-amber-50' : 'border-slate-200/80 bg-white shadow-[0_1px_2px_rgba(15,23,42,0.03)]'}`}
                                        title={flags.length > 0 ? flags.join('\n') : undefined}
                                    >
                                        <div className={`flex items-center justify-between gap-2 text-[11px] font-semibold leading-4 ${gateTone}`}>
                                            <span className="inline-flex items-center gap-1.5"><span className={`h-1.5 w-1.5 rounded-full ${gateDot}`} />降档闸门 · {gateStatus}</span>
                                            <span className="font-normal opacity-70">{gateActive ? `${flags.length} 项命中` : '正常'}</span>
                                        </div>
                                        <div className={`mt-1 text-[11px] leading-4 ${gateActive ? 'text-amber-700/80' : 'text-emerald-700/80'}`}>{gateLine}</div>
                                    </div>
                                </div>
                            );
                        })()}
                    </Panel>
                </div>

                {/* 历史验证卡（系统表格，4 列等宽居中） */}
                <Panel tag="HISTORY" title="历史验证" right={<span className="font-mono sd-mono text-[11px]">近 250 日 · 5 日后收益</span>}>
                    <div className="overflow-hidden rounded-xl border border-slate-100">
                        <table className="w-full table-fixed text-center text-xs">
                            <colgroup><col /><col /><col /><col /></colgroup>
                            <thead className="bg-slate-100/80 text-xs font-semibold text-slate-700">
                                <tr>
                                    <th className="border-b border-slate-100 px-3 py-2.5">环境</th>
                                    <th className="border-b border-slate-100 px-3 py-2.5">样本</th>
                                    <th className="border-b border-slate-100 px-3 py-2.5">平均收益</th>
                                    <th className="border-b border-slate-100 px-3 py-2.5">上涨概率</th>
                                </tr>
                            </thead>
                            <tbody className="divide-y divide-slate-100 bg-white">
                                {regime.forward.map((row) => (
                                    <tr key={row.regime} className={row.regime === regime.regime ? 'bg-indigo-50/50' : undefined}>
                                        <td className="px-3 py-2.5"><span className={`${PILL_SM} ${REGIME_BADGE[row.regime]}`}>{REGIME_LABEL[row.regime]}</span></td>
                                        <td className="px-3 py-2.5 font-mono sd-mono text-slate-500">{row.samples}</td>
                                        <td className={`px-3 py-2.5 font-mono sd-mono font-bold ${row.avgFwd5 === null ? 'text-slate-400' : row.avgFwd5 >= 0 ? 'text-red-600' : 'text-emerald-600'}`}>{fmtPct(row.avgFwd5)}</td>
                                        <td className="px-3 py-2.5 font-mono sd-mono text-slate-500">{fmtRatio(row.upRatio, 0)}</td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                </Panel>
            </div>
        </div>
    );
};
