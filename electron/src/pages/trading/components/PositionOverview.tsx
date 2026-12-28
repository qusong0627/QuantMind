import React, { useEffect, useMemo, useState } from 'react';
import { ChevronDown, ChevronUp, ChevronsUpDown, PieChart as PieChartIcon } from 'lucide-react';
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

type SortKey = 'name' | 'shares' | 'cost' | 'current' | 'value' | 'profit' | 'dailyProfit' | 'profitPercent' | 'tradeTime';
type SortDir = 'asc' | 'desc';
type ColumnKey = 'seq' | SortKey;

const SORT_LABELS: Record<SortKey, string> = {
    name: '股票',
    shares: '持仓数量',
    cost: '成本价',
    current: '现价',
    value: '市值',
    profit: '盈亏金额',
    dailyProfit: '当日收益',
    profitPercent: '盈亏比例',
    tradeTime: '交易时间',
};

const COLUMN_LABELS: Record<ColumnKey, string> = {
    seq: '序号',
    ...SORT_LABELS,
};

const COLUMN_WIDTHS: Record<ColumnKey, string> = {
    seq: '46px',
    name: '116px',
    shares: '78px',
    cost: '76px',
    current: '76px',
    value: '88px',
    profit: '88px',
    dailyProfit: '94px',
    profitPercent: '80px',
    tradeTime: '96px',
};

const DEFAULT_COLUMNS: ColumnKey[] = [
    'seq', 'name', 'shares', 'cost', 'current', 'value', 'profit', 'dailyProfit', 'profitPercent', 'tradeTime',
];
const COLUMN_STORAGE_KEY = 'qm.position_columns.full.v1';

const loadColumnOrder = (): ColumnKey[] => {
    try {
        const raw = localStorage.getItem(COLUMN_STORAGE_KEY);
        if (raw) {
            const arr = JSON.parse(raw);
            if (
                Array.isArray(arr) &&
                arr.length === DEFAULT_COLUMNS.length &&
                DEFAULT_COLUMNS.every((k) => arr.includes(k))
            ) {
                return arr as ColumnKey[];
            }
        }
    } catch {
        // 忽略本地存储异常，回退默认列顺序
    }
    return DEFAULT_COLUMNS;
};

