import type { ManualExecutionPreview, ManualExecutionPreviewOrder } from '../../services/realTradingService';
import { REGIME_LABEL, expectedDataDate, weekdaysBetween } from './regime';
import type {
    AccountSnapshot,
    CheckStatus,
    DecisionConfig,
    GuardCheck,
    InferenceSignalItem,
    JudgedOrder,
    KlineBar,
    PlanEvaluation,
    RegimeState,
} from './types';

export const fmtMoney = (value: number | null | undefined): string => {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return '--';
    const n = Number(value);
    const abs = Math.abs(n);
    if (abs >= 100_000_000) return `${(n / 100_000_000).toFixed(2)} 亿`;
    if (abs >= 10_000) return `${(n / 10_000).toFixed(2)} 万`;
    return n.toLocaleString('zh-CN', { maximumFractionDigits: 0 });
};

const pctText = (ratio: number, digits = 1) => `${(ratio * 100).toFixed(digits)}%`;
const signedPctText = (ratio: number, digits = 2) => `${ratio >= 0 ? '+' : ''}${(ratio * 100).toFixed(digits)}%`;

export function buildSignalLookup(items: InferenceSignalItem[]): Map<string, InferenceSignalItem> {
    const map = new Map<string, InferenceSignalItem>();
    items.forEach((item) => {
        const symbol = String(item.symbol || '').trim();
        if (!symbol) return;
        map.set(symbol, item);
        const code = symbol.split('.')[0];
        if (code) map.set(code, item);
    });
    return map;
}

export function limitPctFor(symbol: string, name?: string): number {
    if (/^\*?ST/i.test(name || '')) return 0.05;
    const code = symbol.split('.')[0];
    if (/^(300|301|688)/.test(code)) return 0.2;
    if (/^(8|4|92)/.test(code)) return 0.3;
    return 0.1;
}

const AMOUNT_WAN_TO_YUAN = 10_000;

function averageAmount(bars: KlineBar[], days = 20): number | null {
    const amounts = bars.slice(-days).map((bar) => Number(bar.amount || 0)).filter((v) => v > 0);
    if (amounts.length === 0) return null;
    return (amounts.reduce((sum, v) => sum + v, 0) / amounts.length) * AMOUNT_WAN_TO_YUAN;
}

function worst(statuses: CheckStatus[]): CheckStatus {
    if (statuses.includes('block')) return 'block';
    if (statuses.includes('warn')) return 'warn';
    return 'pass';
}

