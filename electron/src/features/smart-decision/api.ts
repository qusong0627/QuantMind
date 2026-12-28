import axios from 'axios';
import { SERVICE_URLS } from '../../config/services';
import { authService } from '../../features/auth/services/authService';
import type {
    AccountSnapshot,
    BreadthSnapshot,
    FundBackground,
    IndexSeries,
    InferenceSignalItem,
    KlineBar,
    PositionSnapshot,
    ReferenceQuote,
} from './types';

const client = axios.create({
    timeout: 60000,
    headers: { 'Content-Type': 'application/json' },
});

client.interceptors.request.use((config) => {
    config.baseURL = String(SERVICE_URLS.API_GATEWAY || '').replace(/\/+$/, '');
    const token = authService.getAccessToken();
    if (token) {
        config.headers.Authorization = `Bearer ${token}`;
    }
    const tenantId = authService.getTenantId?.() || localStorage.getItem('tenant_id') || 'default';
    config.headers['X-Tenant-Id'] = tenantId;
    return config;
});

client.interceptors.response.use(
    (response) => response,
    async (error) => authService.handle401Error(error, client),
);

function num(value: unknown, fallback = 0): number {
    const n = Number(value);
    return Number.isFinite(n) ? n : fallback;
}

function unwrap<T>(body: any): T {
    return (body?.data ?? body) as T;
}

export async function fetchInferenceSignals(params: {
    modelId: string;
    runId: string;
    date: string;
    pageSize?: number;
}): Promise<{ items: InferenceSignalItem[]; total: number }> {
    const response = await client.get('/api/v1/models/inference/signals', {
        params: {
            date: params.date,
            model_id: params.modelId,
            run_id: params.runId,
            page: 1,
            page_size: params.pageSize ?? 300,
        },
        timeout: 45000,
    });
    const data = response.data || {};
    const items: InferenceSignalItem[] = Array.isArray(data.items) ? data.items : [];
    return { items, total: num(data.total, items.length) };
}

function normalizePosition(raw: any): PositionSnapshot | null {
    if (!raw || typeof raw !== 'object') return null;
    const symbol = String(raw.symbol || raw.code || raw.security_code || '').trim();
    if (!symbol) return null;
    const volume = num(raw.volume ?? raw.total_volume ?? raw.quantity ?? raw.shares, 0);
    const availableVolume = num(raw.available_volume ?? raw.available ?? raw.can_sell_volume ?? raw.sellable_volume ?? volume, volume);
    const price = num(raw.last_price ?? raw.price ?? raw.current_price ?? raw.close, 0);
    const marketValue = num(raw.market_value ?? raw.marketValue ?? volume * price, 0);
    return { symbol, volume, availableVolume, marketValue, price };
}

export async function fetchSimulationAccount(market = 'CN'): Promise<AccountSnapshot> {
    const response = await client.get('/api/v1/simulation/account', {
        params: { market },
        timeout: 30000,
    });
    const payload = unwrap<any>(response.data) || {};
    const rawPositions = payload.positions;
    const positions: PositionSnapshot[] = [];
    if (Array.isArray(rawPositions)) {
        rawPositions.forEach((item) => {
            const normalized = normalizePosition(item);
            if (normalized) positions.push(normalized);
        });
    } else if (rawPositions && typeof rawPositions === 'object') {
        Object.entries(rawPositions).forEach(([symbol, item]) => {
            const normalized = normalizePosition({ ...(item as object), symbol });
            if (normalized) positions.push(normalized);
        });
    }
    return {
        totalAsset: num(payload.total_asset ?? payload.totalAsset ?? payload.equity, 0),
        availableCash: num(payload.available_cash ?? payload.availableCash ?? payload.cash, 0),
        marketValue: num(payload.market_value ?? payload.marketValue, 0),
        positionCount: num(payload.position_count ?? payload.positionCount, positions.length),
        positions,
    };
}

