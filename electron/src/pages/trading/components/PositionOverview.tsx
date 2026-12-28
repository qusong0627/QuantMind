import React, { useMemo } from 'react';
import { PieChart as PieChartIcon } from 'lucide-react';
import { PieChart as RechartsPieChart, Pie, Cell, ResponsiveContainer, Tooltip, Legend } from 'recharts';

import { NormalizedHolding, PositionSummary } from '../utils/positionMetrics';

interface PositionOverviewProps {
    holdings: NormalizedHolding[];
    summary: PositionSummary;
    variant?: 'full' | 'compact';
    className?: string;
}

const FULL_LEFT_RATIO = 'w-[30%]';
const FULL_RIGHT_RATIO = 'w-[70%]';
const COMPACT_LEFT_RATIO = 'w-1/2';
const COMPACT_RIGHT_RATIO = 'w-1/2';

const formatAmount = (val: number) => {
    if (Math.abs(val) >= 10000) {
        return `¥${(val / 10000).toFixed(2)}万`;
    }
    return `¥${val.toFixed(2)}`;
};

const PositionOverview: React.FC<PositionOverviewProps> = ({ holdings, summary, variant = 'full', className }) => {
    const compact = variant === 'compact';

    const totalAsset = summary.totalAsset;
    const cashValue = summary.cashValue;
    const positionValue = summary.positionValue;
    const positionRatio = summary.positionRatio.toFixed(2);
    const cashRatio = summary.cashRatio.toFixed(2);

    const positionData = useMemo(() => {
        const data = [
            { name: '持仓', value: positionValue, color: '#3B82F6' },
            { name: '现金', value: cashValue, color: '#10B981' },
        ];
        return data.filter(item => item.value >= 0);
    }, [cashValue, positionValue]);

    // 持仓明细全部展示、纵向滚动浏览（不再分页）
    const currentHoldings = holdings;

    const hasChartData = positionData.some(item => item.value > 0);

    return (
        <div className={`h-full flex flex-row gap-4 ${className || ''}`}>
            <div className={`${compact ? COMPACT_LEFT_RATIO : FULL_LEFT_RATIO} bg-white rounded-xl p-6 border border-slate-200 flex flex-col`}>
                <h3 className="text-base font-bold text-slate-800 mb-6 flex items-center">
                    <PieChartIcon className="mr-2 text-indigo-600" size={18} />
                    持仓分布
                </h3>

                <div className="flex-1 relative min-h-0">
                    {hasChartData ? (
                        <ResponsiveContainer width="100%" height="100%">
                            <RechartsPieChart>
                                <Pie
                                    data={positionData}
                                    cx="50%"
                                    cy="50%"
                                    innerRadius={compact ? 70 : 80}
                                    outerRadius={compact ? 90 : 120}
                                    paddingAngle={5}
                                    dataKey="value"
                                >
                                    {positionData.map((entry, index) => (
                                        <Cell key={`cell-${index}`} fill={entry.color} strokeWidth={0} />
                                    ))}
                                </Pie>
                                <Tooltip
                                    formatter={(value: number) => `¥${(value / 10000).toFixed(2)}万`}
                                    contentStyle={{
                                        backgroundColor: '#fff',
                                        borderColor: '#e5e7eb',
                                        borderRadius: '8px',
                                        boxShadow: '0 4px 6px -1px rgba(0, 0, 0, 0.1)',
                                    }}
                                />
                                <Legend
                                    verticalAlign="bottom"
                                    height={36}
                                    formatter={(value, entry: any) => {
                                        const percent = entry.payload.name === '持仓' ? positionRatio : cashRatio;
                                        return `${value} ${percent}%`;
                                    }}
                                />
                            </RechartsPieChart>
                        </ResponsiveContainer>
                    ) : (
                        <div className="h-full flex items-center justify-center text-slate-400 text-sm">
                            暂无持仓数据
                        </div>
                    )}
                    {hasChartData && (
                        <div className="absolute inset-0 flex items-center justify-center pointer-events-none pb-8">
                            <div className="text-center">
                                <div className="text-xs text-slate-400 font-medium">总资产</div>
                                <div className={`${compact ? 'text-lg' : 'text-xl'} font-bold text-slate-800`}>
                                    ¥{((totalAsset || positionValue + cashValue) / 10000).toFixed(2)}万
                                </div>
                            </div>
                        </div>
                    )}
                </div>
            </div>

            <div className={`${compact ? COMPACT_RIGHT_RATIO : FULL_RIGHT_RATIO} bg-white rounded-xl border border-slate-200 overflow-hidden flex flex-col`}>
                <div className="px-6 py-2 border-b border-slate-200 flex items-center justify-between">
                    <h3 className="text-base font-bold text-slate-800">{compact ? '持仓明细' : '持仓明细（按市值排序）'}</h3>
                    {!compact && (
                        <span className={`text-xs font-bold ${summary.dailyProfit == null ? 'text-slate-300' : summary.dailyProfit > 0 ? 'text-red-500' : summary.dailyProfit < 0 ? 'text-emerald-500' : 'text-slate-500'}`}>
                            当日{summary.dailyProfit == null ? '--' : `${summary.dailyProfit > 0 ? '+' : ''}${formatAmount(summary.dailyProfit)}`}
                        </span>
                    )}
                </div>

                <div className="flex-1 overflow-y-auto overflow-x-auto custom-scrollbar pb-2">
                    {currentHoldings.length > 0 ? (
                        <table className={`w-full table-fixed ${compact ? 'min-w-[520px]' : 'min-w-[700px] [&_td]:!py-[8px] [&_th]:!py-[8.5px] [&_th]:!border-r [&_th]:!border-slate-200 [&_td]:!border-r [&_td]:!border-slate-100 [&_th:last-child]:!border-r-0 [&_td:last-child]:!border-r-0'}`}>
                            <thead className="sticky top-0 bg-slate-100 border-b border-slate-200">
                                <tr>
                                    {compact ? (
                                        <>
                                            <th className="w-1/4 px-1.5 py-1.5 text-center text-sm font-semibold text-slate-700 whitespace-nowrap">股票代码</th>
                                            <th className="w-1/4 px-1.5 py-1.5 text-center text-sm font-semibold text-slate-700 whitespace-nowrap">持仓数量</th>
                                            <th className="w-1/4 px-1.5 py-1.5 text-center text-sm font-semibold text-slate-700 whitespace-nowrap">持仓市值</th>
                                            <th className="w-1/4 px-1.5 py-1.5 text-center text-sm font-semibold text-slate-700 whitespace-nowrap">盈亏比例</th>
                                        </>
                                    ) : (
                                        <>
                                            <th className="px-1.5 py-1.5 text-center text-sm font-semibold text-slate-700 whitespace-nowrap">股票</th>
                                            <th className="px-1.5 py-1.5 text-center text-sm font-semibold text-slate-700 whitespace-nowrap">持仓数量</th>
                                            <th className="px-1.5 py-1.5 text-center text-sm font-semibold text-slate-700 whitespace-nowrap">成本价</th>
                                            <th className="px-1.5 py-1.5 text-center text-sm font-semibold text-slate-700 whitespace-nowrap">现价</th>
                                            <th className="px-1.5 py-1.5 text-center text-sm font-semibold text-slate-700 whitespace-nowrap">持仓市值</th>
                                            <th className="px-1.5 py-1.5 text-center text-sm font-semibold text-slate-700 whitespace-nowrap">盈亏金额</th>
                                            <th className="px-1.5 py-1.5 text-center text-sm font-semibold text-slate-700 whitespace-nowrap" title="当日收益=(现价-昨收)×股数，昨收与现价同源自Redis快照">当日收益</th>
                                            <th className="px-1.5 py-1.5 text-center text-sm font-semibold text-slate-700 whitespace-nowrap">盈亏比例</th>
                                        </>
                                    )}
                                </tr>
                            </thead>
                            <tbody>
                                {currentHoldings.map((holding, index) => (
                                    <tr
                                        key={holding.code}
                                        className={`border-b border-slate-100 transition-colors hover:bg-indigo-50/50 ${
                                            index % 2 === 0 ? 'bg-white' : 'bg-indigo-50/30'
                                        }`}
                                    >
                                        {compact ? (
                                            <>
                                                <td className="px-1.5 py-1.5 text-center text-sm font-mono text-slate-900 overflow-hidden text-ellipsis whitespace-nowrap">
                                                    {holding.code}
                                                </td>
                                                <td className="px-1.5 py-1.5 text-center text-sm text-slate-900">
                                                    {holding.shares.toLocaleString()}
                                                </td>
                                                <td className="px-1.5 py-1.5 text-center text-sm font-bold text-slate-900">
                                                    {formatAmount(holding.value)}
                                                </td>
                                                <td className={`px-1.5 py-1.5 text-center text-sm font-semibold ${
                                                    holding.profitPercent > 0 ? 'text-red-500' : holding.profitPercent < 0 ? 'text-emerald-500' : 'text-black'
                                                }`}>
                                                    {holding.profitPercent > 0 ? '+' : ''}{holding.profitPercent.toFixed(2)}%
                                                </td>
                                            </>
                                        ) : (
                                            <>
                                                <td className="px-1.5 py-1 text-center">
                                                    <div className="text-[13px] font-medium text-slate-900 leading-tight whitespace-nowrap overflow-hidden text-ellipsis" title={holding.name}>
                                                        {holding.name}
                                                    </div>
                                                    <div className="mt-0.5 font-mono text-[11px] text-slate-500 leading-tight tracking-tight whitespace-nowrap">
                                                        {holding.code}
                                                    </div>
                                                </td>
                                                <td className="px-1.5 py-1.5 text-center text-[13px] tabular-nums text-slate-900 whitespace-nowrap">
                                                    {holding.shares.toLocaleString()}
                                                </td>
                                                <td className="px-1.5 py-1.5 text-center text-[13px] tabular-nums text-slate-700 whitespace-nowrap">
                                                    ¥{holding.cost.toFixed(2)}
                                                </td>
                                                <td className="px-1.5 py-1.5 text-center text-[13px] tabular-nums font-semibold text-slate-900 whitespace-nowrap">
                                                    ¥{holding.current.toFixed(2)}
                                                </td>
                                                <td className="px-1.5 py-1.5 text-center text-[13px] tabular-nums font-bold text-slate-900 whitespace-nowrap">
                                                    {formatAmount(holding.value)}
                                                </td>
                                                <td className={`px-1.5 py-1.5 text-center text-[13px] tabular-nums font-bold whitespace-nowrap ${
                                                    holding.profit > 0 ? 'text-red-500' : holding.profit < 0 ? 'text-emerald-500' : 'text-black'
                                                }`}>
                                                    {holding.profit > 0 ? '+' : ''}{formatAmount(holding.profit)}
                                                </td>
                                                <td className={`px-1.5 py-1.5 text-center text-[13px] tabular-nums font-bold whitespace-nowrap ${
                                                    holding.dailyProfit == null ? 'text-slate-300' : holding.dailyProfit > 0 ? 'text-red-500' : holding.dailyProfit < 0 ? 'text-emerald-500' : 'text-black'
                                                }`}>
                                                    {holding.dailyProfit == null ? (
                                                        <span title="昨收缺失（停牌/新股/快照过期）">--</span>
                                                    ) : (
                                                        <span className="inline-flex flex-col items-center leading-tight">
                                                            <span>{holding.dailyProfit > 0 ? '+' : ''}{formatAmount(holding.dailyProfit)}</span>
                                                            <span className="text-[11px] font-semibold opacity-80">
                                                                {holding.dailyProfitPercent != null ? `${holding.dailyProfitPercent > 0 ? '+' : ''}${holding.dailyProfitPercent.toFixed(2)}%` : ''}
                                                            </span>
                                                        </span>
                                                    )}
                                                </td>
                                                <td className={`px-1.5 py-1.5 text-center text-[13px] tabular-nums font-semibold whitespace-nowrap ${
                                                    holding.profitPercent > 0 ? 'text-red-500' : holding.profitPercent < 0 ? 'text-emerald-500' : 'text-black'
                                                }`}>
                                                    {holding.profitPercent > 0 ? '+' : ''}{holding.profitPercent.toFixed(2)}%
                                                </td>
                                            </>
                                        )}
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    ) : (
                        <div className="flex flex-col items-center justify-center py-16 text-slate-400">
                            <div className="text-4xl mb-2">📊</div>
                            <p className="text-sm">暂无持仓数据</p>
                        </div>
                    )}
                </div>

            </div>
        </div>
    );
};

export default PositionOverview;
