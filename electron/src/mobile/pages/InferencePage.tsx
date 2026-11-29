import React, { useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Check, ChevronRight, Play, Server } from 'lucide-react';
import {
  BottomSheet,
  Card,
  EmptyState,
  ErrorState,
  ListRow,
  Numeric,
  PrimaryButton,
  SectionHeader,
  SkeletonBlock,
  StatTile,
} from '../ui';
import { MiniBar } from '../charts';
import {
  useBackfillJobs,
  useBackfillPreview,
  useCreateBackfill,
  useModels,
  type ModelSummary,
} from '../api';
import { RecentSignals } from '../RecentSignals';
import { errText } from '../errors';

const pickDefault = (models: ModelSummary[]): ModelSummary | null => {
  const cn = models.filter((m) => m.market === 'CN');
  const pool = cn.length ? cn : models;
  if (!pool.length) return null;
  return [...pool].sort((a, b) => (b.lastPredDate || '').localeCompare(a.lastPredDate || ''))[0];
};

const statusTone = (s: string): 'ok' | 'warn' | 'bad' | 'accent' => {
  const v = s.toLowerCase();
  if (['running', 'in_progress', 'processing'].includes(v)) return 'accent';
  if (['queued', 'pending'].includes(v)) return 'warn';
  if (['failed', 'error'].includes(v)) return 'bad';
  return 'ok';
};

