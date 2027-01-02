import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ExternalLink, Grid3x3, LayoutGrid, ScatterChart, Search } from 'lucide-react';
import { SERVICE_ENDPOINTS } from '../../../config/services';
import { PAGE_LAYOUT } from '../../../config/pageLayout';
import { PageHeader } from '../../../components/layout/PageHeader';
import { IndexRibbon } from '../components/live/IndexRibbon';
import { PulseCards } from '../components/live/PulseCards';
import { IndustryTreemap } from '../components/live/IndustryTreemap';
import { HeatWall } from '../components/live/HeatWall';
import { MoneyQuadrant } from '../components/live/MoneyQuadrant';
import { RankPanel } from '../components/live/RankPanel';
import { IndustryDetailPanel } from '../components/live/IndustryDetailPanel';
import type {
  ColorMetric,
  LiveDetailStock,
  LiveIndustriesResponse,
  LiveIndustry,
  LiveIndustryDetailResponse,
  SizeMetric,
  WallSort,
} from '../components/live/types';

const LIVE_API = `${SERVICE_ENDPOINTS.USER_SERVICE}/market-analysis/live`;
const POLL_MS = 10_000;

type HeroView = 'treemap' | 'wall' | 'quadrant';

const VIEW_OPTIONS: Array<{ value: HeroView; label: string; icon: React.ReactNode }> = [
  { value: 'treemap', label: '矩形树图', icon: <LayoutGrid className="h-3.5 w-3.5" /> },
  { value: 'wall', label: '热力墙', icon: <Grid3x3 className="h-3.5 w-3.5" /> },
  { value: 'quadrant', label: '资金象限', icon: <ScatterChart className="h-3.5 w-3.5" /> },
];

const SIZE_OPTIONS: Array<{ value: SizeMetric; label: string }> = [
  { value: 'turnover', label: '成交额' },
  { value: 'members', label: '成分股数' },
];

const COLOR_OPTIONS: Array<{ value: ColorMetric; label: string }> = [
  { value: 'pct', label: '涨跌' },
  { value: 'breadth', label: '宽度' },
];

const WALL_SORT_OPTIONS: Array<{ value: WallSort; label: string }> = [
  { value: 'pct', label: '涨跌' },
  { value: 'turnover', label: '成交额' },
  { value: 'members', label: '成分股数' },
];

const fmtTime = (sec?: number) =>
  sec ? new Date(sec * 1000).toLocaleTimeString('zh-CN', { hour12: false }) : '--:--:--';

function authHeaders(): HeadersInit {
  const token = localStorage.getItem('access_token') || '';
  return token ? { Authorization: `Bearer ${token}` } : {};
}

