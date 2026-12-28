import type { ManualExecutionPreview, ManualExecutionPreviewOrder } from '../../services/realTradingService';

export type RegimeKey = 'attack' | 'shock' | 'defense' | 'crisis';

export type CheckStatus = 'pass' | 'warn' | 'block' | 'skipped';

export type Decision = 'EXECUTE' | 'REVIEW' | 'HOLD';

export interface SignalQualityPosition {
    pct_market?: number | null;
    pct_industry?: number | null;
    position_score?: number | null;
}

export interface InferenceSignalItem {
    symbol: string;
    stock_name?: string | null;
    display_rank?: number | null;
    fusion_score?: number | null;
    board?: string | null;
    industry?: string | null;
    negative_tag?: string | null;
    quality?: {
        position?: SignalQualityPosition | null;
        [key: string]: unknown;
    } | string | null;
}

export interface KlineBar {
    date: string;
    open: number;
    high: number;
    low: number;
    close: number;
    volume: number;
    amount: number;
}

export interface PositionSnapshot {
    symbol: string;
    volume: number;
    availableVolume: number;
    marketValue: number;
    price: number;
}

export interface AccountSnapshot {
    totalAsset: number;
    availableCash: number;
    marketValue: number;
    positionCount: number;
    positions: PositionSnapshot[];
}

export interface BreadthSnapshot {
    tradeDate: string;
    advance: number;
    decline: number;
    flat: number;
    limitUp: number;
    limitDown: number;
    turnoverYi: number;
    brokenRatioPct: number;
    profitEffectPct: number;
    realtime?: boolean;
    quoteTime?: string;
    // 盘中结构细项（仅实时快照提供）
    medianChangePct?: number;
    up5PctCount?: number;
    down5PctCount?: number;
    amountUpRatio?: number;
    largeAmountUpRatio?: number;
    // 量能比（按时间进度把盘中累计成交额折算为全天，对比上一交易日）
    prevTradeDate?: string;
    prevTurnoverYi?: number;
    turnoverProgressPct?: number;
    projectedTurnoverYi?: number;
    turnoverRatio?: number;
}

export interface FundBackgroundDay {
    tradeDate: string;
    amountYi: number;
    mainNetYi: number;
    mainNetRatioPct: number;
    inflowBreadthPct: number;
}

export interface FundBackground {
    tradeDate: string;
    latestMainNetYi: number;
    latestMainRatioPct: number;
    latestInflowBreadthPct: number;
    latestAmountYi: number;
    mainNet5dYi: number;
    mainRatio5dPct: number;
    inflowBreadth5dPct: number;
    windowDays: number;
    score: number;
    days: FundBackgroundDay[];
}

export interface ReferenceQuote {
    code: string;
    name: string;
    price: number;
    pct: number | null;
    asOf?: string;
    quoteTime?: string;
    amountYi?: number | null;
}

export interface IndexSeries {
    code: string;
    dates: string[];
    closes: number[];
    realtime?: boolean;
    quoteTime?: string;
    name?: string;
    /** 每日广度分（-1~1），与 dates 对齐 */
    breadthScores?: (number | null)[];
    /** 每日资金分（-1~1），与 dates 对齐 */
    fundScores?: (number | null)[];
    /** 参考指数（沪深300 等），仅展示不参与评分 */
    reference?: ReferenceQuote | null;
}

export interface RegimeDimension {
    key: string;
    label: string;
    score: number;
    weight: number;
    summary: string;
    detail: string;
}

export interface RegimeTimelinePoint {
    date: string;
    close: number;
    ma20: number | null;
    ma60: number | null;
    score: number;
    regime: RegimeKey;
}

export interface ForwardStat {
    regime: RegimeKey;
    samples: number;
    avgFwd5: number | null;
    upRatio: number | null;
}

export interface RegimeState {
    indexCode: string;
    asOf: string;
    latestClose: number;
    ma20: number | null;
    ma60: number | null;
    score: number;
    indexRegime: RegimeKey;
    regime: RegimeKey;
    overlayFlags: string[];
    overlayApplied: boolean;
    dimensions: RegimeDimension[];
    timeline: RegimeTimelinePoint[];
    forward: ForwardStat[];
    exposureTarget: number;
    realtime?: boolean;
    quoteTime?: string;
    indexName?: string;
    reference?: ReferenceQuote | null;
    breadthScore?: number | null;
    fundScore?: number | null;
    modelVersion?: string;
    fundBackground?: FundBackground | null;
}

export interface GuardCheck {
    id: string;
    label: string;
    status: CheckStatus;
    detail: string;
}

export interface JudgedOrder {
    key: string;
    symbol: string;
    name: string;
    side: 'BUY' | 'SELL';
    actionLabel: string;
    quantity: number;
    price: number;
    notional: number;
    weightPct: number;
    postWeightPct: number;
    close: number | null;
    changePct: number | null;
    avgAmount20: number | null;
    liquidityRatio: number | null;
    fusionScore: number | null;
    displayRank: number | null;
    industry: string | null;
    status: CheckStatus;
    checks: GuardCheck[];
    rawOrder: ManualExecutionPreviewOrder;
    skipReason?: string;
    skipSource?: string;
}

export interface PlanEvaluation {
    decision: Decision;
    headline: string;
    checks: GuardCheck[];
    orders: JudgedOrder[];
    exposure: {
        now: number;
        post: number;
        /** 策略原始预案后仓位（未按环境目标缩仓前） */
        rawPost: number;
        target: number;
        tolerance: number;
        /** 是否已按环境目标自动调仓 */
        scaled: boolean;
        scale: number;
        /** 本次预览提交给后端的目标仓位，提交时需原样回传以校验预案哈希 */
        appliedTarget: number | null;
        /** 受 100 股整手约束，调仓后未达目标 */
        lotLimited: boolean;
        /** 调仓后距目标仓位的差额（0-1） */
        targetGap: number;
    };
    totals: {
        totalAsset: number;
        availableCash: number;
        marketValue: number;
        buyAmount: number;
        sellAmount: number;
        buyCount: number;
        sellCount: number;
        skippedCount: number;
        drawdownPct: number | null;
    };
    previewHash: string;
    predictionDate: string;
    runId: string;
    modelId: string;
    strategyId: string;
    strategyName: string;
    preview: ManualExecutionPreview;
}

export interface DecisionConfig {
    indexCode: string;
    exposure: Record<RegimeKey, number>;
    exposureTolerance: number;
    maxSingleWeight: number;
    drawdownLimit: number;
    liquidityWarnRatio: number;
    liquidityBlockRatio: number;
    priceGapWarn: number;
    staleTradingDays: number;
    autoEnabled: boolean;
    /** 是否在决策/提交阶段拦截 ST / *ST / 退市风险股；关闭后按策略候选结果执行 */
    excludeSt: boolean;
}

export interface JournalEntry {
    id: string;
    at: string;
    kind: 'decision' | 'auto_execute' | 'manual_execute';
    decision: Decision;
    regime: RegimeKey;
    predictionDate: string;
    previewHash: string;
    strategyName: string;
    buyCount: number;
    sellCount: number;
    skippedCount: number;
    buyAmount: number;
    sellAmount: number;
    taskId?: string;
    error?: string;
    note?: string;
    taskStatus?: string | null;
    taskStage?: string | null;
    taskError?: string | null;
    taskProgress?: number | null;
}
