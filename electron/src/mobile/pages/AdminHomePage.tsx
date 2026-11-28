import React from 'react';
import { useNavigate } from 'react-router-dom';
import { ChevronLeft } from 'lucide-react';
import { Card, ErrorState, ListRow, SectionHeader, SkeletonBlock, StatTile } from '../ui';
import { useBackfillJobs, useSyncProgress, useSystemLoad } from '../api';
import { MiniBar } from '../charts';
import { errText } from '../errors';

const AdminHomePage: React.FC = () => {
  const navigate = useNavigate();
  const load = useSystemLoad();
  const progress = useSyncProgress();
  const jobs = useBackfillJobs();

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
        <div className="text-[20px] font-black tracking-tight text-slate-900">后台管理</div>
        <div className="mt-0.5 text-[11px] text-slate-500">手机端只做「看状态 + 一个动作」</div>
      </header>

      <Card title="服务器资源">
        {load.isError ? (
          <ErrorState message={errText(load.error)} onRetry={() => void load.refetch()} />
        ) : load.isLoading ? (
          <SkeletonBlock h={48} />
        ) : (
          <div className="grid grid-cols-2 gap-3">
            <div>
              <StatTile label="CPU" size="sm" value={load.data?.cpu != null ? `${Math.round(load.data.cpu)}%` : '—'} />
              <div className="mt-1">
                <MiniBar value={load.data?.cpu ?? 0} max={100} tone={(load.data?.cpu ?? 0) >= 85 ? 'bad' : (load.data?.cpu ?? 0) >= 60 ? 'warn' : 'ok'} />
              </div>
            </div>
            <div>
              <StatTile
                label="内存"
                size="sm"
                value={load.data?.memUsed != null ? `${Math.round(load.data.memUsed)}G` : '—'}
                sub={load.data?.memTotal ? `/ ${Math.round(load.data.memTotal)}G` : undefined}
              />
            </div>
            <div>
              <StatTile label="磁盘" size="sm" value={load.data?.disk != null ? `${Math.round(load.data.disk)}%` : '—'} />
              <div className="mt-1">
                <MiniBar value={load.data?.disk ?? 0} max={100} tone={(load.data?.disk ?? 0) >= 90 ? 'bad' : 'ok'} />
              </div>
            </div>
            <div>
              <StatTile
                label="GPU"
                size="sm"
                value={load.data?.gpuUtil != null ? `${Math.round(load.data.gpuUtil)}%` : '—'}
                sub={load.data?.gpuName ? load.data.gpuName.replace('NVIDIA ', '') : undefined}
              />
            </div>
          </div>
        )}
      </Card>

      <Card title="同步与推理">
        <div className="space-y-2">
          <div className="flex items-center justify-between text-[12px]">
            <span className="font-semibold text-slate-700">数据同步</span>
            <span className="m-num text-slate-600">
              {progress.data && progress.data.step !== 'idle' ? `${progress.data.step} ${progress.data.pct ?? ''}%` : '空闲'}
            </span>
          </div>
          <div className="flex items-center justify-between text-[12px]">
            <span className="font-semibold text-slate-700">推理任务</span>
            <span className="m-num text-slate-600">{jobs.data?.length ?? 0} 条</span>
          </div>
        </div>
      </Card>

      <SectionHeader title="更多" extra="配置项留在桌面端" />
      <Card padded={false}>
        <ListRow title="数据管理" sub="市场数据日 / 覆盖率 / 立即同步" onClick={() => navigate('/mine/sync')} />
        <ListRow title="推理监控" sub="默认模型 / 一键补推 / 最近任务" onClick={() => navigate('/inference')} />
        <ListRow title="风控 / 订单 / 系统设置" sub="P1：只读页，正在接" right={<span className="text-[11px] text-slate-400">待接入</span>} />
      </Card>

      <div className="px-1 text-[11px] leading-relaxed text-slate-500">
        移动端不做配置类操作：用户、股票池、特征目录、训练数据集这些请回桌面端。
      </div>
    </div>
  );
};

export default AdminHomePage;
