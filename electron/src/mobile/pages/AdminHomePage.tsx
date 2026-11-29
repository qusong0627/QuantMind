/** 后台管理（手机端）：只做「看状态 + 一个动作」。
 *  - 看状态：系统资源健康度 + 数据同步/推理任务是否在跑
 *  - 一个动作：立即同步 A股数据（提交后台任务，可关页面；桌面端才有配置类操作） */

import React, { useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Activity,
  ChevronLeft,
  Cpu,
  Database,
  Gauge,
  HardDrive,
  MemoryStick,
  Play,
  RefreshCw,
  Server,
  Zap,
} from 'lucide-react';
import { BottomSheet, Card, ErrorState, PrimaryButton, SkeletonBlock } from '../ui';
import { MiniBar } from '../charts';
import { useBackfillJobs, useSyncProgress, useSystemLoad } from '../api';
import { apiClient } from '../../services/api-client';
import { errText } from '../errors';

type Level = 'ok' | 'warn' | 'bad';

const LEVEL_LABEL: Record<Level, string> = { ok: '正常', warn: '注意', bad: '需处理' };
const LEVEL_BG: Record<Level, string> = {
  ok: 'border-emerald-200 bg-emerald-50 text-emerald-700',
  warn: 'border-amber-200 bg-amber-50 text-amber-700',
  bad: 'border-rose-200 bg-rose-50 text-rose-700',
};
const LEVEL_BAR: Record<Level, string> = { ok: '#10b981', warn: '#f59e0b', bad: '#e11d48' };

const levelOf = (v: number | null, warn: number, bad: number): Level =>
  v == null ? 'ok' : v >= bad ? 'bad' : v >= warn ? 'warn' : 'ok';

const worst = (levels: Level[]): Level =>
  levels.includes('bad') ? 'bad' : levels.includes('warn') ? 'warn' : 'ok';

/** 资源格子（随主题：浅色卡 + 状态色条） */
const ResourceCell: React.FC<{
  icon: React.ReactNode;
  label: string;
  value: string;
  sub?: string;
  level: Level;
  pct: number | null;
}> = ({ icon, label, value, sub, level, pct }) => (
  <div className="rounded-xl border border-slate-100 bg-slate-50/60 p-2.5">
    <div className="flex items-center gap-1 text-[8.5px] font-bold uppercase tracking-widest text-slate-400">
      {icon}
      {label}
    </div>
    <div className="mt-1 flex items-baseline gap-1">
      <span className="m-num text-[19px] font-black leading-none text-slate-900">{value}</span>
      {sub ? <span className="truncate text-[9px] text-slate-400">{sub}</span> : null}
    </div>
    <div className="mt-1.5 h-1 rounded-full bg-slate-200/70">
      {pct != null ? (
        <div
          className="h-full rounded-full"
          style={{ width: `${Math.max(1, Math.min(100, pct))}%`, background: LEVEL_BAR[level] }}
        />
      ) : null}
    </div>
  </div>
);

const Row: React.FC<{
  icon: React.ReactNode;
  title: string;
  status: string;
  statusTone?: string;
  bar?: { value: number; max: number; tone: 'ok' | 'warn' | 'bad' | 'accent' };
  detail?: string;
}> = ({ icon, title, status, statusTone = 'text-slate-700', bar, detail }) => (
  <div className="flex items-center gap-3 py-2.5">
    <span className="grid h-9 w-9 shrink-0 place-items-center rounded-xl bg-slate-50 text-slate-500">
      {icon}
    </span>
    <div className="min-w-0 flex-1">
      <div className="flex items-baseline justify-between gap-2">
        <span className="text-[12px] font-bold text-slate-700">{title}</span>
        <span className={`m-num shrink-0 text-[11px] font-bold ${statusTone}`}>{status}</span>
      </div>
      {bar ? (
        <div className="mt-1">
          <MiniBar value={bar.value} max={bar.max} tone={bar.tone} />
        </div>
      ) : null}
      {detail ? <div className="mt-0.5 truncate text-[9.5px] text-slate-400">{detail}</div> : null}
    </div>
  </div>
);

