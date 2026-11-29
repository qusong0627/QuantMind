import React, { useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { ChevronLeft, Search } from 'lucide-react';
import { Card, Chip, EmptyState, ErrorState, SkeletonBlock } from '../ui';
import { useModelListPrefs, useModels, useSystemModels, type ModelMetrics, type ModelSummary } from '../api';
import { errText } from '../errors';

const MARKET_LABEL: Record<string, string> = {
  CN: 'A股',
  HK: '港股',
  US: '美股',
  FUTURES: '期货',
  CRYPTO: '加密',
};

const MARKET_ORDER = ['CN', 'HK', 'US', 'FUTURES', 'CRYPTO'];

type SourceFilter = 'all' | 'mine' | 'system' | 'archived';

const SOURCE_OPTIONS: Array<{ id: SourceFilter; label: string }> = [
  { id: 'all', label: '全部来源' },
  { id: 'mine', label: '我的模型' },
  { id: 'system', label: '系统模型' },
  { id: 'archived', label: '已归档' },
];

/** 指标数值：3 位小数（IC/AUC）/ 2 位（ICIR）；缺失一律「—」，绝不显示成 0 */
const fmt = (v: number | null | undefined, digits: number): string =>
  v == null || !Number.isFinite(v) ? '—' : v.toFixed(digits);

const MetricChip: React.FC<{ label: string; value: string }> = ({ label, value }) => (
  <span className="inline-flex items-baseline gap-1 rounded bg-slate-50 px-1.5 py-0.5 text-[10px] text-slate-500">
    {label}
    <b className="m-num font-bold text-slate-800">{value}</b>
  </span>
);

/** 指标行：优先 IC 口径；分类模型没有 IC 时退回 AUC；都没有显示「无指标」 */
const MetricsLine: React.FC<{ m?: ModelMetrics }> = ({ m }) => {
  if (!m) return <span className="text-[10px] text-slate-400">无指标</span>;
  const hasIc = m.valIc != null || m.testIc != null;
  const hasAuc = m.valAuc != null || m.testAuc != null;
  if (hasIc) {
    return (
      <>
        <MetricChip label="验证IC" value={fmt(m.valIc, 3)} />
        <MetricChip label="测试IC" value={fmt(m.testIc, 3)} />
        <MetricChip label="测试ICIR" value={fmt(m.testIcir, 2)} />
      </>
    );
  }
  if (hasAuc) {
    return (
      <>
        <MetricChip label="验证AUC" value={fmt(m.valAuc, 3)} />
        <MetricChip label="测试AUC" value={fmt(m.testAuc, 3)} />
      </>
    );
  }
  return <span className="text-[10px] text-slate-400">无指标</span>;
};

const ModelListPage: React.FC = () => {
  const navigate = useNavigate();
  const mine = useModels();
  const system = useSystemModels();
  const listPrefs = useModelListPrefs();
  const [market, setMarket] = useState<string | null>(null);
  const [source, setSource] = useState<SourceFilter>('all');
  const [folderId, setFolderId] = useState<string | null>(null);
  const [search, setSearch] = useState('');

  // 桌面置顶/收藏：手机上同样优先（置顶按人工顺序，其次收藏，再次原有排序）
  const pinnedOrder = useMemo(
    () => new Map(listPrefs.data.pinned.map((id, i) => [id, i])),
    [listPrefs.data.pinned],
  );
  const favSet = useMemo(() => new Set(listPrefs.data.favorites), [listPrefs.data.favorites]);
  const rankOf = (id: string): number => (pinnedOrder.has(id) ? 0 : favSet.has(id) ? 1 : 2);
  const folders = useMemo(
    () => listPrefs.data.folders.filter((f) => (market ? f.market === market : true)),
    [listPrefs.data.folders, market],
  );
  // 切市场时清掉文件夹筛选（否则会筛出空列表）
  React.useEffect(() => {
    setFolderId(null);
  }, [market]);

  const all = useMemo(() => {
    const userItems = mine.data ?? [];
    const existing = new Set(userItems.map((m) => m.id));
    // 系统模型排在前面，已物化成用户模型的按 model_id 去重（和桌面同一口径）
    const sysItems = (system.data ?? []).filter((s) => !existing.has(s.id));
    return [...sysItems, ...userItems];
  }, [mine.data, system.data]);

  const marketCounts = useMemo(() => {
    const map = new Map<string, number>();
    all.forEach((m) => map.set(m.market, (map.get(m.market) ?? 0) + 1));
    return map;
  }, [all]);

  const query = search.trim().toLowerCase();

  const rows = useMemo(() => {
    return all
      .filter((m) => (market ? m.market === market : true))
      .filter((m) => (folderId ? listPrefs.data.modelFolders[m.id] === folderId : true))
      .filter((m) => {
        if (source === 'all') return true;
        if (source === 'system') return Boolean(m.isSystem);
        if (source === 'archived') return m.archived;
        return !m.isSystem && !m.archived;
      })
      .filter((m) => {
        if (!query) return true;
        const hay = `${m.name} ${m.id} ${m.type} ${MARKET_LABEL[m.market] ?? m.market}`.toLowerCase();
        return hay.includes(query);
      })
      .sort((a, b) => {
        const ra = rankOf(a.id);
        const rb = rankOf(b.id);
        if (ra !== rb) return ra - rb;
        if (ra === 0) {
          return (pinnedOrder.get(a.id) ?? 0) - (pinnedOrder.get(b.id) ?? 0);
        }
        if (Boolean(a.isSystem) !== Boolean(b.isSystem)) return a.isSystem ? -1 : 1;
        if (a.archived !== b.archived) return a.archived ? 1 : -1;
        return (b.lastPredDate || '').localeCompare(a.lastPredDate || '');
      });
  }, [all, market, source, query, folderId, listPrefs.data.modelFolders, pinnedOrder, favSet]);

  const sourceCounts = useMemo(() => {
    return {
      all: all.length,
      mine: all.filter((m) => !m.isSystem && !m.archived).length,
      system: all.filter((m) => m.isSystem).length,
      archived: all.filter((m) => m.archived).length,
    } as Record<SourceFilter, number>;
  }, [all]);

  const loading = mine.isLoading || system.isLoading;
  const error = mine.error;

  return (
    <div className="m-page">
      {/* 顶部 3 行（返回/市场 · 模型库/来源 · 文件夹 · 搜索）吸顶；只滑模型列表 */}
      <div className="sticky top-0 z-20 -mx-[var(--m-pad)] space-y-1.5 bg-[var(--m-bg)] px-[var(--m-pad)] pb-1.5 pt-1">
      {/* 第一行：返回推理 + 市场分类 */}
      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={() => navigate('/inference')}
          className="m-hit w-fit shrink-0 gap-0.5 rounded-full border border-slate-200 bg-white px-3 text-[12px] font-semibold text-slate-600"
        >
          <ChevronLeft size={14} /> 返回推理
        </button>
        <div className="m-scroll-x flex flex-1 items-center gap-2">
          <Chip active={market === null} onClick={() => setMarket(null)}>
            全部 {all.length}
          </Chip>
          {MARKET_ORDER.filter((m) => (marketCounts.get(m) ?? 0) > 0).map((m) => (
            <Chip key={m} active={market === m} onClick={() => setMarket(m)}>
              {MARKET_LABEL[m] ?? m} {marketCounts.get(m)}
            </Chip>
          ))}
        </div>
      </div>

      {/* 第二行：模型库 + 来源分类 */}
      <div className="flex items-center gap-2">
        <div className="shrink-0 text-[20px] font-black tracking-tight text-slate-900">模型库</div>
        <div className="m-scroll-x flex flex-1 items-center gap-2">
          {SOURCE_OPTIONS.map((s) => (
            <Chip key={s.id} active={source === s.id} onClick={() => setSource(s.id)}>
              {s.label} {sourceCounts[s.id]}
            </Chip>
          ))}
        </div>
      </div>

      {/* 桌面文件夹分类（与电脑端同步；只显示当前市场下的文件夹） */}
      {folders.length ? (
        <div className="m-scroll-x flex gap-2">
          <Chip active={!folderId} onClick={() => setFolderId(null)}>
            全部文件夹
          </Chip>
          {folders.map((f) => (
            <Chip
              key={`${f.market}-${f.id}`}
              active={folderId === f.id}
              onClick={() => setFolderId(folderId === f.id ? null : f.id)}
            >
              {f.name}
            </Chip>
          ))}
        </div>
      ) : null}

      {/* 检索模型 */}
      <div className="relative">
        <Search size={15} className="pointer-events-none absolute left-4 top-1/2 -translate-y-1/2 text-slate-400" />
        <input
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="搜索模型名 / ID / 类型，如 fused189、lightgbm"
          enterKeyHint="search"
          className="h-10 w-full rounded-xl border border-slate-200 bg-white pl-10 pr-9 text-[16px] text-slate-900 outline-none transition-colors focus:border-indigo-400"
        />
        {search ? (
          <button
            type="button"
            aria-label="清空搜索"
            onClick={() => setSearch('')}
            className="absolute right-3 top-1/2 flex h-7 w-7 -translate-y-1/2 items-center justify-center rounded-full bg-slate-100 text-[13px] text-slate-500"
          >
            ×
          </button>
        ) : null}
      </div>

      {query ? (
        <div className="text-[11px] text-slate-500">
          命中 {rows.length} 个模型
        </div>
      ) : null}
      </div>

      <Card padded={false}>
        {loading ? (
          <div className="space-y-3 px-4 py-4">
            <SkeletonBlock h={52} />
            <SkeletonBlock h={52} />
            <SkeletonBlock h={52} />
          </div>
        ) : error ? (
          <ErrorState message={errText(error)} onRetry={() => void mine.refetch()} />
        ) : !rows.length ? (
          <EmptyState
            title={query ? '没有匹配的模型' : '这个分类下没有模型'}
            hint={query ? '换个关键词，或清空搜索。' : '换个市场或来源看看。'}
          />
        ) : (
          rows.map((m) => (
            <ModelRow
              key={`${m.isSystem ? 'sys' : 'usr'}-${m.id}`}
              model={m}
              pinned={pinnedOrder.has(m.id)}
              favorite={favSet.has(m.id)}
              onOpen={() => navigate(`/inference/models/${encodeURIComponent(m.id)}`)}
            />
          ))
        )}
      </Card>
    </div>
  );
};

const ModelRow: React.FC<{
  model: ModelSummary;
  pinned?: boolean;
  favorite?: boolean;
  onOpen: () => void;
}> = ({ model, pinned = false, favorite = false, onOpen }) => {
  const stale = !model.lastPredDate;
  return (
    <button
      type="button"
      onClick={onOpen}
      className="flex w-full items-start gap-2.5 border-b border-slate-100 px-3.5 py-2.5 text-left transition-colors last:border-0 active:bg-slate-50"
    >
      <span
        className="mt-1.5 inline-block h-1.5 w-1.5 shrink-0 rounded-full"
        style={{
          background: model.archived ? '#94a3b8' : model.isSystem ? '#6366f1' : stale ? '#f59e0b' : '#10b981',
        }}
        aria-hidden
      />
      <span className="min-w-0 flex-1">
        <span className="flex min-w-0 items-center gap-1.5">
          <span className="truncate text-[14px] font-semibold text-slate-800">{model.name}</span>
          {model.isDefault ? (
            <span className="shrink-0 rounded bg-indigo-50 px-1 py-0.5 text-[9px] font-bold text-indigo-700">默认</span>
          ) : null}
          {model.isSystem ? (
            <span className="shrink-0 rounded bg-slate-100 px-1 py-0.5 text-[9px] font-bold text-slate-600">系统</span>
          ) : null}
          {model.archived ? (
            <span className="shrink-0 rounded bg-slate-200 px-1 py-0.5 text-[9px] font-bold text-slate-600">已归档</span>
          ) : null}
          {pinned ? (
            <span className="shrink-0 rounded bg-indigo-600 px-1 py-0.5 text-[9px] font-bold text-white">置顶</span>
          ) : favorite ? (
            <span className="shrink-0 rounded bg-amber-50 px-1 py-0.5 text-[9px] font-bold text-amber-700">★收藏</span>
          ) : null}
        </span>
        <span className="mt-0.5 block truncate text-[11px] text-slate-500">
          {MARKET_LABEL[model.market] ?? model.market} · {model.type || '—'}
          {model.period ? ` · 周期 ${model.period}` : ''}
          {model.features ? ` · ${model.features} 特征` : ''}
        </span>
        <span className="mt-1 flex flex-wrap items-center gap-1">
          <MetricsLine m={model.metrics} />
        </span>
      </span>
      <span className="shrink-0 text-right">
        <span className="m-num block text-[12px] text-slate-600">
          {model.isSystem ? '内置' : model.lastPredDate ? model.lastPredDate.slice(5) : '未推理'}
        </span>
        <span className="block text-[10px] text-slate-400">
          {model.isSystem ? '系统' : stale ? '落后' : '正常'}
        </span>
      </span>
    </button>
  );
};

export default ModelListPage;
