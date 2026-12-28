import type {
    BreadthSnapshot,
    DecisionConfig,
    ForwardStat,
    FundBackground,
    IndexSeries,
    RegimeDimension,
    RegimeKey,
    RegimeState,
    RegimeTimelinePoint,
} from './types';

export const REGIME_ORDER: RegimeKey[] = ['attack', 'shock', 'defense', 'crisis'];

export const REGIME_LABEL: Record<RegimeKey, string> = {
    attack: '进攻',
    shock: '震荡',
    defense: '防守',
    crisis: '危机',
};

/** 多维环境权重（v2，与服务端 smart_decision_engine 保持同口径） */
export const REGIME_WEIGHTS = {
    trend: 0.24,
    momentum: 0.14,
    breadth: 0.20,
    fund: 0.14,
    volatility: 0.10,
    drawdown: 0.18,
};

/** 广度分规则：上涨占比 40% + 涨跌中位数 30% + 涨额占比 30%（缺失项权重归一） */
export const BREADTH_SCORE_RULES = {
    advScale: 0.25,
    medianScalePct: 1.2,
    amountUpCenter: 50,
    amountUpScale: 20,
    wAdv: 0.40,
    wMedian: 0.30,
    wAmount: 0.30,
};

const SCORE_CUTS = { attack: 0.4, shock: -0.1, defense: -0.4 };
const CRISIS_DRAWDOWN = -0.15;
const MIN_HISTORY = 65;
const FORWARD_DAYS = 5;
const FORWARD_WINDOW = 250;
const TIMELINE_TAIL = 120;

export const OVERLAY_RULES = {
    advanceRatioMin: 0.35,
    limitDownMax: 30,
    brokenRatioMaxPct: 40,
    medianChangeMinPct: -1.5,
    amountUpRatioMin: 40,
    largeAmountUpRatioMin: 40,
    minFlags: 2,
};

export const FUND_RULES = {
    mainRatio5dMinPct: -1.0,
    inflowBreadth5dMinPct: 35,
};

const clamp = (value: number, min: number, max: number) => Math.min(max, Math.max(min, value));
const round4 = (value: number) => Math.round(value * 10000) / 10000;
const mean = (xs: number[]) => xs.reduce((sum, x) => sum + x, 0) / xs.length;
const std = (xs: number[]) => {
    const m = mean(xs);
    return Math.sqrt(mean(xs.map((x) => (x - m) * (x - m))));
};
const signedPct = (ratio: number, digits = 1) => `${ratio >= 0 ? '+' : ''}${(ratio * 100).toFixed(digits)}%`;
const pct = (ratio: number, digits = 1) => `${(ratio * 100).toFixed(digits)}%`;
const ratioText = (ratio: number | null, digits = 1) => (ratio === null || !Number.isFinite(ratio) ? '--' : `${(ratio * 100).toFixed(digits)}%`);
const fmtYi = (value: number) => `${value >= 0 ? '+' : ''}${value.toFixed(1)} 亿`;

function downgrade(regime: RegimeKey): RegimeKey {
    const index = REGIME_ORDER.indexOf(regime);
    return REGIME_ORDER[Math.min(index + 1, REGIME_ORDER.length - 1)];
}

export function regimeFromScore(score: number, drawdown: number): RegimeKey {
    if (drawdown <= CRISIS_DRAWDOWN) return 'crisis';
    if (score >= SCORE_CUTS.attack) return 'attack';
    if (score >= SCORE_CUTS.shock) return 'shock';
    if (score >= SCORE_CUTS.defense) return 'defense';
    return 'crisis';
}