const InferencePage: React.FC = () => {
  const navigate = useNavigate();
  const models = useModels();
  const jobs = useBackfillJobs();
  const preview = useBackfillPreview();
  const create = useCreateBackfill();
  const [sheetOpen, setSheetOpen] = useState(false);

  const defaultModel = useMemo(() => pickDefault(models.data ?? []), [models.data]);
  // 后端补推任务至少 2 个模型（MIN_MODELS=2），所以默认勾选前两个
  const [selected, setSelected] = useState<string[]>([]);
  const candidates = useMemo(
    () => [...(models.data ?? [])].sort((a, b) => (b.lastPredDate || '').localeCompare(a.lastPredDate || '')),
    [models.data],
  );
  React.useEffect(() => {
    if (selected.length || !candidates.length) return;
    setSelected(candidates.slice(0, 2).map((m) => m.id));
  }, [candidates, selected.length]);
  const toggleSelected = (id: string) =>
    setSelected((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));

  // 模型推理信号：按数据日直读 pred.parquet（秒级），最近 3 天并排展示
  const [signalDate, setSignalDate] = useState('');
  React.useEffect(() => {
    if (signalDate) return;
    const d0 = defaultModel?.lastPredDate || '';
    if (d0) setSignalDate(d0);
  }, [defaultModel, signalDate]);
  const activeJob = useMemo(
    () => (jobs.data ?? []).find((j) => ['running', 'queued', 'pending'].includes(j.status.toLowerCase())),
    [jobs.data],
  );
  const lastJob = jobs.data?.[0];

  const openPreview = async () => {
    if (selected.length < 2) return;
    setSheetOpen(true);
    await preview.mutateAsync(selected).catch(() => undefined);
  };

  const confirmRun = async () => {
    if (selected.length < 2) return;
    await create.mutateAsync(selected).catch(() => undefined);
    setSheetOpen(false);
  };

  return (
    <div className="m-page">
      {/* 标题行吸顶：下面滚动时不跟着走 */}
      <div className="sticky top-0 z-20 -mx-[var(--m-pad)] bg-[var(--m-bg)] px-[var(--m-pad)] pb-1.5 pt-1">
      <header className="flex items-end justify-between">
        <div>
          <div className="text-[20px] font-black tracking-tight text-slate-900">推理</div>
          <div className="mt-0.5 text-[11px] text-slate-500">默认模型 · 一键补推到最新交易日</div>
        </div>
        <button
          type="button"
          onClick={() => navigate('/inference/models')}
          className="m-hit gap-0.5 rounded-full border border-slate-200 bg-white px-3 text-[12px] font-semibold text-slate-600"
        >
          模型库 <ChevronRight size={14} />
        </button>
      </header>
      </div>

      <Card title="默认模型" extra={defaultModel ? `${defaultModel.market} · ${defaultModel.type || '—'}` : ''}>
        {models.isLoading ? (
          <SkeletonBlock h={48} />
        ) : models.isError ? (
          <ErrorState message={errText(models.error)} onRetry={() => void models.refetch()} />
        ) : !defaultModel ? (
          <EmptyState
            title="还没有可用模型"
            hint="去桌面端训练一个 CN 模型，或让 QuantBot 帮你跑一次训练。"
          />
        ) : (
          <button
            type="button"
            onClick={() => navigate('/inference/models')}
            className="flex w-full items-center justify-between gap-3 text-left"
          >
            <div className="min-w-0">
              <div className="truncate text-[15px] font-bold text-slate-900">{defaultModel.name}</div>
              <div className="mt-1 flex gap-3 text-[11px] text-slate-500">
                <span>周期 {defaultModel.period || '—'}</span>
                <span>最近推理 {defaultModel.lastPredDate || '从未'}</span>
              </div>
            </div>
            <ChevronRight size={16} className="shrink-0 text-slate-400" />
          </button>
        )}
      </Card>

      <section className="m-card px-4 py-4">
        {activeJob ? (
          <div className="space-y-2">
            <div className="flex items-center justify-between text-[12px] font-semibold text-slate-700">
              <span className="inline-flex items-center gap-1.5">
                <Server size={13} className="text-indigo-500" />
                推理进行中
              </span>
              <span className="m-num text-slate-600">
                {activeJob.doneDays}/{activeJob.totalDays || '—'}
              </span>
            </div>
            <MiniBar
              value={activeJob.doneDays}
              max={activeJob.totalDays || 1}
              tone={statusTone(activeJob.status)}
            />
            <div className="text-[11px] text-slate-500">
              {activeJob.models} 个模型 · {activeJob.status}
            </div>
          </div>
        ) : (
          <>
            <PrimaryButton
              onClick={() => void openPreview()}
              disabled={selected.length < 2}
              loading={preview.isPending}
            >
              <span className="inline-flex items-center gap-1.5">
                <Play size={15} /> 运行推理 · {selected.length} 个模型
              </span>
            </PrimaryButton>
            {selected.length < 2 ? (
              <div className="mt-2 text-[11px] text-amber-600">
                补推任务至少需要 2 个模型（后端硬规则），当前只选了 {selected.length} 个。
              </div>
            ) : null}
          </>
        )}
        {create.isError ? (
          <div className="mt-2 text-[11px] text-rose-600">{errText(create.error)}</div>
        ) : null}
      </section>

      <SectionHeader title="模型推理信号" extra={defaultModel?.name ?? ''} />
      <Card>
        <div className="flex items-center gap-2">
          <span className="shrink-0 text-[12px] text-slate-500">截止数据日</span>
          <input
            type="date"
            value={signalDate}
            onChange={(e) => setSignalDate(e.target.value)}
            className="h-9 flex-1 rounded-lg border border-slate-200 bg-white px-2 text-[14px] text-slate-900 outline-none focus:border-indigo-400"
          />
          {defaultModel?.lastPredDate ? (
            <button
              type="button"
              onClick={() => setSignalDate(defaultModel.lastPredDate)}
              className="m-hit shrink-0 rounded-lg border border-slate-200 bg-white px-2 text-[11px] font-semibold text-slate-600"
            >
              最新
            </button>
          ) : null}
        </div>
      </Card>

      {!defaultModel ? (
        <Card>
          <div className="text-[12px] text-slate-500">先在「模型库」里选一个模型。</div>
        </Card>
      ) : (
        <RecentSignals modelId={defaultModel.id} endDate={signalDate} top={20} />
      )}

      <SectionHeader title="最近任务" extra={jobs.data?.length ? `${jobs.data.length} 条` : ''} />
      <Card padded={false}>
        {jobs.isLoading ? (
          <div className="px-4 py-3">
            <SkeletonBlock h={40} />
          </div>
        ) : !jobs.data?.length ? (
          <EmptyState title="暂无推理任务" hint="点上面的「运行推理」会给默认模型补推缺口。" />
        ) : (
          jobs.data.slice(0, 5).map((j) => (
            <ListRow
              key={j.id}
              title={`${j.models || '—'} 个模型 · ${j.status}`}
              sub={`覆盖 ${j.doneDays}/${j.totalDays || '—'} 日${j.createdAt ? ` · ${j.createdAt.slice(0, 16).replace('T', ' ')}` : ''}`}
              right={<span className={`font-bold ${j.status.toLowerCase() === 'failed' ? 'text-rose-600' : 'text-slate-600'}`}>{j.status}</span>}
            />
          ))
        )}
      </Card>

      {lastJob?.status?.toLowerCase() === 'failed' ? (
        <div className="rounded-xl border border-rose-100 bg-rose-50 px-3 py-2 text-[11px] text-rose-700">
          最近一次任务失败，去桌面端「模型管理 → 推理监控」看失败原因。
        </div>
      ) : null}

      <BottomSheet
        open={sheetOpen}
        title="确认运行推理"
        full
        onClose={() => setSheetOpen(false)}
        footer={
          <div className="flex gap-2">
            <PrimaryButton tone="neutral" onClick={() => setSheetOpen(false)}>
              取消
            </PrimaryButton>
            <PrimaryButton
              onClick={() => void confirmRun()}
              loading={create.isPending}
              disabled={preview.isError || selected.length < 2}
            >
              确认
            </PrimaryButton>
          </div>
        }
      >
        <div className="flex h-full min-h-0 flex-col gap-3">
          <div className="flex shrink-0 items-center justify-between">
            <span className="text-[12px] font-semibold text-slate-600">选择模型</span>
            <span className="text-[11px] text-slate-500">
              已选 <b className="m-num text-indigo-600">{selected.length}</b> 个 · 至少 2 个
            </span>
          </div>

          {/* 列表撑满剩余高度（全屏弹层不再下面一大块空白） */}
          <div className="min-h-0 flex-1 overflow-y-auto rounded-xl border border-slate-100">
            {candidates.map((m) => {
              const on = selected.includes(m.id);
              return (
                <button
                  key={m.id}
                  type="button"
                  onClick={() => toggleSelected(m.id)}
                  className={`flex w-full items-center gap-2.5 border-b border-slate-100 px-3 py-2.5 text-left transition-colors last:border-0 ${
                    on ? 'bg-indigo-50/60' : 'bg-transparent active:bg-slate-50'
                  }`}
                >
                  <span
                    aria-hidden
                    className={`flex h-4 w-4 shrink-0 items-center justify-center rounded border ${
                      on ? 'border-indigo-600 bg-indigo-600 text-white' : 'border-slate-300 bg-white'
                    }`}
                  >
                    {on ? <Check size={11} strokeWidth={3} /> : null}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-[12.5px] font-semibold text-slate-800">
                      {m.name}
                    </span>
                    <span className="mt-0.5 block truncate text-[10px] text-slate-500">
                      {m.market}
                      {m.type ? ` · ${m.type}` : ''}
                      {m.period ? ` · 周期 ${m.period}` : ''}
                      {m.lastPredDate ? ` · 最近推理 ${m.lastPredDate.slice(5)}` : ' · 未推理'}
                    </span>
                  </span>
                </button>
              );
            })}
            {!candidates.length ? (
              <div className="px-3 py-3 text-[12px] text-slate-500">没有可补推的用户模型。</div>
            ) : null}
          </div>

          {/* 补推概览：固定底部，短内容不再留大空白 */}
          <div className="shrink-0">
            {preview.isPending ? (
              <SkeletonBlock h={56} />
            ) : preview.isError ? (
              <ErrorState message={errText(preview.error)} onRetry={() => void openPreview()} />
            ) : (
              <div className="rounded-xl border border-slate-100 bg-slate-50/60 px-3.5 py-2.5">
                {preview.data?.days ? (
                  <>
                    <div className="text-[13px] text-slate-700">
                      将补推 <b className="m-num text-[15px] text-indigo-600">{preview.data.days}</b> 个交易日
                      {preview.data.dateFrom ? (
                        <span className="m-num ml-1 text-[11px] text-slate-500">
                          {preview.data.dateFrom} ~ {preview.data.dateTo}
                        </span>
                      ) : null}
                    </div>
                    <div className="mt-1 text-[11px] leading-relaxed text-slate-500">
                      任务在后台串行执行，可以关掉页面；随时回到这里看进度。
                    </div>
                  </>
                ) : (
                  <div className="flex items-center gap-1.5 text-[12.5px] font-semibold text-emerald-600">
                    <Check size={14} /> 已经是最新，无需补推
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </BottomSheet>
    </div>
  );
};

export default InferencePage;
