import React, { useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { ChevronLeft, ExternalLink } from 'lucide-react';
import { Card, Chip, ErrorState, SectionHeader, SkeletonBlock, StatTile } from '../ui';
import { RegimeChart } from '../charts';
import { useInferenceCoverage, useMarketRegime, useModelDetail } from '../api';
import { RecentSignals } from '../RecentSignals';
import { SignalReturnsTable } from '../SignalReturnsTable';
import { SignalEvalPanel } from '../SignalEvalPanel';
import { ModelPerformanceCard } from '../ModelPerformanceCard';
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
  const [indexOffset, setIndexOffset] = useState(1);
  const regime = useMarketRegime(id, 90, indexOffset);
  const coverage = useInferenceCoverage(id);
  const [signalDate, setSignalDate] = useState('');
  const [regimeIdx, setRegimeIdx] = useState<string[]>([]);

  // 数据/对齐方式变化后：选择收敛到实际可用指数（默认首个），不静默画空线；
  // 用户手动清空（仅均分）后不再自动塞回
  const regimeIndices = regime.data?.indices;
  const regimeTouched = React.useRef(false);
  React.useEffect(() => {
    const avail = regimeIndices ?? [];
    if (!avail.length) return;
    setRegimeIdx((prev) => {
      const kept = prev.filter((c) => avail.some((i) => i.code === c));
      if (kept.length === prev.length && prev.length > 0) return prev;
      if (regimeTouched.current) return kept;
      return kept.length ? kept : [avail[0].code];
    });
  }, [regimeIndices]);
  const toggleRegimeIdx = (code: string) => {
    regimeTouched.current = true;
    setRegimeIdx((prev) => (prev.includes(code) ? prev.filter((c) => c !== code) : [...prev, code]));
  };

  React.useEffect(() => {
    if (signalDate) return;
    const d0 = coverage.data?.latest || q.data?.lastInferenceDate || '';
    if (d0) setSignalDate(d0);
  }, [coverage.data, q.data, signalDate]);
  const d = q.data;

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

          <SectionHeader
            title="大盘分析"
            extra={
              regime.data
                ? `近 ${regime.data.series.length} 日 · T+${regime.data.indexOffset}`
                : '近 90 日'
            }
          />
          <Card>
            {regime.isLoading ? (
              <SkeletonBlock h={168} />
            ) : regime.isError ? (
              <div className="text-[12px] text-slate-500">大盘分析暂不可用（需模型已有推理均分）</div>
            ) : !regime.data?.series.length ? (
              <div className="text-[12px] text-slate-500">暂无推理均分时序 —— 先跑一次推理。</div>
            ) : (
              (() => {
                const rd = regime.data!;
                const indices = rd.indices ?? [];
                const selected = indices.filter((i) => regimeIdx.includes(i.code));
                const primary = selected[0] ?? indices[0];
                // 单选有成分映射的指数时，均分按该指数范围算（与桌面口径一致）
                const scoped = selected.length === 1 ? selected[0] : null;
                const scopedPts = scoped?.points.filter((p) => p.score != null) ?? [];
                const useScoped = Boolean(
                  scoped &&
                    scoped.points.length > 0 &&
                    scopedPts.length >= Math.max(2, Math.floor(scoped.points.length * 0.6)),
                );
                const scoreSeries = useScoped
                  ? scopedPts.map((p) => ({ date: p.date, score: p.score as number }))
                  : rd.series;
                const scoreLabel = useScoped && scoped ? `均分（${scoped.name}）` : '均分（全市场）';
                const lastPoint = [...scoreSeries].reverse().find((p) => p.score != null);
                const bull = rd.thresholds.bull;
                const bear = rd.thresholds.bear;
                const bullDays = scoreSeries.filter((p) => p.score != null && p.score >= bull).length;
                const bearDays = scoreSeries.filter((p) => p.score != null && p.score < bear).length;
                const lastScore = lastPoint?.score ?? rd.latestScore;
                const lastRegime =
                  lastScore == null ? '' : lastScore >= bull ? 'bull' : lastScore < bear ? 'bear' : 'sideways';
                const regimeChip =
                  lastRegime === 'bull'
                    ? { label: '偏强', cls: 'bg-rose-50 text-rose-600' }
                    : lastRegime === 'bear'
                      ? { label: '偏弱', cls: 'bg-emerald-50 text-emerald-600' }
                      : { label: '震荡', cls: 'bg-slate-100 text-slate-500' };
                return (
                  <>
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0">
                        <div className="text-[11px] text-slate-500">
                          {scoreLabel} · {lastPoint?.date || rd.latestDate || '—'}（信号日 T）
                        </div>
                        <div className="m-num text-[26px] font-black leading-tight text-slate-900">
                          {lastScore == null ? '—' : lastScore.toFixed(4)}
                        </div>
                        <div className="mt-0.5 text-[11px] text-slate-500">
                          近 {scoreSeries.length} 日 · 最新样本{' '}
                          {(useScoped
                            ? (scoped?.points[scoped.points.length - 1]?.count ?? rd.latestCount)
                            : rd.latestCount
                          ).toLocaleString()}{' '}
                          只
                        </div>
                      </div>
                      <span className={`shrink-0 rounded-full px-2 py-0.5 text-[11px] font-bold ${regimeChip.cls}`}>
                        {regimeChip.label}
                      </span>
                    </div>

                    {indices.length ? (
                      <>
                        <div className="m-scroll-x mt-2 flex gap-2">
                          {indices.map((i) => (
                            <Chip
                              key={i.code}
                              active={regimeIdx.includes(i.code)}
                              onClick={() => toggleRegimeIdx(i.code)}
                            >
                              {i.name}
                            </Chip>
                          ))}
                          {selected.length ? (
                            <Chip
                              active={false}
                              onClick={() => {
                                regimeTouched.current = true;
                                setRegimeIdx([]);
                              }}
                            >
                              仅均分
                            </Chip>
                          ) : null}
                        </div>
                        <div className="mt-1.5 flex items-center gap-2">
                          <span className="shrink-0 text-[10px] text-slate-400">指数对齐</span>
                          {[0, 1, 2].map((n) => (
                            <Chip
                              key={n}
                              active={indexOffset === n}
                              onClick={() => setIndexOffset(n)}
                            >
                              T+{n}
                            </Chip>
                          ))}
                          <span className="text-[9.5px] text-slate-400">
                            {indexOffset === 1 ? '次日可交易口径' : indexOffset === 0 ? '同日期' : `T+${indexOffset}`}
                          </span>
                        </div>
                      </>
                    ) : null}

                    <div className="mt-1">
                      <RegimeChart
                        series={scoreSeries}
                        indices={selected.map((i) => ({ code: i.code, name: i.name, points: i.points }))}
                        thresholds={rd.thresholds}
                      />
                    </div>

                    <div className="mt-2 grid grid-cols-3 gap-2 border-t border-slate-100 pt-2">
                      <div>
                        <div className="text-[10px] text-slate-400">{primary?.name ?? '指数'} 区间</div>
                        <div
                          className={`m-num text-[13px] font-bold ${
                            primary?.changePct == null
                              ? 'text-slate-500'
                              : primary.changePct > 0
                                ? 'm-up'
                                : primary.changePct < 0
                                  ? 'm-down'
                                  : 'text-slate-500'
                          }`}
                        >
                          {primary?.changePct == null
                            ? '—'
                            : `${primary.changePct > 0 ? '+' : primary.changePct < 0 ? '−' : ''}${Math.abs(primary.changePct).toFixed(2)}%`}
                        </div>
                      </div>
                      <div>
                        <div className="text-[10px] text-slate-400">偏强 / 偏弱天数</div>
                        <div className="m-num text-[13px] font-bold text-slate-800">
                          <span className="m-up">{bullDays}</span>
                          <span className="mx-0.5 text-slate-300">/</span>
                          <span className="m-down">{bearDays}</span>
                          <span className="ml-1 text-[10px] font-normal text-slate-400">
                            /{scoreSeries.length} 日
                          </span>
                        </div>
                      </div>
                      <div>
                        <div className="text-[10px] text-slate-400">指数口径</div>
                        <div className="truncate text-[12px] font-semibold text-slate-700">
                          {primary?.scope === 'constituents'
                            ? `成分股${primary.constituentCount ? `（${primary.constituentCount}）` : ''}`
                            : primary?.scope === 'exchange'
                              ? '交易所'
                              : '全市场'}
                        </div>
                      </div>
                    </div>

                    <div className="mt-2 text-[11px] leading-relaxed text-slate-500">
                      {scoreLabel} = 当日该范围 pred 均值（信号日 T）；指数按窗口首日=100
                      归一、右轴显示，按 T+{rd.indexOffset} 对齐。背景带按阈值 {'>'}
                      {rd.thresholds.bull.toFixed(3)} 偏强、{'<'}
                      {rd.thresholds.bear.toFixed(3)} 偏弱划分；点按图表看当日读数，可多选指数叠加。
                    </div>
                  </>
                );
              })()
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

          <SignalReturnsTable modelId={id} topN={20} />

          <ModelPerformanceCard model={d} />

          {/* 测试集实盘力：滚动 3 个月、可执行口径；未计算时一键计算 */}
          <SignalEvalPanel modelId={id} />

          {d.featureNames.length || d.featureCategories.length ? (
            <>
              <SectionHeader
                title="特征工程"
                extra={d.featureNames.length ? `${d.featureNames.length} 维` : ''}
              />
              <Card>
                {d.featureCategories.length ? (
                  <div className="mb-2 flex flex-wrap gap-1.5">
                    {d.featureCategories.map((c) => (
                      <span
                        key={c}
                        className="rounded-full bg-indigo-50 px-2 py-0.5 text-[10px] font-bold text-indigo-700"
                      >
                        {c}
                      </span>
                    ))}
                  </div>
                ) : null}
                {d.featureNames.length ? (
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
                ) : null}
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