export const MarketAnalysisPage: React.FC = () => {
  const [data, setData] = useState<LiveIndustriesResponse | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [selected, setSelected] = useState<LiveIndustry | null>(null);
  const [detail, setDetail] = useState<LiveDetailStock[]>([]);
  const [detailLoading, setDetailLoading] = useState(false);

  const [query, setQuery] = useState('');
  const [view, setView] = useState<HeroView>('treemap');
  const [sizeMetric, setSizeMetric] = useState<SizeMetric>('turnover');
  const [colorMetric, setColorMetric] = useState<ColorMetric>('pct');
  const [wallSort, setWallSort] = useState<WallSort>('pct');

  const industries = useMemo(() => data?.industries || [], [data]);
  const industriesRef = useRef<LiveIndustry[]>(industries);
  industriesRef.current = industries;
  const selectedRef = useRef<LiveIndustry | null>(null);
  selectedRef.current = selected;

  const load = useCallback(async () => {
    try {
      const res = await fetch(`${LIVE_API}/industries`, {
        headers: authHeaders(),
        cache: 'no-store',
      });
      const json = (await res.json()) as LiveIndustriesResponse;
      if (!res.ok || !json.ok) {
        throw new Error(json?.error || `HTTP ${res.status}`);
      }
      setData(json);
      setError('');

      const cur = selectedRef.current;
      if (cur) {
        const fresh = json.industries.find((x) => x.code === cur.code);
        if (fresh) setSelected(fresh);
      }
    } catch (e: any) {
      setError(e?.message || '实时行情加载失败');
    } finally {
      setLoading(false);
    }
  }, []);

  const loadDetail = useCallback(async (code: string) => {
    setDetailLoading(true);
    try {
      const res = await fetch(`${LIVE_API}/industry/${code}`, {
        headers: authHeaders(),
        cache: 'no-store',
      });
      const json = (await res.json()) as LiveIndustryDetailResponse;
      setDetail(res.ok && json.ok ? json.stocks || [] : []);
    } catch {
      setDetail([]);
    } finally {
      setDetailLoading(false);
    }
  }, []);

  useEffect(() => {
    let alive = true;
    let timer: number | undefined;
    const tick = async () => {
      await load();
      if (selectedRef.current) await loadDetail(selectedRef.current.code);
      if (alive) timer = window.setTimeout(tick, POLL_MS);
    };
    void tick();
    return () => {
      alive = false;
      if (timer) window.clearTimeout(timer);
    };
  }, [load, loadDetail]);

  useEffect(() => {
    if (!selected) {
      setDetail([]);
      return;
    }
    void loadDetail(selected.code);
  }, [selected?.code, loadDetail]);

  useEffect(() => {
    if (!selected) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setSelected(null);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [selected]);

  const handleSelect = useCallback((code: string) => {
    setSelected((prev) => {
      if (prev?.code === code) return null;
      return industriesRef.current.find((x) => x.code === code) || null;
    });
  }, []);

  const openOnlineData = useCallback(() => {
    const url = 'https://www.quantmindai.cn/market-live';
    const api = (window as any).electronAPI;
    if (api?.openExternal) {
      api.openExternal(url);
    } else {
      window.open(url, '_blank', 'noopener,noreferrer');
    }
  }, []);

  const visible = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return industries;
    return industries.filter(
      (x) => x.name.toLowerCase().includes(q) || x.code.toLowerCase().includes(q),
    );
  }, [industries, query]);

  const statusTone = error ? 'error' : data?.stale ? 'warn' : 'live';
  const statusDot =
    statusTone === 'error'
      ? 'bg-red-500'
      : statusTone === 'warn'
        ? 'bg-amber-500'
        : 'bg-emerald-500';
  const statusText = error
    ? '连接异常'
    : data?.stale
      ? `已收盘 ${fmtTime(data?.trade_ts)}`
      : `实时 ${fmtTime(data?.trade_ts)}`;

  return (
    <div className={PAGE_LAYOUT.outerClass}>
      <div className={PAGE_LAYOUT.frameClass}>
        <PageHeader
          eyebrow="MARKET ANALYSIS"
          market="CN"
          title="市场分析"
          badge={
            <span className="rounded-full border border-slate-200/70 bg-[#f2f2f7] px-2.5 py-0.5 text-[11px] font-bold text-[#007aff]">
              在线实时大屏 · DB5
            </span>
          }
          right={
            <div className="flex items-center gap-2 text-xs font-semibold">
              <div className="flex items-center gap-2 rounded-full border border-slate-200 bg-slate-50 px-3 py-1.5 text-slate-600 font-mono">
                <span className={`h-1.5 w-1.5 rounded-full ${statusDot}`} />
                <span>{statusText}</span>
              </div>
              <button
                type="button"
                onClick={openOnlineData}
                title="在浏览器中打开在线市场数据大屏"
                className="inline-flex items-center gap-1.5 rounded-full border border-[#007aff]/20 bg-[#f2f2f7] px-3.5 py-1.5 text-xs font-bold text-[#007aff] transition-colors hover:bg-[#e5e5ea] hover:border-[#007aff]/35"
              >
                <ExternalLink className="h-3.5 w-3.5" />
                在线数据
              </button>
            </div>
          }
        />

        {/* 主画布：保留顶部 Dock 之外的安全留白 */}
        <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto bg-[#f4f6f8] p-4 pb-[calc(var(--dock-height,64px)+12px)] custom-scrollbar xl:overflow-hidden">
          <IndexRibbon indices={data?.indices || []} />

          {error && (
            <div className="shrink-0 rounded-xl border border-red-200 bg-red-50 px-4 py-2 text-center text-xs font-bold text-red-700">
              行情暂不可用：{error}
              {data ? '（当前保留上一次成功数据）' : ''}
            </div>
          )}

          <PulseCards market={data?.market} industries={industries} onSelect={handleSelect} />

          {/* 主区：左 8 列三视图全景 + 右 4 列榜单 / 下钻 */}
          <section className="grid grid-cols-1 gap-3 xl:min-h-0 xl:flex-1 xl:grid-cols-12">
            <div className="flex flex-col gap-2.5 rounded-[22px] border border-slate-200/80 bg-white p-4 shadow-sm xl:col-span-8 xl:min-h-0">
              <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-2.5">
                <div className="flex flex-wrap items-center gap-2">
                  {/* 三视图切换 */}
                  <div className="flex items-center rounded-full border border-slate-200/80 bg-slate-100/80 p-0.5">
                    {VIEW_OPTIONS.map((o) => {
                      const active = o.value === view;
                      return (
                        <button
                          key={o.value}
                          type="button"
                          onClick={() => setView(o.value)}
                          className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-bold transition-colors ${
                            active
                              ? 'bg-white text-[#007aff] shadow-sm ring-1 ring-slate-200/70'
                              : 'text-slate-500 hover:text-slate-700'
                          }`}
                        >
                          {o.icon}
                          {o.label}
                        </button>
                      );
                    })}
                  </div>

                  {/* 面积 / 排序 */}
                  {view === 'wall' ? (
                    <div className="flex items-center gap-1 rounded-full border border-slate-200/80 bg-slate-50 px-2 py-0.5 text-[11px]">
                      <span className="px-1 font-bold text-slate-400">排序</span>
                      {WALL_SORT_OPTIONS.map((o) => (
                        <button
                          key={o.value}
                          type="button"
                          onClick={() => setWallSort(o.value)}
                          className={`rounded-full px-2.5 py-0.5 font-bold ${
                            wallSort === o.value
                              ? 'bg-[#f2f2f7] text-[#007aff] border border-slate-200/70'
                              : 'text-slate-500 hover:text-slate-700'
                          }`}
                        >
                          {o.label}
                        </button>
                      ))}
                    </div>
                  ) : (
                    <div className="flex items-center gap-1 rounded-full border border-slate-200/80 bg-slate-50 px-2 py-0.5 text-[11px]">
                      <span className="px-1 font-bold text-slate-400">
                        {view === 'quadrant' ? '气泡' : '面积'}
                      </span>
                      {SIZE_OPTIONS.map((o) => (
                        <button
                          key={o.value}
                          type="button"
                          onClick={() => setSizeMetric(o.value)}
                          className={`rounded-full px-2.5 py-0.5 font-bold ${
                            sizeMetric === o.value
                              ? 'bg-[#f2f2f7] text-[#007aff] border border-slate-200/70'
                              : 'text-slate-500 hover:text-slate-700'
                          }`}
                        >
                          {o.label}
                        </button>
                      ))}
                    </div>
                  )}

                  {/* 着色 */}
                  {view !== 'quadrant' && (
                    <div className="flex items-center gap-1 rounded-full border border-slate-200/80 bg-slate-50 px-2 py-0.5 text-[11px]">
                      <span className="px-1 font-bold text-slate-400">着色</span>
                      {COLOR_OPTIONS.map((o) => (
                        <button
                          key={o.value}
                          type="button"
                          onClick={() => setColorMetric(o.value)}
                          className={`rounded-full px-2.5 py-0.5 font-bold ${
                            colorMetric === o.value
                              ? 'bg-[#f2f2f7] text-[#007aff] border border-slate-200/70'
                              : 'text-slate-500 hover:text-slate-700'
                          }`}
                        >
                          {o.label}
                        </button>
                      ))}
                    </div>
                  )}
                </div>

                {/* 搜索行业 */}
                <div className="relative w-48">
                  <Search className="absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
                  <input
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                    placeholder="搜索行业名称或代码"
                    className="w-full rounded-full border border-slate-200 bg-slate-50/70 py-1 pl-8 pr-3 text-xs text-slate-700 placeholder-slate-400 outline-none focus:border-[#007aff]/30 focus:bg-white"
                  />
                </div>
              </div>

              <div className="min-h-[380px] flex-1 xl:min-h-0">
                {visible.length === 0 ? (
                  <div className="flex h-full w-full items-center justify-center rounded-xl border border-dashed border-slate-200 bg-slate-50/60 text-xs text-slate-400">
                    {loading ? '实时行情加载中…' : industries.length ? '没有匹配的行业' : '暂无实时行情数据'}
                  </div>
                ) : view === 'treemap' ? (
                  <IndustryTreemap
                    data={visible}
                    selectedCode={selected?.code}
                    onSelect={handleSelect}
                    sizeMetric={sizeMetric}
                    colorMetric={colorMetric}
                  />
                ) : view === 'wall' ? (
                  <HeatWall
                    data={visible}
                    selectedCode={selected?.code}
                    onSelect={handleSelect}
                    colorMetric={colorMetric}
                    sortBy={wallSort}
                  />
                ) : (
                  <MoneyQuadrant
                    data={visible}
                    selectedCode={selected?.code}
                    onSelect={handleSelect}
                    sizeMetric={sizeMetric}
                  />
                )}
              </div>
            </div>

            <aside className="flex max-h-[560px] flex-col rounded-[22px] border border-slate-200/80 bg-white p-4 shadow-sm xl:col-span-4 xl:max-h-none xl:min-h-0">
              {selected ? (
                <IndustryDetailPanel
                  industry={selected}
                  stocks={detail}
                  loading={detailLoading}
                  onBack={() => setSelected(null)}
                />
              ) : (
                <RankPanel data={visible} onSelect={handleSelect} />
              )}
            </aside>
          </section>
        </div>
      </div>
    </div>
  );
};

export default MarketAnalysisPage;
