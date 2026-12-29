import axios, { AxiosHeaders } from 'axios';
import { SERVICE_ENDPOINTS, SERVICE_URLS } from '../config/services';
import { authService } from '../features/auth/services/authService';
import type { ExecutionConfig, LiveTradeConfig } from '../types/liveTrading';

function getTenantId(): string {
    const fromEnv = String((import.meta as any).env?.VITE_TENANT_ID || '').trim();
    return fromEnv || 'default';
}

const configuredRealTradingApiUrl = String((import.meta as any).env?.VITE_REAL_TRADING_API_URL || '').trim();
const configuredRealTradingDirectUrl = String((import.meta as any).env?.VITE_REAL_TRADING_DIRECT_URL || '').trim();

function createHttpClient(baseURL: string) {
    const client = axios.create({
        baseURL: baseURL.replace(/\/+$/, ''),
        timeout: 30000,
    });

    client.interceptors.request.use((config) => {
        const token = authService.getAccessToken();
        if (token) {
            if (!config.headers) {
                config.headers = new AxiosHeaders();
            }
            config.headers.set('Authorization', `Bearer ${token}`);
        }
        return config;
    });

    client.interceptors.response.use(
        (response) => response,
        async (error) => {
            if (error.response?.status === 401) {
                return authService.handle401Error(error, client);
            }
            return Promise.reject(error);
        }
    );

    return client;
}

function getRuntimeRealTradingApiBase(): string {
    return (
        configuredRealTradingApiUrl ||
        `${SERVICE_ENDPOINTS.API_GATEWAY}/real-trading`
    ).replace(/\/+$/, '');
}

// 仅在显式配置直连地址时启用 fallback，避免开发环境误打到本地 Vite 地址。
function getRuntimeRealTradingDirectApiBase(): string | null {
    const normalized = configuredRealTradingDirectUrl.replace(/\/+$/, '');
    return normalized || null;
}

function hasDistinctDirectFallback(): boolean {
    const direct = getRuntimeRealTradingDirectApiBase();
    if (!direct) return false;
    return direct !== getRuntimeRealTradingApiBase();
}

function shouldUseDirectFallback(error: any): boolean {
    if (!hasDistinctDirectFallback()) {
        return false;
    }
    const status = Number(error?.response?.status ?? 0);
    if (!status) {
        return true;
    }
    return status === 502 || status === 503 || status === 504;
}

type RealTradingRequestConfig = {
    method: 'get' | 'post' | 'put' | 'delete' | 'patch';
    url: string;
    params?: Record<string, unknown>;
    data?: unknown;
    headers?: Record<string, string>;
    // 重接口（手动任务预览/创建）可显式放宽超时，默认沿用 client 的 30s。
    timeout?: number;
};

async function requestRealTradingWithFallback<T>(
    config: RealTradingRequestConfig,
    allowFallback: boolean = true,
): Promise<T> {
    const http = createHttpClient(getRuntimeRealTradingApiBase());
    try {
        const response = await http.request<T>(config as any);
        return response.data;
    } catch (error: any) {
        if (!allowFallback || !shouldUseDirectFallback(error)) {
            throw error;
        }
        const directApiBase = getRuntimeRealTradingDirectApiBase();
        if (!directApiBase) {
            throw error;
        }
        const directHttp = createHttpClient(directApiBase);
        const response = await directHttp.request<T>(config as any);
        return response.data;
    }
}

export interface RealTradingStatus {
    status: 'running' | 'stopped' | 'not_running' | 'starting' | 'error';
    user_id: string;
    mode?: 'REAL' | 'SHADOW' | 'SIMULATION';
    orchestration_mode?: 'docker' | 'k8s';
    message?: string;
    daily_pnl?: number | null;
    daily_return?: number | null;
    portfolio?: {
        portfolio_id?: number;
        daily_pnl?: number | null;
        daily_return?: number | null;
        total_pnl?: number | null;
        total_return?: number | null;
        total_value?: number | null;
        initial_capital?: number | null;
        run_status?: string | null;
        updated_at?: string | null;
        position_count?: number | null;
    } | null;
    k8s_status?: {
        name: string;
        replicas: number;
        ready_replicas: number;
        available_replicas: number;
        unavailable_replicas: number;
    };
    strategy?: {
        id: string;
        name: string;
        description: string;
    };
    execution_config?: ExecutionConfig | null;
    live_trade_config?: LiveTradeConfig | null;
    latest_hosted_task?: ManualExecutionTaskRecord | null;
    next_trigger?: {
        phase?: string;
        trade_date?: string;
        target_at?: string;
        window_start_at?: string;
        window_end_at?: string;
        reason?: string;
    } | null;
    latest_signal_run_id?: string | null;
    signal_source_status?: {
        available: boolean;
        source?: 'inference' | 'fallback' | 'missing' | 'window_pending' | 'expired' | 'mismatch' | string;
        message?: string;
        execution_window_start?: string;
        execution_window_end?: string;
    } | null;
    trading_permission?: TradingPermission;
    signal_readiness?: SignalReadiness | null;
}

export interface RealTradingLogs {
    tenant_id?: string;
    user_id: string;
    logs: string;
}