export function breadthScoreFromValues(
    advRatio: number | null,
    medianPct: number | null,
    amountUpPct?: number | null,
): number | null {
    const parts: [number, number][] = [];
    if (advRatio !== null && Number.isFinite(advRatio)) {
        parts.push([BREADTH_SCORE_RULES.wAdv, clamp((advRatio - 0.5) / BREADTH_SCORE_RULES.advScale, -1, 1)]);
    }
    if (medianPct !== null && Number.isFinite(medianPct)) {
        parts.push([BREADTH_SCORE_RULES.wMedian, clamp(medianPct / BREADTH_SCORE_RULES.medianScalePct, -1, 1)]);
    }
    if (amountUpPct !== undefined && amountUpPct !== null && Number.isFinite(amountUpPct)) {
        parts.push([BREADTH_SCORE_RULES.wAmount, clamp((amountUpPct - BREADTH_SCORE_RULES.amountUpCenter) / BREADTH_SCORE_RULES.amountUpScale, -1, 1)]);
    }
    const totalW = parts.reduce((sum, [w]) => sum + w, 0);
    if (totalW <= 0) return null;
    return parts.reduce((sum, [w, v]) => sum + w * v, 0) / totalW;
}

function pointScore(
    trend: number,
    momentum: number,
    breadthScore: number | null,
    fundScore: number | null,
    volatility: number,
    drawdown: number,
): number {
    const parts: [number, number | null][] = [
        [REGIME_WEIGHTS.trend, trend],
        [REGIME_WEIGHTS.momentum, momentum],
        [REGIME_WEIGHTS.breadth, breadthScore],
        [REGIME_WEIGHTS.fund, fundScore],
        [REGIME_WEIGHTS.volatility, volatility],
        [REGIME_WEIGHTS.drawdown, drawdown],
    ];
    let totalW = 0;
    let acc = 0;
    for (const [w, v] of parts) {
        if (v === null || !Number.isFinite(v)) continue;
        totalW += w;
        acc += w * v;
    }
    return totalW > 0 ? acc / totalW : 0;
}

interface IndexPoint {
    idx: number;
    score: number;
    trend: number;
    momentum: number;
    breadth: number | null;
    fund: number | null;
    volatility: number;
    drawdown: number;
    ma20: number;
    ma60: number;
    slope5: number;
    ret20: number;
    dd60: number;
    vol20: number;
    volPct: number;
    regime: RegimeKey;
}

function buildIndexPoints(
    closes: number[],
    breadthScores: (number | null)[] = [],
    fundScores: (number | null)[] = [],
): (IndexPoint | null)[] {
    const rets = closes.map((c, i) => (i === 0 ? 0 : c / closes[i - 1] - 1));
    const vol20: (number | null)[] = closes.map((_, i) => (
        i >= 20 ? std(rets.slice(i - 19, i + 1)) * Math.sqrt(252) : null
    ));

    return closes.map((close, i) => {
        if (i < MIN_HISTORY) return null;
        const ma20 = mean(closes.slice(i - 19, i + 1));
        const ma60 = mean(closes.slice(i - 59, i + 1));
        const ma20Five = mean(closes.slice(i - 24, i - 4));
        const slope5 = ma20 / ma20Five - 1;
        const trend = clamp(
            (clamp((close / ma20 - 1) / 0.02, -1, 1)
                + clamp((ma20 / ma60 - 1) / 0.03, -1, 1)
                + clamp(slope5 / 0.01, -1, 1)) / 3,
            -1,
            1,
        );
        const ret20 = close / closes[i - 20] - 1;
        const momentum = clamp(ret20 / 0.05, -1, 1);
        const vol = vol20[i] as number;
        const window = vol20.slice(Math.max(0, i - 249), i + 1).filter((v): v is number => v !== null);
        const volPct = window.length >= 60 ? window.filter((v) => v <= vol).length / window.length : 0.5;
        const volatility = clamp((0.5 - volPct) * 2, -1, 1);
        const high60 = Math.max(...closes.slice(i - 59, i + 1));
        const dd60 = close / high60 - 1;
        const drawdown = clamp((dd60 + 0.075) / 0.045, -1, 1);
        const bRaw = i < breadthScores.length ? breadthScores[i] : null;
        const fRaw = i < fundScores.length ? fundScores[i] : null;
        const bScore = bRaw !== null && bRaw !== undefined && Number.isFinite(bRaw) ? clamp(bRaw, -1, 1) : null;
        const fScore = fRaw !== null && fRaw !== undefined && Number.isFinite(fRaw) ? clamp(fRaw, -1, 1) : null;
        const score = pointScore(trend, momentum, bScore, fScore, volatility, drawdown);
        return {
            idx: i,
            score,
            trend,
            momentum,
            breadth: bScore,
            fund: fScore,
            volatility,
            drawdown,
            ma20,
            ma60,
            slope5,
            ret20,
            dd60,
            vol20: vol,
            volPct,
            regime: regimeFromScore(score, dd60),
        };
    });
}