export async function fetchStockKline(symbol: string, days = 60): Promise<KlineBar[]> {
    const response = await client.get(`/api/v1/market/kline/${encodeURIComponent(symbol)}`, {
        params: { days, market: 'A' },
        timeout: 20000,
    });
    const payload = unwrap<any>(response.data) || {};
    const rawItems = Array.isArray(payload.items) ? payload.items : [];
    const bars: KlineBar[] = [];
    rawItems.forEach((item: any) => {
        const close = num(item.close, NaN);
        if (!Number.isFinite(close)) return;
        bars.push({
            date: String(item.date || ''),
            open: num(item.open, close),
            high: num(item.high, close),
            low: num(item.low, close),
            close,
            volume: num(item.volume, 0),
            amount: num(item.amount, 0),
        });
    });
    return bars;
}

export async function fetchIndexSeries(code: string, days = 500, realtime = false): Promise<IndexSeries> {
    const response = await client.get('/api/v1/market/index-kline', {
        params: realtime ? { symbol: code, days, realtime: true } : { symbol: code, days },
        timeout: 20000,
    });
    const payload = unwrap<any>(response.data) || {};
    const dates: string[] = Array.isArray(payload.dates) ? payload.dates.map((d: unknown) => String(d)) : [];
    const closes: number[] = Array.isArray(payload.close) ? payload.close.map((c: unknown) => num(c, NaN)) : [];
    const pairs = dates
        .map((date, index) => ({ date, close: closes[index] }))
        .filter((pair) => Number.isFinite(pair.close));
    return {
        code,
        dates: pairs.map((pair) => pair.date),
        closes: pairs.map((pair) => pair.close),
        realtime: payload.realtime === true,
        quoteTime: String(payload.quote_time || ''),
        name: String(payload.name || ''),
    };
}

export async function fetchCompositeSeries(
    days = 500,
    realtime = false,
    referenceCode = '000300.SH',
): Promise<IndexSeries> {
    const response = await client.get('/api/v1/market/composite-index', {
        params: realtime ? { days, realtime: true, symbol: referenceCode } : { days, symbol: referenceCode },
        timeout: 30000,
    });
    const payload = unwrap<any>(response.data) || {};
    const dates: string[] = Array.isArray(payload.dates) ? payload.dates.map((d: unknown) => String(d)) : [];
    const closes: number[] = Array.isArray(payload.close) ? payload.close.map((c: unknown) => num(c, NaN)) : [];
    const bArr: any[] = Array.isArray(payload.breadth_scores) ? payload.breadth_scores : [];
    const fArr: any[] = Array.isArray(payload.fund_scores) ? payload.fund_scores : [];
    const rows = dates
        .map((date, i) => ({ date, close: closes[i], b: bArr[i], f: fArr[i] }))
        .filter((row) => Number.isFinite(row.close))
        .map((row) => ({
            date: row.date,
            close: row.close,
            b: row.b === null || row.b === undefined || !Number.isFinite(Number(row.b)) ? null : Number(row.b),
            f: row.f === null || row.f === undefined || !Number.isFinite(Number(row.f)) ? null : Number(row.f),
        }));
    const refRaw = payload.reference;
    const reference: ReferenceQuote | null = refRaw && refRaw.code
        ? {
            code: String(refRaw.code),
            name: String(refRaw.name || refRaw.code),
            price: num(refRaw.price, 0),
            pct: refRaw.pct === null || refRaw.pct === undefined ? null : num(refRaw.pct, 0),
            asOf: refRaw.as_of ? String(refRaw.as_of).slice(0, 10) : undefined,
            quoteTime: String(refRaw.quote_time || ''),
            amountYi: refRaw.amount_yi === null || refRaw.amount_yi === undefined ? null : num(refRaw.amount_yi, 0),
        }
        : null;
    return {
        code: String(payload.code || 'ALL_A_EQ'),
        name: String(payload.name || '全市场等权指数'),
        dates: rows.map((row) => row.date),
        closes: rows.map((row) => row.close),
        breadthScores: rows.map((row) => row.b),
        fundScores: rows.map((row) => row.f),
        realtime: payload.realtime === true,
        quoteTime: String(payload.quote_time || ''),
        reference,
    };
}