export interface ManualExecutionTaskRecord {
    task_id: string;
    tenant_id: string;
    user_id: string;
    strategy_id: string;
    strategy_name: string;
    run_id: string;
    model_id: string;
    prediction_trade_date: string;
    trading_mode: 'REAL' | 'SHADOW' | 'SIMULATION' | string;
    status: 'queued' | 'validating' | 'dispatching' | 'running' | 'completed' | 'failed' | string;
    stage?: string;
    error_stage?: string | null;
    error_message?: string | null;
    signal_count?: number;
    order_count?: number;
    success_count?: number;
    failed_count?: number;
    progress?: number;
    task_type?: 'manual' | 'hosted' | string;
    task_source?: string;
    trigger_mode?: 'manual' | 'schedule' | string;
    trigger_context_json?: Record<string, unknown> | null;
    strategy_snapshot_json?: Record<string, unknown> | null;
    parent_runtime_id?: string | null;
    request_json?: Record<string, unknown> | null;
    result_json?: Record<string, unknown> | null;
    created_at?: string;
    updated_at?: string;
}

export interface ManualExecutionLogEntry {
    id: string;
    task_id: string;
    tenant_id: string;
    user_id: string;
    line: string;
    ts: string;
    level: string;
    stage?: string;
    status?: string;
    progress?: number;
    signal_index?: number;
    order_index?: number;
    summary?: Record<string, unknown> | string;
}

export interface ManualExecutionLogSnapshot {
    task_id: string;
    status?: string;
    stage?: string;
    progress?: number;
    signal_count?: number;
    order_count?: number;
    success_count?: number;
    failed_count?: number;
    error_stage?: string;
    error_message?: string;
    updated_at?: string;
    last_line?: string;
    summary?: Record<string, unknown>;
    logs_tail?: string;
}

export interface ManualExecutionLogsResponse {
    entries: ManualExecutionLogEntry[];
    next_id: string;
    snapshot: ManualExecutionLogSnapshot | null;
    task?: ManualExecutionTaskRecord;
}

export interface DecisionJournalApiEntry {
    id: string;
    at: string;
    kind: 'decision' | 'auto_execute' | 'manual_execute' | string;
    decision: 'EXECUTE' | 'REVIEW' | 'HOLD' | string;
    regime: 'attack' | 'shock' | 'defense' | 'crisis' | string;
    prediction_date?: string;
    preview_hash?: string;
    strategy_name?: string;
    buy_count?: number;
    sell_count?: number;
    skipped_count?: number;
    buy_amount?: number;
    sell_amount?: number;
    task_id?: string | null;
    error?: string | null;
    note?: string | null;
    task_status?: string | null;
    task_stage?: string | null;
    task_error_message?: string | null;
    task_progress?: number | null;
}

export interface DecisionJournalQueryOptions {
    offset?: number;
    filter?: string;
    decision?: string;
    start?: string;
    end?: string;
}

export interface DecisionJournalCreatePayload {
    id: string;
    at: string;
    kind: string;
    decision: string;
    regime: string;
    prediction_date?: string;
    preview_hash?: string;
    strategy_name?: string;
    buy_count?: number;
    sell_count?: number;
    skipped_count?: number;
    buy_amount?: number;
    sell_amount?: number;
    task_id?: string | null;
    error?: string | null;
    note?: string | null;
}

export interface SmartDecisionBinding {
    model_id: string;
    strategy_id: string;
    run_id: string;
}

export interface SmartDecisionStatus {
    server_time: string;
    window_open: boolean;
    auto_enabled: boolean;
    last_run_at?: string | null;
    last_run_summary?: Record<string, any> | null;
    unread_alerts: number;
}

export interface SmartDecisionConfigResponse {
    config: {
        indexCode: string;
        exposure: Record<'attack' | 'shock' | 'defense' | 'crisis', number>;
        exposureTolerance: number;
        maxSingleWeight: number;
        drawdownLimit: number;
        liquidityWarnRatio: number;
        liquidityBlockRatio: number;
        priceGapWarn: number;
        staleTradingDays: number;
        autoEnabled: boolean;
        excludeSt: boolean;
    };
    binding: SmartDecisionBinding;
    last_run_at?: string | null;
    last_run_summary?: Record<string, any> | null;
    status: SmartDecisionStatus;
    updated_at?: string | null;
}

export interface SmartDecisionRobotHolding {
    symbol: string;
    name: string;
    rank?: number | null;
    score?: number | null;
    target_amount: number;
    current_value: number;
    current_volume: number;
    available_volume: number;
    weight_pct: number;
    drift_pct?: number | null;
    opened?: string | null;
    held_days: number;
    expired: boolean;
    is_new: boolean;
}

export interface SmartDecisionRobotIntent {
    id: string;
    purpose: string;
    side: string;
    symbol: string;
    quantity: number;
    price: number;
    notional: number;
    status: string;
    task_status?: string | null;
    task_id?: string | null;
    created_at?: string | null;
}

export interface SmartDecisionRobotTask {
    task_id: string;
    status: string;
    error_message?: string | null;
    order_count?: number | null;
    success_count?: number | null;
    failed_count?: number | null;
    purpose?: string | null;
    created_at?: string | null;
    updated_at?: string | null;
}

