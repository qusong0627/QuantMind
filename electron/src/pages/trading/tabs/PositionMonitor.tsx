import { useAppSelector } from '../../../store';
import { selectCurrentMarket } from '../../../store/slices/uiSlice';
import React, { useEffect, useRef, useState } from 'react';
import { Button, Checkbox, Modal, Tag, message } from 'antd';
import { AlertTriangle, Trash2 } from 'lucide-react';

import { AccountInfo, realTradingService } from '../../../services/realTradingService';
import { marketDataService } from '../../../services/marketDataService';
import { websocketService, MessageType } from '../../../services/websocketService';
import { buildNormalizedHoldings, extractPositionCodes, getPositionSummary, NormalizedHolding } from '../utils/positionMetrics';
import PositionOverview from '../components/PositionOverview';
import { normalizeSymbol } from '../../../utils/portfolioUtils';

interface PositionMonitorProps {
    userId: string;
    isActive: boolean;
    accountInfo: AccountInfo | null;
    tradingMode?: string;
    /** 模拟多任务：清仓只动当前选中任务 */
    taskId?: string;
}

/** stream 服务推送的实时行情消息（topic stock.{code}） */
interface LiveQuote {
    stock_code: string;
    data?: {
        price?: number | null;
        /** 昨收：与 Now 同源的 Redis 快照 PreClose/Close（老推送可能缺失） */
        pre_close?: number | null;
        close_price?: number | null;
        open?: number | null;
        high?: number | null;
        low?: number | null;
        is_stale?: boolean;
        timestamp?: string | number;
    };
}

/** 持仓明细叠加实时价：现价/市值/盈亏全部按 live price 重算，当日收益按昨收重算 */
const mergeLivePrices = (
    holdings: NormalizedHolding[],
    live: Record<string, number>,
    prevCloseMap: Record<string, number> = {},
): NormalizedHolding[] => {
    return holdings.map(h => {
        const prev = prevCloseMap[h.code];
        const base = prev != null && Number.isFinite(prev) && prev > 0
            ? { ...h, prevClose: prev }
            : h;
        const price = live[h.code];
        if (price == null || !Number.isFinite(price) || price <= 0) {
            // 无实时价时，若刚拿到昨收也把当日收益补算一次
            if (base !== h && base.prevClose > 0 && base.current > 0) {
                const dp = (base.current - base.prevClose) * base.shares;
                const dv = base.prevClose * base.shares;
                return { ...base, dailyProfit: dp, dailyProfitPercent: dv > 0 ? (dp / dv) * 100 : 0 };
            }
            return base;
        }
        const value = base.shares * price;
        const profit = base.cost > 0 ? (price - base.cost) * base.shares : 0;
        const costValue = base.shares * base.cost;
        const dailyProfit = base.prevClose > 0
            ? (price - base.prevClose) * base.shares
            : null;
        const dailyBase = base.prevClose > 0 ? base.prevClose * base.shares : 0;
        return {
            ...base,
            current: price,
            value,
            profit,
            profitPercent: costValue > 0 ? (profit / costValue) * 100 : 0,
            dailyProfit,
            dailyProfitPercent: dailyProfit == null ? null : dailyBase > 0 ? (dailyProfit / dailyBase) * 100 : 0,
        };
    });
};

