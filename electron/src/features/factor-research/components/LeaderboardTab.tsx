/**
 * 因子研究 —— 排行榜页签：区间内全列排序（综合分 = 0.5×有效性 + 0.5×业绩）、
 * 双标签展示与筛选、勾选带入对比 / 合成。
 *
 * 2026-10-10 筛选能力整改（用户：几百个因子「不知道怎么挑」）：
 * - **列头漏斗**：每列可筛（数值区间 / 文本 / 下拉），阈值按显示单位输入
 *   （年化填 15 = 15%）；回撤按幅度、RankIC 可切「按绝对值」；
 * - **标签单个筛选**：点一个标签就只看它；组内 OR、组间 AND（见 common.matchTagFilter），
 *   行内标签芯片也可直接点；
 * - **筛选栏**：搜索（名/代码）+ 命中计数 + 一键清除，替代原先「只能靠目录分类」的窄路径。
 *
 * 分类限定：左侧目录点 L1/L2 后，这里只排那一类（榜单内的名次/综合分本就是
 * 全库截面口径，分类只是过滤视图）；顶部徽章可一键清除。
 *
 * 市场分层（2026-10）：超额列、口径文案、自选存储键都按市场。
 * 超额列 = CN 存量两列（excess_300/800，键已发布）或非 CN 的**本市场基准表**逐条一列
 * （值走 `excess_by_bench`，名来自 meta.benchmarks）；无基准市场（期货）整段不渲染——
 * 挂两列全「—」的 A 股超额是假话。环境标签口径的基准同理取本市场主基准。
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { ArrowRightLeft, CheckSquare, Combine, Filter, Layers, Loader2, PackagePlus, Search, Square, Star, X } from 'lucide-react';
import type { BenchMeta, CategoryFilter, LeaderboardDedupMeta, LeaderboardRow, ResearchMarket } from '../types/factorResearch';
import { Card, ENV_TAGS, TIME_TAGS, TagChip, fmtNum, fmtPct } from './common';
import {
  COL_FILTERS,
  EMPTY_LEADERBOARD_FILTERS,
  applyLeaderboardFilters,
  countActiveFilters,
} from './leaderboardFilters';
import type { LeaderboardFilters } from './leaderboardFilters';
import { ColumnFilterPopover } from './ColumnFilterPopover';
import type { ColFilterValue } from './ColumnFilterPopover';
import { loadScopedFavs, saveFavs, scopedFavKey, toggleInFavs } from './favorites';

interface Props {
  rows: LeaderboardRow[];
  loading: boolean;
  error: string | null;
  selected: string[];
  tagFilter: string[];
  n: number;
  onNChange: (n: number) => void;
  onToggle: (code: string) => void;
  onToggleTag: (tag: string) => void;
  /** 左侧目录选中的分类限定（null=全部） */
  categoryFilter: CategoryFilter | null;
  onClearCategoryFilter: () => void;
  /** 清除全部标签筛选（页面持有 tagFilter，组件只发请求） */
  onClearTagFilter?: () => void;
  /** 当前数据集（private / classic）：自选收藏按数据集隔离存储 */
  dataset: string;
  /** 本页当前市场：超额列与口径文案按它分派（见文件头） */
  market: ResearchMarket;
  onSendCompare: () => void;
  onSendCompose: () => void;
  onOpenSingle: (code: string) => void;
  meta: Record<string, unknown>;
  /** 去重开关（口径同筛选页：|ρ| ≥ 阈值的同源因子只留榜单更靠前者）；页面持有状态与取数 */
  dedup: boolean;
  /** 去重阈值（|ρ| ≥ 它视为同源）；只在开关打开时生效，改值由页面触发重取数 */
  dedupRho: number;
  onToggleDedup: () => void;
  onDedupRhoChange: (rho: number) => void;
  /** 仅管理员可见：把勾选因子写进训练因子目录草稿。非管理员不传（不渲染）。 */
  onRegisterToTraining?: () => void;
}

type Col = {
  /** 静态列 = LeaderboardRow 字段名；动态超额列 = `bench:{基准代码}`（见 cellValue） */
  key: string;
  label: string;
  width?: string;
  align?: 'left' | 'right';
  fmt?: (v: unknown, row: LeaderboardRow) => string;
  hint?: string;
};

/**
 * 列清单三段拼：基础列（各市场同）→ 超额列（按市场生成）→ 后置列（各市场同）。
 * 超额列见文件头；`CN_EXCESS_COLS` 的键是已发布的存量字段，非 CN 的键来自
 * meta.benchmarks（本市场基准表，无基准市场为空 → 整段不渲染）。
 */