export interface SmartDecisionRobotOverview {
    enabled: boolean;
    auto_enabled: boolean;
    window_open: boolean;
    server_time: string;
    trade_date: string;
    policy: {
        policy_version: number;
        mode: string;
        target_positions: number;
        daily_new_entries: number;
        hold_days: number;
        risk_degree: number;
        weight_by_score: boolean;
        trend_bonus: number;
        max_single_weight: number;
        intraday_band: number;
        intraday_min_notional: number;
        intraday_cooldown_seconds: number;
        intraday_max_per_symbol: number;
        min_order_value: number;
        dd_trigger: number;
        dd_cut: number;
        dd_stop: number;
        dd_stop_cut: number;
        exclude_st: boolean;
    };
    target: {
        trade_date: string;
        is_today: boolean;
        model_id: string;
        run_id: string;
        strategy_id: string;
        regime: string;
        target_exposure: number;
        target_amount_per_slot: number;
        count: number;
        holdings: SmartDecisionRobotHolding[];
        updated_at?: string | null;
    } | null;
    account: {
        total_asset: number;
        cash: number;
        market_value: number;
        position_count: number;
        exposure: number;
    };
    drawdown: {
        ratio: number;
        tier: 'normal' | 'cut' | 'stop' | string;
        label: string;
        target_exposure: number;
    };
    intents: SmartDecisionRobotIntent[];
    tasks: SmartDecisionRobotTask[];
}

export interface SmartDecisionAlert {
    id: string;
    category: string;
    level: 'error' | 'warn' | 'info' | string;
    title: string;
    message: string;
    task_id?: string | null;
    journal_id?: string | null;
    preview_hash?: string | null;
    created_at: string;
    read_at?: string | null;
}

export interface ManualExecutionPreviewOrder {
    symbol: string;
    name?: string;
    side: 'BUY' | 'SELL' | string;
    trade_action?: string;
    quantity: number;
    order_type: 'LIMIT' | 'MARKET' | string;
    price?: number;
    reference_price?: number;
    estimated_notional?: number;
    current_volume?: number;
    current_market_value?: number;
    reason?: string;
    fusion_score?: number;
}

export interface ManualExecutionPreviewSkippedItem {
    symbol: string;
    action: 'BUY' | 'SELL' | string;
    reason: string;
    source?: string;
}

export interface ManualExecutionRiskScaling {
    applied: boolean;
    target_exposure: number;
    raw_post_exposure: number;
    post_exposure: number;
    raw_buy_amount: number;
    scaled_buy_amount: number;
    scale: number;
    raw_buy_count?: number;
    scaled_buy_count?: number;
    dropped_buy_orders?: Array<{ symbol: string; quantity: number; reason: string }>;
    /** 受 100 股整手约束，调仓后未达目标 */
    lot_limited?: boolean;
    lot_capped?: boolean;
    target_gap?: number;
}

export interface ManualExecutionPreview {
    preview_hash: string;
    account_snapshot: {
        account_id?: string;
        snapshot_at?: string;
        total_asset: number;
        available_cash: number;
        market_value: number;
        position_count: number;
    };
    strategy_context: {
        model_id: string;
        run_id: string;
        prediction_trade_date: string;
        strategy_id: string;
        strategy_name: string;
        trading_mode: 'REAL' | string;
        strategy_params?: Record<string, unknown>;
        note?: string | null;
    };
    sell_orders: ManualExecutionPreviewOrder[];
    buy_orders: ManualExecutionPreviewOrder[];
    skipped_items: ManualExecutionPreviewSkippedItem[];
    summary: {
        signal_count?: number;
        buy_candidate_count?: number;
        sell_candidate_count?: number;
        sell_order_count?: number;
        buy_order_count?: number;
        skipped_count?: number;
        estimated_sell_proceeds?: number;
        estimated_buy_amount?: number;
        estimated_remaining_cash?: number;
        available_cash?: number;
        inferred_signal_plan?: boolean;
        strategy_type?: string;
        topk?: number;
        n_drop?: number;
    };
    risk_scaling?: ManualExecutionRiskScaling | null;
}


export interface Order {
    id: number;
    order_id: string;
    symbol: string;
    symbol_name?: string;
    side: 'buy' | 'sell';
    order_type: string;
    status: string;
    quantity: number;
    price?: number;
    order_value: number;
    filled_quantity: number;
    average_price?: number;
    filled_value?: number;
    trade_action?: string;
    submitted_at?: string;
    created_at: string;
    filled_at?: string;
    client_order_id?: string;
    exchange_order_id?: string;
}

export interface OrdersQueryOptions {
    portfolioId?: number;
    symbol?: string;
    startDate?: string;
    endDate?: string;
    limit?: number;
    offset?: number;
}

export interface Trade {
    id: number;
    trade_id: string;
    symbol: string;
    symbol_name?: string;
    side: 'buy' | 'sell';
    quantity: number;
    price: number;
    trade_value: number;
    commission: number;
    executed_at: string;
}

export interface VerifiedStrategy {
    id: string;
    name: string;
    description: string;
    status: string;
}

export interface SimulationSettings {
    initial_cash: number;
    last_modified_at?: string | null;
    next_allowed_modified_at?: string | null;
    can_modify: boolean;
    cooldown_days: number;
    amount_step: number;
}