function judgeOrder(params: {
    order: ManualExecutionPreviewOrder;
    signal?: InferenceSignalItem;
    bars: KlineBar[];
    position?: { volume: number; availableVolume: number };
    totalAsset: number;
    config: DecisionConfig;
}): JudgedOrder {
    const { order, signal, bars, position, totalAsset, config } = params;
    const symbol = String(order.symbol || '').trim();
    const side: 'BUY' | 'SELL' = String(order.side || '').toUpperCase() === 'SELL' ? 'SELL' : 'BUY';
    const quantity = Number(order.quantity ?? 0);
    const price = Number(order.price ?? order.reference_price ?? 0);
    const notional = Number(order.estimated_notional ?? price * quantity);
    const name = String(order.name || signal?.stock_name || symbol || '--');
    const currentVolume = Number(order.current_volume ?? position?.volume ?? 0);
    const availableVolume = Number(position?.availableVolume ?? currentVolume);
    const weightPct = totalAsset > 0 ? (notional / totalAsset) * 100 : 0;
    const postQty = side === 'BUY' ? currentVolume + quantity : Math.max(0, currentVolume - quantity);
    const postWeightPct = totalAsset > 0 ? ((postQty * price) / totalAsset) * 100 : 0;

    const last = bars[bars.length - 1];
    const prev = bars[bars.length - 2];
    const close = last ? last.close : null;
    const changePct = last && prev && prev.close > 0 ? last.close / prev.close - 1 : null;
    const avgAmount20 = averageAmount(bars);
    const liquidityRatio = avgAmount20 && notional > 0 ? notional / avgAmount20 : null;

    const checks: GuardCheck[] = [];
    const limit = limitPctFor(symbol, name);

    if (changePct === null) {
        checks.push({ id: 'limit', label: '涨跌停', status: 'warn', detail: '无近期 K 线，涨跌停未校验' });
    } else if (side === 'BUY' && changePct >= limit - 0.005) {
        checks.push({ id: 'limit', label: '涨跌停', status: 'block', detail: `最近交易日涨幅 ${signedPctText(changePct)}，接近涨停，次日买入成交不确定` });
    } else if (side === 'SELL' && changePct <= -(limit - 0.005)) {
        checks.push({ id: 'limit', label: '涨跌停', status: 'block', detail: `最近交易日跌幅 ${signedPctText(changePct)}，接近跌停，卖出可能无法成交` });
    } else if (Math.abs(changePct) >= limit * 0.8) {
        checks.push({ id: 'limit', label: '涨跌停', status: 'warn', detail: `最近交易日涨跌 ${signedPctText(changePct)}，接近停板（限 ${(limit * 100).toFixed(0)}%）` });
    } else {
        checks.push({ id: 'limit', label: '涨跌停', status: 'pass', detail: `最近交易日涨跌 ${signedPctText(changePct)}` });
    }

    const isSt = /^(?:S?\*?ST)/i.test(name) || name.includes('退');
    const excludeSt = config.excludeSt !== false;
    if (side === 'BUY' && isSt && excludeSt) {
        checks.push({ id: 'st', label: 'ST 过滤', status: 'block', detail: '风险警示股禁止买入（配置已开启剔除 ST）' });
    } else if (side === 'BUY' && isSt) {
        checks.push({ id: 'st', label: 'ST 过滤', status: 'pass', detail: '配置已关闭剔除 ST，按策略信号执行' });
    } else {
        checks.push({ id: 'st', label: 'ST 过滤', status: 'pass', detail: isSt ? '卖出不受限制' : '非风险警示股' });
    }

    if (side === 'SELL') {
        if (currentVolume <= 0 || quantity > availableVolume) {
            checks.push({ id: 'sellable', label: '可卖数量', status: 'block', detail: `计划卖出 ${quantity}，可卖 ${availableVolume}` });
        } else {
            checks.push({ id: 'sellable', label: '可卖数量', status: 'pass', detail: `计划卖出 ${quantity}，可卖 ${availableVolume}` });
        }
    }

    if (side === 'BUY') {
        const cap = config.maxSingleWeight * 100;
        if (postWeightPct > cap) {
            checks.push({ id: 'weight', label: '单票上限', status: 'block', detail: `成交后权重 ${postWeightPct.toFixed(2)}%，超过 ${cap.toFixed(0)}%` });
        } else {
            checks.push({ id: 'weight', label: '单票上限', status: 'pass', detail: `成交后权重 ${postWeightPct.toFixed(2)}%` });
        }
    }

    if (liquidityRatio === null) {
        checks.push({ id: 'liquidity', label: '流动性', status: 'warn', detail: '无成交额数据，流动性未校验' });
    } else if (liquidityRatio >= config.liquidityBlockRatio) {
        checks.push({ id: 'liquidity', label: '流动性', status: 'block', detail: `委托金额占 20 日均成交额 ${pctText(liquidityRatio)}，超过 ${pctText(config.liquidityBlockRatio, 0)}` });
    } else if (liquidityRatio >= config.liquidityWarnRatio) {
        checks.push({ id: 'liquidity', label: '流动性', status: 'warn', detail: `委托金额占 20 日均成交额 ${pctText(liquidityRatio)}，建议分批` });
    } else {
        checks.push({ id: 'liquidity', label: '流动性', status: 'pass', detail: `委托金额占 20 日均成交额 ${pctText(liquidityRatio)}` });
    }

    if (close && price > 0) {
        const gap = price / close - 1;
        if (Math.abs(gap) > config.priceGapWarn) {
            checks.push({ id: 'price_gap', label: '价格偏离', status: 'warn', detail: `参考价较最新收盘 ${signedPctText(gap)}` });
        } else {
            checks.push({ id: 'price_gap', label: '价格偏离', status: 'pass', detail: `参考价较最新收盘 ${signedPctText(gap)}` });
        }
    }

    if (!signal) {
        checks.push({ id: 'signal', label: '模型信号', status: 'warn', detail: '未匹配到模型信号明细' });
    } else {
        checks.push({ id: 'signal', label: '模型信号', status: 'pass', detail: `全市场排名 #${signal.display_rank ?? '--'}` });
    }

    return {
        key: `${side}:${symbol}`,
        symbol,
        name,
        side,
        actionLabel: side === 'BUY' ? '买入' : '卖出',
        quantity,
        price,
        notional,
        weightPct,
        postWeightPct,
        close,
        changePct,
        avgAmount20,
        liquidityRatio,
        fusionScore: signal?.fusion_score ?? (Number.isFinite(Number(order.fusion_score)) ? Number(order.fusion_score) : null),
        displayRank: signal?.display_rank ?? null,
        industry: signal?.industry ?? null,
        status: worst(checks.map((c) => c.status)),
        checks,
        rawOrder: order,
    };
}