function breadthFlags(breadth: BreadthSnapshot | null): string[] {
    if (!breadth) return [];
    const flags: string[] = [];
    const total = breadth.advance + breadth.decline;
    if (total > 0) {
        const ratio = breadth.advance / total;
        if (ratio < OVERLAY_RULES.advanceRatioMin) {
            flags.push(`上涨家数占比 ${pct(ratio)}，低于 ${pct(OVERLAY_RULES.advanceRatioMin, 0)}`);
        }
    }
    if (breadth.limitDown >= OVERLAY_RULES.limitDownMax) {
        flags.push(`跌停 ${breadth.limitDown} 家，达到 ${OVERLAY_RULES.limitDownMax} 家警戒线`);
    }
    if (breadth.brokenRatioPct >= OVERLAY_RULES.brokenRatioMaxPct) {
        flags.push(`涨停炸板率 ${breadth.brokenRatioPct.toFixed(1)}%，达到 ${OVERLAY_RULES.brokenRatioMaxPct}% 警戒线`);
    }
    if (breadth.medianChangePct !== undefined && breadth.medianChangePct <= OVERLAY_RULES.medianChangeMinPct) {
        flags.push(`涨跌中位数 ${breadth.medianChangePct.toFixed(2)}%，个股普遍下跌`);
    }
    if (breadth.amountUpRatio !== undefined && breadth.amountUpRatio > 0 && breadth.amountUpRatio < OVERLAY_RULES.amountUpRatioMin) {
        flags.push(`涨额占比 ${breadth.amountUpRatio.toFixed(1)}%，成交额偏向下跌股`);
    }
    if (breadth.largeAmountUpRatio !== undefined && breadth.largeAmountUpRatio > 0 && breadth.largeAmountUpRatio < OVERLAY_RULES.largeAmountUpRatioMin) {
        flags.push(`大额股上涨占比 ${breadth.largeAmountUpRatio.toFixed(1)}%，大资金偏弱`);
    }
    return flags;
}

function fundFlags(fund: FundBackground | null | undefined): string[] {
    if (!fund) return [];
    const flags: string[] = [];
    if (fund.mainRatio5dPct <= FUND_RULES.mainRatio5dMinPct) {
        flags.push(`近5日主力净流出占成交额 ${Math.abs(fund.mainRatio5dPct).toFixed(2)}%，大资金持续净流出`);
    }
    if (fund.inflowBreadth5dPct < FUND_RULES.inflowBreadth5dMinPct) {
        flags.push(`主力净流入家数占比 ${fund.inflowBreadth5dPct.toFixed(1)}%，低于 ${FUND_RULES.inflowBreadth5dMinPct}%`);
    }
    return flags;
}