export interface SimulationFundSnapshot {
    snapshot_date: string;
    total_asset: string;
    available_balance: string;
    frozen_balance: string;
    market_value: string;
    initial_capital: string;
    total_pnl: string;
    today_pnl: string;
    source: string;
}

export interface RealAccountLedgerDailySnapshot {
    account_id?: string;
    snapshot_date: string;
    last_snapshot_at?: string;
    snapshot_kind?: 'daily_ledger';
    total_asset: number;
    cash: number;
    market_value: number;
    initial_equity: number;
    day_open_equity: number;
    month_open_equity: number;
    broker_today_pnl_raw?: number;
    today_pnl_raw: number;
    monthly_pnl_raw: number;
    total_pnl_raw: number;
    floating_pnl_raw: number;
    daily_pnl?: number;
    monthly_pnl?: number;
    total_pnl?: number;
    floating_pnl?: number;
    daily_return_pct: number;
    total_return_pct: number;
    daily_return_ratio?: number;
    total_return_ratio?: number;
    baseline?: {
        initial_equity: number;
        day_open_equity: number;
        month_open_equity: number;
    };
    position_count: number;
    source: string;
}

export interface StartTradingResponse {
    status: string;
    message?: string;
    effective_execution_config?: ExecutionConfig;
    effective_live_trade_config?: LiveTradeConfig;
    trading_permission?: TradingPermission;
    signal_readiness?: SignalReadiness | null;
    k8s_result?: any;
}

export type TradingPermission = 'trade_enabled' | 'observe_only' | 'blocked' | string;

export interface SignalReadiness {
    available?: boolean;
    status?: string;
    message?: string;
    latest_run_id?: string | null;
    data_trade_date?: string | null;
    prediction_trade_date?: string | null;
    execution_window_start?: string | null;
    execution_window_end?: string | null;
    signal_count?: number;
    redis_latest_run_id?: string | null;
    trading_permission?: TradingPermission;
    blocking?: boolean;
}

export interface PreflightCheckItem {
    key: string;
    label: string;
    ok: boolean;
    required: boolean;
    message: string;
    details?: Record<string, any>;
}

export interface PreflightCheckResponse {
    ready: boolean;
    mode: 'REAL' | 'SHADOW' | 'SIMULATION';
    user_id: string;
    tenant_id: string;
    checked_at?: string;
    trading_permission?: TradingPermission;
    signal_readiness?: SignalReadiness | null;
    checks: PreflightCheckItem[];
}

export interface TradingPrecheckItem {
    key: string;
    label: string;
    passed: boolean;
    detail: string;
}

export interface TradingPrecheckResult {
    passed: boolean;
    checked_at: string;
    items: TradingPrecheckItem[];
    trading_permission?: TradingPermission;
    signal_readiness?: SignalReadiness | null;
}

export interface TradingPrecheckFailure {
    message: string;
    checked_at?: string;
    items: TradingPrecheckItem[];
    first_failed_reason?: string;
    trading_permission?: TradingPermission;
    signal_readiness?: SignalReadiness | null;
}

function resolveErrorMessage(error: any): string {
    const status = error?.response?.status;
    const detail = error?.response?.data?.detail;
    const messageFromBody = error?.response?.data?.message;
    if (detail && typeof detail === 'object' && typeof detail.message === 'string') {
        return detail.message;
    }
    const msg = typeof detail === 'string'
        ? detail
        : (typeof messageFromBody === 'string' ? messageFromBody : '');

    if (msg) return msg;
    if (status === 401) return '登录已过期，请重新登录';
    if (status === 403) return '无权限访问交易服务';
    if (status === 404) return '交易资源不存在';
    if (status === 429) return '请求过于频繁，请稍后重试';
    if (status === 502 || status === 503 || status === 504) {
        return '交易服务暂不可用，请检查网关、交易后端与本机直连地址';
    }
    if (!status) {
        return '交易服务暂时不可达，请检查网关、交易容器、本机直连地址与网络连通性';
    }
    return error?.message || '交易请求失败';
}

function buildConfigWarning(): string | null {
    if (!configuredRealTradingApiUrl) return null;
    const normalized = configuredRealTradingApiUrl.replace(/\/+$/, '');
    const validPattern = /\/api\/v1\/real-trading$/;
    if (!validPattern.test(normalized)) {
        return 'VITE_REAL_TRADING_API_URL 建议指向 /api/v1/real-trading；若无直连需求，可留空并走网关默认地址';
    }
    return null;
}

function buildUnavailableRealAccount(
    reason: 'unbound' | 'not_reported' | 'not_found',
    message: string,
): AccountInfo {
    return {
        account_id: undefined,
        total_asset: 0,
        cash: 0,
        available_cash: 0,
        frozen_cash: 0,
        market_value: 0,
        today_pnl: 0,
        daily_pnl: 0,
        monthly_pnl: 0,
        total_pnl: 0,
        total_return: 0,
        total_return_pct: 0,
        daily_return_pct: 0,
        daily_return_ratio: 0,
        total_return_ratio: 0,
        floating_pnl: 0,
        is_online: false,
        positions: [],
        position_count: 0,
        message,
        account_unavailable_reason: reason,
        baseline: {
            initial_equity: 0,
            day_open_equity: 0,
            month_open_equity: 0,
        },
    };
}