export function evaluatePlan(params: {
    preview: ManualExecutionPreview;
    account: AccountSnapshot | null;
    klines: Record<string, KlineBar[]>;
    signals: Map<string, InferenceSignalItem>;
    regime: RegimeState;
    config: DecisionConfig;
    drawdownPct: number | null;
    now: Date;
}): PlanEvaluation {
    const { preview, account, klines, signals, regime, config, drawdownPct, now } = params;
    const ctx = preview.strategy_context;
    const totalAsset = Number(account?.totalAsset || preview.account_snapshot?.total_asset || 0) || 1;
    const marketValue = Number(account?.marketValue ?? preview.account_snapshot?.market_value ?? 0);
    const availableCash = Number(account?.availableCash ?? preview.account_snapshot?.available_cash ?? 0);

    const positions = new Map<string, { volume: number; availableVolume: number }>();
    (account?.positions || []).forEach((pos) => {
        const value = { volume: pos.volume, availableVolume: pos.availableVolume };
        positions.set(pos.symbol, value);
        const code = pos.symbol.split('.')[0];
        if (code) positions.set(code, value);
    });

    const judged = [
        ...(preview.sell_orders || []).map((order) => ({ order, side: 'SELL' as const })),
        ...(preview.buy_orders || []).map((order) => ({ order, side: 'BUY' as const })),
    ].map(({ order }) => {
        const symbol = String(order.symbol || '');
        const code = symbol.split('.')[0];
        return judgeOrder({
            order,
            signal: signals.get(symbol) || signals.get(code),
            bars: klines[symbol] || klines[code] || [],
            position: positions.get(symbol) || positions.get(code),
            totalAsset,
            config,
        });
    }).sort((a, b) => {
        if (a.side !== b.side) return a.side === 'SELL' ? -1 : 1;
        return b.notional - a.notional;
    });

    const orderKeys = new Set(judged.map((o) => o.key));
    const skippedByKey = new Map<string, JudgedOrder>();
    for (const item of preview.skipped_items || []) {
        const symbol = String(item.symbol || '').trim().toUpperCase();
        if (!symbol) continue;
        const side: 'BUY' | 'SELL' = String(item.action || '').toUpperCase() === 'SELL' ? 'SELL' : 'BUY';
        const orderKey = `${side}:${symbol}`;
        if (orderKeys.has(orderKey)) continue;
        const reason = String(item.reason || '未生成委托').trim() || '未生成委托';
        const existing = skippedByKey.get(orderKey);
        if (existing) {
            if (existing.skipReason && !existing.skipReason.includes(reason)) {
                existing.skipReason = `${existing.skipReason}；${reason}`;
            }
            continue;
        }
        const code = symbol.split('.')[0];
        const signal = signals.get(symbol) || signals.get(code);
        const bars = klines[symbol] || klines[code] || [];
        const last = bars[bars.length - 1];
        const prev = bars[bars.length - 2];
        const name = String(signal?.stock_name || symbol);
        skippedByKey.set(orderKey, {
            key: `skipped:${orderKey}`,
            symbol,
            name,
            side,
            actionLabel: side === 'BUY' ? '买入' : '卖出',
            quantity: 0,
            price: 0,
            notional: 0,
            weightPct: 0,
            postWeightPct: 0,
            close: last ? last.close : null,
            changePct: last && prev && prev.close > 0 ? last.close / prev.close - 1 : null,
            avgAmount20: averageAmount(bars),
            liquidityRatio: null,
            fusionScore: signal?.fusion_score ?? null,
            displayRank: signal?.display_rank ?? null,
            industry: signal?.industry ?? null,
            status: 'skipped',
            checks: [],
            rawOrder: { symbol, name, side, quantity: 0, order_type: 'LIMIT', price: 0 },
            skipReason: reason,
            skipSource: item.source || '',
        });
    }
    const skippedOrders = Array.from(skippedByKey.values()).sort((a, b) => {
        if (a.side !== b.side) return a.side === 'SELL' ? -1 : 1;
        return (b.fusionScore ?? -Infinity) - (a.fusionScore ?? -Infinity);
    });

    const buys = judged.filter((o) => o.side === 'BUY');
    const sells = judged.filter((o) => o.side === 'SELL');
    const buyAmount = buys.reduce((sum, o) => sum + o.notional, 0);
    const sellAmount = sells.reduce((sum, o) => sum + o.notional, 0);
    const nowExposure = marketValue / totalAsset;
    const postExposure = (marketValue + buyAmount - sellAmount) / totalAsset;
    const target = regime.exposureTarget;
    const tolerance = config.exposureTolerance;
    const scaling = preview.risk_scaling || null;
    const scaledApplied = !!scaling?.applied;
    const rawPostExposure = scaling && Number.isFinite(Number(scaling.raw_post_exposure))
        ? Number(scaling.raw_post_exposure)
        : postExposure;
    const targetGap = scaling && Number.isFinite(Number(scaling.target_gap))
        ? Number(scaling.target_gap)
        : (target > 0 ? Math.max(0, target - postExposure) : 0);
    const lotLimited = !!scaling?.lot_limited || (targetGap > 0.002 && !!scaling?.lot_capped);

    const expected = expectedDataDate(now);
    const checks: GuardCheck[] = [];

    const predictionDate = String(ctx.prediction_trade_date || '');
    if (!predictionDate) {
        checks.push({ id: 'signal_fresh', label: '信号时效', status: 'block', detail: '预案缺少预测交易日' });
    } else {
        const lag = weekdaysBetween(predictionDate, expected);
        if (lag > config.staleTradingDays) {
            checks.push({ id: 'signal_fresh', label: '信号时效', status: 'block', detail: `预测日 ${predictionDate} 落后应有数据日 ${expected} ${lag} 个交易日` });
        } else {
            checks.push({ id: 'signal_fresh', label: '信号时效', status: 'pass', detail: `预测日 ${predictionDate}，应有数据日 ${expected}` });
        }
    }

    if (regime.realtime) {
        const nameText = regime.indexName ? `${regime.indexName}，` : '';
        checks.push({ id: 'index_fresh', label: '行情时效', status: 'pass', detail: `${regime.indexName || regime.indexCode} 盘中实时（${nameText}${regime.quoteTime || ''}）` });
    } else {
        const indexLag = weekdaysBetween(regime.asOf, expected);
        if (indexLag > config.staleTradingDays) {
            checks.push({ id: 'index_fresh', label: '行情时效', status: 'block', detail: `${regime.indexName || regime.indexCode} 最新 ${regime.asOf}，落后 ${indexLag} 个交易日` });
        } else {
            checks.push({ id: 'index_fresh', label: '行情时效', status: 'pass', detail: `${regime.indexName || regime.indexCode} 最新 ${regime.asOf}` });
        }
    }

    if (buys.length > 0) {
        if (regime.regime === 'crisis') {
            checks.push({ id: 'regime_gate', label: '环境准入', status: 'pass', detail: `危机环境限仓 ${pctText(target, 0)}，目标仓位内允许建仓，由仓位闸门约束` });
        } else if (regime.regime === 'defense') {
            checks.push({ id: 'regime_gate', label: '环境准入', status: 'warn', detail: '防守环境新开仓需人工确认' });
        } else {
            checks.push({ id: 'regime_gate', label: '环境准入', status: 'pass', detail: `${REGIME_LABEL[regime.regime]}环境允许开仓` });
        }
    } else {
        checks.push({ id: 'regime_gate', label: '环境准入', status: 'pass', detail: '本次仅卖出，不增加风险敞口' });
    }

    if (buys.length > 0 && postExposure > target + tolerance) {
        const detail = scaledApplied
            ? `按环境目标 ${pctText(target, 0)} 调仓后仓位仍为 ${pctText(postExposure, 1)}（原始预案 ${pctText(rawPostExposure, 1)}），超过目标 + 容差 ${pctText(tolerance, 0)}，已拦截`
            : `策略原始预案后仓位 ${pctText(postExposure, 0)}，超过目标 ${pctText(target, 0)} + 容差 ${pctText(tolerance, 0)}，已拦截`;
        checks.push({ id: 'exposure', label: '仓位目标', status: 'block', detail });
    } else {
        const detail = scaledApplied
            ? `策略原始预案后仓位 ${pctText(rawPostExposure, 1)}，已按环境目标 ${pctText(target, 0)} 自动调仓至 ${pctText(postExposure, 1)}`
            : `策略原始预案后仓位 ${pctText(postExposure, 0)}，目标 ${pctText(target, 0)}`;
        checks.push({ id: 'exposure', label: '仓位目标', status: 'pass', detail });
    }

    if (buys.length > 0) {
        if (drawdownPct === null) {
            checks.push({ id: 'drawdown', label: '回撤熔断', status: 'warn', detail: '无净值历史，回撤熔断未校验' });
        } else if (drawdownPct >= config.drawdownLimit) {
            checks.push({ id: 'drawdown', label: '回撤熔断', status: 'block', detail: `账户自峰值回撤 ${pctText(drawdownPct)}，达到 ${pctText(config.drawdownLimit, 0)} 熔断线` });
        } else {
            checks.push({ id: 'drawdown', label: '回撤熔断', status: 'pass', detail: `账户自峰值回撤 ${pctText(drawdownPct)}` });
        }
    } else {
        checks.push({ id: 'drawdown', label: '回撤熔断', status: 'pass', detail: '本次仅卖出，不触发熔断' });
    }

    const remaining = Number(preview.summary?.estimated_remaining_cash);
    if (Number.isFinite(remaining) && remaining < -1) {
        checks.push({ id: 'cash', label: '资金充足', status: 'block', detail: `预计缺口 ${fmtMoney(-remaining)}` });
    } else {
        checks.push({ id: 'cash', label: '资金充足', status: 'pass', detail: `可用资金 ${fmtMoney(availableCash)}` });
    }

    const planBlock = checks.find((c) => c.status === 'block');
    const reviewWarn = checks.find((c) => c.id === 'regime_gate' && c.status === 'warn');
    const orderBlocks = judged.filter((o) => o.status === 'block').length;

    let decision: PlanEvaluation['decision'];
    let headline: string;
    if (judged.length === 0) {
        decision = 'HOLD';
        headline = skippedOrders.length > 0
            ? `策略未产生委托，${skippedOrders.length} 只标的未生成委托`
            : '策略未产生委托，无需执行';
    } else if (planBlock) {
        decision = 'HOLD';
        headline = `暂缓执行：${planBlock.detail}`;
    } else if (reviewWarn || orderBlocks > 0) {
        decision = 'REVIEW';
        headline = reviewWarn
            ? `需人工确认：${reviewWarn.detail}`
            : `需人工确认：${orderBlocks} 笔委托触发风控拦截`;
    } else {
        decision = 'EXECUTE';
        headline = `${REGIME_LABEL[regime.regime]}环境，买入 ${buys.length} 笔、卖出 ${sells.length} 笔，全部通过风控闸门`;
    }

    return {
        decision,
        headline,
        checks,
        orders: [...judged, ...skippedOrders],
        exposure: {
            now: nowExposure,
            post: postExposure,
            rawPost: rawPostExposure,
            target,
            tolerance,
            scaled: scaledApplied,
            scale: scaling && Number.isFinite(Number(scaling.scale)) ? Number(scaling.scale) : 1,
            appliedTarget: scaling && Number.isFinite(Number(scaling.target_exposure)) ? Number(scaling.target_exposure) : null,
            lotLimited,
            targetGap,
        },
        totals: {
            totalAsset,
            availableCash,
            marketValue,
            buyAmount,
            sellAmount,
            buyCount: buys.length,
            sellCount: sells.length,
            skippedCount: skippedOrders.length,
            drawdownPct,
        },
        previewHash: preview.preview_hash,
        predictionDate,
        runId: ctx.run_id,
        modelId: ctx.model_id,
        strategyId: ctx.strategy_id,
        strategyName: ctx.strategy_name,
        preview,
    };
}

export function executionWindowOpen(now: Date): boolean {
    const day = now.getDay();
    if (day === 0 || day === 6) return false;
    const minutes = now.getHours() * 60 + now.getMinutes();
    return minutes >= 9 * 60 + 15 && minutes <= 15 * 60;
}

export function drawdownFromSeries(totals: number[], current: number | null): number | null {
    const series = totals.filter((v) => Number.isFinite(v) && v > 0);
    if (series.length === 0 || current === null || !Number.isFinite(current) || current <= 0) return null;
    const peak = Math.max(...series, current);
    return peak > 0 ? Math.max(0, 1 - current / peak) : null;
}