const BASE_COLS: Col[] = [
  { key: 'rank', label: '#', width: 'w-8', align: 'left' },
  // 因子列必须**定宽**。此前它没有宽度，在 `table-layout: auto` 下由内容决定：
  // 私人库每个因子都要渲染 name_cn + code + l1/l2（外加两个可能的徽章），
  // 于是它把剩下来的宽度全部吃掉，后面 9 个数值列被挤成一条缝。
  { key: 'name', label: '因子', width: 'w-[13rem]', align: 'left' },
  { key: 'composite', label: '综合分', width: 'w-14', align: 'right', fmt: (v) => fmtNum(v as number, 3) },
  { key: 'annual_return', label: '年化', width: 'w-14', align: 'right', fmt: (v) => fmtPct(v as number) },
  { key: 'sharpe', label: '夏普', width: 'w-12', align: 'right', fmt: (v) => fmtNum(v as number) },
  {
    key: 'fitness',
    label: 'Fitness',
    width: 'w-16',
    align: 'right',
    hint:
      '世坤 BRAIN 口径：Fitness = IR × √(|Returns| / max(Turnover, 0.125))。' +
      '本工作台为月频：Returns=月均毛收益×12、IR=月均/月标准差×√12、Turnover=月均单边换手÷21。' +
      '五档：≥2.5 卓越｜2–2.5 优秀｜1.5–2 良好｜1–1.5 一般｜<1 需改进。' +
      '月频组合日均换手通常 <12.5%，换手项多数落在地板，Fitness 近似 夏普×√(|年化|/0.125)；不做验收门槛。',
    fmt: (v) => fmtNum(v as number),
  },
  {
    key: 'brain_turnover',
    label: '日均换手',
    width: 'w-16',
    align: 'right',
    hint:
      '月均单边换手 ÷21 的日均折算（与 Fitness 同口径，不是逐日实测）。' +
      '月频组合通常 1–5%/日；<0.125 时 Fitness 换手项落在地板。',
    fmt: (v) => fmtPct(v as number, 2),
  },
  { key: 'max_drawdown', label: '最大回撤', width: 'w-16', align: 'right', fmt: (v) => fmtPct(v as number) },
  { key: 'win_rate', label: '月胜率', width: 'w-14', align: 'right', fmt: (v) => fmtPct(v as number) },
];
const CN_EXCESS_COLS: Col[] = [
  { key: 'excess_300', label: '超额300', width: 'w-16', align: 'right', fmt: (v) => fmtPct(v as number) },
  { key: 'excess_800', label: '超额800', width: 'w-16', align: 'right', fmt: (v) => fmtPct(v as number) },
];
const TAIL_COLS: Col[] = [
  { key: 'ic_mean', label: 'RankIC', width: 'w-14', align: 'right', fmt: (v) => fmtNum(v as number, 3) },
  { key: 'ic_ir', label: 'IC_IR', width: 'w-12', align: 'right', fmt: (v) => fmtNum(v as number) },
  { key: 'median_mv_yi', label: '中位市值(亿)', width: 'w-20', align: 'right', fmt: (v) => fmtNum(v as number, 0) },
];

/** 动态超额列（非 CN）的键前缀：`bench:{基准代码}` */
const BENCH_COL_PREFIX = 'bench:';

/** 排序/展示取值：动态超额列读 excess_by_bench，其余读行字段。 */
const cellValue = (r: LeaderboardRow, key: string): number | null | undefined => {
  if (key.startsWith(BENCH_COL_PREFIX)) {
    return r.excess_by_bench?.[key.slice(BENCH_COL_PREFIX.length)] ?? null;
  }
  return r[key as keyof LeaderboardRow] as number | null | undefined;
};

/** 排行榜自选的键前缀（与因子报告左栏的收藏是两套集合，互不串；
 *  市场/数据集隔离与旧键迁移口径见 favorites.loadScopedFavs）。 */
const FAVS_PREFIX = 'qm:factor-research:lb-favs';

/**
 * 去重阈值可选档位（|ρ| ≥ 档位视为同源）。默认档 0.9 与筛选页口径一致
 * （见 FactorResearchPage 的 LEADERBOARD_DEDUP_RHO_DEFAULT）；后端接受任意
 * >0 的值，这里只给常用档，避免手填出 0.999 之类把榜单剔成个位数的怪口径。
 */
export const DEDUP_RHO_OPTIONS = [0.8, 0.85, 0.9, 0.95] as const;

/** 列 key → 人话标签（浮层标题用；mv_style / industry 不在列清单里，动态超额列由列自带的 label 走） */
const LABELS: Record<string, string> = {
  ...Object.fromEntries([...BASE_COLS, ...CN_EXCESS_COLS, ...TAIL_COLS].map((c) => [String(c.key), c.label])),
  mv_style: '市值风格',
  industry: '前三行业',
};

/** 标签开关（组内 OR / 组间 AND 由 common.matchTagFilter 定义）；count = 当前其他条件下命中数 */
const TagToggle: React.FC<{ tag: string; count: number; on: boolean; onClick: () => void }> = ({ tag, count, on, onClick }) => (
  <button
    onClick={onClick}
    aria-pressed={on}
    title={on ? `取消筛选：${tag}` : `只看「${tag}」的因子（当前其他条件下命中 ${count} 个）`}
    className={`inline-flex items-center gap-0.5 rounded-full transition-all ${
      on ? 'ring-2 ring-indigo-300' : 'opacity-75 hover:opacity-100'
    }`}
  >
    <TagChip tag={tag} small />
    <span className={`font-mono text-[9px] ${on ? 'text-indigo-500 font-bold' : 'text-slate-400'}`}>{count}</span>
  </button>
);