export const realTradingService = {
    getFriendlyError: (error: any): string => resolveErrorMessage(error),
    getConfigWarning: (): string | null => buildConfigWarning(),
    extractTradingPrecheckFailure: (error: any): TradingPrecheckFailure | null => {
        const detail = error?.response?.data?.detail;
        if (!detail || typeof detail !== 'object' || detail.precheck_failed !== true) {
            return null;
        }
        return {
            message: typeof detail.message === 'string' ? detail.message : '次日预测排名准备度未通过',
            checked_at: typeof detail.checked_at === 'string' ? detail.checked_at : undefined,
            items: Array.isArray(detail.items) ? detail.items : [],
            first_failed_reason: typeof detail.first_failed_reason === 'string' ? detail.first_failed_reason : undefined,
            trading_permission: typeof detail.trading_permission === 'string' ? detail.trading_permission : undefined,
            signal_readiness: detail.signal_readiness && typeof detail.signal_readiness === 'object' ? detail.signal_readiness : null,
        };
    },

    preflight: async (
        tradingMode: 'REAL' | 'SHADOW' | 'SIMULATION',
        _userId: string,
        _tenantId: string = getTenantId()
    ): Promise<PreflightCheckResponse> => {
        return await requestRealTradingWithFallback<PreflightCheckResponse>({
            method: 'get',
            url: '/preflight',
            params: {
                trading_mode: tradingMode,
            },
        });
    },

    getTradingPrecheck: async (
        tradingMode: 'REAL' | 'SHADOW' | 'SIMULATION'
    ): Promise<TradingPrecheckResult> => {
        return await requestRealTradingWithFallback<TradingPrecheckResult>({
            method: 'get',
            url: '/trading-precheck',
            params: {
                trading_mode: tradingMode,
            },
        });
    },

    // Start Real Trading using strategy ID and mode
    start: async (
        _userId: string,
        strategyId: string,
        tradingMode: string = 'REAL',
        _tenantId: string = getTenantId(),
        executionConfig?: ExecutionConfig,
        liveTradeConfig?: LiveTradeConfig
    ): Promise<StartTradingResponse> => {
        const formData = new FormData();
        formData.append('strategy_id', strategyId);
        formData.append('trading_mode', tradingMode);
        if (executionConfig) {
            formData.append('execution_config', JSON.stringify(executionConfig));
        }
        if (liveTradeConfig) {
            formData.append('live_trade_config', JSON.stringify(liveTradeConfig));
        }

        return await requestRealTradingWithFallback<StartTradingResponse>({
            method: 'post',
            url: '/start',
            data: formData,
            headers: {
                'Content-Type': 'multipart/form-data',
            },
        });
    },

    // Stop Real Trading
    stop: async (_userId: string, _tenantId: string = getTenantId()) => {
        return await requestRealTradingWithFallback({
            method: 'post',
            url: '/stop',
            data: {},
        });
    },

    // Get Status
    getStatus: async (userId?: string, tradingMode?: string, tenantId: string = getTenantId()): Promise<RealTradingStatus> => {
        const actualUserId = userId || (authService.getStoredUser() as any)?.user_id || (authService.getStoredUser() as any)?.sub || '';
        return await requestRealTradingWithFallback<RealTradingStatus>({
            method: 'get',
            url: '/status',
            params: {
                user_id: actualUserId,
                tenant_id: tenantId,
                trading_mode: tradingMode?.toUpperCase(),
            },
        });
    },

    // Get Logs
    getLogs: async (_userId: string, tail: number = 100, _tenantId: string = getTenantId()): Promise<RealTradingLogs> => {
        return await requestRealTradingWithFallback<RealTradingLogs>({
            method: 'get',
            url: '/logs',
            params: { tail },
        });
    },

    previewManualExecution: async (payload: {
        model_id: string;
        run_id: string;
        strategy_id: string;
        trading_mode?: 'REAL' | 'SHADOW' | 'SIMULATION';
        target_exposure?: number;
        note?: string;
    }): Promise<ManualExecutionPreview> => {
        return await requestRealTradingWithFallback<ManualExecutionPreview>({
            method: 'post',
            url: '/manual-executions/preview',
            data: payload,
            // 后端需拉账户快照 + 构建全市场信号计划（必要时回退读 pred.parquet），
            // 首次冷启动可能超过 30s，放宽到 120s，与网关代理超时对齐。
            timeout: 120000,
        });
    },

    createManualExecution: async (payload: {
        model_id: string;
        run_id: string;
        strategy_id: string;
        trading_mode?: 'REAL' | 'SHADOW' | 'SIMULATION';
        preview_hash?: string;
        target_exposure?: number;
        note?: string;
        idempotency_key?: string;
    }): Promise<{ status: string; task_id: string; task?: ManualExecutionTaskRecord; preview_summary?: Record<string, unknown>; deduped?: boolean }> => {
        return await requestRealTradingWithFallback<{
            status: string;
            task_id: string;
            task?: ManualExecutionTaskRecord;
            preview_summary?: Record<string, unknown>;
        }>({
            method: 'post',
            url: '/manual-executions',
            data: payload,
            // 与预览同口径的重接口，放宽超时避免冷启动误报失败。
            timeout: 120000,
        });
    },

    listManualExecutions: async (
        limit: number = 10,
        filters?: {
            task_type?: 'manual' | 'hosted' | string;
            task_source?: string;
            active_runtime_id?: string;
        },
    ): Promise<{ items: ManualExecutionTaskRecord[]; total: number; limit: number }> => {
        return await requestRealTradingWithFallback<{
            items: ManualExecutionTaskRecord[];
            total: number;
            limit: number;
        }>({
            method: 'get',
            url: '/manual-executions',
            params: {
                limit,
                task_type: filters?.task_type,
                task_source: filters?.task_source,
                active_runtime_id: filters?.active_runtime_id,
            },
        });
    },

    clearManualExecutions: async (): Promise<{ cleared_count: number }> => {
        return await requestRealTradingWithFallback<{ cleared_count: number }>({
            method: 'delete',
            url: '/manual-executions',
        });
    },

    getManualExecution: async (taskId: string): Promise<ManualExecutionTaskRecord> => {
        return await requestRealTradingWithFallback<ManualExecutionTaskRecord>({
            method: 'get',
            url: `/manual-executions/${taskId}`,
        });
    },

    listDecisionJournal: async (
        limit: number = 100,
        options?: DecisionJournalQueryOptions,
    ): Promise<{ items: DecisionJournalApiEntry[]; total: number; limit?: number; offset?: number; has_more?: boolean }> => {
        const params: Record<string, unknown> = { limit };
        if (options?.offset) params.offset = options.offset;
        if (options?.filter && options.filter !== 'all') params.filter = options.filter;
        if (options?.decision) params.decision = options.decision;
        if (options?.start) params.start = options.start;
        if (options?.end) params.end = options.end;
        return await requestRealTradingWithFallback<{ items: DecisionJournalApiEntry[]; total: number; limit?: number; offset?: number; has_more?: boolean }>({
            method: 'get',
            url: '/decision-journal',
            params,
        });
    },

    downloadDecisionJournal: async (options?: DecisionJournalQueryOptions): Promise<string> => {
        const params: Record<string, unknown> = {};
        if (options?.filter && options.filter !== 'all') params.filter = options.filter;
        if (options?.decision) params.decision = options.decision;
        if (options?.start) params.start = options.start;
        if (options?.end) params.end = options.end;
        const http = createHttpClient(getRuntimeRealTradingApiBase());
        const response = await http.get('/decision-journal/export', {
            params,
            responseType: 'blob',
            timeout: 60000,
        });
        const disposition = String(response.headers?.['content-disposition'] || '');
        const matched = disposition.match(/filename="?([^";]+)"?/i);
        const filename = matched?.[1] || `decision_journal_${Date.now()}.csv`;
        const blob = new Blob([response.data], { type: 'text/csv;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = url;
        link.download = filename;
        document.body.appendChild(link);
        link.click();
        link.remove();
        window.setTimeout(() => URL.revokeObjectURL(url), 3000);
        return filename;
    },

    getSmartDecisionConfig: async (): Promise<SmartDecisionConfigResponse> => {
        return await requestRealTradingWithFallback<SmartDecisionConfigResponse>({
            method: 'get',
            url: '/smart-decision/config',
        });
    },

    updateSmartDecisionConfig: async (payload: {
        config?: Record<string, unknown>;
        binding?: Partial<SmartDecisionBinding>;
    }): Promise<SmartDecisionConfigResponse> => {
        return await requestRealTradingWithFallback<SmartDecisionConfigResponse>({
            method: 'put',
            url: '/smart-decision/config',
            data: payload,
        });
    },

    getSmartDecisionStatus: async (): Promise<SmartDecisionStatus> => {
        return await requestRealTradingWithFallback<SmartDecisionStatus>({
            method: 'get',
            url: '/smart-decision/status',
        });
    },

    getSmartDecisionRobot: async (): Promise<SmartDecisionRobotOverview> => {
        return await requestRealTradingWithFallback<SmartDecisionRobotOverview>({
            method: 'get',
            url: '/smart-decision/robot',
        });
    },

    getSmartDecisionLastPlan: async (): Promise<{
        saved_at: string | null;
        preview_hash?: string;
        evaluation: Record<string, unknown> | null;
    }> => {
        return await requestRealTradingWithFallback<{
            saved_at: string | null;
            preview_hash?: string;
            evaluation: Record<string, unknown> | null;
        }>({
            method: 'get',
            url: '/smart-decision/last-plan',
        });
    },

    listSmartDecisionAlerts: async (
        limit: number = 50,
        unreadOnly: boolean = false,
    ): Promise<{ items: SmartDecisionAlert[]; unread: number }> => {
        return await requestRealTradingWithFallback<{ items: SmartDecisionAlert[]; unread: number }>({
            method: 'get',
            url: '/smart-decision/alerts',
            params: { limit, unread_only: unreadOnly },
        });
    },

    markSmartDecisionAlertsRead: async (ids?: string[]): Promise<{ updated: number; unread: number }> => {
        return await requestRealTradingWithFallback<{ updated: number; unread: number }>({
            method: 'post',
            url: '/smart-decision/alerts/read',
            data: { ids: ids ?? null },
        });
    },

    getDecisionStreamUrl: (): string | null => {
        const token = authService.getAccessToken();
        if (!token) return null;
        return `${getRuntimeRealTradingApiBase()}/manual-executions/stream?token=${encodeURIComponent(token)}`;
    },

    createDecisionJournal: async (
        payload: DecisionJournalCreatePayload,
    ): Promise<{ status: string; item: DecisionJournalApiEntry }> => {
        return await requestRealTradingWithFallback<{ status: string; item: DecisionJournalApiEntry }>({
            method: 'post',
            url: '/decision-journal',
            data: payload,
        });
    },

    getManualExecutionLogs: async (
        taskId: string,
        afterId: string = '0-0',
        limit: number = 200,
    ): Promise<ManualExecutionLogsResponse> => {
        return await requestRealTradingWithFallback<ManualExecutionLogsResponse>({
            method: 'get',
            url: `/manual-executions/${taskId}/logs`,
            params: {
                after_id: afterId,
                limit,
            },
        });
    },

    // Get Orders
    getOrders: async (
        userId: string,
        status?: string,
        tradingMode?: 'real' | 'simulation' | 'REAL' | 'SIMULATION' | 'SHADOW',
        options?: OrdersQueryOptions,
    ): Promise<Order[]> => {
        const token = authService.getAccessToken();
        const normalizedStatus = status ? status.toUpperCase() : undefined;
        const normalizedTradingMode = tradingMode ? tradingMode.toUpperCase() : undefined;
        const normalizedRoute = normalizedTradingMode === 'SIMULATION'
            ? `${SERVICE_ENDPOINTS.API_GATEWAY}/simulation/orders`
            : `${SERVICE_ENDPOINTS.API_GATEWAY}/orders`;
        const response = await axios.get(normalizedRoute, {
            params: {
                user_id: userId,
                status: normalizedStatus,
                trading_mode: normalizedTradingMode,
                portfolio_id: options?.portfolioId,
                symbol: options?.symbol,
                start_date: options?.startDate,
                end_date: options?.endDate,
                limit: options?.limit,
                offset: options?.offset,
            },
            headers: token ? new AxiosHeaders({ Authorization: `Bearer ${token}` }) : undefined,
            timeout: 30000,
        });
        return response.data;
    },

    // Get Account Info
    getAccount: async (userId: string, tenantId: string = getTenantId()): Promise<AccountInfo> => {
        try {
            return await requestRealTradingWithFallback<AccountInfo>({
                method: 'get',
                url: '/account',
            });
        } catch (error: any) {
            const status = Number(error?.response?.status ?? 0);
            if (status === 401 || status === 403) {
                throw error;
            }
            if (status === 404) {
                return buildUnavailableRealAccount(
                    'unbound',
                    '当前账户未绑定模拟交易账号',
                );
            }
            throw error;
        }
    },

    // Get Account Info by Runtime Mode
    getRuntimeAccount: async (
        userId: string,
        tenantId: string = getTenantId(),
        runtimeMode?: string | null,
        market?: string,
    ): Promise<AccountInfo | null> => {
        const normalizedMode = String(runtimeMode || '').trim().toUpperCase();
        if (normalizedMode === 'SIMULATION') {
            return await realTradingService.getSimulationAccount(userId, tenantId, market).catch(() => null);
        }
        return await realTradingService.getAccount(userId, tenantId).catch(() => null);
    },

    // Get Simulation Account Info
    getSimulationAccount: async (
        _userId: string,
        _tenantId: string = getTenantId(),
        market?: string,
        options?: { timeoutMs?: number },
    ): Promise<AccountInfo | null> => {
        const token = authService.getAccessToken();
        const timeoutMs = Number(options?.timeoutMs);
        const response = await axios.get(`${SERVICE_ENDPOINTS.API_GATEWAY}/simulation/account`, {
            params: market ? { market } : undefined,
            headers: token ? new AxiosHeaders({ Authorization: `Bearer ${token}` }) : undefined,
            // 资金概览等仪表盘入口用更短超时，避免 30s 挂起后被前端兜成「假 100 万」
            timeout: Number.isFinite(timeoutMs) && timeoutMs > 0 ? timeoutMs : 30000,
        });
        return response.data?.data || null;
    },

    getAccountLedgerDaily: async (
        days: number = 30,
        _userId: string = 'current',
        _tenantId: string = getTenantId(),
        accountId?: string,
    ): Promise<RealAccountLedgerDailySnapshot[]> => {
        const params: Record<string, string | number> = { days };
        if (accountId) {
            params.account_id = accountId;
        }
        return await requestRealTradingWithFallback<RealAccountLedgerDailySnapshot[]>({
            method: 'get',
            url: '/account/ledger/daily',
            params,
        }).then((data) => Array.isArray(data) ? data : []);
    },

    // Reset Simulation Account
    resetSimulationAccount: async (
        _userId: string,
        initialCash: number,
        _tenantId: string = getTenantId(),
        market?: string
    ): Promise<AccountInfo | null> => {
        const token = authService.getAccessToken();
        const response = await axios.post(
            `${SERVICE_ENDPOINTS.API_GATEWAY}/simulation/reset`,
            { initial_cash: initialCash, market },
            {
                headers: token ? new AxiosHeaders({ Authorization: `Bearer ${token}` }) : undefined,
                timeout: 30000,
            }
        );
        return response.data?.data || null;
    },

    // Liquidate All Simulation Positions (preserves history & equity curve)
    liquidateSimulationPositions: async (params: {
        market?: string;
        stop_running_strategy?: boolean;
        cancel_open_orders?: boolean;
        force_immediate?: boolean;
        idempotency_key?: string;
    }): Promise<{
        batch_id: string;
        market: string;
        strategy_stopped: boolean;
        cancelled_orders: number;
        total: number;
        filled: number;
        queued: number;
        skipped: number;
        failed: number;
        items: Array<{
            symbol: string;
            side: string;
            quantity: number;
            price?: number;
            commission?: number;
            status: 'filled' | 'queued' | 'skipped' | 'failed';
            order_id?: string;
            reason?: string;
        }>;
        account?: AccountInfo | null;
    }> => {
        const token = authService.getAccessToken();
        const response = await axios.post(
            `${SERVICE_ENDPOINTS.API_GATEWAY}/simulation/positions/liquidate`,
            params,
            {
                headers: token ? new AxiosHeaders({ Authorization: `Bearer ${token}` }) : undefined,
                timeout: 60000,
            }
        );
        return response.data?.data;
    },

    // Get Simulation Settings
    getSimulationSettings: async (): Promise<SimulationSettings | null> => {
        const token = authService.getAccessToken();
        const response = await axios.get(`${SERVICE_ENDPOINTS.API_GATEWAY}/simulation/settings`, {
            headers: token ? new AxiosHeaders({ Authorization: `Bearer ${token}` }) : undefined,
            timeout: 30000,
        });
        return response.data?.data || null;
    },

    // Update Simulation Settings
    updateSimulationSettings: async (initialCash: number): Promise<SimulationSettings | null> => {
        const token = authService.getAccessToken();
        const response = await axios.put(
            `${SERVICE_ENDPOINTS.API_GATEWAY}/simulation/settings`,
            { initial_cash: initialCash },
            {
                headers: token ? new AxiosHeaders({ Authorization: `Bearer ${token}` }) : undefined,
                timeout: 30000,
            }
        );
        return response.data?.data || null;
    },

    // Get Simulation Fund Snapshots (from DB table simulation_fund_snapshots / 分市场快照)
    getSimulationDailySnapshots: async (days: number = 1, market?: string): Promise<SimulationFundSnapshot[]> => {
        const token = authService.getAccessToken();
        const params: Record<string, unknown> = { days };
        if (market) params.market = String(market).toUpperCase();
        const response = await axios.get(`${SERVICE_ENDPOINTS.API_GATEWAY}/simulation/snapshots/daily`, {
            params,
            headers: token ? new AxiosHeaders({ Authorization: `Bearer ${token}` }) : undefined,
            timeout: 30000,
        });
        return Array.isArray(response.data) ? response.data : [];
    },

    // Get Real Account Settings
    getRealAccountSettings: async (): Promise<{ initial_equity: number; last_modified_at?: string; can_modify: boolean } | null> => {
        try {
            return await requestRealTradingWithFallback<{ initial_equity: number; last_modified_at?: string; can_modify: boolean }>({
                method: 'get',
                url: '/account/settings',
            });
        } catch (err) {
            console.error('Failed to get real account settings', err);
            return null;
        }
    },

    // Update Real Account Settings
    updateRealAccountSettings: async (initialEquity: number): Promise<boolean> => {
        try {
            const response = await requestRealTradingWithFallback<{ success?: boolean }>({
                method: 'put',
                url: '/account/settings',
                data: { initial_equity: initialEquity },
            });
            return response?.success === true;
        } catch (err) {
            console.error('Failed to update real account settings', err);
            return false;
        }
    },
};


export interface AccountInfo {
    account_id?: string;
    snapshot_kind?: 'account_snapshot';
    timestamp?: string | number;
    total_asset: number;
    /** 可用资金（available_cash 为 0 时 fallback 到 cash） */
    cash: number;
    available_cash?: number;
    /** 冻结资金（委托冻结 + 资产缺口冻结） */
    frozen_cash?: number;
    frozen?: number;
    market_value: number;
    today_pnl?: number;
    daily_pnl?: number;
    daily_return?: number;
    monthly_pnl?: number;
    total_pnl?: number;
    total_return?: number;
    total_return_pct?: number;
    daily_return_pct?: number;
    daily_return_ratio?: number;
    total_return_ratio?: number;
    floating_pnl?: number;
    broker_today_pnl_raw?: number;
    initial_equity?: number;
    day_open_equity?: number;
    month_open_equity?: number;
    baseline?: {
        initial_equity: number;
        day_open_equity: number;
        month_open_equity: number;
    };
    is_online?: boolean;
    message?: string;
    account_unavailable_reason?: 'unbound' | 'not_reported' | 'not_found';
    position_count?: number;
    positions: Array<{
        symbol?: string;
        volume?: number;
        available_volume?: number;
        market_value?: number;
        price?: number;
        last_price?: number;
        cost_price?: number;
    }> | Record<string, {
        volume?: number;
        market_value?: number;
        price?: number;
        last_price?: number;
        cost_price?: number;
    }>;
}