export async function fetchLatestBreadth(realtime = false): Promise<BreadthSnapshot | null> {
    const response = await client.get('/api/v1/market-analysis/breadth', {
        params: realtime ? { realtime: true } : undefined,
    });
    const body = response.data || {};
    if (!body.trade_date) return null;
    return {
        tradeDate: String(body.trade_date).slice(0, 10),
        advance: num(body.advance_count, 0),
        decline: num(body.decline_count, 0),
        flat: num(body.flat_count, 0),
        limitUp: num(body.limit_up_count, 0),
        limitDown: num(body.limit_down_count, 0),
        turnoverYi: num(body.total_turnover_yi, 0),
        brokenRatioPct: num(body.limit_up_broken_ratio ?? body.exploded_ratio, 0),
        profitEffectPct: num(body.profit_effect, 0),
        realtime: body.realtime === true,
        quoteTime: String(body.quote_time || ''),
        medianChangePct: body.median_change_pct !== undefined && body.median_change_pct !== null ? num(body.median_change_pct, 0) : undefined,
        up5PctCount: body.up_5pct_count !== undefined && body.up_5pct_count !== null ? num(body.up_5pct_count, 0) : undefined,
        down5PctCount: body.down_5pct_count !== undefined && body.down_5pct_count !== null ? num(body.down_5pct_count, 0) : undefined,
        amountUpRatio: body.amount_up_ratio !== undefined && body.amount_up_ratio !== null ? num(body.amount_up_ratio, 0) : undefined,
        largeAmountUpRatio: body.large_amount_up_ratio !== undefined && body.large_amount_up_ratio !== null ? num(body.large_amount_up_ratio, 0) : undefined,
        prevTradeDate: body.prev_trade_date ? String(body.prev_trade_date).slice(0, 10) : undefined,
        prevTurnoverYi: body.prev_turnover_yi !== undefined && body.prev_turnover_yi !== null ? num(body.prev_turnover_yi, 0) : undefined,
        turnoverProgressPct: body.turnover_progress_pct !== undefined && body.turnover_progress_pct !== null ? num(body.turnover_progress_pct, 0) : undefined,
        projectedTurnoverYi: body.projected_turnover_yi !== undefined && body.projected_turnover_yi !== null ? num(body.projected_turnover_yi, 0) : undefined,
        turnoverRatio: body.turnover_ratio !== undefined && body.turnover_ratio !== null ? num(body.turnover_ratio, 0) : undefined,
    };
}

export async function fetchFundBackground(): Promise<FundBackground | null> {
    const response = await client.get('/api/v1/market-analysis/fund-background');
    const body = unwrap<any>(response.data) || {};
    if (!body.trade_date) return null;
    return {
        tradeDate: String(body.trade_date).slice(0, 10),
        latestMainNetYi: num(body.latest_main_net_yi, 0),
        latestMainRatioPct: num(body.latest_main_ratio_pct, 0),
        latestInflowBreadthPct: num(body.latest_inflow_breadth_pct, 0),
        latestAmountYi: num(body.latest_amount_yi, 0),
        mainNet5dYi: num(body.main_net_5d_yi, 0),
        mainRatio5dPct: num(body.main_ratio_5d_pct, 0),
        inflowBreadth5dPct: num(body.inflow_breadth_5d_pct, 0),
        windowDays: num(body.window_days, 0),
        score: num(body.score, 0),
        days: Array.isArray(body.days)
            ? body.days.map((d: any) => ({
                tradeDate: String(d.trade_date || '').slice(0, 10),
                amountYi: num(d.amount_yi, 0),
                mainNetYi: num(d.main_net_yi, 0),
                mainNetRatioPct: num(d.main_net_ratio_pct, 0),
                inflowBreadthPct: num(d.inflow_breadth_pct, 0),
            }))
            : [],
    };
}