const AdminHomePage: React.FC = () => {
  const navigate = useNavigate();
  const qc = useQueryClient();
  const load = useSystemLoad();
  const progress = useSyncProgress();
  const jobs = useBackfillJobs();

  const [confirmOpen, setConfirmOpen] = useState(false);
  const [taskId, setTaskId] = useState<string | null>(null);

  // 触发后的任务状态：与数据同步页同一端点
  const taskStatus = useQuery({
    queryKey: ['m', 'admin-sync-task', taskId],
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
      return s === 'SUCCESS' || s === 'FAILURE' ? false : 4000;
    },
    retry: 0,
  });

  const trigger = useMutation({
    mutationFn: async () => {
      const body = await apiClient.post<any>('/api/v1/admin/data-platform/daily-sync', { market: 'CN' });
      return String((body as { data?: { task_id?: string } })?.data?.task_id ?? '');
    },
    onSuccess: (id) => {
      setConfirmOpen(false);
      setTaskId(id || null);
      void qc.invalidateQueries({ queryKey: ['m', 'sync-progress'] });
    },
  });

  const memRatio =
    load.data?.memUsed != null && load.data?.memTotal
      ? (load.data.memUsed / load.data.memTotal) * 100
      : null;
  const cpuLevel = levelOf(load.data?.cpu ?? null, 60, 85);
  const memLevel = levelOf(memRatio, 85, 93);
  const diskLevel = levelOf(load.data?.disk ?? null, 80, 90);
  const gpuLevel = levelOf(load.data?.gpuTemp ?? null, 80, 90);
  const health = worst([cpuLevel, memLevel, diskLevel, gpuLevel]);

  const activeJob = useMemo(
    () =>
      (jobs.data ?? []).find((j) =>
        ['running', 'queued', 'pending'].includes(j.status.toLowerCase()),
      ),
    [jobs.data],
  );
  const syncBusy = Boolean(progress.data && progress.data.step !== 'idle');
  const taskText =
    taskStatus.data?.status === 'SUCCESS'
      ? '同步完成'
      : taskStatus.data?.status === 'FAILURE'
        ? `同步失败：${taskStatus.data.error || '未知原因'}`
        : taskStatus.data?.status === 'STARTED'
          ? '同步执行中…'
          : taskId
            ? '任务排队中…'
            : '';
  const taskTone =
    taskStatus.data?.status === 'SUCCESS'
      ? 'text-emerald-600'
      : taskStatus.data?.status === 'FAILURE'
        ? 'text-rose-600'
        : 'text-indigo-600';

  return (
    <div className="m-page">
      <header className="flex items-center justify-between gap-2">
        <div className="min-w-0">
          <div className="text-[9px] font-black uppercase tracking-[0.22em] text-indigo-500">
            Admin Console
          </div>
          <div className="mt-0.5 text-[21px] font-black tracking-tight text-slate-900">后台管理</div>
          <div className="mt-0.5 text-[10.5px] text-slate-500">只做「看状态 + 一个动作」· 配置回桌面端</div>
        </div>
        <button
          type="button"
          onClick={() => navigate('/mine')}
          className="m-hit shrink-0 gap-0.5 rounded-full border border-slate-200 bg-white px-3 text-[12px] font-semibold text-slate-600"
        >
          <ChevronLeft size={14} /> 返回
        </button>
      </header>

      {/* 系统健康头图 */}
      <section>
        {load.isError ? (
          <Card>
            <ErrorState message={errText(load.error)} onRetry={() => void load.refetch()} />
          </Card>
        ) : load.isLoading ? (
          <Card>
            <SkeletonBlock h={120} />
          </Card>
        ) : (
          <div className="m-card p-3.5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-1.5 text-[10px] font-bold uppercase tracking-widest text-slate-500">
                <Server size={12} /> 系统资源
              </div>
              <span className={`rounded-full border px-2 py-0.5 text-[9.5px] font-black ${LEVEL_BG[health]}`}>
                <Activity size={9} className="mr-0.5 inline" />
                {LEVEL_LABEL[health]}
              </span>
            </div>
            <div className="mt-2 grid grid-cols-2 gap-2">
              <ResourceCell
                icon={<Cpu size={10} />}
                label="CPU"
                value={load.data?.cpu != null ? `${Math.round(load.data.cpu)}%` : '—'}
                level={cpuLevel}
                pct={load.data?.cpu ?? null}
              />
              <ResourceCell
                icon={<MemoryStick size={10} />}
                label="内存"
                value={load.data?.memUsed != null ? `${Math.round(load.data.memUsed)}G` : '—'}
                sub={load.data?.memTotal ? `/ ${Math.round(load.data.memTotal)}G` : undefined}
                level={memLevel}
                pct={memRatio}
              />
              <ResourceCell
                icon={<HardDrive size={10} />}
                label="磁盘"
                value={load.data?.disk != null ? `${Math.round(load.data.disk)}%` : '—'}
                level={diskLevel}
                pct={load.data?.disk ?? null}
              />
              <ResourceCell
                icon={<Zap size={10} />}
                label="GPU"
                value={load.data?.gpuUtil != null ? `${Math.round(load.data.gpuUtil)}%` : '—'}
                sub={
                  load.data?.gpuTemp != null
                    ? `${Math.round(load.data.gpuTemp)}°C`
                    : load.data?.gpuName
                      ? load.data.gpuName.replace('NVIDIA ', '')
                      : undefined
                }
                level={gpuLevel}
                pct={load.data?.gpuUtil ?? null}
              />
            </div>
            <div className="mt-2 flex items-center justify-between text-[8.5px] text-slate-400">
              <span>阈值：资源 ≥85% 注意 · ≥90% 需处理</span>
              <button
                type="button"
                onClick={() => void load.refetch()}
                className="inline-flex items-center gap-1 text-slate-400 active:text-indigo-600"
              >
                <RefreshCw size={9} className={load.isFetching ? 'animate-spin' : ''} /> 刷新
              </button>
            </div>
          </div>
        )}
      </section>

      {/* 运行状态 */}
      <Card padded={false}>
        <div className="flex items-center justify-between px-3.5 pt-2.5">
          <span className="flex items-center gap-1.5 text-[11px] font-black uppercase tracking-[0.14em] text-slate-500">
            <Gauge size={12} className="text-indigo-500" /> 运行状态
          </span>
          <span className="text-[9px] text-slate-400">自动刷新</span>
        </div>
        <div className="divide-y divide-slate-100 px-3.5">
          <Row
            icon={<Database size={15} />}
            title="数据同步"
            status={
              syncBusy
                ? `${progress.data?.step ?? '执行中'} ${progress.data?.pct != null ? `${Math.round(progress.data.pct)}%` : ''}`
                : '空闲'
            }
            statusTone={syncBusy ? 'text-indigo-600' : 'text-emerald-600'}
            bar={
              syncBusy
                ? { value: progress.data?.pct ?? 0, max: 100, tone: 'accent' }
                : undefined
            }
            detail={syncBusy ? progress.data?.detail : '没有正在执行的数据同步'}
          />
          <Row
            icon={<Play size={15} />}
            title="推理任务"
            status={
              activeJob
                ? `${activeJob.doneDays}/${activeJob.totalDays || '—'} 日`
                : '空闲'
            }
            statusTone={activeJob ? 'text-indigo-600' : 'text-emerald-600'}
            bar={
              activeJob
                ? { value: activeJob.doneDays, max: activeJob.totalDays || 1, tone: 'accent' }
                : undefined
            }
            detail={
              activeJob
                ? `${activeJob.models} 个模型 · ${activeJob.status}`
                : `最近任务 ${jobs.data?.length ?? 0} 条 · 无运行中的补推`
            }
          />
          {taskText ? (
            <Row
              icon={<RefreshCw size={15} className={taskStatus.isFetching ? 'animate-spin' : ''} />}
              title="本次同步任务"
              status={taskText}
              statusTone={taskTone}
              detail={taskId ? `任务 ${taskId.slice(0, 10)}…` : undefined}
            />
          ) : null}
        </div>
        {trigger.isError ? (
          <div className="px-3.5 pb-2 text-[10px] text-rose-600">{errText(trigger.error)}</div>
        ) : null}
      </Card>

      {/* 一个动作 */}
      <Card>
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="text-[12px] font-black text-slate-800">立即同步 A股数据</div>
            <div className="mt-0.5 text-[10px] leading-relaxed text-slate-500">
              依次更新 parquet → PG → Qlib 缓存；后台执行，可关页面，进度在上方「数据同步」。
            </div>
          </div>
          <span className="shrink-0 rounded-full bg-amber-50 px-2 py-0.5 text-[9px] font-bold text-amber-700">
            写数据 · 谨慎
          </span>
        </div>
        <div className="mt-2">
          <PrimaryButton onClick={() => setConfirmOpen(true)} disabled={syncBusy || trigger.isPending}>
            <span className="inline-flex items-center gap-1.5">
              <Play size={14} /> {syncBusy ? '同步进行中…' : '立即同步 A股'}
            </span>
          </PrimaryButton>
        </div>
      </Card>

      <div className="px-1 pb-2 text-[10px] leading-relaxed text-slate-400">
        用户 / 股票池 / 特征目录 / 训练数据集等配置类操作留在桌面端；手机端不做。
      </div>

      <BottomSheet
        open={confirmOpen}
        title="确认立即同步？"
        onClose={() => setConfirmOpen(false)}
        footer={
          <div className="flex gap-2">
            <PrimaryButton tone="neutral" onClick={() => setConfirmOpen(false)}>
              取消
            </PrimaryButton>
            <PrimaryButton onClick={() => trigger.mutate()} loading={trigger.isPending}>
              确认同步
            </PrimaryButton>
          </div>
        }
      >
        <div className="space-y-2 text-[12px] leading-relaxed text-slate-600">
          <p>会为 A股 触发一次完整的每日同步（QuantDB parquet → PG → Qlib 缓存），耗时可能较长。</p>
          <p className="text-slate-500">任务在后台串行执行，提交后可以关掉页面，稍后回来这里看状态。</p>
          <p className="text-slate-400">若盘中正在使用实时行情，不影响行情通道；同步只写历史数据。</p>
        </div>
      </BottomSheet>
    </div>
  );
};

export default AdminHomePage;
