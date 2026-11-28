import React, { useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';
import { CheckCircle2, ChevronDown, ChevronLeft, ChevronRight, Database, RefreshCw, Search } from 'lucide-react';
import { apiClient } from '../../services/api-client';
import {
  BottomSheet,
  Card,
  Chip,
  EmptyState,
  ErrorState,
  ListRow,
  PrimaryButton,
  SectionHeader,
  SkeletonBlock,
} from '../ui';
import { MiniBar } from '../charts';
import {
  useMarketCatalog,
  useMarketDates,
  useStockFields,
  useStockSearch,
  useSyncBoard,
  useSyncDatasets,
  useSyncJob,
  useSyncProgress,
  type StockField,
  type StockSuggestion,
  type SyncDatasetRow,
  type SyncDatasetStatus,
} from '../api';
import { errText } from '../errors';

/** 后端市场码 → 前端标签 */
const MARKET_LABEL: Record<string, string> = {
  CN: 'A股',
  HK: '港股',
  US: '美股',
  FUTURES: '期货',
  CUSTOM: '自定义因子',
  CRYPTO: '加密',
};
const labelOf = (m: string) => MARKET_LABEL[m.toUpperCase()] ?? m;

/** 后端可触发同步的市场（daily-sync 端点支持的口径） */
const SYNCABLE_MARKETS = ['CN', 'HK', 'US', 'FUTURES', 'CUSTOM'];

/** YYYYMMDD / ISO → MM-DD */
const shortDate = (v: string): string => {
  if (!v) return '—';
  const s = v.replace(/[-/:T]/g, '');
  return /^\d{8}/.test(s) ? `${s.slice(4, 6)}-${s.slice(6, 8)}` : v;
};

const STATUS_STYLE: Record<SyncDatasetStatus, { label: string; cls: string; dot: string }> = {
  up_to_date: { label: '最新', cls: 'bg-emerald-50 text-emerald-700', dot: 'bg-emerald-500' },
  updates_available: { label: '可更新', cls: 'bg-amber-50 text-amber-700', dot: 'bg-amber-500' },
  not_synced: { label: '未同步', cls: 'bg-rose-50 text-rose-600', dot: 'bg-rose-500' },
  no_meta: { label: '无日期元信息', cls: 'bg-slate-100 text-slate-500', dot: 'bg-slate-400' },
  local_only: { label: '已落盘', cls: 'bg-emerald-50 text-emerald-700', dot: 'bg-emerald-500' },
  unknown: { label: '未知', cls: 'bg-slate-100 text-slate-500', dot: 'bg-slate-400' },
};

/** 数据集同步页可选市场（与后端 console 路由一一对应） */
const DATASET_MARKETS = [
  { id: 'CN', label: 'A股' },
  { id: 'HK', label: '港股' },
  { id: 'US', label: '美股' },
  { id: 'FUTURES', label: '期货' },
  { id: 'CRYPTO', label: '加密' },
] as const;

const datasetStatusText = (d: SyncDatasetRow): string => {
  const base = STATUS_STYLE[d.status].label;
  if (d.status === 'updates_available') {
    if (d.newDays != null && d.newDays > 0) return `云端新 ${d.newDays} 天`;
    if (d.newFiles != null && d.newFiles > 0) return `云端新 ${d.newFiles} 文件`;
  }
  return base;
};

/** 数据集一行的勾选 + 状态 */
const DatasetRow: React.FC<{
  row: SyncDatasetRow;
  checked: boolean;
  onToggle: () => void;
}> = ({ row, checked, onToggle }) => {
  const st = STATUS_STYLE[row.status];
  return (
    <button
      type="button"
      onClick={onToggle}
      className={`flex w-full items-start gap-2.5 border-b border-slate-100 px-3 py-2.5 text-left transition-colors last:border-0 ${
        checked ? 'bg-indigo-50/60' : 'bg-transparent'
      }`}
    >
      <span
        aria-hidden
        className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border ${
          checked ? 'border-indigo-600 bg-indigo-600 text-white' : 'border-slate-300 bg-white'
        }`}
      >
        {checked ? <CheckCircle2 size={11} strokeWidth={3} /> : null}
      </span>
      <span className="min-w-0 flex-1">
        <span className="flex items-center gap-1.5">
          <span className="truncate text-[13px] font-semibold text-slate-800">{row.name}</span>
          <span className={`shrink-0 rounded px-1 py-0.5 text-[9px] font-bold ${st.cls}`}>
            {datasetStatusText(row)}
          </span>
        </span>
        <span className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[10px] text-slate-500">
          <span className="m-num">{row.dataset}</span>
          <span>
            本地 {shortDate(row.local.endDate || '')}
            {row.local.files ? ` · ${row.local.files} 文件` : ''}
            {row.local.sizeMb ? ` · ${row.local.sizeMb.toFixed(1)}MB` : ''}
          </span>
          {row.remote?.maxDate ? (
            <span className="text-slate-600">云端 {shortDate(row.remote.maxDate)}</span>
          ) : null}
        </span>
      </span>
    </button>
  );
};

const SyncPage: React.FC = () => {
  const navigate = useNavigate();
  const qc = useQueryClient();
  const [tab, setTab] = useState<'markets' | 'datasets' | 'fields'>('markets');

  return (
    <div className="m-page">
      <button
        type="button"
        onClick={() => navigate('/mine')}
        className="m-hit w-fit gap-0.5 rounded-full border border-slate-200 bg-white px-3 text-[12px] font-semibold text-slate-600"
      >
        <ChevronLeft size={14} /> 返回我的
      </button>

      <header className="px-1">
        <div className="text-[20px] font-black tracking-tight text-slate-900">数据同步</div>
        <div className="mt-0.5 text-[11px] text-slate-500">
          市场数据日 · 数据集云端比对 · 个股字段查询
        </div>
      </header>

      <div className="m-scroll-x flex gap-2 px-1">
        <Chip active={tab === 'markets'} onClick={() => setTab('markets')}>
          市场
        </Chip>
        <Chip active={tab === 'datasets'} onClick={() => setTab('datasets')}>
          数据集
        </Chip>
        <Chip active={tab === 'fields'} onClick={() => setTab('fields')}>
          查字段
        </Chip>
      </div>

      {tab === 'markets' ? <MarketsTab qc={qc} /> : null}
      {tab === 'datasets' ? <DatasetsTab /> : null}
      {tab === 'fields' ? <FieldsTab /> : null}
    </div>
  );
};

// ═══════════════════════════ 市场 tab ═══════════════════════════

const MarketsTab: React.FC<{ qc: ReturnType<typeof useQueryClient> }> = ({ qc }) => {
  const progress = useSyncProgress();
  const dates = useMarketDates();
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [market, setMarket] = useState('CN');
  const [taskId, setTaskId] = useState<string | null>(null);

  const taskStatus = useQuery({
    queryKey: ['m', 'sync-task', taskId],
    enabled: Boolean(taskId),
    queryFn: async () => {
      const body = await apiClient.get<any>(
        `/api/v1/admin/data-platform/daily-sync/status/${encodeURIComponent(taskId ?? '')}`,
      );
      const d = body?.data ?? body ?? {};
      return { status: String(d.status ?? ''), error: d.error ? String(d.error) : '' };
    },
    refetchInterval: (query) => {
      const s = query.state.data?.status;
      return s === 'SUCCESS' || s === 'FAILURE' ? false : 3000;
    },
    retry: 0,
  });

  const trigger = useMutation({
    mutationFn: async (m: string) => {
      const body = await apiClient.post<any>('/api/v1/admin/data-platform/daily-sync', { market: m });
      return String((body as { data?: { task_id?: string } })?.data?.task_id ?? '');
    },
    onSuccess: (id) => {
      setConfirmOpen(false);
      setTaskId(id || null);
      void qc.invalidateQueries({ queryKey: ['m', 'sync-progress'] });
      void qc.invalidateQueries({ queryKey: ['m', 'market-dates'] });
    },
  });

  const statusText = useMemo(() => {
    const s = taskStatus.data?.status;
    if (!taskId) return '';
    if (s === 'SUCCESS') return '同步完成';
    if (s === 'FAILURE') return `同步失败：${taskStatus.data?.error || '未知原因'}`;
    if (s === 'STARTED') return '同步执行中…';
    return '任务排队中…';
  }, [taskId, taskStatus.data]);

  const rows = dates.data ?? [];

  return (
    <>
      <SectionHeader
        title="各市场数据日"
        extra={dates.isFetching ? '读取中…' : rows.length ? `${rows.length} 个市场` : ''}
      />
      <Card padded={false}>
        {dates.isLoading ? (
          <div className="space-y-2 px-4 py-3">
            <SkeletonBlock h={36} />
            <SkeletonBlock h={36} />
            <SkeletonBlock h={36} />
          </div>
        ) : dates.isError ? (
          <ErrorState message={errText(dates.error)} onRetry={() => void dates.refetch()} />
        ) : !rows.length ? (
          <EmptyState title="没有拿到市场数据日" hint="需要管理员权限，或数据目录未挂载。" />
        ) : (
          rows.map((r) => {
            const lag = r.lagDays;
            const tone =
              lag == null
                ? 'text-slate-500'
                : lag >= 7
                  ? 'text-rose-600'
                  : lag >= 3
                    ? 'text-amber-600'
                    : 'text-emerald-600';
            const active = market === r.market;
            const syncable = SYNCABLE_MARKETS.includes(r.market);
            return (
              <ListRow
                key={r.market}
                title={
                  <span className="flex items-center gap-1.5">
                    <span
                      className={`h-1.5 w-1.5 rounded-full ${active ? 'bg-indigo-500' : 'bg-slate-300'}`}
                      aria-hidden
                    />
                    <span>{r.label}</span>
                    {syncable ? (
                      <span className="rounded bg-slate-100 px-1 py-0.5 text-[9px] font-bold text-slate-500">
                        可同步
                      </span>
                    ) : null}
                  </span>
                }
                sub={
                  r.latest
                    ? `${shortDate(r.latest)} · ${r.partitions.toLocaleString()} 个日分区${r.root ? ` · ${r.root}` : ''}`
                    : r.root
                }
                right={
                  <span className="flex flex-col items-end gap-0.5">
                    <span className="m-num text-[12px] text-slate-700">{shortDate(r.latest)}</span>
                    <span className={`text-[10px] ${tone}`}>
                      {lag == null ? '未知' : lag <= 0 ? '最新' : `落后 ${lag} 天`}
                    </span>
                  </span>
                }
                onClick={() => {
                  setMarket(r.market);
                  if (syncable) setConfirmOpen(true);
                }}
              />
            );
          })
        )}
      </Card>

      <Card title="同步状态" extra={progress.data?.step && progress.data.step !== 'idle' ? progress.data.step : '空闲'}>
        <div className="space-y-2">
          {progress.isLoading ? (
            <SkeletonBlock h={30} />
          ) : progress.data && progress.data.step !== 'idle' ? (
            <>
              <div className="flex items-center justify-between text-[12px] font-semibold text-slate-700">
                <span>{progress.data.step}</span>
                <span className="m-num">
                  {progress.data.pct != null ? `${Math.round(progress.data.pct)}%` : '—'}
                </span>
              </div>
              <MiniBar value={progress.data.pct ?? 0} max={100} tone="accent" />
              {progress.data.detail ? (
                <div className="text-[11px] text-slate-500">{progress.data.detail}</div>
              ) : null}
            </>
          ) : (
            <div className="text-[12px] text-slate-500">当前没有正在跑的同步任务。</div>
          )}

          {taskId ? (
            <div className="flex items-center justify-between gap-2 rounded-lg bg-slate-50 px-3 py-2 text-[12px]">
              <span className={taskStatus.data?.status === 'FAILURE' ? 'text-rose-600' : 'text-slate-700'}>
                {statusText}
              </span>
              <button
                type="button"
                aria-label="刷新任务状态"
                onClick={() => void taskStatus.refetch()}
                className="m-hit w-8 justify-center rounded-lg border border-slate-200 text-slate-500"
              >
                <RefreshCw size={13} className={taskStatus.isFetching ? 'animate-spin' : ''} />
              </button>
            </div>
          ) : null}
        </div>
      </Card>

      <PrimaryButton onClick={() => setConfirmOpen(true)}>
        立即同步 · {labelOf(market)}
      </PrimaryButton>
      {trigger.isError ? <div className="text-[11px] text-rose-600">{errText(trigger.error)}</div> : null}

      <div className="px-1 text-[11px] leading-relaxed text-slate-500">
        触发的是后台 Celery 任务，可以关掉页面；定时同步仍以桌面端「同步调度」里的配置为准。
        落后天数是自然日，周末与节假日会虚高。
      </div>

      <BottomSheet
        open={confirmOpen}
        title={`确认同步 · ${labelOf(market)}`}
        onClose={() => setConfirmOpen(false)}
        footer={
          <div className="flex gap-2">
            <PrimaryButton tone="neutral" onClick={() => setConfirmOpen(false)}>
              取消
            </PrimaryButton>
            <PrimaryButton onClick={() => trigger.mutate(market)} loading={trigger.isPending}>
              确认同步
            </PrimaryButton>
          </div>
        }
      >
        <div className="space-y-2 text-[13px] leading-relaxed text-slate-700">
          <div>
            将提交一次 <b>{labelOf(market)}</b> 增量同步任务。
          </div>
          <div className="rounded-lg bg-amber-50 px-3 py-2 text-[11px] text-amber-700">
            数据量大时会跑几分钟；如果已有同步在跑，可能被拒绝。
            想只更新某几个数据集，用「数据集」页勾选更省流量。
          </div>
        </div>
      </BottomSheet>
    </>
  );
};

// ═══════════════════════════ 数据集 tab ═══════════════════════════

const DatasetsTab: React.FC = () => {
  const [market, setMarket] = useState('CN');
  const [refreshKey, setRefreshKey] = useState(0);
  const isCn = market === 'CN';
  const board = useSyncBoard(refreshKey, isCn);
  const catalog = useMarketCatalog(market);
  const data = isCn ? board.data : catalog.data;
  const isLoading = isCn ? board.isLoading : catalog.isLoading;
  const error = isCn ? board.error : catalog.error;
  const refetch = isCn ? board.refetch : catalog.refetch;

  const [group, setGroup] = useState<string | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [withPg, setWithPg] = useState(false);
  const [withQlib, setWithQlib] = useState(false);
  const [days, setDays] = useState(5);
  const [jobId, setJobId] = useState<string | null>(null);

  const sync = useSyncDatasets();
  const job = useSyncJob(market, jobId);

  const rows = useMemo(() => {
    const all = data?.datasets ?? [];
    return group ? all.filter((d) => d.group === group) : all;
  }, [data, group]);

  const updatable = useMemo(
    () => (data?.datasets ?? []).filter((d) => d.status === 'updates_available').map((d) => d.dataset),
    [data],
  );

  const toggle = (name: string) =>
    setSelected((prev) => (prev.includes(name) ? prev.filter((x) => x !== name) : [...prev, name]));

  const selectedRows = (data?.datasets ?? []).filter((d) => selected.includes(d.dataset));

  const submit = async () => {
    const created = await sync
      .mutateAsync({ market, datasets: selected, withPg, withQlib, days })
      .catch(() => null);
    setConfirmOpen(false);
    if (created?.id) {
      setJobId(created.id);
      setSelected([]);
    }
  };

  const changeMarket = (m: string) => {
    setMarket(m);
    setGroup(null);
    setSelected([]);
    setJobId(null);
  };

  const s = data?.summary;

  return (
    <>
      <div className="m-scroll-x flex gap-2 px-1">
        {DATASET_MARKETS.map((m) => (
          <Chip key={m.id} active={market === m.id} onClick={() => changeMarket(m.id)}>
            {m.label}
          </Chip>
        ))}
      </div>

      <Card
        title={isCn ? '云端比对' : `${DATASET_MARKETS.find((m) => m.id === market)?.label}本地数据集`}
        extra={
          <button
            type="button"
            onClick={() => {
              if (isCn) setRefreshKey((k) => k + 1);
              else void refetch();
            }}
            className="inline-flex items-center gap-1 text-[11px] font-semibold text-indigo-600"
          >
            <RefreshCw size={12} className={(isCn ? board.isFetching : catalog.isFetching) ? 'animate-spin' : ''} />{' '}
            刷新
          </button>
        }
      >
        {isLoading ? (
          <SkeletonBlock h={54} />
        ) : error ? (
          <ErrorState message={errText(error)} onRetry={() => void refetch()} />
        ) : !s ? (
          <div className="text-[12px] text-slate-500">没有拿到数据集目录。</div>
        ) : isCn ? (
          <>
            <div className="grid grid-cols-4 gap-2">
              <div className="rounded-lg bg-slate-50 px-2 py-1.5">
                <div className="m-num text-[17px] font-black text-slate-900">{s.total}</div>
                <div className="text-[10px] text-slate-500">数据集</div>
              </div>
              <div className="rounded-lg bg-amber-50 px-2 py-1.5">
                <div className="m-num text-[17px] font-black text-amber-700">{s.updates}</div>
                <div className="text-[10px] text-amber-700">可更新</div>
              </div>
              <div className="rounded-lg bg-emerald-50 px-2 py-1.5">
                <div className="m-num text-[17px] font-black text-emerald-700">{s.upToDate}</div>
                <div className="text-[10px] text-emerald-700">已最新</div>
              </div>
              <div className="rounded-lg bg-slate-100 px-2 py-1.5">
                <div className="m-num text-[17px] font-black text-slate-600">{s.noMeta}</div>
                <div className="text-[10px] text-slate-500">无元信息</div>
              </div>
            </div>
            <div className="mt-2 flex items-center justify-between text-[10px] text-slate-400">
              <span>{board.data?.cached ? '缓存结果（5 分钟）' : '刚重扫'}</span>
              <span>{board.data?.generatedAt?.slice(11, 19)}</span>
            </div>
          </>
        ) : (
          <>
            <div className="grid grid-cols-3 gap-2">
              <div className="rounded-lg bg-slate-50 px-2 py-1.5">
                <div className="m-num text-[17px] font-black text-slate-900">{s.total}</div>
                <div className="text-[10px] text-slate-500">数据集</div>
              </div>
              <div className="rounded-lg bg-emerald-50 px-2 py-1.5">
                <div className="m-num text-[17px] font-black text-emerald-700">{s.upToDate}</div>
                <div className="text-[10px] text-emerald-700">已落盘</div>
              </div>
              <div className="rounded-lg bg-rose-50 px-2 py-1.5">
                <div className="m-num text-[17px] font-black text-rose-600">{s.notSynced}</div>
                <div className="text-[10px] text-rose-600">未同步</div>
              </div>
            </div>
            <div className="mt-2 text-[10px] text-slate-400">
              本地摄取市场：没有云端日期元信息，勾选后按「最近 N 个交易日」拉取。
            </div>
          </>
        )}
      </Card>

      <div className="m-scroll-x flex gap-2 px-1">
        <Chip active={group === null} onClick={() => setGroup(null)}>
          全部 {(data?.datasets ?? []).length}
        </Chip>
        {(data?.groups ?? []).map((g) => (
          <Chip key={g.id} active={group === g.id} onClick={() => setGroup(g.id)}>
            {g.name}
            {g.updates ? <span className="ml-1 text-amber-600">↑{g.updates}</span> : null}
          </Chip>
        ))}
      </div>

      <div className="flex items-center justify-between gap-2 px-1">
        <button
          type="button"
          disabled={!updatable.length}
          onClick={() => setSelected(updatable)}
          className="m-hit rounded-full border border-amber-200 bg-amber-50 px-3 text-[11px] font-semibold text-amber-700 disabled:opacity-40"
        >
          勾选全部可更新{updatable.length ? `（${updatable.length}）` : ''}
        </button>
        <div className="flex items-center gap-2">
          {selected.length ? (
            <button
              type="button"
              onClick={() => setSelected([])}
              className="m-hit rounded-full border border-slate-200 bg-white px-3 text-[11px] font-semibold text-slate-600"
            >
              清空
            </button>
          ) : null}
          <button
            type="button"
            onClick={() => setSelected(rows.map((r) => r.dataset))}
            className="m-hit rounded-full border border-slate-200 bg-white px-3 text-[11px] font-semibold text-slate-600"
          >
            全选本页
          </button>
        </div>
      </div>

      <Card padded={false}>
        {isLoading ? (
          <div className="space-y-2 px-4 py-3">
            <SkeletonBlock h={44} />
            <SkeletonBlock h={44} />
            <SkeletonBlock h={44} />
          </div>
        ) : !rows.length ? (
          <EmptyState title="这个分类下没有数据集" hint="换个大类看看。" />
        ) : (
          rows.map((row) => (
            <DatasetRow
              key={row.dataset}
              row={row}
              checked={selected.includes(row.dataset)}
              onToggle={() => toggle(row.dataset)}
            />
          ))
        )}
      </Card>

      <div className="px-1 text-[11px] leading-relaxed text-slate-500">
        {isCn
          ? '「可更新」= 云端最新日期晚于本地（或云端文件数更多）。「无日期元信息」是单文件/按标的布局的数据集，云端不提供日期维度——勾选后仍会做一次增量同步（不下载未变化文件）。'
          : '港股/美股/期货/加密是本地摄取，没有云端日期元信息：勾选后按天数窗口重新拉取并转 Qlib 缓存。'}
      </div>

      {selected.length ? (
        <div className="sticky bottom-2 z-10 px-1">
          <PrimaryButton onClick={() => setConfirmOpen(true)}>
            更新勾选 · {selected.length} 个数据集
          </PrimaryButton>
        </div>
      ) : null}

      {job.data ? (
        <Card title="同步任务" extra={job.data.status}>
          <div className="space-y-2">
            <div className="flex items-center justify-between text-[12px] text-slate-700">
              <span className="truncate">{job.data.current || job.data.stage || '准备中…'}</span>
              <span className="m-num shrink-0 text-slate-500">
                {job.data.done}/{job.data.total}
              </span>
            </div>
            <MiniBar
              value={job.data.done}
              max={job.data.total || 1}
              tone={job.data.status === 'failed' ? 'bad' : 'accent'}
            />
            {job.data.results.length ? (
              <div className="divide-y divide-slate-100">
                {job.data.results.map((r) => (
                  <div key={r.dataset} className="flex items-center justify-between py-1 text-[11px]">
                    <span className="m-num truncate text-slate-600">{r.dataset}</span>
                    <span
                      className={
                        r.status === 'failed'
                          ? 'text-rose-600'
                          : r.status === 'synced'
                            ? 'text-emerald-600'
                            : 'text-slate-500'
                      }
                    >
                      {r.status === 'synced'
                        ? `已同步 ${r.downloaded}`
                        : r.status === 'failed'
                          ? r.error || '失败'
                          : r.reason || r.status}
                    </span>
                  </div>
                ))}
              </div>
            ) : null}
            {job.data.status !== 'running' ? (
              <button
                type="button"
                onClick={() => {
                  setJobId(null);
                  if (isCn) setRefreshKey((k) => k + 1);
                  else void refetch();
                }}
                className="m-hit w-full justify-center rounded-lg border border-slate-200 bg-white text-[12px] font-semibold text-slate-600"
              >
                关闭
              </button>
            ) : null}
          </div>
        </Card>
      ) : null}

      <BottomSheet
        open={confirmOpen}
        title={`更新 ${selected.length} 个数据集`}
        onClose={() => setConfirmOpen(false)}
        footer={
          <div className="flex gap-2">
            <PrimaryButton tone="neutral" onClick={() => setConfirmOpen(false)}>
              取消
            </PrimaryButton>
            <PrimaryButton
              onClick={() => void submit()}
              loading={sync.isPending}
              disabled={!selected.length}
            >
              开始同步
            </PrimaryButton>
          </div>
        }
      >
        <div className="space-y-3 text-[13px] leading-relaxed text-slate-700">
          <div className="max-h-[160px] space-y-1 overflow-y-auto rounded-lg border border-slate-100 p-2">
            {selectedRows.map((r) => (
              <div key={r.dataset} className="flex items-center justify-between gap-2 text-[12px]">
                <span className="truncate">{r.name}</span>
                <span className={`shrink-0 text-[10px] ${STATUS_STYLE[r.status].cls} rounded px-1`}>
                  {datasetStatusText(r)}
                </span>
              </div>
            ))}
          </div>
          {isCn ? (
            <label className="flex items-center justify-between gap-2 rounded-lg border border-slate-100 px-3 py-2">
              <span>
                <span className="text-[13px] font-semibold">同步后回填 PG</span>
                <span className="block text-[10px] text-slate-500">stock_daily_latest（桌面端默认关）</span>
              </span>
              <input
                type="checkbox"
                checked={withPg}
                onChange={(e) => setWithPg(e.target.checked)}
                className="h-4 w-4 accent-indigo-600"
              />
            </label>
          ) : (
            <div className="rounded-lg border border-slate-100 px-3 py-2">
              <div className="mb-1.5 text-[13px] font-semibold">最近 N 个交易日</div>
              <div className="flex gap-2">
                {[5, 20, 60, 120].map((d) => (
                  <Chip key={d} active={days === d} onClick={() => setDays(d)}>
                    {d}
                  </Chip>
                ))}
              </div>
            </div>
          )}
          <label className="flex items-center justify-between gap-2 rounded-lg border border-slate-100 px-3 py-2">
            <span>
              <span className="text-[13px] font-semibold">同步后重建 Qlib 缓存</span>
              <span className="block text-[10px] text-slate-500">增量，耗时随数据量增长</span>
            </span>
            <input
              type="checkbox"
              checked={withQlib}
              onChange={(e) => setWithQlib(e.target.checked)}
              className="h-4 w-4 accent-indigo-600"
            />
          </label>
          {sync.isError ? (
            <div className="rounded-lg bg-rose-50 px-3 py-2 text-[11px] text-rose-700">
              {errText(sync.error)}
            </div>
          ) : (
            <div className="rounded-lg bg-amber-50 px-3 py-2 text-[11px] text-amber-700">
              {isCn
                ? '同步走云端流量：会先做预算预检，不足会直接拒绝（可在桌面端放行）。'
                : '同步在后台任务里跑，可以关掉页面；完成后回到这里看结果。'}
            </div>
          )}
        </div>
      </BottomSheet>
    </>
  );
};

// ═══════════════════════════ 查字段 tab ═══════════════════════════

/** 数值展示：金额折算万/亿；百分比/倍数带单位；缺失一律「—」，不显示成 0 */
function formatField(f: { value: string | number | boolean | null; unit?: string; kind?: string }): {
  text: string;
  unit: string;
} {
  const v = f.value;
  if (v === null || v === undefined || v === '') return { text: '—', unit: '' };
  if (typeof v === 'boolean') return { text: v ? '是' : '否', unit: '' };
  const kind = f.kind ?? 'num';
  if (typeof v === 'string') {
    if (kind === 'date') return { text: v.slice(0, 10), unit: '' };
    return { text: v, unit: '' };
  }
  if (kind === 'bool') return { text: v ? '是' : '否', unit: '' };
  if (kind === 'pct') return { text: v.toFixed(2), unit: '%' };
  if (kind === 'ratio') return { text: v.toFixed(2), unit: f.unit || '倍' };
  if (kind === 'int') return { text: Math.round(v).toLocaleString('zh-CN'), unit: f.unit ?? '' };
  if (kind === 'money') {
    const abs = Math.abs(v);
    if (abs >= 1e8) return { text: (v / 1e8).toFixed(2), unit: '亿元' };
    if (abs >= 1e4) return { text: (v / 1e4).toFixed(2), unit: '万元' };
    return { text: v.toFixed(2), unit: f.unit || '元' };
  }
  // 普数值：大数带千分位两位小数，小数保留 4 位有效
  const abs = Math.abs(v);
  const text =
    abs >= 1e6
      ? v.toLocaleString('zh-CN', { maximumFractionDigits: 0 })
      : abs >= 1000
        ? v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
        : Number.isInteger(v)
          ? String(v)
          : String(Number(v.toPrecision(5)));
  return { text, unit: f.unit ?? '' };
}

const FieldRow: React.FC<{ f: StockField }> = ({ f }) => {
  const { text, unit } = formatField(f);
  const label = f.label || f.key;
  return (
    <div className="flex items-start justify-between gap-3 px-4 py-2">
      <div className="min-w-0">
        <div className="truncate text-[12.5px] font-medium text-slate-700">{label}</div>
        {f.label ? (
          <div className="m-num truncate text-[9.5px] leading-tight text-slate-400">{f.key}</div>
        ) : null}
      </div>
      <div className="shrink-0 text-right">
        <span className="m-num text-[13px] font-bold text-slate-900">{text}</span>
        {unit ? <span className="ml-0.5 text-[10px] text-slate-400">{unit}</span> : null}
      </div>
    </div>
  );
};

const FieldsTab: React.FC = () => {
  const [input, setInput] = useState('');
  const [debounced, setDebounced] = useState('');
  const [symbol, setSymbol] = useState('');
  const [filter, setFilter] = useState('');
  const [focused, setFocused] = useState(false);
  const [openSections, setOpenSections] = useState<Record<string, boolean>>({});
  const q = useStockFields(symbol);
  const suggest = useStockSearch(debounced);

  React.useEffect(() => {
    const t = window.setTimeout(() => setDebounced(input.trim()), 250);
    return () => window.clearTimeout(t);
  }, [input]);

  const kw = filter.trim().toLowerCase();
  const sections = (q.data?.sections ?? []).map((sec) => ({
    ...sec,
    fields: kw
      ? sec.fields.filter((f) => {
          const hay = `${f.key} ${f.label ?? ''} ${String(f.value ?? '')}`.toLowerCase();
          return hay.includes(kw);
        })
      : sec.fields,
  }));
  const shown = sections.reduce((n, s) => n + s.fields.length, 0);

  const run = (value?: string) => {
    const v = (value ?? input).trim();
    if (!v) return;
    setSymbol(v);
    setFocused(false);
  };
  const pick = (s: StockSuggestion) => {
    setInput(s.name ? `${s.name} ${s.symbol}` : s.symbol);
    run(s.symbol);
    setFocused(false);
  };

  const showSuggest = focused && debounced.length >= 1 && Boolean(suggest.data?.length);

  return (
    <>
      <div className="relative px-1">
        <Search size={15} className="pointer-events-none absolute left-4 top-1/2 -translate-y-1/2 text-slate-400" />
        <input
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onFocus={() => setFocused(true)}
          onBlur={() => window.setTimeout(() => setFocused(false), 150)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              run();
              e.currentTarget.blur();
            }
          }}
          placeholder="股票名称 / 代码 / 拼音，如 茅台、600519、gzmt"
          enterKeyHint="search"
          className="h-10 w-full rounded-xl border border-slate-200 bg-white pl-10 pr-16 text-[16px] text-slate-900 outline-none transition-colors focus:border-indigo-400"
        />
        <button
          type="button"
          onClick={() => run()}
          className="m-hit absolute right-2 top-1/2 -translate-y-1/2 justify-center rounded-lg bg-indigo-600 px-2.5 text-[12px] font-bold text-white"
        >
          查询
        </button>
        {showSuggest ? (
          <div className="absolute left-1 right-1 top-11 z-30 overflow-hidden rounded-xl border border-slate-200 bg-white shadow-lg">
            {(suggest.data ?? []).map((s) => (
              <button
                key={s.symbol}
                type="button"
                onMouseDown={(e) => {
                  e.preventDefault();
                  pick(s);
                }}
                className="flex w-full items-center justify-between gap-2 border-b border-slate-100 px-3 py-2 text-left last:border-0 active:bg-slate-50"
              >
                <span className="truncate text-[13px] font-semibold text-slate-800">{s.name}</span>
                <span className="m-num shrink-0 text-[11px] text-slate-400">{s.symbol}</span>
              </button>
            ))}
          </div>
        ) : null}
      </div>

      {!symbol ? (
        <Card>
          <div className="flex items-start gap-2 text-[12px] leading-relaxed text-slate-500">
            <Database size={14} className="mt-0.5 shrink-0 text-slate-400" />
            输入名称/代码/拼音首字母（支持联想），返回该股票在本地数据仓里的字段快照：基础信息（152 列）+
            行情 / 估值 / 技术指标 / ML 特征的最新一行。字段带中文名与单位，缺失值一律显示「—」。
          </div>
        </Card>
      ) : q.isLoading ? (
        <Card>
          <SkeletonBlock h={20} />
          <div className="mt-3 space-y-2">
            <SkeletonBlock h={14} />
            <SkeletonBlock h={14} />
            <SkeletonBlock h={14} />
          </div>
        </Card>
      ) : q.isError ? (
        <Card>
          <ErrorState message={errText(q.error)} onRetry={() => void q.refetch()} />
        </Card>
      ) : q.data ? (
        <>
          <Card>
            <div className="flex items-baseline justify-between gap-2">
              <div className="min-w-0">
                <div className="truncate text-[17px] font-black text-slate-900">
                  {q.data.name || q.data.symbol}
                </div>
                <div className="m-num text-[11px] text-slate-500">
                  {q.data.symbol} · {q.data.fieldCount} 个字段
                  {kw ? ` · 命中 ${shown}` : ''}
                </div>
              </div>
            </div>
            <div className="relative mt-2">
              <input
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                placeholder="过滤字段：中文名 / 英文名 / 值，如 收盘、PE、J_zgb"
                className="h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-[14px] text-slate-900 outline-none focus:border-indigo-400"
              />
            </div>
          </Card>

          {sections.map((sec) => {
            const open = openSections[sec.id] ?? Boolean(kw);
            return (
              <section key={sec.id} className="m-card">
                <button
                  type="button"
                  onClick={() => setOpenSections((prev) => ({ ...prev, [sec.id]: !open }))}
                  className="flex w-full items-center justify-between gap-2 px-4 py-3 text-left"
                >
                  <span className="min-w-0">
                    <span className="block truncate text-[13px] font-bold text-slate-800">{sec.name}</span>
                    <span className="text-[10px] text-slate-500">
                      {sec.missing
                        ? '本地无该数据集'
                        : `${sec.fields.length} 个字段${sec.dataDate ? ` · 数据日 ${shortDate(sec.dataDate)}` : ''}`}
                    </span>
                  </span>
                  <ChevronDown
                    size={15}
                    className={`shrink-0 text-slate-400 transition-transform ${open ? 'rotate-180' : ''}`}
                  />
                </button>
                {open && !sec.missing ? (
                  <div className="divide-y divide-slate-100 border-t border-slate-100">
                    {sec.fields.map((f) => (
                      <FieldRow key={f.key} f={f} />
                    ))}
                    {!sec.fields.length ? (
                      <div className="px-4 py-2 text-[11px] text-slate-400">没有匹配的字段</div>
                    ) : null}
                  </div>
                ) : null}
              </section>
            );
          })}

          {kw && !shown ? (
            <div className="flex items-center justify-center gap-1 text-[11px] text-slate-400">
              <ChevronRight size={12} /> 没有字段命中「{filter}」
            </div>
          ) : null}
        </>
      ) : null}
    </>
  );
};

export default SyncPage;
