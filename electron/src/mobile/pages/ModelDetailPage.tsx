import React, { useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { ChevronLeft, ExternalLink } from 'lucide-react';
import { Card, ErrorState, Numeric, SectionHeader, SkeletonBlock, StatTile } from '../ui';
import { Sparkline } from '../charts';
import { useInferenceCoverage, useMarketRegime, useModelDetail } from '../api';
import { RecentSignals } from '../RecentSignals';
import { errText } from '../errors';

const InfoRow: React.FC<{ label: string; value: React.ReactNode }> = ({ label, value }) => (
  <div className="flex items-start justify-between gap-3 border-b border-slate-100 py-2 last:border-0">
    <span className="shrink-0 text-[12px] text-slate-500">{label}</span>
    <span className="min-w-0 text-right text-[13px] font-semibold text-slate-800">{value || '—'}</span>
  </div>
);

const ModelDetailPage: React.FC = () => {
  const { id = '' } = useParams();
  const navigate = useNavigate();
  const q = useModelDetail(id);
  const regime = useMarketRegime(id);
  const coverage = useInferenceCoverage(id);
  const [signalDate, setSignalDate] = useState('');

  React.useEffect(() => {
    if (signalDate) return;
    const d0 = coverage.data?.latest || q.data?.lastInferenceDate || '';
    if (d0) setSignalDate(d0);
  }, [coverage.data, q.data, signalDate]);
  const d = q.data;
  const regimeScores = (regime.data?.series ?? [])
    .map((p) => p.score)
    .filter((v): v is number => v !== null && Number.isFinite(v));

  return (
    <div className="m-page">
      <button
        type="button"
        onClick={() => navigate('/inference/models')}
        className="m-hit w-fit gap-0.5 rounded-full border border-slate-200 bg-white px-3 text-[12px] font-semibold text-slate-600"
      >
        <ChevronLeft size={14} /> 返回模型库
      </button>

      {q.isLoading ? (
        <div className="m-card px-4 py-4">
          <SkeletonBlock h={22} />
          <div className="mt-3 space-y-2">
            <SkeletonBlock h={14} />
            <SkeletonBlock h={14} />
            <SkeletonBlock h={14} />
          </div>
        </div>
      ) : q.isError ? (
        <Card>
          <ErrorState message={errText(q.error)} onRetry={() => void q.refetch()} />
        </Card>
      ) : !d ? null : (
        <>
          <header className="px-1">
            <div className="flex items-center gap-2">
              <h1 className="truncate text-[19px] font-black tracking-tight text-slate-900">{d.name}</h1>
              {d.isDefault ? (
                <span className="shrink-0 rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-bold text-indigo-700">
                  默认
                </span>
              ) : null}
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
              <span className="rounded bg-slate-100 px-1.5 py-0.5 font-bold text-slate-600">{d.market}</span>
              <span>{d.type || '—'}</span>
              <span>周期 {d.period || '—'}</span>
              {d.status ? <span className="text-slate-400">· {d.status}</span> : null}
            </div>
          </header>

          <SectionHeader title="推理" />
          <Card>
            <div className="grid grid-cols-2 gap-3">
              <StatTile
                label="最近推理日"
                size="sm"
                value={d.lastInferenceDate || coverage.data?.latest || '从未'}
              />
              <StatTile label="最近状态" size="sm" value={d.lastStatus || '—'} />
            </div>
          </Card>

          <SectionHeader title="推理覆盖" extra={coverage.data?.upToDate ? '已到最新' : ''} />
          <Card>
            {coverage.isLoading ? (
              <SkeletonBlock h={40} />
            ) : coverage.isError ? (
              <div className="text-[12px] text-slate-500">覆盖信息暂不可用</div>
            ) : (
              <div className="grid grid-cols-3 gap-2">
                <StatTile label="最新推理日" size="sm" value={coverage.data?.latest || '—'} />
                <StatTile label="覆盖天数" size="sm" value={coverage.data?.count ?? 0} />
                <StatTile label="缺口" size="sm" value={coverage.data?.gaps ?? 0} />
              </div>
            )}
          </Card>

          <SectionHeader title="大盘分析" extra={regime.data?.indexName || '近 90 日'} />
          <Card>
            {regime.isLoading ? (
              <SkeletonBlock h={56} />
            ) : regime.isError ? (
              <div className="text-[12px] text-slate-500">大盘分析暂不可用（需模型已有推理均分）</div>
            ) : !regime.data?.series.length ? (
              <div className="text-[12px] text-slate-500">暂无推理均分时序 —— 先跑一次推理。</div>
            ) : (
              <>
                <div className="flex items-center justify-between gap-3">
                  <div className="min-w-0">
                    <div className="text-[11px] text-slate-500">
                      最新均分 · {regime.data.latestDate || '—'}
                    </div>
                    <div className="m-num text-[26px] font-black leading-tight text-slate-900">
                      {regime.data.latestScore == null ? '—' : regime.data.latestScore.toFixed(4)}
                    </div>
                    <div className="mt-0.5 text-[11px] text-slate-500">
                      样本 {regime.data.latestCount || 0} 只 · 近 {regime.data.series.length} 日
                    </div>
                  </div>
                  {regimeScores.length > 2 ? (
                    <Sparkline values={regimeScores} width={108} height={46} byDirection={false} />
                  ) : null}
                </div>
                {regime.data.indexPoints.length > 1 ? (
                  <div className="mt-3 flex items-center justify-between border-t border-slate-100 pt-3">
                    <div className="min-w-0 text-[12px] text-slate-600">
                      {regime.data.indexName || '指数'} · 最新 {regime.data.indexPoints[regime.data.indexPoints.length - 1].date}
                    </div>
                    <Numeric value={regime.data.indexChangePct} digits={2} pct />
                  </div>
                ) : null}
                <div className="mt-2 text-[11px] leading-relaxed text-slate-500">
                  均分 = 当日全市场 pred 均值（信号日 T），指数按 T+1 对齐；完整口径与多指数对比在桌面端「模型管理 → 大盘分析」。
                </div>
              </>
            )}
          </Card>

          <SectionHeader title="推理信号" extra="最近 5 天" />
          <Card>
            <div className="flex items-center gap-2">
              <span className="shrink-0 text-[12px] text-slate-500">截止数据日</span>
              <input
                type="date"
                value={signalDate}
                onChange={(e) => setSignalDate(e.target.value)}
                className="h-9 flex-1 rounded-lg border border-slate-200 bg-white px-2 text-[14px] text-slate-900 outline-none focus:border-indigo-400"
              />
              {coverage.data?.latest ? (
                <button
                  type="button"
                  onClick={() => setSignalDate(coverage.data?.latest ?? '')}
                  className="m-hit shrink-0 rounded-lg border border-slate-200 bg-white px-2 text-[11px] font-semibold text-slate-600"
                >
                  最新
                </button>
              ) : null}
            </div>
          </Card>
          <RecentSignals modelId={id} endDate={signalDate} top={20} />

          <SectionHeader title="训练指标" extra={d.metrics.length ? `${d.metrics.length} 项` : ''} />
          {(() => {
            const r = d.ranking;
            const hasIc = r && (r.valIc != null || r.testIc != null || r.testIcir != null || r.valIcir != null);
            const hasAuc = r && (r.valAuc != null || r.testAuc != null);
            if (!hasIc && !hasAuc) return null;
            const pct = (v: number | null | undefined) =>
              v == null || !Number.isFinite(v) ? '—' : `${(v * 100).toFixed(2)}%`;
            const num = (v: number | null | undefined, dg = 3) =>
              v == null || !Number.isFinite(v) ? '—' : v.toFixed(dg);
            return (
              <Card>
                <div className="mb-2 text-[11px] font-semibold text-slate-500">
                  {hasIc ? '排序质量（验证 / 测试）' : '分类质量（AUC 口径）'}
                </div>
                <div className="grid grid-cols-3 gap-2">
                  {hasIc ? (
                    <>
                      <StatTile label="验证 IC" size="sm" value={num(r?.valIc)} />
                      <StatTile label="测试 IC" size="sm" value={num(r?.testIc)} />
                      <StatTile label="验证 ICIR" size="sm" value={num(r?.valIcir, 2)} />
                      <StatTile label="测试 ICIR" size="sm" value={num(r?.testIcir, 2)} />
                      <StatTile label="验证多空" size="sm" value={pct(r?.valLs)} />
                      <StatTile label="测试多空" size="sm" value={pct(r?.testLs)} />
                    </>
                  ) : (
                    <>
                      <StatTile label="验证 AUC" size="sm" value={num(r?.valAuc)} />
                      <StatTile label="测试 AUC" size="sm" value={num(r?.testAuc)} />
                    </>
                  )}
                </div>
                {!hasIc && hasAuc ? (
                  <div className="mt-2 rounded-lg bg-slate-50 px-3 py-2 text-[11px] leading-relaxed text-slate-500">
                    这是<b>分类目标</b>（涨/跌）模型：AUC/RMSE 衡量分类准确度，不是选股排序能力。
                    要看排序赚不赚钱，用下面的「推理信号」分数排名，或桌面端「测试集实盘力」（IC / 多空）。
                  </div>
                ) : null}
              </Card>
            );
          })()}
          <Card>
            {d.metrics.length ? (
              <>
                <div className="mb-2 text-[11px] font-semibold text-slate-500">全部指标（训练 / 验证 / 测试分列）</div>
                <div className="grid grid-cols-2 gap-x-4 gap-y-2">
                  {d.metrics.map((m) => (
                    <div key={m.key} className="min-w-0">
                      <div className="truncate text-[11px] text-slate-500">{m.key}</div>
                      <div className="m-num text-[14px] font-bold text-slate-900">{m.value}</div>
                    </div>
                  ))}
                </div>
              </>
            ) : (
              <div className="text-[12px] text-slate-500">这个模型没有落训练指标（可能是导入模型）。</div>
            )}
          </Card>

          {d.featureNames.length ? (
            <>
              <SectionHeader title="特征" extra={`共 ${d.featureNames.length} 个`} />
              <Card>
                <div className="flex flex-wrap gap-1.5">
                  {d.featureNames.slice(0, 24).map((f) => (
                    <span key={f} className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600">
                      {f}
                    </span>
                  ))}
                  {d.featureNames.length > 24 ? (
                    <span className="text-[10px] text-slate-400">… 还有 {d.featureNames.length - 24} 个</span>
                  ) : null}
                </div>
              </Card>
            </>
          ) : null}

          <SectionHeader title="产物完整性" />
          <Card>
            {d.assetGaps.length ? (
              <ul className="space-y-1 text-[12px] text-amber-700">
                {d.assetGaps.map((g) => (
                  <li key={g} className="rounded-lg bg-amber-50 px-2 py-1">
                    缺 {g}
                  </li>
                ))}
              </ul>
            ) : (
              <div className="text-[12px] text-emerald-600">健全：目录 / 脚本 / 权重 / 预测产物都在。</div>
            )}
          </Card>

          <SectionHeader title="基础信息" />
          <Card>
            <InfoRow label="模型 ID" value={<span className="m-num text-[11px]">{d.id}</span>} />
            <InfoRow label="市场" value={d.market} />
            <InfoRow label="类型" value={d.type || '—'} />
            <InfoRow label="预测周期" value={d.period || '—'} />
            <InfoRow label="创建时间" value={d.createdAt} />
            <InfoRow label="更新时间" value={d.updatedAt} />
          </Card>

          <button
            type="button"
            onClick={() => window.open('/index.html#/model-registry', '_blank')}
            className="m-hit justify-center gap-1.5 rounded-xl border border-slate-200 bg-white text-[13px] font-semibold text-slate-700"
          >
            <ExternalLink size={14} /> 在桌面端打开完整面板
          </button>

          <div className="px-1 text-[11px] leading-relaxed text-slate-500">
            训练曲线、特征重要性、回测明细这些重面板留在桌面端；手机上给的是「看模型靠不靠谱」的判断项：指标、推理覆盖、产物完整性。
          </div>
        </>
      )}
    </div>
  );
};

export default ModelDetailPage;