const PositionMonitor: React.FC<PositionMonitorProps> = ({
    userId: _userId,
    isActive,
    accountInfo,
    tradingMode = 'SIMULATION',
    taskId,
}) => {
    const currentMarket = useAppSelector(selectCurrentMarket);
    const [stockNames, setStockNames] = useState<Record<string, string>>({});
    const [livePrices, setLivePrices] = useState<Record<string, number>>({});
    const [livePrevClose, setLivePrevClose] = useState<Record<string, number>>({});
    const livePricesRef = useRef<Record<string, number>>({});
    const livePrevCloseRef = useRef<Record<string, number>>({});
    const subscribedRef = useRef<string[]>([]);

    // 模拟盘一键清仓弹窗状态
    const [liquidateOpen, setLiquidateOpen] = useState(false);
    const [liquidating, setLiquidating] = useState(false);
    const [stopStrategyOnLiquidate, setStopStrategyOnLiquidate] = useState(true);
    const [forceImmediateOnLiquidate, setForceImmediateOnLiquidate] = useState(true);
    const [liquidateIdemKey, setLiquidateIdemKey] = useState('');
    const [liquidateResult, setLiquidateResult] = useState<Awaited<
        ReturnType<typeof realTradingService.liquidateSimulationPositions>
    > | null>(null);

    React.useEffect(() => {
        if (!accountInfo || !accountInfo.positions) return;

        const codes = extractPositionCodes(accountInfo).filter(code => !stockNames[code]);
        if (codes.length === 0) return;

        const fetchNames = async () => {
            try {
                const results = await marketDataService.getStockDetailsBatch(codes, 10, 50);
                const newNames: Record<string, string> = {};
                results.forEach(({ code, result }) => {
                    if (result.success && result.data?.name) {
                        newNames[code] = result.data.name;
                    }
                });
                if (Object.keys(newNames).length > 0) {
                    (setStockNames as any)(prev => ({ ...prev, ...newNames }));
                }
            } catch (err) {
                console.error('Failed to fetch stock names in batch:', err);
            }
        };
        fetchNames();
    }, [accountInfo, stockNames]);

    // 订阅持仓股实时行情（topic stock.{code}，stream 服务 2s 推一次）
    useEffect(() => {
        if (!isActive) return;
        const codes = extractPositionCodes(accountInfo);
        if (codes.length === 0) return;
        const toSubscribe = codes.filter(c => !subscribedRef.current.includes(c));
        if (toSubscribe.length === 0) return;
        subscribedRef.current = [...subscribedRef.current, ...toSubscribe];
        websocketService.subscribe({ symbols: toSubscribe });
    }, [isActive, accountInfo]);

    useEffect(() => {
        if (!isActive) return;
        const handler = (data: unknown) => {
            const msg = data as LiveQuote;
            const code = normalizeSymbol(String(msg?.stock_code || ''));
            if (!code) return;
            const price = Number(msg?.data?.price);
            const prevRaw = msg?.data?.pre_close ?? msg?.data?.close_price;
            const prev = Number(prevRaw);
            let priceChanged = false;
            let prevChanged = false;
            if (Number.isFinite(price) && price > 0) {
                const next = { ...livePricesRef.current, [code]: price };
                livePricesRef.current = next;
                setLivePrices(next);
                priceChanged = true;
            }
            if (Number.isFinite(prev) && prev > 0 && livePrevCloseRef.current[code] !== prev) {
                const nextPrev = { ...livePrevCloseRef.current, [code]: prev };
                livePrevCloseRef.current = nextPrev;
                setLivePrevClose(nextPrev);
                prevChanged = true;
            }
            if (!priceChanged && !prevChanged) return;
        };
        websocketService.addMessageHandler('quote' as MessageType, handler);
        return () => {
            websocketService.removeMessageHandler('quote' as MessageType, handler);
        };
    }, [isActive]);

    // 退页时退订持仓行情
    useEffect(() => {
        if (isActive || subscribedRef.current.length === 0) return;
        websocketService.unsubscribe(subscribedRef.current);
        subscribedRef.current = [];
    }, [isActive]);

    const holdings = React.useMemo(() => {
        return mergeLivePrices(buildNormalizedHoldings(accountInfo, stockNames, livePrevClose), livePrices, livePrevClose);
    }, [accountInfo, stockNames, livePrices, livePrevClose]);

    const summary = React.useMemo(
        () => getPositionSummary(accountInfo, holdings),
        [accountInfo, holdings],
    );

    if (!isActive) return null;

    const isSimulation = String(tradingMode || 'SIMULATION').toUpperCase() === 'SIMULATION';
    const hasHoldings = holdings.length > 0;

    const openLiquidateModal = () => {
        setLiquidateResult(null);
        setLiquidateIdemKey(`liq_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`);
        setLiquidateOpen(true);
    };

    const handleConfirmLiquidate = async () => {
        try {
            setLiquidating(true);
            const res = await realTradingService.liquidateSimulationPositions({
                market: currentMarket || 'CN',
                stop_running_strategy: stopStrategyOnLiquidate,
                cancel_open_orders: true,
                force_immediate: forceImmediateOnLiquidate,
                idempotency_key: liquidateIdemKey,
                task_id: taskId,
            });
            setLiquidateResult(res);
            window.dispatchEvent(new Event('refresh-account-data'));
            window.dispatchEvent(new Event('refresh-strategy-status'));
            if (res.failed === 0 && res.skipped === 0 && res.queued === 0) {
                message.success(`一键清仓完成：共成交 ${res.filled} 只持仓，资金已回流现金账户`);
            } else {
                message.info(
                    `清仓提交完成：成交 ${res.filled} / 排队 ${res.queued} / 跳过 ${res.skipped} / 失败 ${res.failed}`,
                );
            }
        } catch (err: any) {
            const detail = err?.response?.data?.detail || err?.message || '未知错误';
            message.error(`一键清仓失败：${detail}`);
        } finally {
            setLiquidating(false);
        }
    };

    const formatYuan = (v: number) =>
        `¥${Number(v || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

    return (
        <div className="h-full p-2.5 pb-[50px] flex flex-col gap-2">
            {/* 顶部状态栏：行情来源 + 持仓数量 + 模拟盘一键清仓 */}
            <div className="flex items-center gap-2 px-3 py-1.5 rounded-xl border border-slate-200/80 bg-white/80 text-[11px] shrink-0">
                {currentMarket === 'CN' && (
                    <>
                        <span className="font-black text-slate-500">行情来源</span>
                        <span className="inline-flex items-center gap-1.5 font-bold text-emerald-600">
                            <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse" />
                            远程全市场行情 Redis
                        </span>
                    </>
                )}
                <div className="ml-auto flex items-center gap-2.5">
                    <span className="text-slate-400 font-mono text-[11px]">
                        监控 {extractPositionCodes(accountInfo).length} 只持仓
                    </span>
                    {isSimulation && (
                        <Button
                            size="small"
                            shape="round"
                            disabled={!hasHoldings}
                            icon={<Trash2 size={12} />}
                            onClick={openLiquidateModal}
                            className="!rounded-full !bg-red-50 !text-red-700 !border-red-200 hover:!bg-red-100 hover:!border-red-300 disabled:!bg-slate-50 disabled:!text-slate-300 disabled:!border-slate-200 font-bold text-[11px] inline-flex items-center gap-1 px-3"
                        >
                            一键清仓
                        </Button>
                    )}
                </div>
            </div>
            <div className="flex-1 min-h-0">
                <PositionOverview holdings={holdings} summary={summary} variant="full" />
            </div>

            {/* 模拟盘一键清仓二次确认与结果回执弹窗 */}
            <Modal
                open={liquidateOpen}
                centered
                width={540}
                title={
                    <div className="flex items-center gap-2">
                        <span className="w-7 h-7 rounded-lg bg-red-50 text-red-600 border border-red-200 inline-flex items-center justify-center">
                            <AlertTriangle size={15} />
                        </span>
                        <span className="font-black text-slate-800 text-sm">模拟盘一键清仓</span>
                        <Tag className="!m-0 !rounded-md !bg-indigo-50 !text-indigo-600 !border-indigo-100 text-[11px] font-bold">
                            保留历史数据
                        </Tag>
                    </div>
                }
                onCancel={() => {
                    if (!liquidating) {
                        setLiquidateOpen(false);
                    }
                }}
                footer={
                    liquidateResult ? (
                        <Button
                            type="primary"
                            shape="round"
                            className="!rounded-full !bg-indigo-600 hover:!bg-indigo-700 !border-none font-bold px-5"
                            onClick={() => setLiquidateOpen(false)}
                        >
                            完成并关闭
                        </Button>
                    ) : (
                        <div className="flex items-center justify-end gap-2">
                            <Button
                                shape="round"
                                className="!rounded-full border-slate-200 text-slate-600 font-semibold px-4"
                                disabled={liquidating}
                                onClick={() => setLiquidateOpen(false)}
                            >
                                取消
                            </Button>
                            <Button
                                shape="round"
                                loading={liquidating}
                                disabled={!hasHoldings}
                                onClick={handleConfirmLiquidate}
                                className="!rounded-full !bg-red-50 !text-red-700 !border-red-200 hover:!bg-red-100 font-bold px-4"
                            >
                                确认全部清仓（{holdings.length} 只）
                            </Button>
                        </div>
                    )
                }
            >
                {!liquidateResult ? (
                    <div className="space-y-3 pt-1 text-xs">
                        <div className="p-3 rounded-xl bg-slate-50 border border-slate-200 text-slate-600 leading-relaxed">
                            本次操作将把当前 <strong className="text-slate-800">{holdings.length} 只持仓</strong>
                            （预估市值 <strong className="font-mono text-slate-800">{formatYuan(summary.positionValue)}</strong>）全部按市价卖出变现回现金账户。
                            <span className="block mt-1 text-slate-500">
                                历史成交记录、收益曲线与当前累计总资金将完整保留，清仓后可直接切换并运行新策略。
                            </span>
                        </div>

                        <div className="max-h-44 overflow-y-auto rounded-xl border border-slate-200 divide-y divide-slate-100">
                            {holdings.map((h) => (
                                <div key={h.code} className="flex items-center justify-between px-3 py-1.5 text-xs">
                                    <div className="min-w-0">
                                        <span className="font-bold text-slate-800">{h.name}</span>
                                        <span className="ml-1.5 font-mono text-[11px] text-slate-400">{h.code}</span>
                                    </div>
                                    <div className="flex items-center gap-3 font-mono text-[11px] shrink-0">
                                        <span className="text-slate-600">{h.shares.toLocaleString()} 股</span>
                                        <span className="text-slate-800 font-bold">{formatYuan(h.value)}</span>
                                    </div>
                                </div>
                            ))}
                        </div>

                        <div className="space-y-2 pt-1">
                            <Checkbox
                                checked={stopStrategyOnLiquidate}
                                onChange={(e) => setStopStrategyOnLiquidate(e.target.checked)}
                                className="text-xs text-slate-700"
                            >
                                同时停止当前运行中的模拟策略（避免旧策略继续买入）
                            </Checkbox>
                            <Checkbox
                                checked={forceImmediateOnLiquidate}
                                onChange={(e) => setForceImmediateOnLiquidate(e.target.checked)}
                                className="text-xs text-slate-700"
                            >
                                非交易时段按最新价立即成交（跳过收盘/T+1 限制，立即空仓以便切新策略）
                            </Checkbox>
                        </div>
                    </div>
                ) : (
                    <div className="space-y-3 pt-1 text-xs">
                        <div className="grid grid-cols-4 gap-2">
                            <div className="p-2.5 rounded-xl bg-emerald-50 border border-emerald-200 text-center">
                                <div className="text-[11px] text-emerald-700">已成交</div>
                                <div className="text-base font-black font-mono text-emerald-700">{liquidateResult.filled}</div>
                            </div>
                            <div className="p-2.5 rounded-xl bg-amber-50 border border-amber-200 text-center">
                                <div className="text-[11px] text-amber-700">排队中</div>
                                <div className="text-base font-black font-mono text-amber-700">{liquidateResult.queued}</div>
                            </div>
                            <div className="p-2.5 rounded-xl bg-slate-50 border border-slate-200 text-center">
                                <div className="text-[11px] text-slate-500">已跳过</div>
                                <div className="text-base font-black font-mono text-slate-700">{liquidateResult.skipped}</div>
                            </div>
                            <div className="p-2.5 rounded-xl bg-red-50 border border-red-200 text-center">
                                <div className="text-[11px] text-red-700">失败</div>
                                <div className="text-base font-black font-mono text-red-700">{liquidateResult.failed}</div>
                            </div>
                        </div>

                        <div className="flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
                            {liquidateResult.strategy_stopped && (
                                <Tag className="!m-0 !rounded-md !bg-indigo-50 !text-indigo-600 !border-indigo-100">
                                    已停止运行中策略
                                </Tag>
                            )}
                            {liquidateResult.cancelled_orders > 0 && (
                                <Tag className="!m-0 !rounded-md !bg-slate-100 !text-slate-600 !border-slate-200">
                                    已撤在途挂单 {liquidateResult.cancelled_orders} 笔
                                </Tag>
                            )}
                        </div>

                        <div className="max-h-52 overflow-y-auto rounded-xl border border-slate-200 divide-y divide-slate-100">
                            {liquidateResult.items.map((it) => (
                                <div key={`${it.symbol}-${it.order_id || ''}`} className="flex items-center justify-between gap-2 px-3 py-1.5">
                                    <div className="min-w-0">
                                        <span className="font-mono font-bold text-slate-800">{it.symbol}</span>
                                        <span className="ml-2 font-mono text-[11px] text-slate-500">{it.quantity} 股</span>
                                        {it.price ? (
                                            <span className="ml-2 font-mono text-[11px] text-slate-500">@ {it.price.toFixed(2)}</span>
                                        ) : null}
                                        {it.reason && (
                                            <div className="text-[11px] text-slate-400 truncate" title={it.reason}>
                                                {it.reason}
                                            </div>
                                        )}
                                    </div>
                                    <Tag
                                        className={
                                            it.status === 'filled'
                                                ? '!m-0 !rounded-md !bg-emerald-50 !text-emerald-700 !border-emerald-200'
                                                : it.status === 'queued'
                                                  ? '!m-0 !rounded-md !bg-amber-50 !text-amber-700 !border-amber-200'
                                                  : it.status === 'skipped'
                                                    ? '!m-0 !rounded-md !bg-slate-100 !text-slate-600 !border-slate-200'
                                                    : '!m-0 !rounded-md !bg-red-50 !text-red-700 !border-red-200'
                                        }
                                    >
                                        {it.status === 'filled'
                                            ? '已成交'
                                            : it.status === 'queued'
                                              ? '排队中'
                                              : it.status === 'skipped'
                                                ? '已跳过'
                                                : '失败'}
                                    </Tag>
                                </div>
                            ))}
                        </div>
                    </div>
                )}
            </Modal>
        </div>
    );
};

export default PositionMonitor;
