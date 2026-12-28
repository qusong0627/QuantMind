import type {
    DecisionJournalApiEntry,
    DecisionJournalCreatePayload,
    ManualExecutionPreview,
    ManualExecutionPreviewOrder,
} from '../../services/realTradingService';
import type { DecisionConfig, GuardCheck, JudgedOrder, JournalEntry, PlanEvaluation } from './types';

const CONFIG_KEY = 'qm:smart_decision:config:v2';

export const DEFAULT_CONFIG: DecisionConfig = {
    indexCode: '000300.SH',
    exposure: { attack: 1, shock: 0.7, defense: 0.4, crisis: 0.2 },
    exposureTolerance: 0.1,
    maxSingleWeight: 0.15,
    drawdownLimit: 0.1,
    liquidityWarnRatio: 0.03,
    liquidityBlockRatio: 0.1,
    priceGapWarn: 0.03,
    staleTradingDays: 2,
    autoEnabled: false,
    excludeSt: true,
};

export function loadConfig(): DecisionConfig {
    try {
        const raw = localStorage.getItem(CONFIG_KEY);
        if (!raw) return { ...DEFAULT_CONFIG, exposure: { ...DEFAULT_CONFIG.exposure } };
        const parsed = JSON.parse(raw) as Partial<DecisionConfig>;
        return {
            ...DEFAULT_CONFIG,
            ...parsed,
            exposure: { ...DEFAULT_CONFIG.exposure, ...(parsed.exposure || {}) },
        };
    } catch {
        return { ...DEFAULT_CONFIG, exposure: { ...DEFAULT_CONFIG.exposure } };
    }
}

export function saveConfig(config: DecisionConfig): void {
    localStorage.setItem(CONFIG_KEY, JSON.stringify(config));
}

export function mapJournalEntry(item: DecisionJournalApiEntry): JournalEntry {
    return {
        id: String(item.id || ''),
        at: String(item.at || ''),
        kind: (item.kind === 'auto_execute' || item.kind === 'manual_execute' ? item.kind : 'decision'),
        decision: (item.decision === 'EXECUTE' || item.decision === 'REVIEW' || item.decision === 'HOLD' ? item.decision : 'HOLD'),
        regime: (item.regime === 'attack' || item.regime === 'shock' || item.regime === 'defense' || item.regime === 'crisis' ? item.regime : 'shock'),
        predictionDate: String(item.prediction_date || ''),
        previewHash: String(item.preview_hash || ''),
        strategyName: String(item.strategy_name || ''),
        buyCount: Number(item.buy_count || 0),
        sellCount: Number(item.sell_count || 0),
        skippedCount: Number(item.skipped_count || 0),
        buyAmount: Number(item.buy_amount || 0),
        sellAmount: Number(item.sell_amount || 0),
        ...(item.task_id ? { taskId: String(item.task_id) } : {}),
        ...(item.error ? { error: String(item.error) } : {}),
        ...(item.note ? { note: String(item.note) } : {}),
        ...(item.task_status ? { taskStatus: String(item.task_status) } : {}),
        ...(item.task_stage ? { taskStage: String(item.task_stage) } : {}),
        ...(item.task_error_message ? { taskError: String(item.task_error_message) } : {}),
        ...(item.task_progress !== null && item.task_progress !== undefined ? { taskProgress: Number(item.task_progress) } : {}),
    };
}

export function toJournalPayload(entry: JournalEntry): DecisionJournalCreatePayload {
    return {
        id: entry.id,
        at: entry.at,
        kind: entry.kind,
        decision: entry.decision,
        regime: entry.regime,
        prediction_date: entry.predictionDate,
        preview_hash: entry.previewHash,
        strategy_name: entry.strategyName,
        buy_count: entry.buyCount,
        sell_count: entry.sellCount,
        skipped_count: entry.skippedCount,
        buy_amount: entry.buyAmount,
        sell_amount: entry.sellAmount,
        task_id: entry.taskId || null,
        error: entry.error || null,
        note: entry.note || null,
    };
}

export function lastDecisionFor(previewHash: string, entries: JournalEntry[]): JournalEntry | undefined {
    return entries.find((entry) => entry.kind === 'decision' && entry.previewHash === previewHash);
}

export function hasSubmittedFor(previewHash: string, entries: JournalEntry[]): boolean {
    return entries.some((entry) => entry.kind !== 'decision' && entry.previewHash === previewHash && !!entry.taskId);
}

export function newEntryId(): string {
    return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}


const LAST_PLAN_PREFIX = 'qm:smart_decision:last_plan:v1';

export interface SavedPlanRecord {
    evaluation: PlanEvaluation;
    savedAt: string;
}

function lastPlanKey(userId: string, market: string): string {
    return `${LAST_PLAN_PREFIX}:${userId || 'anonymous'}:${market || 'CN'}`;
}