const PositionOverview: React.FC<PositionOverviewProps> = ({ holdings, summary, variant = 'full', className }) => {
    const compact = variant === 'compact';
    const [sortKey, setSortKey] = useState<SortKey>('value');
    const [sortDir, setSortDir] = useState<SortDir>('desc');
    const [columnOrder, setColumnOrder] = useState<ColumnKey[]>(loadColumnOrder);
    const [dragKey, setDragKey] = useState<ColumnKey | null>(null);
    const [overKey, setOverKey] = useState<ColumnKey | null>(null);

    useEffect(() => {
        if (!compact) {
            try { localStorage.setItem(COLUMN_STORAGE_KEY, JSON.stringify(columnOrder)); } catch { /* ignore */ }
        }
    }, [columnOrder, compact]);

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

    // 持仓明细全部展示、纵向滚动浏览（不再分页）；点击表头按列排序
    const currentHoldings = useMemo(() => {
        if (compact) return holdings;
        const dir = sortDir === 'asc' ? 1 : -1;
        const sorted = [...holdings];
        sorted.sort((a, b) => {
            if (sortKey === 'name') {
                return dir * `${a.name || a.code}`.localeCompare(`${b.name || b.code}`, 'zh-Hans-CN');
            }
            if (sortKey === 'tradeTime') {
                const av = a.tradeTime || null;
                const bv = b.tradeTime || null;
                if (!av && !bv) return a.code.localeCompare(b.code);
                if (!av) return 1;
                if (!bv) return -1;
                return dir * av.localeCompare(bv);
            }
            const av = a[sortKey] as number | null | undefined;
            const bv = b[sortKey] as number | null | undefined;
            // 缺失值（如当日收益的昨收缺失）始终排在末尾
            if (av == null && bv == null) return a.code.localeCompare(b.code);
            if (av == null) return 1;
            if (bv == null) return -1;
            if (av === bv) return a.code.localeCompare(b.code);
            return dir * (av - bv);
        });
        return sorted;
    }, [holdings, sortKey, sortDir, compact]);

    const toggleSort = (key: SortKey) => {
        if (key === sortKey) {
            setSortDir(prev => (prev === 'desc' ? 'asc' : 'desc'));
        } else {
            setSortKey(key);
            setSortDir(key === 'name' ? 'asc' : 'desc');
        }
    };

    const handleDragStart = (e: React.DragEvent<HTMLTableCellElement>, key: ColumnKey) => {
        setDragKey(key);
        e.dataTransfer.effectAllowed = 'move';
        e.dataTransfer.setData('text/plain', key);
    };

    const handleDragOver = (e: React.DragEvent<HTMLTableCellElement>, key: ColumnKey) => {
        if (!dragKey || dragKey === key) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = 'move';
        if (overKey !== key) setOverKey(key);
    };

    const handleDrop = (e: React.DragEvent<HTMLTableCellElement>, target: ColumnKey) => {
        e.preventDefault();
        const source = dragKey || (e.dataTransfer.getData('text/plain') as ColumnKey);
        if (source && source !== target && DEFAULT_COLUMNS.includes(source)) {
            setColumnOrder((prev) => {
                const next = prev.filter((k) => k !== source);
                const idx = next.indexOf(target);
                next.splice(idx < 0 ? next.length : idx, 0, source);
                return next;
            });
        }
        setDragKey(null);
        setOverKey(null);
    };

    const handleDragEnd = () => {
        setDragKey(null);
        setOverKey(null);
    };

    const thDragProps = (key: ColumnKey) => ({
        draggable: true,
        onDragStart: (e: React.DragEvent<HTMLTableCellElement>) => handleDragStart(e, key),
        onDragOver: (e: React.DragEvent<HTMLTableCellElement>) => handleDragOver(e, key),
        onDrop: (e: React.DragEvent<HTMLTableCellElement>) => handleDrop(e, key),
        onDragEnd: handleDragEnd,
        style: { width: COLUMN_WIDTHS[key] },
        title: `拖动可调整「${COLUMN_LABELS[key]}」列顺序`,
    });

    const dragThClass = (key: ColumnKey) => [
        'px-1.5 py-1.5 text-center text-[13px] font-semibold whitespace-nowrap select-none cursor-grab active:cursor-grabbing transition-colors',
        overKey === key && dragKey !== key ? 'bg-indigo-100/80 ring-1 ring-inset ring-indigo-400' : '',
        dragKey === key ? 'opacity-55' : '',
    ].filter(Boolean).join(' ');

    const renderHeaderCell = (key: ColumnKey) => {
        if (key === 'seq') {
            return (
                <th key={key} className={`${dragThClass(key)} text-slate-700`} {...thDragProps(key)}>
                    序号
                </th>
            );
        }
        const sortCol = key as SortKey;
        const active = sortKey === sortCol;
        const Icon = !active ? ChevronsUpDown : sortDir === 'asc' ? ChevronUp : ChevronDown;
        return (
            <th key={key} className={`${dragThClass(key)} ${active ? 'text-indigo-600' : 'text-slate-700'}`} {...thDragProps(key)}>
                <button
                    type="button"
                    draggable={false}
                    onClick={() => toggleSort(sortCol)}
                    aria-sort={active ? (sortDir === 'asc' ? 'ascending' : 'descending') : 'none'}
                    className="inline-flex w-full cursor-pointer select-none items-center justify-center gap-0.5 transition-colors hover:text-indigo-600 focus:outline-none"
                    title={sortCol === 'dailyProfit'
                        ? '当日收益=(现价-昨收)×股数，昨收与现价同源自Redis快照；点击按当日收益排序'
                        : `点击按${SORT_LABELS[sortCol]}排序`}
                >
                    <span>{SORT_LABELS[sortCol]}</span>
                    <Icon
                        size={12}
                        strokeWidth={2.5}
                        className={active ? 'shrink-0' : 'shrink-0 text-slate-300 transition-colors group-hover:text-indigo-400'}
                    />
                </button>
            </th>
        );
    };

    const renderBodyCell = (key: ColumnKey, holding: NormalizedHolding, rowIndex: number) => {
        switch (key) {
            case 'seq':
                return (
                    <td key={key} className="px-1.5 py-1.5 text-center">
                        <span className="inline-flex h-5 w-5 items-center justify-center rounded-full border border-slate-200 bg-slate-50 text-[11px] font-semibold tabular-nums text-slate-500">
                            {rowIndex + 1}
                        </span>
                    </td>
                );
            case 'name':
                return (
                    <td key={key} className="px-1.5 py-1 text-center">
                        <div className="text-[13px] font-medium text-slate-900 leading-tight whitespace-nowrap overflow-hidden text-ellipsis" title={holding.name}>
                            {holding.name}
                        </div>
                        <div className="mt-0.5 font-mono text-[11px] text-slate-500 leading-tight tracking-tight whitespace-nowrap">
                            {holding.code}
                        </div>
                    </td>
                );
            case 'shares':
                return (
                    <td key={key} className="px-1.5 py-1.5 text-center text-[13px] tabular-nums text-slate-900 whitespace-nowrap">
                        {holding.shares.toLocaleString()}
                    </td>
                );
            case 'cost':
                return (
                    <td key={key} className="px-1.5 py-1.5 text-center text-[13px] tabular-nums text-slate-700 whitespace-nowrap">
                        ¥{holding.cost.toFixed(2)}
                    </td>
                );
            case 'current':
                return (
                    <td key={key} className="px-1.5 py-1.5 text-center text-[13px] tabular-nums font-semibold text-slate-900 whitespace-nowrap">
                        ¥{holding.current.toFixed(2)}
                    </td>
                );
            case 'value':
                return (
                    <td key={key} className="px-1.5 py-1.5 text-center text-[13px] tabular-nums font-bold text-slate-900 whitespace-nowrap">
                        {formatAmount(holding.value)}
                    </td>
                );
            case 'profit':
                return (
                    <td key={key} className={`px-1.5 py-1.5 text-center text-[13px] tabular-nums font-bold whitespace-nowrap ${
                        holding.profit > 0 ? 'text-red-500' : holding.profit < 0 ? 'text-emerald-500' : 'text-black'
                    }`}>
                        {holding.profit > 0 ? '+' : ''}{formatAmount(holding.profit)}
                    </td>
                );
            case 'dailyProfit':
                return (
                    <td key={key} className={`px-1.5 py-1.5 text-center text-[13px] tabular-nums font-bold whitespace-nowrap ${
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
                );
            case 'profitPercent':
                return (
                    <td key={key} className={`px-1.5 py-1.5 text-center text-[13px] tabular-nums font-semibold whitespace-nowrap ${
                        holding.profitPercent > 0 ? 'text-red-500' : holding.profitPercent < 0 ? 'text-emerald-500' : 'text-black'
                    }`}>
                        {holding.profitPercent > 0 ? '+' : ''}{holding.profitPercent.toFixed(2)}%
                    </td>
                );
            case 'tradeTime': {
                const t = holding.tradeTime;
                const datePart = t ? t.slice(0, 10) : '';
                const timePart = t && t.length >= 19 ? t.slice(11, 19) : '';
                return (
                    <td key={key} className="px-1.5 py-1.5 text-center text-[11px] tabular-nums text-slate-600 whitespace-nowrap" title={t ? `最近买入成交：${t}` : '暂无成交时间'}>
                        {t ? (
                            <span className="inline-flex flex-col items-center leading-tight">
                                <span className="text-slate-400">{datePart.slice(5)}</span>
                                <span className="font-mono text-slate-700">{timePart || datePart}</span>
                            </span>
                        ) : (
                            <span className="text-slate-300">--</span>
                        )}
                    </td>
                );
            }
            default:
                return null;
        }
    };

    const hasChartData = positionData.some(item => item.value > 0);

    return (
        <div className={`h-full flex flex-row gap-4 ${className || ''}`}>
            <div className={`${compact ? COMPACT_LEFT_RATIO : FULL_LEFT_RATIO} bg-white rounded-xl p-5 border border-slate-200 flex flex-col`}>
                <h3 className="text-base font-bold text-slate-800 mb-4 flex items-center">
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
                <div className="px-5 py-2 border-b border-slate-200 flex items-center justify-between">
                    <div className="flex items-center gap-2 min-w-0">
                        <h3 className="text-base font-bold text-slate-800 whitespace-nowrap">持仓明细</h3>
                        {!compact && (
                            <span className="px-2 py-0.5 rounded-full border border-indigo-200 bg-indigo-50 text-[11px] font-semibold text-indigo-600 whitespace-nowrap">
                                按{SORT_LABELS[sortKey]}{sortDir === 'desc' ? '降序' : '升序'}
                            </span>
                        )}
                    </div>
                    {!compact && (
                        <span className={`text-xs font-bold ${summary.dailyProfit == null ? 'text-slate-300' : summary.dailyProfit > 0 ? 'text-red-500' : summary.dailyProfit < 0 ? 'text-emerald-500' : 'text-slate-500'}`}>
                            当日{summary.dailyProfit == null ? '--' : `${summary.dailyProfit > 0 ? '+' : ''}${formatAmount(summary.dailyProfit)}`}
                        </span>
                    )}
                </div>

                <div className="flex-1 overflow-y-auto overflow-x-auto custom-scrollbar pb-2">
                    {currentHoldings.length > 0 ? (
                        <table className={`w-full table-fixed border-separate border-spacing-0 ${compact ? 'min-w-[520px]' : 'min-w-[880px] [&_td]:!py-[8px] [&_th]:!py-[8.5px]'}`}>
                            <thead className="sticky top-0 z-20 bg-slate-100 [&_th]:bg-slate-100 [&_th]:border-b [&_th]:border-slate-200 [&_th]:align-middle [&_th]:leading-tight">
                                <tr>
                                    {compact ? (
                                        <>
                                            <th className="w-1/4 px-1.5 py-1.5 text-center text-[13px] font-semibold text-slate-700 whitespace-nowrap">股票代码</th>
                                            <th className="w-1/4 px-1.5 py-1.5 text-center text-[13px] font-semibold text-slate-700 whitespace-nowrap">持仓数量</th>
                                            <th className="w-1/4 px-1.5 py-1.5 text-center text-[13px] font-semibold text-slate-700 whitespace-nowrap">持仓市值</th>
                                            <th className="w-1/4 px-1.5 py-1.5 text-center text-[13px] font-semibold text-slate-700 whitespace-nowrap">盈亏比例</th>
                                        </>
                                    ) : (
                                        columnOrder.map(renderHeaderCell)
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
                                            columnOrder.map((key) => renderBodyCell(key, holding, index))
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