export const LeaderboardTab: React.FC<Props> = ({
  rows, loading, error, selected, tagFilter, n, onNChange, onToggle, onToggleTag,
  categoryFilter, onClearCategoryFilter, onClearTagFilter, dataset, market,
  onSendCompare, onSendCompose, onOpenSingle, meta, dedup, dedupRho, onToggleDedup, onDedupRhoChange,
  onRegisterToTraining,
}) => {
  /** 期货无市值：同列展示「持仓名义规模」，风格档与筛选选项随之改口径 */
  const isFutures = market === 'FUTURES';
  const dedupMeta = meta.dedup as LeaderboardDedupMeta | undefined;
  const dedupDropped = dedupMeta?.applied ? dedupMeta.dropped : undefined;
  const [sortKey, setSortKey] = useState<string>('composite');
  const [asc, setAsc] = useState(false);
  // 排行榜一次返回全库（4000+ 行）；DOM 全量渲染会把浏览器拖死。滚动到接近
  // 底部时追加 100 行（滚动加载，不是分页；排序/筛选仍是全库口径）。
  const [visibleCount, setVisibleCount] = useState(100);
  const tableScrollRef = useRef<HTMLDivElement | null>(null);
  const [filters, setFilters] = useState<LeaderboardFilters>(EMPTY_LEADERBOARD_FILTERS);
  const [filterOpen, setFilterOpen] = useState<{ key: string; x: number; y: number } | null>(null);
  const [favsOnly, setFavsOnly] = useState(false);
  // 自选按市场 × 数据集隔离：切换任一维时同步换库（render 期调整派生状态的官方模式）
  const favsKey = scopedFavKey(FAVS_PREFIX, market, dataset);
  const [favs, setFavs] = useState<string[]>(() => loadScopedFavs(FAVS_PREFIX, market, dataset));
  const [favsKeyState, setFavsKeyState] = useState(favsKey);
  if (favsKeyState !== favsKey) {
    setFavsKeyState(favsKey);
    setFavs(loadScopedFavs(FAVS_PREFIX, market, dataset));
  }
  const toggleFav = (code: string) => {
    const next = toggleInFavs(favs, code);
    setFavs(next);
    saveFavs(favsKey, next);
  };

  /** 本市场基准清单（meta 下发；CN 的列不读它，走存量键） */
  const benchList = useMemo(() => (meta.benchmarks as BenchMeta[] | undefined) ?? [], [meta]);
  /** 期货的规模风格档位与股票市值风格不同，筛选下拉必须跟着换 */
  const colFilters = useMemo(
    () =>
      isFutures
        ? {
            ...COL_FILTERS,
            mv_style: {
              ...COL_FILTERS.mv_style,
              options: ['大规模', '中规模', '小规模'],
            },
          }
        : COL_FILTERS,
    [isFutures],
  );
  /** 环境标签口径里的基准名（后端 env_tags 取本市场主基准）：CN 存量=沪深300；无基准市场=null */
  const benchPrimaryName = market === 'CN' ? '沪深300' : (benchList[0]?.name ?? null);
  /** 股票池事实：私人库构建器把它写进 factors.json 的 meta.universe（CN=ST/退市口径，
   *  非 CN 明说无该口径）。拿不到时非 CN 不编口径；CN 回退存量文案。 */
  const universeNote = useMemo(() => {
    const u = meta.universe;
    if (market !== 'CN') {
      return typeof u === 'string' && u ? `股票池：${u}` : '股票池为该市场因子面板内的标的';
    }
    return '股票池为全 A 非 ST/退市、前复权价';
  }, [meta, market]);
  /** 超额列：CN 存量两列；非 CN 逐基准一列；无基准市场为空 → 不渲染（见文件头） */
  const excessCols = useMemo<Col[]>(() => {
    if (market === 'CN') return CN_EXCESS_COLS;
    return benchList.map((b) => ({
      key: `${BENCH_COL_PREFIX}${b.code}`,
      label: `超额${b.name}`,
      width: 'w-24',
      align: 'right' as const,
      fmt: (v: unknown) => fmtPct(v as number),
    }));
  }, [market, benchList]);
  const tailCols = useMemo<Col[]>(
    () =>
      TAIL_COLS.map((c) => {
        if (c.key !== 'median_mv_yi') return c;
        return {
          ...c,
          label: isFutures ? '中位规模(亿)' : '中位市值(亿)',
          hint: isFutures
            ? '持仓名义规模 = 收盘价 × 合约乘数 × 持仓量（20 日均值）；无持仓数据的外盘/现货退 20 日成交额'
            : '最新截面 Top-N 持仓的中位总市值（本币亿元）',
          fmt: (v) => fmtNum(v as number, isFutures ? 2 : market === 'CN' ? 0 : 1),
        };
      }),
    [isFutures, market],
  );
  const cols = useMemo(
    () => [...BASE_COLS, ...excessCols, ...tailCols],
    [excessCols, tailCols],
  );

  const view = useMemo(() => {
    const scoped = favsOnly ? rows.filter((r) => favs.includes(r.code)) : rows;
    const filtered = applyLeaderboardFilters(scoped, filters, tagFilter, categoryFilter);
    const sorted = [...filtered];
    sorted.sort((a, b) => {
      if (sortKey === 'name') {
        return asc ? a.name_cn.localeCompare(b.name_cn) : b.name_cn.localeCompare(a.name_cn);
      }
      const av = cellValue(a, sortKey);
      const bv = cellValue(b, sortKey);
      const na = av === null || av === undefined || Number.isNaN(av) ? -Infinity : Number(av);
      const nb = bv === null || bv === undefined || Number.isNaN(bv) ? -Infinity : Number(bv);
      return asc ? na - nb : nb - na;
    });
    return sorted;
  }, [rows, sortKey, asc, tagFilter, categoryFilter, filters, favsOnly, favs]);

  const visibleRows = view.slice(0, visibleCount);
  // 筛选/排序/切库后重新从 100 行开始
  useEffect(() => {
    setVisibleCount(100);
  }, [rows, filters, tagFilter, categoryFilter, sortKey, asc, favsOnly]);
  const loadMore = () => setVisibleCount((n) => Math.min(n + 100, view.length));
  const onTableScroll = (e: React.UIEvent<HTMLDivElement>) => {
    if (filterOpen) setFilterOpen(null);
    const el = e.currentTarget;
    if (
      visibleCount < view.length &&
      el.scrollTop + el.clientHeight >= el.scrollHeight - 160
    ) {
      loadMore();
    }
  };

  /** 每个标签的命中数：在「除标签外」的当前筛选下，该标签能捞到多少行 */
  const tagCounts = useMemo(() => {
    const scoped = favsOnly ? rows.filter((r) => favs.includes(r.code)) : rows;
    const base = applyLeaderboardFilters(scoped, filters, [], categoryFilter);
    const counts: Record<string, number> = {};
    for (const t of [...ENV_TAGS, ...TIME_TAGS]) {
      counts[t] = base.filter((r) => r.env_tag === t || r.time_tag === t).length;
    }
    return counts;
  }, [rows, filters, categoryFilter, favsOnly, favs]);

  const range = meta?.range as { start?: string; end?: string; n_months?: number } | undefined;

  const clickSort = (key: string) => {
    if (key === sortKey) {
      setAsc(!asc);
    } else {
      setSortKey(key);
      setAsc(key === 'max_drawdown'); // 回撤默认升序（最抗跌在前）
    }
  };

  const colActive = (key: string): boolean => {
    const cfg = colFilters[key];
    if (!cfg) return false;
    if (cfg.kind === 'text') return (key === 'industry' ? filters.industry : filters.name).trim() !== '';
    if (cfg.kind === 'select') return filters.mvStyle !== '';
    const f = filters.numeric[key];
    return !!f && (f.min !== undefined || f.max !== undefined);
  };

  const openFilter = (e: React.MouseEvent<HTMLButtonElement>, key: string) => {
    e.stopPropagation();
    if (filterOpen?.key === key) {
      setFilterOpen(null);
      return;
    }
    const r = e.currentTarget.getBoundingClientRect();
    setFilterOpen({ key, x: r.left, y: r.bottom + 4 });
  };

  const valueFor = (key: string): ColFilterValue => {
    const cfg = colFilters[key];
    if (cfg.kind === 'text') return { kind: 'text', text: key === 'industry' ? filters.industry : filters.name };
    if (cfg.kind === 'select') return { kind: 'select', value: filters.mvStyle };
    return { kind: 'range', filter: filters.numeric[key] || {} };
  };

  const applyValue = (prev: LeaderboardFilters, key: string, v: ColFilterValue): LeaderboardFilters => {
    if (v.kind === 'text') {
      return key === 'industry' ? { ...prev, industry: v.text } : { ...prev, name: v.text };
    }
    if (v.kind === 'select') return { ...prev, mvStyle: v.value };
    return { ...prev, numeric: { ...prev.numeric, [key]: v.filter } };
  };

  const activeCount =
    countActiveFilters(filters) + tagFilter.length + (categoryFilter ? 1 : 0) + (favsOnly ? 1 : 0);
  const clearAll = () => {
    setFilters(EMPTY_LEADERBOARD_FILTERS);
    setFilterOpen(null);
    setFavsOnly(false);
    if (tagFilter.length && onClearTagFilter) onClearTagFilter();
    if (categoryFilter) onClearCategoryFilter();
  };

  const tabFiltered = countActiveFilters(filters) > 0 || tagFilter.length > 0;
  const emptyHint =
    favsOnly && favs.length === 0
      ? '还没有收藏因子——点每行最前面的 ★ 收藏，这里就会显示它们'
      : categoryFilter && !tabFiltered
        ? '该分类下没有因子——点上方「分类」徽章清除限定'
        : '没有符合当前筛选的因子——点「清除筛选」回到全量';

  /** 表头单元格：点文字排序 + 漏斗筛选（无配置的列只有排序）。
   *  label 缺省查 LABELS；动态超额列的标签不在表里，由列自带传入。
   *  hint 给列头补口径说明（悬停可见）。 */
  const headCell = (key: string, width: string, align: 'left' | 'right', sortable = true, label?: string, hint?: string) => {
    const cfg = colFilters[key];
    const active = colActive(key);
    const text = label ?? LABELS[key];
    return (
      <th key={key} className={`group/th py-1 ${width} ${align === 'right' ? 'text-right' : 'text-left'}`}>
        <div className={`flex items-center gap-0.5 ${align === 'right' ? 'justify-end' : ''}`}>
          {sortable ? (
            <button onClick={() => clickSort(key)} title={hint || '点击排序'} className="hover:text-slate-600">
              {text}
              {sortKey === key ? (
                <span className="ml-0.5 text-indigo-500">{asc ? '↑' : '↓'}</span>
              ) : (
                <span className="ml-0.5 text-slate-200">↕</span>
              )}
            </button>
          ) : (
            <span>{text}</span>
          )}
          {cfg && (
            <button
              data-lb-funnel
              onClick={(e) => openFilter(e, key)}
              aria-label={`筛选 ${text}`}
              title={`筛选「${text}」`}
              className={
                active
                  ? 'text-indigo-500'
                  : 'text-slate-300 opacity-0 group-hover/th:opacity-100 focus-visible:opacity-100 hover:text-indigo-400'
              }
            >
              <Filter className="w-2.5 h-2.5" />
            </button>
          )}
        </div>
      </th>
    );
  };

  return (
    <div className="flex-1 min-w-0 min-h-0 flex flex-col gap-1.5">
      {/* 工具条 */}
      <div className="shrink-0 flex items-center gap-2 flex-wrap">
        <span className="flex items-center gap-1">
          <span className="text-[10px] font-bold text-slate-400">持仓数</span>
          <input
            type="number"
            min={1}
            max={100}
            value={n}
            onChange={(e) => onNChange(Math.max(1, Math.min(100, Number(e.target.value) || 30)))}
            className="w-14 rounded-lg border border-slate-200 px-1.5 py-0.5 text-[11px] font-mono text-right"
          />
          {[10, 30, 50].map((x) => (
            <button
              key={x}
              onClick={() => onNChange(x)}
              className={`rounded-full border px-2 py-0.5 text-[10px] font-bold ${
                n === x ? 'border-blue-200 bg-blue-50 text-blue-600' : 'border-slate-200 text-slate-500 hover:bg-slate-50'
              }`}
            >
              {x}
            </button>
          ))}
        </span>
        <span className="text-[10px] text-slate-300">|</span>
        <span className="text-[11px] font-bold text-slate-400">
          {range ? `${range.start} ~ ${range.end} · ${range.n_months} 个月末` : ''}
        </span>
        <div className="flex-1" />
        <button
          onClick={onSendCompare}
          disabled={selected.length < 2}
          className="flex items-center gap-1.5 rounded-full border border-blue-200 bg-blue-50 px-3 py-1 text-[11px] font-bold text-blue-600 hover:bg-blue-100 disabled:opacity-40 disabled:cursor-not-allowed"
        >
          <ArrowRightLeft className="w-3 h-3" />
          带入对比（{selected.length}）
        </button>
        <button
          onClick={onSendCompose}
          disabled={selected.length < 1}
          className="flex items-center gap-1.5 rounded-full border border-violet-200 bg-violet-50 px-3 py-1 text-[11px] font-bold text-violet-600 hover:bg-violet-100 disabled:opacity-40 disabled:cursor-not-allowed"
        >
          <Layers className="w-3 h-3" />
          带入合成（{selected.length}）
        </button>
        {onRegisterToTraining && (
          <button
            onClick={onRegisterToTraining}
            disabled={selected.length < 1}
            title="把勾选的因子写进训练因子目录草稿（只写草稿，需在训练数据集页发布后模型才会用上）"
            className="flex items-center gap-1.5 rounded-full bg-slate-900 px-3 py-1 text-[11px] font-bold text-white hover:bg-slate-700 disabled:opacity-40 disabled:cursor-not-allowed"
          >
            <PackagePlus className="w-3 h-3" />
            注册到训练目录（{selected.length}）
          </button>
        )}
      </div>

      {/* 筛选栏：搜索 + 自选 + 分类徽章 + 标签（环境/时效两组）+ 计数与清除 */}
      <div className="shrink-0 rounded-xl border border-slate-200/80 bg-white px-2 py-1 flex items-center gap-1.5 flex-wrap">
        <div className="relative shrink-0">
          <Search className="w-3 h-3 text-slate-400 absolute left-2 top-1/2 -translate-y-1/2" />
          <input
            data-testid="lb-search"
            value={filters.name}
            onChange={(e) => setFilters((prev) => ({ ...prev, name: e.target.value }))}
            placeholder="搜索因子名 / 代码…"
            className="w-36 rounded-lg border border-slate-200 bg-slate-50/70 pl-7 pr-2 py-0.5 text-[11px] outline-none focus:border-indigo-300 focus:bg-white"
          />
        </div>
        <button
          data-testid="lb-favs-only"
          onClick={() => setFavsOnly(!favsOnly)}
          aria-pressed={favsOnly}
          title={favsOnly ? '取消：显示全部因子' : '只看收藏的因子（点每行最前面的 ★ 收藏）'}
          className={`flex items-center gap-0.5 rounded-full border px-2 py-0.5 text-[10px] font-bold transition-colors ${
            favsOnly
              ? 'border-amber-300 bg-amber-50 text-amber-600'
              : 'border-slate-200 text-slate-500 hover:border-amber-200 hover:text-amber-500'
          }`}
        >
          <Star className="w-2.5 h-2.5" fill={favsOnly ? 'currentColor' : 'none'} />
          自选 {favs.length}
        </button>
        <button
          data-testid="lb-dedup"
          onClick={onToggleDedup}
          aria-pressed={dedup}
          title={
            dedup
              ? `取消去重：恢复全量榜单（当前已剔除同源重复因子并重新排名${dedupDropped != null ? `，剔除 ${dedupDropped} 个` : ''}）`
              : `去重（与筛选页同口径）：|ρ| ≥ ${dedupRho} 的同源因子只保留榜单更靠前的一个，剔除后重新排名`
          }
          className={`flex items-center gap-0.5 rounded-full border px-2 py-0.5 text-[10px] font-bold transition-colors ${
            dedup
              ? 'border-sky-300 bg-sky-50 text-sky-600'
              : 'border-slate-200 text-slate-500 hover:border-sky-200 hover:text-sky-500'
          }`}
        >
          <Combine className="w-2.5 h-2.5" />
          去重 |ρ|≥{dedupRho}
          {dedup && dedupDropped != null && ` · 剔除 ${dedupDropped}`}
        </button>
        {/* 阈值只在开启后出现：关着的时候调它没有意义，摆在筛选栏里反而多一枚噪音 */}
        {dedup && (
          <select
            data-testid="lb-dedup-rho"
            value={dedupRho}
            onChange={(e) => onDedupRhoChange(Number(e.target.value))}
            title="去重阈值：|ρ| ≥ 阈值的同源因子只保留榜单更靠前的一个（换档后按新口径重新取数）"
            className="rounded-full border border-sky-200 bg-sky-50/60 px-1.5 py-0.5 text-[10px] font-bold text-sky-600 outline-none hover:border-sky-300"
          >
            {DEDUP_RHO_OPTIONS.map((v) => (
              <option key={v} value={v}>
                |ρ|≥{v}
              </option>
            ))}
          </select>
        )}
        {categoryFilter && (
          <button
            onClick={onClearCategoryFilter}
            title="清除分类限定（回到全部因子）"
            className="flex items-center gap-1 rounded-full border border-blue-200 bg-blue-50 px-2 py-0.5 text-[10px] font-bold text-blue-600 hover:bg-blue-100"
          >
            分类：{categoryFilter.l1}
            {categoryFilter.category
              ? ` / ${categoryFilter.categoryLabel || categoryFilter.category}`
              : categoryFilter.l2
                ? ` / ${categoryFilter.l2}`
                : ''}
            <X className="w-2.5 h-2.5" />
          </button>
        )}
        <span className="h-3.5 w-px bg-slate-200" />
        <span className="text-[10px] font-bold text-slate-400">环境</span>
        {ENV_TAGS.map((t) => (
          <TagToggle key={t} tag={t} count={tagCounts[t] ?? 0} on={tagFilter.includes(t)} onClick={() => onToggleTag(t)} />
        ))}
        <span className="h-3.5 w-px bg-slate-200" />
        <span className="text-[10px] font-bold text-slate-400">时效</span>
        {TIME_TAGS.map((t) => (
          <TagToggle key={t} tag={t} count={tagCounts[t] ?? 0} on={tagFilter.includes(t)} onClick={() => onToggleTag(t)} />
        ))}
        <div className="flex-1" />
        <span className="font-mono text-[10px] text-slate-500">{`命中 ${view.length} / ${rows.length}`}</span>
        {activeCount > 0 && (
          <button
            data-testid="lb-clear-filters"
            onClick={clearAll}
            className="flex items-center gap-0.5 rounded-full border border-slate-200 px-2 py-0.5 text-[10px] font-bold text-slate-500 hover:border-indigo-200 hover:text-indigo-600"
          >
            <X className="w-2.5 h-2.5" />
            清除筛选（{activeCount}）
          </button>
        )}
      </div>

      {/* 说明 */}
      <details className="shrink-0 rounded-xl border border-slate-200/80 bg-white px-3 py-1.5 text-[10px] text-slate-500">
        <summary className="cursor-pointer font-bold text-slate-600 select-none">
          综合分与标签口径（点击展开）
        </summary>
        <div className="mt-1.5 leading-relaxed space-y-1">
          <p>
            所有因子按综合得分排名。综合分 = 因子有效性(50%) + 实战业绩(50%)：分项指标在**全因子截面**标准化
            (z-score) 后加权，方向已统一（数值越大越好）。有效性 = RankIC 均值与 IC_IR；业绩 = 年化 / 夏普 /
            −最大回撤 / 月度胜率。业绩口径：top-N 等权（持仓数可切换）、月末调仓、0.2% 双边成本（按换手计）；
            区间选择会整体重算。{isFutures ? '中位规模 / 规模风格与前三板块' : '中位市值 / 市值风格与前三行业'}按最新截面的 Top-N 持仓统计
            （{isFutures
              ? '期货无市值：规模 = 收盘价 × 合约乘数 × 持仓量（20 日均值），无持仓数据的外盘/现货退 20 日成交额；规模风格阈值：大规模≥500亿 · 中规模100-500亿 · 小规模<100亿'
              : `市值风格阈值：大盘≥500亿 · 中盘100-500亿 · 小盘<100亿${market === 'CN' ? '' : '，单位随该市场估值快照（HK 港元 / US 美元）'}`}；
            个别标的缺数据时该行显示「—」，不代填）。{universeNote}。
          </p>
          <p>
            <b>Fitness</b>（世坤 BRAIN 口径，单列不并入综合分）= IR × √(|Returns| / max(Turnover, 0.125))；
            月频工作台按日频口径折算：Returns=月均毛收益×12、IR=月均/月标准差×√12、Turnover=月均单边换手÷21。
            五档：≥2.5 卓越 · 2–2.5 优秀 · 1.5–2 良好 · 1–1.5 一般 · &lt;1 需改进（悬停单元格看分级与三个输入）。
            ⚠️ 月频组合日均换手通常低于 12.5% 地板，换手项多数不参与区分，Fitness 近似 夏普×√(|年化|/0.125)；
            它是**粗筛分**，样本不足 6 个月不计算，做过参数搜索的因子仍须补 DSR/PBO。
          </p>
          <p>
            <b>时间窗</b>：主库 2016-07 起（行情/ST PIT 自 2016-01，股票池 120 日预热 →
            2016 上半年为空窗）。时代档：2016–2019 / 2020–2024 / 2025–今。
            私有因子方向只在校准窗 <b>2020-01 ~ 2024-12</b> 冻结，2016–2019 是独立的
            样本外窗口；出现「退市覆盖缺口」徽章时该窗口只能做研究，不得作为验收依据
            （逐月缺口见 coverage.json）。
          </p>
          <p>
            标签（每个因子 2 个，按当前区间自动判定，基准 top-30）：
            {benchPrimaryName ? (
              <>市场环境——{benchPrimaryName} 滚动 3 月涨跌 &gt;+5% 记牛、&lt;−5% 记熊、其余震荡，
              因子在三环境的月均超额（组合−{benchPrimaryName}）在因子间 z-score，取最高者 → 牛市进攻型 / 熊市防御型 / 震荡占优型，
              三项 z 均 &lt; 0.5 → 全天候型；</>
            ) : (
              <>市场环境——本市场没有指数基准（基准表为空），环境标签恒为「全天候型」；</>
            )}
            时效——近 12 月 RankIC 均值与区间全样本之差：&gt;+0.012 近期转强、
            &lt;−0.012 近期失效、两者 |RankIC| 都 &lt; 0.01 持续低效、其余长期稳定型。
            环境标签为**因子报告口径**（离线按当前区间计算）；与平台 regime 时间线（20 日量价三态）是两套口径，
            不并入、不可互比。
          </p>
          <p>
            <b>筛选</b>：点列头漏斗按列筛（阈值按显示单位填——年化填 15 表示 15%；回撤按幅度；
            RankIC 可勾「按绝对值」找强因子，正反不限）；上方搜索框 = 因子名/代码包含。
            <b>标签</b>：点一个只看它；同组多选取并集（环境内 / 时效内），两组同时选取得交集。
            点行内标签、{isFutures ? '规模' : '市值'}风格芯片同样能直接筛。
            <b>自选</b>：行首 ★ 收藏（按数据集记住），「自选 N」一键只看收藏。
            <b>去重</b>：一键剔同源（|ρ| ≥ 阈值，默认 0.9、可切 0.8/0.85/0.9/0.95，逐月截面 Spearman
            均值口径，与筛选页一致）——
            成对的重复因子只留榜单更靠前的一个，其余不再显示、名次重新连续编号（综合分不重算）。
            <b>排序</b>：点列头文字（如「最大回撤」看最抗跌、「年化」看最赚钱）。
            点左侧目录的分类名（L1/L2）= 只看该类，再点一次或点「分类」徽章取消；
            勾选因子后一键带入对比 / 合成
            {/* 只在实际有入口时提这句：经典因子库不提供注册（后端会逐条跳过），
                写死这句话会把用户指向一个刷不出来的「刷新字段」流程。 */}
            {onRegisterToTraining && '；管理员还可「注册到训练目录」，把勾选的因子写进训练特征库的草稿'}。
          </p>
        </div>
      </details>

      {/* 表格 */}
      <Card
        title={`因子排行榜（${view.length}${activeCount > 0 ? ` / 全部 ${rows.length}` : ''}）`}
        className="flex-1 min-w-0"
        extra={
          loading && rows.length ? (
            <span className="flex items-center gap-1 text-[10px] font-bold text-indigo-500">
              <Loader2 className="w-3 h-3 animate-spin" /> 重算中…
            </span>
          ) : (
            <span className="text-[10px] text-slate-400">点击行看单因子 · 点列头排序 · 漏斗按列筛选</span>
          )
        }
      >
        {error ? (
          <div className="h-full flex items-center justify-center text-xs text-rose-500">{error}</div>
        ) : loading && rows.length === 0 ? (
          // 首次进入要现算全库综合分（私人库 2000+ 因子需数秒）：给可读的进度提示，
          // 而不是一块无字灰屏。已有数据的重算不落到这里（表格变暗 + 「重算中」）。
          <div className="h-full flex flex-col items-center justify-center gap-3">
            <Loader2 className="w-5 h-5 animate-spin text-indigo-400" />
            <div className="text-xs text-slate-400">正在加载因子数据…</div>
            <div className="text-[10px] text-slate-300">
              首次进入需要数秒（私人因子库 2000+ 因子现算综合分与标签）
            </div>
          </div>
        ) : (
          <div className="h-full flex flex-col min-h-0">
            <div
              ref={tableScrollRef}
              data-testid="leaderboard-scroll"
              className={`flex-1 min-h-0 min-w-0 overflow-auto custom-scrollbar ${loading ? 'opacity-60 pointer-events-none' : ''}`}
              onScroll={onTableScroll}
            >
              <table className="w-full min-w-[1500px] text-[11px]">
              <thead className="sticky top-0 z-10 bg-white/95 backdrop-blur-sm shadow-[0_1px_0_0_#e2e8f0]">
                <tr className="text-slate-400 font-bold">
                  <th className="w-6 py-1" aria-label="自选"></th>
                  <th className="text-left py-1 pl-1 w-8"></th>
                  {cols.map((c) => headCell(c.key, c.width || '', c.align || 'left', true, c.label, c.hint))}
                  {headCell('mv_style', 'w-16', 'right', false, isFutures ? '规模风格' : '市值风格')}
                  <th className="text-left py-1 pl-1">标签</th>
                  {headCell('industry', '', 'left', false, isFutures ? '前三板块' : '前三行业')}
                </tr>
              </thead>
              <tbody>
                {view.length === 0 && (
                  <tr>
                    <td colSpan={cols.length + 5} className="py-6 text-center text-[11px] text-slate-400">
                      {emptyHint}
                    </td>
                  </tr>
                )}
                {visibleRows.map((r) => {
                  const isSel = selected.includes(r.code);
                  const isFav = favs.includes(r.code);
                  return (
                    <tr
                      key={r.code}
                      className={`group border-t border-slate-100 cursor-pointer transition-colors ${
                        isSel ? 'bg-indigo-50/60' : 'even:bg-slate-50/40 hover:bg-slate-100/50'
                      }`}
                      onClick={() => onOpenSingle(r.code)}
                    >
                      <td className="py-1 pl-1.5 w-6">
                        <button
                          data-testid={`lb-fav-${r.code}`}
                          onClick={(e) => { e.stopPropagation(); toggleFav(r.code); }}
                          aria-label={isFav ? `取消收藏 ${r.name_cn}` : `收藏 ${r.name_cn}`}
                          title={isFav ? '取消收藏' : '收藏（可用「只看自选」收窄）'}
                          className={`transition-colors ${
                            isFav
                              ? 'text-amber-400 hover:text-amber-500'
                              : 'text-slate-300 opacity-0 group-hover:opacity-100 focus-visible:opacity-100 hover:text-amber-400'
                          }`}
                        >
                          <Star className="w-3 h-3" fill={isFav ? 'currentColor' : 'none'} />
                        </button>
                      </td>
                      <td className="py-1 pl-1" onClick={(e) => { e.stopPropagation(); onToggle(r.code); }}>
                        {isSel ? <CheckSquare className="w-3.5 h-3.5 text-blue-600" /> : <Square className="w-3.5 h-3.5 text-slate-300" />}
                      </td>
                      <td className={`py-1 font-mono ${r.rank <= 3 ? 'text-amber-600 font-bold' : 'text-slate-400'}`}>{r.rank}</td>
                      <td className="py-1 w-[13rem] max-w-[13rem]">
                        {/* flex-wrap：正常一行放得下；带徽章的少数行让徽章折到第二行，
                            而不是把徽章裁掉（它们是数据质量告警，被裁等于没告警）。 */}
                        <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 min-w-0">
                          {/* data-testid：e2e 探针的行点击落点。收藏星/勾选/标签格
                              都 stopPropagation，点它们**不会**进单因子分析 —— 探针
                              必须点这枚不拦截冒泡的名字格（冒泡到 tr 的 onOpenSingle）。 */}
                          <span
                            data-testid={`lb-name-${r.code}`}
                            className="font-bold text-slate-700 max-w-[7rem] truncate"
                            title={r.name_cn}
                          >
                            {r.name_cn}
                          </span>
                          {/* 私人因子库 2754/2754 的 name_cn 与 code 是**同一个字符串**（实测），
                              两个都印等于把同一串字符排两遍并挤掉后面的数值列；只有经典库
                              （82/82 两者不同、name_cn 是「动量」这类中文名）才需要并列显示。 */}
                          {r.code !== r.name_cn && (
                            <span className="shrink-0 font-mono text-[10px] text-slate-400" title={r.code}>
                              {r.code}
                            </span>
                          )}
                          {/* 分类标签：旧版是 9px 浅灰「Al / l2」，几乎看不见；改成可见芯片，
                              悬停给完整 l1/l2。私人库用语义类别，经典库回退 l2。 */}
                          <span
                            className="shrink-0 rounded-full bg-slate-100 px-1.5 py-[1px] text-[9px] font-bold text-slate-500"
                            title={`${r.l1} / ${r.l2}`}
                          >
                            {r.category_name || r.l2}
                          </span>
                          {r.insufficient && (
                            <span className="shrink-0 rounded-full bg-amber-50 border border-amber-100 px-1.5 py-[1px] text-[9px] font-bold text-amber-600">
                              数据不足（{r.n_months ?? 0} 月）
                            </span>
                          )}
                          {r.suspicious && (
                            <span
                              className="shrink-0 rounded-full bg-orange-50 border border-orange-100 px-1.5 py-[1px] text-[9px] font-bold text-orange-600"
                              title="|IC|>0.3 或 |ICIR|>5，超出真实因子的物理上限，疑似未来函数（数据质量问题，已沉底不参与正常排序）"
                            >
                              疑似未来函数
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="py-1 text-right font-mono font-bold text-indigo-600">{fmtNum(r.composite, 3)}</td>
                      <td className={`py-1 text-right font-mono font-bold ${(r.annual_return || 0) >= 0 ? 'text-rose-600' : 'text-emerald-600'}`}>
                        {fmtPct(r.annual_return)}
                      </td>
                      <td className="py-1 text-right font-mono text-slate-600">{fmtNum(r.sharpe)}</td>
                      <td
                        className={`py-1 text-right font-mono ${
                          r.fitness == null ? 'text-slate-300' : r.fitness >= 0 ? 'text-rose-600' : 'text-emerald-600'
                        }`}
                        title={
                          r.fitness == null
                            ? '样本不足 6 个月或序列退化，Fitness 不可计算'
                            : `${r.fitness_grade ?? ''}｜可对账输入：毛 IR ${fmtNum(r.brain_ir)} · 简单年化毛收益 ${fmtPct(r.brain_returns)} · 日均单边换手 ${fmtPct(r.brain_turnover, 2)}`
                        }
                      >
                        {fmtNum(r.fitness)}
                      </td>
                      <td
                        className={`py-1 text-right font-mono ${r.brain_turnover == null ? 'text-slate-300' : 'text-slate-600'}`}
                        title={
                          r.brain_turnover == null
                            ? '样本不足 6 个月或序列退化，换手不可计算'
                            : `月均单边换手 ÷21 的日均折算；Fitness 口径，非逐日实测`
                        }
                      >
                        {fmtPct(r.brain_turnover, 2)}
                      </td>
                      <td className="py-1 text-right font-mono text-slate-500">{fmtPct(r.max_drawdown)}</td>
                      <td className="py-1 text-right font-mono text-slate-500">{fmtPct(r.win_rate)}</td>
                      {/* 超额列按市场渲染（CN 两列 / 非 CN 逐基准一列 / 无基准市场无此段） */}
                      {excessCols.map((ec) => {
                        const v = cellValue(r, ec.key);
                        return (
                          <td key={ec.key} className={`py-1 text-right font-mono ${(v || 0) >= 0 ? 'text-rose-600' : 'text-emerald-600'}`}>
                            {fmtPct(v)}
                          </td>
                        );
                      })}
                      <td className={`py-1 text-right font-mono ${(r.ic_mean || 0) >= 0 ? 'text-rose-600' : 'text-emerald-600'}`}>
                        {fmtNum(r.ic_mean, 3)}
                      </td>
                      <td className="py-1 text-right font-mono text-slate-500">{fmtNum(r.ic_ir)}</td>
                      <td className="py-1 text-right font-mono text-slate-600">
                        {fmtNum(r.median_mv_yi, isFutures ? 2 : market === 'CN' ? 0 : 1)}
                      </td>
                      <td className="py-1 text-right">
                        {r.mv_style ? (
                          <button
                            onClick={(e) => {
                              e.stopPropagation();
                              setFilters((prev) => ({ ...prev, mvStyle: prev.mvStyle === r.mv_style ? '' : (r.mv_style as string) }));
                            }}
                            title={filters.mvStyle === r.mv_style ? `取消该${isFutures ? '规模' : '市值'}风格筛选` : `只看「${r.mv_style}」的因子`}
                            className={`rounded-full border px-1.5 py-[1px] text-[9px] font-bold transition-colors ${
                              filters.mvStyle === r.mv_style
                                ? 'border-indigo-200 bg-indigo-50 text-indigo-600'
                                : 'border-slate-200 bg-slate-50 text-slate-500 hover:border-indigo-200 hover:text-indigo-500'
                            }`}
                          >
                            {r.mv_style}
                          </button>
                        ) : (
                          <span className="text-slate-300">—</span>
                        )}
                      </td>
                      <td className="py-1 pl-1">
                        <span className="flex items-center gap-1">
                          {r.env_tag && (
                            <button
                              onClick={(e) => { e.stopPropagation(); onToggleTag(r.env_tag); }}
                              title={tagFilter.includes(r.env_tag) ? `取消筛选：${r.env_tag}` : `只看「${r.env_tag}」的因子`}
                              className="transition-transform hover:scale-105"
                            >
                              <TagChip tag={r.env_tag} small />
                            </button>
                          )}
                          {r.time_tag && (
                            <button
                              onClick={(e) => { e.stopPropagation(); onToggleTag(r.time_tag); }}
                              title={tagFilter.includes(r.time_tag) ? `取消筛选：${r.time_tag}` : `只看「${r.time_tag}」的因子`}
                              className="transition-transform hover:scale-105"
                            >
                              <TagChip tag={r.time_tag} small />
                            </button>
                          )}
                        </span>
                      </td>
                      <td className="py-1 pl-1 text-[10px] text-slate-500 whitespace-nowrap">
                        {(r.top_industries || []).map((x) => `${x.name} ${x.count}`).join('、') || '—'}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
              </table>
            </div>
            {view.length > 0 && (
              <div className="shrink-0 flex items-center justify-end gap-2 border-t border-slate-100 pt-1 text-[10px] text-slate-500">
                <span className="font-mono">
                  已显示 {Math.min(visibleCount, view.length)} / {view.length} 个
                </span>
                {visibleCount < view.length ? (
                  <button
                    onClick={loadMore}
                    className="rounded-lg border border-slate-200 bg-white px-1.5 py-0.5 font-bold text-slate-600 hover:bg-slate-50"
                  >
                    滚动或点此加载更多
                  </button>
                ) : (
                  <span className="text-slate-400">已到末尾</span>
                )}
              </div>
            )}
          </div>
        )}
      </Card>

      {/* 列筛选浮层（fixed 定位，逃出表格滚动容器的裁剪） */}
      {filterOpen && colFilters[filterOpen.key] && (
        <ColumnFilterPopover
          label={
            filterOpen.key === 'median_mv_yi' && isFutures
              ? '中位规模(亿)'
              : filterOpen.key === 'mv_style' && isFutures
                ? '规模风格'
                : filterOpen.key === 'industry' && isFutures
                  ? '前三板块'
                  : LABELS[filterOpen.key]
          }
          config={colFilters[filterOpen.key]}
          value={valueFor(filterOpen.key)}
          anchor={filterOpen}
          onChange={(v) => setFilters((prev) => applyValue(prev, filterOpen.key, v))}
          onClose={() => setFilterOpen(null)}
        />
      )}
    </div>
  );
};
