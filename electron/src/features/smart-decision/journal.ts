import type { DecisionJournalApiEntry, DecisionJournalCreatePayload } from '../../services/realTradingService';
import type { DecisionConfig, JournalEntry, PlanEvaluation } from './types';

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