export function computeRegime(params: {
    series: IndexSeries;
    breadth: BreadthSnapshot | null;
    config: DecisionConfig;
    fund?: FundBackground | null;
}): RegimeState | null {
    const { series, breadth, config, fund } = params;
    const closes = series.closes;
    const n = closes.length;
    if (n < MIN_HISTORY + 1) return null;

    const points = buildIndexPoints(closes, series.breadthScores || [], series.fundScores || []);
    const rawLatest = points[n - 1];
    if (!rawLatest) return null;

    const asOf = series.dates[n - 1];

    // 最新一日广度分：盘中实时优先用实时快照重算，否则沿用历史分序列
    let latestBreadth = rawLatest.breadth;
    if (series.realtime && breadth && breadth.realtime && breadth.tradeDate === asOf) {
        const bTotal = breadth.advance + breadth.decline;
        const live = breadthScoreFromValues(
            bTotal > 0 ? breadth.advance / bTotal : null,
            breadth.medianChangePct ?? null,
            breadth.amountUpRatio ?? null,
        );
        if (live !== null) latestBreadth = round4(clamp(live, -1, 1));
    }
    // 资金分：日频主力资金最新分（滞后一个交易日收盘数据，作为当日背景）
    let latestFund = rawLatest.fund;
    if (fund && Number.isFinite(fund.score)) latestFund = round4(clamp(fund.score, -1, 1));

    const latestScore = pointScore(
        rawLatest.trend,
        rawLatest.momentum,
        latestBreadth,
        latestFund,
        rawLatest.volatility,
        rawLatest.drawdown,
    );
    const latestBaseRegime = regimeFromScore(latestScore, rawLatest.dd60);
    const latest = { ...rawLatest, breadth: latestBreadth, fund: latestFund, score: latestScore, regime: latestBaseRegime };

    const pool = points
        .filter((p): p is IndexPoint => p !== null && p.idx + FORWARD_DAYS < n)
        .slice(-FORWARD_WINDOW);
    const forward: ForwardStat[] = REGIME_ORDER.map((regime) => {
        const hits = pool.filter((p) => p.regime === regime);
        if (hits.length === 0) return { regime, samples: 0, avgFwd5: null, upRatio: null };
        const fwd = hits.map((p) => closes[p.idx + FORWARD_DAYS] / closes[p.idx] - 1);
        return {
            regime,
            samples: hits.length,
            avgFwd5: mean(fwd),
            upRatio: fwd.filter((x) => x > 0).length / fwd.length,
        };
    });

    const timeline: RegimeTimelinePoint[] = points
        .filter((p): p is IndexPoint => p !== null)
        .slice(-TIMELINE_TAIL)
        .map((p) => ({
            date: series.dates[p.idx],
            close: closes[p.idx],
            ma20: p.ma20,
            ma60: p.ma60,
            score: p.score,
            regime: p.regime,
        }));
    if (timeline.length > 0) {
        timeline[timeline.length - 1] = {
            ...timeline[timeline.length - 1],
            score: latestScore,
            regime: latestBaseRegime,
        };
    }

    const flags = [...breadthFlags(breadth), ...fundFlags(fund)];
    const overlayApplied = !!breadth && breadth.tradeDate === asOf;
    const overlayTriggered = overlayApplied && flags.length >= OVERLAY_RULES.minFlags;
    const regime = overlayTriggered ? downgrade(latestBaseRegime) : latestBaseRegime;

    // ── 维度依据文案 ──────────────────────────────────────────────
    const bTotal = breadth ? breadth.advance + breadth.decline : 0;
    const bAdvRatio = breadth && bTotal > 0 ? breadth.advance / bTotal : null;
    const bMedian = breadth?.medianChangePct ?? null;
    const breadthSummaryParts: string[] = [];
    if (bAdvRatio !== null) breadthSummaryParts.push(`上涨占比 ${ratioText(bAdvRatio, 1)}`);
    if (bMedian !== null) breadthSummaryParts.push(`涨跌中位数 ${bMedian >= 0 ? '+' : ''}${bMedian.toFixed(2)}%`);
    const breadthSummary = breadthSummaryParts.length > 0 ? breadthSummaryParts.join(' · ') : '宽度数据暂不可用';
    const breadthDetailParts: string[] = [];
    if (breadth?.amountUpRatio !== undefined) breadthDetailParts.push(`涨额占比 ${breadth.amountUpRatio.toFixed(1)}%`);
    if (breadth?.largeAmountUpRatio !== undefined) breadthDetailParts.push(`大额股上涨 ${breadth.largeAmountUpRatio.toFixed(1)}%`);

    const fundSummary = fund
        ? `近${fund.windowDays}日主力 ${fmtYi(fund.mainNet5dYi)}（占成交额 ${fund.mainRatio5dPct >= 0 ? '+' : ''}${fund.mainRatio5dPct.toFixed(2)}%）`
        : '资金数据暂不可用';
    const fundDetail = fund
        ? `单日主力 ${fmtYi(fund.latestMainNetYi)} · 净流入家数 ${fund.latestInflowBreadthPct.toFixed(1)}%`
        : '';

    const dimensions: RegimeDimension[] = [
        {
            key: 'trend',
            label: '趋势',
            score: latest.trend,
            weight: REGIME_WEIGHTS.trend,
            summary: `等权指数较 MA20 ${signedPct(closes[n - 1] / latest.ma20 - 1)}`,
            detail: `MA20 ${latest.ma20.toFixed(2)} · MA60 ${latest.ma60.toFixed(2)} · MA20 五日斜率 ${signedPct(latest.slope5, 2)}`,
        },
        {
            key: 'momentum',
            label: '动量',
            score: latest.momentum,
            weight: REGIME_WEIGHTS.momentum,
            summary: `20 日涨跌幅 ${signedPct(latest.ret20)}`,
            detail: '',
        },
        {
            key: 'breadth',
            label: '广度',
            score: latestBreadth ?? 0,
            weight: latestBreadth !== null ? REGIME_WEIGHTS.breadth : 0,
            summary: breadthSummary,
            detail: breadthDetailParts.join(' · '),
        },
        {
            key: 'fund',
            label: '资金',
            score: latestFund ?? 0,
            weight: latestFund !== null ? REGIME_WEIGHTS.fund : 0,
            summary: fundSummary,
            detail: fundDetail,
        },
        {
            key: 'volatility',
            label: '波动',
            score: latest.volatility,
            weight: REGIME_WEIGHTS.volatility,
            summary: `20 日年化波动率 ${pct(latest.vol20)}`,
            detail: `近 250 日分位 ${pct(latest.volPct, 0)}`,
        },
        {
            key: 'drawdown',
            label: '回撤',
            score: latest.drawdown,
            weight: REGIME_WEIGHTS.drawdown,
            summary: `距 60 日高点 ${signedPct(latest.dd60)}`,
            detail: '',
        },
    ];

    return {
        indexCode: series.code,
        asOf,
        latestClose: closes[n - 1],
        ma20: latest.ma20,
        ma60: latest.ma60,
        score: latestScore,
        indexRegime: latestBaseRegime,
        regime,
        overlayFlags: flags,
        overlayApplied,
        dimensions,
        timeline,
        forward,
        exposureTarget: config.exposure[regime],
        realtime: !!series.realtime,
        quoteTime: series.realtime ? series.quoteTime : undefined,
        indexName: series.name || '全市场等权指数',
        reference: series.reference ?? null,
        breadthScore: latestBreadth,
        fundScore: latestFund,
        modelVersion: 'v2_multi_dim',
        fundBackground: fund ?? null,
    };
}

export function previousWeekday(from: Date): Date {
    const d = new Date(from.getFullYear(), from.getMonth(), from.getDate());
    d.setDate(d.getDate() - 1);
    while (d.getDay() === 0 || d.getDay() === 6) d.setDate(d.getDate() - 1);
    return d;
}

export function toDateKey(value: Date): string {
    const y = value.getFullYear();
    const m = String(value.getMonth() + 1).padStart(2, '0');
    const d = String(value.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
}

export function expectedDataDate(now: Date): string {
    const day = now.getDay();
    const isWeekday = day >= 1 && day <= 5;
    const afterClose = now.getHours() * 60 + now.getMinutes() >= 15 * 60 + 30;
    if (isWeekday && afterClose) return toDateKey(now);
    return toDateKey(previousWeekday(now));
}

export function weekdaysBetween(earlier: string, later: string): number {
    const start = Date.parse(`${earlier.slice(0, 10)}T00:00:00Z`);
    const end = Date.parse(`${later.slice(0, 10)}T00:00:00Z`);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return 0;
    let count = 0;
    for (let t = start + 86400000; t <= end; t += 86400000) {
        const day = new Date(t).getUTCDay();
        if (day !== 0 && day !== 6) count += 1;
    }
    return count;
}