export function loadLastPlanEvaluation(userId: string, market: string): SavedPlanRecord | null {
    try {
        const raw = localStorage.getItem(lastPlanKey(userId, market));
        if (!raw) return null;
        const parsed = JSON.parse(raw) as Partial<SavedPlanRecord> & Partial<PlanEvaluation>;
        const ev = (parsed && 'evaluation' in parsed && parsed.evaluation ? parsed.evaluation : parsed) as Partial<PlanEvaluation> | null;
        if (!ev || !ev.previewHash || !ev.exposure || !ev.totals || !Array.isArray(ev.orders) || !Array.isArray(ev.checks) || !ev.preview) {
            return null;
        }
        return {
            evaluation: ev as PlanEvaluation,
            savedAt: typeof (parsed as Partial<SavedPlanRecord>).savedAt === 'string' ? (parsed as SavedPlanRecord).savedAt : '',
        };
    } catch {
        return null;
    }
}

export function saveLastPlanEvaluation(
    userId: string,
    market: string,
    evaluation: PlanEvaluation,
    savedAt: string,
): void {
    try {
        localStorage.setItem(lastPlanKey(userId, market), JSON.stringify({ savedAt, evaluation }));
    } catch {
        // 本地缓存失败不影响页面使用，仅丢失刷新后的上一次记录回显
    }
}


/**
 * 把服务端保存的 snake_case 决策评估快照映射为前端 PlanEvaluation，
 * 用于当前计算无可执行调仓时回显上一次决策记录（跨浏览器/清缓存后仍可用）。
 */
export function mapServerPlanEvaluation(raw: unknown): PlanEvaluation | null {
    if (!raw || typeof raw !== 'object') return null;
    const e = raw as Record<string, any>;
    const exposure = e.exposure;
    const totals = e.totals;
    if (!exposure || !totals || !e.decision) return null;
    const toCheck = (c: any): GuardCheck => ({
        id: String(c?.id || ''),
        label: String(c?.label || ''),
        status: c?.status === 'block' || c?.status === 'warn' || c?.status === 'pass' || c?.status === 'skipped' ? c.status : 'pass',
        detail: String(c?.detail || ''),
    });
    const orders: JudgedOrder[] = (Array.isArray(e.orders) ? e.orders : []).map((o: any) => ({
        key: String(o?.key || ''),
        symbol: String(o?.symbol || ''),
        name: String(o?.name || o?.symbol || ''),
        side: o?.side === 'SELL' ? 'SELL' : 'BUY',
        actionLabel: String(o?.action_label || (o?.side === 'SELL' ? '卖出' : '买入')),
        quantity: Number(o?.quantity ?? 0),
        price: Number(o?.price ?? 0),
        notional: Number(o?.notional ?? 0),
        weightPct: Number(o?.weight_pct ?? 0),
        postWeightPct: Number(o?.post_weight_pct ?? 0),
        close: o?.close ?? null,
        changePct: o?.change_pct ?? null,
        avgAmount20: o?.avg_amount20 ?? null,
        liquidityRatio: o?.liquidity_ratio ?? null,
        fusionScore: o?.fusion_score ?? null,
        displayRank: o?.display_rank ?? null,
        industry: o?.industry ?? null,
        status: o?.status === 'block' || o?.status === 'warn' || o?.status === 'pass' || o?.status === 'skipped' ? o.status : 'pass',
        checks: Array.isArray(o?.checks) ? o.checks.map(toCheck) : [],
        rawOrder: (o?.raw_order || {
            symbol: String(o?.symbol || ''),
            name: String(o?.name || ''),
            side: o?.side === 'SELL' ? 'SELL' : 'BUY',
            quantity: Number(o?.quantity ?? 0),
            order_type: 'LIMIT',
            price: Number(o?.price ?? 0),
        }) as ManualExecutionPreviewOrder,
        skipReason: o?.skip_reason,
        skipSource: o?.skip_source,
    }));
    return {
        decision: e.decision,
        headline: String(e.headline || ''),
        checks: Array.isArray(e.checks) ? e.checks.map(toCheck) : [],
        orders,
        exposure: {
            now: Number(exposure.now ?? 0),
            post: Number(exposure.post ?? 0),
            rawPost: Number(exposure.raw_post ?? exposure.post ?? 0),
            target: Number(exposure.target ?? 0),
            tolerance: Number(exposure.tolerance ?? 0),
            scaled: !!exposure.scaled,
            scale: Number(exposure.scale ?? 1),
            appliedTarget: exposure.applied_target ?? null,
            lotLimited: !!exposure.lot_limited,
            targetGap: Number(exposure.target_gap ?? 0),
        },
        totals: {
            totalAsset: Number(totals.total_asset ?? 0),
            availableCash: Number(totals.available_cash ?? 0),
            marketValue: Number(totals.market_value ?? 0),
            buyAmount: Number(totals.buy_amount ?? 0),
            sellAmount: Number(totals.sell_amount ?? 0),
            buyCount: Number(totals.buy_count ?? 0),
            sellCount: Number(totals.sell_count ?? 0),
            skippedCount: Number(totals.skipped_count ?? 0),
            drawdownPct: totals.drawdown_pct ?? null,
        },
        previewHash: String(e.preview_hash || ''),
        predictionDate: String(e.prediction_date || ''),
        runId: String(e.run_id || ''),
        modelId: String(e.model_id || ''),
        strategyId: String(e.strategy_id || ''),
        strategyName: String(e.strategy_name || ''),
        // 快照仅用于回显展示，提交入口在空预案状态下已禁用，不依赖预览明细
        preview: {} as ManualExecutionPreview,
    };
}
