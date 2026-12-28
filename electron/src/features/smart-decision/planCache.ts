import type { ManualExecutionPreview } from '../../services/realTradingService';
import type { AccountSnapshot, InferenceSignalItem, KlineBar } from './types';

const PLAN_CACHE_PREFIX = 'qm:smart_decision:plan_cache:v1';

export interface PlanCachePayload {
    /** 模型 / 批次 / 策略 / 目标仓位 / 市场组成的上下文指纹 */
    key: string;
    /** 本地自然日 YYYY-MM-DD，跨日自动失效 */
    day: string;
    /** 预案生成时间（毫秒时间戳） */
    savedAt: number;
    /** 本次计算结论为“无可执行调仓”时标记，同样缓存避免重复计算 */
    empty?: boolean;
    message?: string;
    preview: ManualExecutionPreview | null;
    account: AccountSnapshot | null;
    signals?: InferenceSignalItem[];
    klines?: Record<string, KlineBar[]>;
}

function storageKey(userId: string, market: string): string {
    return `${PLAN_CACHE_PREFIX}:${userId || 'anonymous'}:${market || 'CN'}`;
}

export function localDayKey(date: Date = new Date()): string {
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, '0');
    const day = String(date.getDate()).padStart(2, '0');
    return `${year}-${month}-${day}`;
}

export function buildPlanContextKey(input: {
    market: string;
    modelId: string;
    runId: string;
    strategyId: string;
    strategyParams?: unknown;
    tradingMode: string;
    targetExposure: number;
}): string {
    let params = '';
    try {
        params = JSON.stringify(input.strategyParams ?? null);
    } catch {
        params = '';
    }
    return [
        input.market,
        input.modelId,
        input.runId,
        input.strategyId,
        input.tradingMode,
        input.targetExposure.toFixed(4),
        params,
    ].join('|');
}

/** 账户指纹：资产、现金与持仓发生任何变化（成交/出入金）都会变更 */
export function accountSignature(snapshot: AccountSnapshot | null): string {
    if (!snapshot) return '';
    const positions = [...(snapshot.positions || [])]
        .map((item) => `${String(item.symbol || '').toUpperCase()}:${Number(item.volume ?? 0)}`)
        .sort()
        .join(',');
    return [
        Number(snapshot.totalAsset || 0).toFixed(2),
        Number(snapshot.availableCash || 0).toFixed(2),
        Number(snapshot.marketValue || 0).toFixed(2),
        Number(snapshot.positionCount || 0),
        positions,
    ].join('|');
}

export function loadPlanCache(userId: string, market: string): PlanCachePayload | null {
    try {
        const raw = localStorage.getItem(storageKey(userId, market));
        if (!raw) return null;
        const parsed = JSON.parse(raw) as Partial<PlanCachePayload>;
        if (!parsed || typeof parsed.key !== 'string' || typeof parsed.day !== 'string' || typeof parsed.savedAt !== 'number') {
            return null;
        }
        if (!parsed.empty && !parsed.preview) return null;
        return {
            key: parsed.key,
            day: parsed.day,
            savedAt: parsed.savedAt,
            empty: !!parsed.empty,
            message: typeof parsed.message === 'string' ? parsed.message : undefined,
            preview: parsed.preview ?? null,
            account: parsed.account ?? null,
            signals: Array.isArray(parsed.signals) ? parsed.signals : [],
            klines: parsed.klines && typeof parsed.klines === 'object' ? parsed.klines : {},
        };
    } catch {
        return null;
    }
}

export function savePlanCache(userId: string, market: string, payload: PlanCachePayload): void {
    const key = storageKey(userId, market);
    try {
        localStorage.setItem(key, JSON.stringify(payload));
        return;
    } catch {
        // 超出本地存储配额时退化为不缓存明细（信号 / K 线），保留预案主体保证可复用
    }
    try {
        localStorage.setItem(key, JSON.stringify({ ...payload, signals: [], klines: {} }));
    } catch {
        // 本地缓存失败不影响页面使用
    }
}

export function clearPlanCache(userId: string, market: string): void {
    try {
        localStorage.removeItem(storageKey(userId, market));
    } catch {
        // ignore
    }
}
