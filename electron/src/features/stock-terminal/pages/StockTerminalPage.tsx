/** 个股终端 — 搜索驱动展示：顶部搜索 + 左右布局（左 K线大图·推理分数底部副图 + 右详情） */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { CandlestickChart, Search, Layers, Building2, Database, TrendingUp, TrendingDown, Info } from 'lucide-react';
import { message, Select } from 'antd';
import { PAGE_LAYOUT } from '../../../config/pageLayout';
import { StockListItem, StockProfile, KlineBar } from '../types';
import { stockTerminalService, type KlineAdjust } from '../services/stockTerminalService';
import { modelTrainingService } from '../../../services/modelTrainingService';
import { StockSearchBar } from '../components/StockSearchBar';
import { type Point as ScorePoint } from '../components/InferenceScoreChart';
import { KlineChart, type IndicatorConfig } from '../components/kline/KlineChart';
import { OverviewTab } from '../components/OverviewTab';
import { FinancialsTab, ValuationTab, ChipFlowTab, MarginTab, SentimentTab, HoldersTab } from '../components/tabs/P2Tabs';
import { NewsTab } from '../components/tabs/NewsTab';
import { L2FeatureCard } from '../components/L2FeatureCard';
import { normalizeSymbol } from '../../../utils/portfolioUtils';
import {
  useRealtimeSnapshots,
  REALTIME_POLL_INTERVAL_MS,
  normalizeTradeDate,
  canAppendRealtimeBar,
} from '../../../services/realtimeSnapshotService';

type DetailTab = 'overview' | 'financials' | 'valuation' | 'chipflow' | 'margin' | 'sentiment' | 'holders' | 'news' | 'l2';

const DETAIL_TABS: { id: DetailTab; label: string }[] = [
  { id: 'overview', label: '概况' },
  { id: 'financials', label: '财务' },
  { id: 'valuation', label: '估值' },
  { id: 'chipflow', label: '筹码' },
  { id: 'margin', label: '融资' },
  { id: 'sentiment', label: '形态' },
  { id: 'holders', label: '股东' },
  { id: 'news', label: '资讯' },
  { id: 'l2', label: 'L2' },
];

const KLINE_PERIODS: { key: 'daily' | 'weekly' | 'monthly'; label: string }[] = [
  { key: 'daily', label: '日K' },
  { key: 'weekly', label: '周K' },
  { key: 'monthly', label: '月K' },
];

/** 复权方式切换项：与后端 /market/kline 的 adjust 参数对应 */
const KLINE_ADJUSTS: { key: KlineAdjust; label: string }[] = [
  { key: 'none', label: '不复权' },
  { key: 'qfq', label: '前复权' },
  { key: 'hfq', label: '后复权' },
];

/** K 线指标配置：模块级常量，避免每次 render 生成新对象导致图表 option 重算 */
const KLINE_CONFIG: IndicatorConfig = { ma: true, subplots: ['vol'] };

function resampleBars(bars: KlineBar[], period: 'weekly' | 'monthly'): KlineBar[] {
  const map = new Map<string, KlineBar[]>();
  for (const b of bars) {
    const key = period === 'weekly' ? weekKey(b.date) : b.date.slice(0, 7);
    if (!map.has(key)) map.set(key, []);
    map.get(key)!.push(b);
  }
  return [...map.entries()].sort((a, b) => a[0].localeCompare(b[0])).map(([, grp]) => ({
    date: period === 'weekly' ? grp[grp.length - 1].date : `${grp[0].date.slice(0, 7)}-01`,
    open: grp[0].open,
    high: Math.max(...grp.map((g) => g.high)),
    low: Math.min(...grp.map((g) => g.low)),
    close: grp[grp.length - 1].close,
    volume: grp.reduce((s, g) => s + (g.volume ?? 0), 0),
  }));
}

function weekKey(date: string): string {
  const d = new Date(date + 'T00:00:00');
  const day = (d.getDay() + 6) % 7;
  d.setDate(d.getDate() - day);
  return d.toISOString().slice(0, 10);
}

export default function StockTerminalPage() {
  const [selected, setSelected] = useState<StockListItem | null>(null);
  const [profile, setProfile] = useState<StockProfile | null>(null);
  const [rawDailyBars, setRawDailyBars] = useState<KlineBar[]>([]);
  const [barsLoading, setBarsLoading] = useState(false);
  const [period, setPeriod] = useState<'daily' | 'weekly' | 'monthly'>('daily');
  const [adjust, setAdjust] = useState<KlineAdjust>('qfq');
  const [signalDate, setSignalDate] = useState<string | undefined>(undefined);
  const [detailTab, setDetailTab] = useState<DetailTab>('overview');
  const [watchlist, setWatchlist] = useState<Set<string>>(new Set());
  const [scorePoints, setScorePoints] = useState<ScorePoint[]>([]);
  const [scoreLoading, setScoreLoading] = useState(false);
  // 多模型切换：当前选中模型（undefined=默认模型）+ 下拉模型列表
  const [modelId, setModelId] = useState<string | undefined>(undefined);
  const [scoreModels, setScoreModels] = useState<Array<{ model_id: string; display_name?: string }>>([]);
  const [modelName, setModelName] = useState<string>('');
  const [scoreLast, setScoreLast] = useState<{ value: number; date: string; up: boolean } | null>(null);

  // 拉起推理分数：喂给 K线底部分数副图 + 顶部最近分数 + 模型下拉列表。
  // 不渲染独立折线图组件，分数统一由 K线底部副图承载（与主图同 x 轴对齐）。
  useEffect(() => {
    if (!selected) {
      setScorePoints([]);
      setScoreLast(null);
      setScoreModels([]);
      setScoreLoading(false);
      return;
    }
    let cancelled = false;
    setScoreLoading(true);
    setScorePoints([]);
    setScoreLast(null);
    const code = normalizeSymbol(selected.symbol);
    modelTrainingService
      .getStockInferenceHistory(code, 750, modelId || undefined)
      .then((resp) => {
        if (cancelled) return;
        const pts: ScorePoint[] = (resp.items ?? [])
          .filter((it) => it.fusion_score != null)
          .map((it) => ({
            date: String(it.trade_date).slice(0, 10),
            value: Number(it.fusion_score),
            side: it.signal_side ? String(it.signal_side) : null,
          }))
          .sort((a, b) => a.date.localeCompare(b.date));
        setScorePoints(pts);
        const last = pts[pts.length - 1];
        setScoreLast(last && typeof last.value === 'number'
          ? { value: Number(last.value), date: last.date, up: Number(last.value) >= 0 }
          : null);
        const models = resp.models ?? [];
        setScoreModels(models);
        const chosen = modelId ? models.find((m) => m.model_id === modelId) : models[0];
        setModelName(chosen ? (chosen.display_name || chosen.model_id || '') : '');
      })
      .catch(() => {
        if (!cancelled) {
          setScorePoints([]);
          setScoreLast(null);
        }
      })
      .finally(() => {
        if (!cancelled) setScoreLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [selected, modelId]);

  // 自选星标：用户股票池 favorites（与全局股票池对齐）
  useEffect(() => {
    let cancelled = false;
    import('../../../services/userStockPoolService')
      .then(({ listUserPoolSymbols, USER_POOL_FAVORITES }) =>
        listUserPoolSymbols(USER_POOL_FAVORITES).then((symbols) => {
          if (!cancelled) setWatchlist(new Set(symbols.map((s) => normalizeSymbol(String(s)))));
        }),
      )
      .catch(() => {
        if (!cancelled) setWatchlist(new Set());
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const handleSelect = useCallback((item: StockListItem) => {
    setSelected(item);
    setDetailTab('overview');
    setSignalDate(undefined);
  }, []);

  // K 线柱点击 → 该日记为「点选日」，右侧 profile 与各 Tab 的 asof 全部跟随
  const handleBarClick = useCallback((bar: KlineBar) => {
    setSignalDate(bar.date);
  }, []);

  // 分数副图数据：保持稳定引用，避免每次 render 让 KlineChart 重算 option
  const scoreSubplotPoints = useMemo(
    () => scorePoints.map((p) => ({ date: p.date, value: p.value })),
    [scorePoints],
  );

  // 页头展示的分数：点选历史日时取该日（含之前最近一条）的分数，未点选时为最新分数，
  // 与右侧详情 / 各 Tab 的 asof 口径保持一致
  const scoreShown = useMemo(() => {
    if (!scorePoints.length) return null;
    if (!signalDate) return scoreLast;
    const hit = [...scorePoints].reverse().find((p) => p.date <= signalDate);
    return hit ? { value: hit.value, date: hit.date, up: hit.value >= 0 } : null;
  }, [scorePoints, signalDate, scoreLast]);

  // 详情随选中+信号日联动
  useEffect(() => {
    if (!selected) {
      setProfile(null);
      return;
    }
    let cancelled = false;
    stockTerminalService.getProfile(normalizeSymbol(selected.symbol), signalDate).then((p) => {
      if (!cancelled) setProfile(p);
    });
    return () => {
      cancelled = true;
    };
  }, [selected, signalDate]);

  // K线随选中+复权方式联动；取数回 2 年（≈500 根）不硬截断——首屏由 dataZoom
  // 聚焦最近 200 根，滑条可向左拖回看更早日期；周/月由日K重采样。
  useEffect(() => {
    if (!selected) {
      setRawDailyBars([]);
      return;
    }
    let cancelled = false;
    setBarsLoading(true);
    const endD = new Date();
    const startD = new Date(endD);
    startD.setFullYear(startD.getFullYear() - 2);
    const iso = (d: Date) => d.toISOString().slice(0, 10);
    stockTerminalService
      .getDailyKline(normalizeSymbol(selected.symbol), 500, adjust, iso(startD), iso(endD))
      .then((items) => {
        if (cancelled) return;
        setRawDailyBars(items);
      })
      .catch(() => {
        if (!cancelled) {
          setRawDailyBars([]);
          message.error('K线加载失败');
        }
      })
      .finally(() => {
        if (!cancelled) setBarsLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [selected, adjust]);

  // 远端行情 Redis（quantmindai.cn db3）30 秒轮询：仅在 QuantDB 尚未入库当日时补充动态K线与现价/涨跌幅
  const selectedSymbols = useMemo(
    () => (selected ? [normalizeSymbol(selected.symbol)] : []),
    [selected],
  );
  const { snapshots: liveSnapshots } = useRealtimeSnapshots(selectedSymbols, {
    enabled: Boolean(selected),
    intervalMs: REALTIME_POLL_INTERVAL_MS,
  });
  const liveSnap = selected ? liveSnapshots[normalizeSymbol(selected.symbol)] ?? null : null;

  const lastQuantDbDate = rawDailyBars.length ? normalizeTradeDate(rawDailyBars[rawDailyBars.length - 1].date) : '';
  const profileTradeDateNorm = normalizeTradeDate(profile?.trade_date);
  const quantDbLatestDate = [lastQuantDbDate, profileTradeDateNorm]
    .filter(Boolean)
    .sort()
    .pop() ?? '';
  const liveSnapDateNorm = normalizeTradeDate(liveSnap?.trade_date);
  const hasNewerLiveSnap = Boolean(
    liveSnap && liveSnapDateNorm && (!quantDbLatestDate || liveSnapDateNorm > quantDbLatestDate),
  );
  // 未点选历史日且 QuantDB 尚未覆盖快照交易日时，页头/右侧价格与概况卡优先显示实时行情；QuantDB 入库后自动回落 QuantDB
  const useLiveQuote = !signalDate && hasNewerLiveSnap;

  const displayProfile = useMemo<StockProfile | null>(() => {
    if (!profile) return null;
    if (!useLiveQuote || !liveSnap) return profile;
    const priceRatio =
      profile.close && profile.close > 0 ? liveSnap.price / profile.close : null;
    const liveTotalMv =
      profile.total_share && profile.total_share > 0
        ? (liveSnap.price * profile.total_share) / 1e8
        : profile.total_mv != null && priceRatio != null
          ? profile.total_mv * priceRatio
          : profile.total_mv;
    const liveFloatMv =
      profile.float_mv != null && priceRatio != null
        ? profile.float_mv * priceRatio
        : profile.float_mv;
    return {
      ...profile,
      close: liveSnap.price,
      pct_change: liveSnap.change_pct,
      trade_date: liveSnap.trade_date,
      total_mv: liveTotalMv,
      float_mv: liveFloatMv,
    };
  }, [profile, useLiveQuote, liveSnap]);

  const lastDailyBar = rawDailyBars.length ? rawDailyBars[rawDailyBars.length - 1] : null;
  const canAppendLiveBar = useMemo(
    () =>
      canAppendRealtimeBar({
        lastBar: lastDailyBar,
        snapshot: liveSnap,
        adjust,
      }),
    [lastDailyBar, liveSnap, adjust],
  );

  const bars = useMemo(() => {
    const merged = canAppendLiveBar && liveSnap
      ? [
          ...rawDailyBars,
          {
            date: liveSnapDateNorm,
            open: liveSnap.open,
            high: liveSnap.high,
            low: liveSnap.low,
            close: liveSnap.price,
            // 上游 Redis Volume 单位为手，QuantDB 日K成交量单位为股，A 股乘 100 对齐副图量能高度
            volume: liveSnap.volume > 0 ? liveSnap.volume * 100 : 0,
            amount: liveSnap.amount,
          },
        ]
      : rawDailyBars;
    if (period !== 'daily' && merged.length) {
      return resampleBars(merged, period);
    }
    return merged;
  }, [rawDailyBars, canAppendLiveBar, liveSnap, liveSnapDateNorm, period]);

  const displayClose = useLiveQuote && liveSnap
    ? liveSnap.price
    : (profile?.close ?? selected?.close ?? null);
  const displayPctChange = useLiveQuote && liveSnap
    ? liveSnap.change_pct
    : (profile?.pct_change ?? selected?.pct_change ?? null);
  const displayTradeDate = useLiveQuote && liveSnap
    ? liveSnap.trade_date
    : (profile?.trade_date ?? '');
  const up = (displayPctChange ?? 0) >= 0;

  // 首屏缩放窗口：默认聚焦最近 200 根；根数不足 200 时全显（周/月重采样后根数少）
  const zoomStart = bars.length > 200 ? Number((100 - (200 / bars.length) * 100).toFixed(1)) : 0;

  return (
    /* 统一标准全屏卡片布局（PAGE_LAYOUT 标准外框） */
    <div className={PAGE_LAYOUT.outerClass}>
      <div className={PAGE_LAYOUT.frameClass}>
        {/* 顶栏：标题 + 居中搜索框（1fr auto 1fr 网格保证搜索框视口严格居中，不随右侧内容宽度偏移）+ 价格/模型 */}
        <header className={PAGE_LAYOUT.headerClass} style={{ height: `${PAGE_LAYOUT.headerHeight}px`, display: 'grid', gridTemplateColumns: '1fr auto 1fr', alignItems: 'center' }}>
          <div className="flex items-center gap-3 min-w-0 justify-self-start">
            <div className="w-10 h-10 bg-indigo-50 border border-indigo-100 rounded-2xl flex items-center justify-center shrink-0">
              <CandlestickChart className="w-5 h-5 text-indigo-600" />
            </div>
            <div className="flex items-center min-w-0">
              <h1 className="text-lg font-bold text-slate-800 tracking-tight whitespace-nowrap">个股终端</h1>
            </div>
          </div>
          <div className="justify-self-center min-w-0 w-full max-w-[560px]">
            <StockSearchBar onSelect={handleSelect} watchlistSymbols={watchlist} />
          </div>
          {selected && (
            <div className="hidden md:flex items-center gap-2 text-[11px] text-slate-500 justify-self-end">
              <span className="font-mono font-bold text-slate-700">{selected.symbol}</span>
              <span className="text-slate-300">·</span>
              <span className={`font-mono font-bold ${up ? 'text-red-600' : 'text-emerald-600'}`}>
                {displayClose != null ? displayClose.toFixed(3) : '--'}
                {displayPctChange != null ? ` ${up ? '+' : ''}${displayPctChange.toFixed(2)}%` : ''}
              </span>
              {useLiveQuote && (
                <span className="rounded-md border border-indigo-100 bg-indigo-50 px-1.5 py-0.5 text-[10px] font-bold text-indigo-600">
                  实时
                </span>
              )}
              <span className="text-slate-300">·</span>
              <Select
                size="small"
                style={{ width: 130 }}
                placeholder="默认模型"
                value={modelId ?? undefined}
                onChange={(v) => setModelId(v === 'default' ? undefined : (v as string | undefined))}
                popupMatchSelectWidth={false}
                allowClear
                options={[
                  { value: 'default', label: '默认模型' },
                  ...scoreModels.map((m) => ({ value: m.model_id, label: m.display_name || m.model_id })),
                ]}
              />
            </div>
          )}
        </header>
        {selected && (
          <div className="mx-0 px-4 py-2 bg-indigo-50/50 border-b border-slate-200/70 flex items-center gap-2.5">
            <div className="w-6 h-6 rounded-lg bg-indigo-100/80 flex items-center justify-center shrink-0">
              <Info className="w-3.5 h-3.5 text-indigo-600" />
            </div>
            <p className="text-xs leading-none text-slate-600 flex-1">
              <span className="font-bold text-slate-700">模型推理分说明：</span>
              基于历史行情与模型权重离线推导，用于刻画个股在全市场截面中的<span className="font-semibold text-slate-700">相对收益与风险分位</span>；与 K 线价格绝对走势相反，受全市场分布与波动共同影响，<span className="font-semibold text-slate-700">不以绝对值论高低</span>，宜作横向对比与趋势参考。
            </p>
          </div>
        )}

        {/* 主体 */}
        {!selected ? (
          <div className="flex-1 flex flex-col items-center justify-center gap-3 bg-[#f4f6f8] p-8 text-center">
            <div className="w-14 h-14 rounded-2xl bg-indigo-50 border border-indigo-100 flex items-center justify-center">
              <Search className="w-6 h-6 text-indigo-600" />
            </div>
            <div className="text-sm font-bold text-slate-700">在上方搜索框输入代码或名称开始</div>
            <div className="text-xs text-slate-400 max-w-[420px] leading-relaxed">
              不会预加载全量列表，输入关键词后联想最相关的 8 只股票；选中后左侧展示历史K线与默认模型推理分，右侧展示个股详情。
            </div>
            {/* 数据提示：一句话引导下载完整数据包并保持更新 */}
            <div className="flex items-center gap-1.5 text-[11px] text-slate-400">
              <Database className="w-3.5 h-3.5 shrink-0 text-slate-300" />
              <span>温馨提示：请先下载完整行情数据包并保持每日更新，否则可能搜不到标的、K线或推理分为空。</span>
            </div>
          </div>
        ) : (
          <div className="flex flex-1 min-h-0 overflow-hidden bg-[#f4f6f8] p-4 gap-4">
            {/* 左侧：K线大图（推理分数在底部独立副图，与主图 x 轴对齐） */}
            <div className="flex-1 min-w-0 flex flex-col overflow-hidden">
              {/* K线卡 */}
              <div className="flex-1 min-h-0 flex flex-col rounded-3xl bg-white border border-slate-200/70 shadow-sm overflow-hidden">
                <div className="flex items-center justify-between px-4 py-2.5 border-b border-slate-100 bg-slate-50/60 shrink-0">
                  <div className="flex items-center gap-4 min-w-0">
                    <span className="text-xs font-black text-slate-700 truncate">
                      {selected.name} <span className="font-mono text-[11px] text-slate-400">{selected.symbol}</span>
                    </span>
                    {(profile || useLiveQuote) && (
                      <span className="flex items-center gap-1.5">
                        <span className={`text-[11px] font-mono font-bold ${up ? 'text-red-600' : 'text-emerald-600'}`}>
                          {displayClose != null ? displayClose.toFixed(3) : '--'} {up ? '+' : ''}{(displayPctChange ?? 0).toFixed(2)}%
                        </span>
                        {useLiveQuote && (
                          <span className="rounded-md border border-indigo-100 bg-indigo-50 px-1.5 py-0.5 text-[10px] font-bold text-indigo-600">
                            实时
                          </span>
                        )}
                      </span>
                    )}
                    {scoreShown && (
                      <span className="flex items-center gap-2 shrink-0 text-[11px]">
                        <span className="text-slate-300">·</span>
                        <span className="flex items-center gap-0.5 text-slate-500">
                          {scoreShown.up
                            ? <TrendingUp className="w-3 h-3 text-red-600" />
                            : <TrendingDown className="w-3 h-3 text-emerald-500" />}
                          <span className="font-mono font-bold text-slate-700">{scoreShown.value.toFixed(4)}</span>
                        </span>
                      </span>
                    )}
                    {modelName && <span className="hidden xl:inline text-[10px] font-mono text-indigo-500 truncate max-w-[120px]">· {modelName}</span>}
                    {signalDate && (
                      <span className="shrink-0 text-[10px] px-1.5 py-0.5 rounded-md bg-indigo-50 border border-indigo-100 text-indigo-600 font-bold">
                        历史 {signalDate}
                      </span>
                    )}
                    {useLiveQuote && !canAppendLiveBar && lastQuantDbDate && (
                      <span
                        className="shrink-0 text-[10px] px-1.5 py-0.5 rounded-md bg-amber-50 border border-amber-200 text-amber-700 font-bold"
                        title={`本地日线仅覆盖至 ${lastQuantDbDate}，与实时快照（${liveSnapDateNorm}）不同步或口径不一致，K线图不再拼接`}
                      >
                        K线滞后至 {lastQuantDbDate}
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    <div className="flex items-center gap-1 p-1 bg-slate-100 rounded-full shrink-0">
                      {KLINE_PERIODS.map((p) => (
                        <button
                          key={p.key}
                          onClick={() => setPeriod(p.key)}
                          className={`px-3 py-1 rounded-full text-[11px] font-bold transition-colors ${period === p.key ? 'bg-white text-indigo-600 shadow-sm' : 'text-slate-500 hover:text-slate-700'}`}
                        >
                          {p.label}
                        </button>
                      ))}
                      <div className="w-px h-4 bg-slate-200 mx-1" />
                      {KLINE_ADJUSTS.map((a) => (
                        <button
                          key={a.key}
                          onClick={() => setAdjust(a.key)}
                          className={`px-2.5 py-1 rounded-full text-[11px] font-bold transition-colors ${adjust === a.key ? 'bg-white text-indigo-600 shadow-sm' : 'text-slate-500 hover:text-slate-700'}`}
                        >
                          {a.label}
                        </button>
                      ))}
                    </div>
                  </div>
                </div>
                <div className="flex-1 min-h-0 p-2 flex flex-col">
                  {barsLoading ? (
                    <div className="h-full flex items-center justify-center text-xs text-slate-400">K线加载中…</div>
                  ) : bars.length ? (
                    <div className="flex-1 min-h-0">
                      <KlineChart
                        bars={bars}
                        config={KLINE_CONFIG}
                        period={period}
                        scorePoints={scoreSubplotPoints}
                        showScoreSubplot={true}
                        scoreLoading={scoreLoading}
                        zoomStart={zoomStart}
                        zoomEnd={100}
                        selectedDate={signalDate}
                        onBarClick={handleBarClick}
                      />
                    </div>
                  ) : (
                    <div className="h-full flex items-center justify-center text-xs text-slate-400">暂无K线</div>
                  )}
                </div>
              </div>
            </div>

            {/* 右侧：详情 — 400px 定宽，上 2/5 下 3/5，概念标签横向排列、超 400 换行 */}
            <div className="w-[400px] max-w-[400px] shrink-0 flex flex-col rounded-3xl bg-white border border-slate-200/80 shadow-sm overflow-hidden">
              {/* 上方：头部 + 概念标签（纯内容高度，横向排列、超宽换行） */}
              <div className="shrink-0 flex flex-col overflow-hidden border-b border-slate-100">
                <div className="px-4 py-3 bg-slate-50/60 shrink-0">
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2 min-w-0">
                        <span className="w-7 h-7 rounded-lg bg-indigo-50 border border-indigo-100 flex items-center justify-center text-indigo-600 shrink-0">
                          <Building2 className="w-3.5 h-3.5" />
                        </span>
                        <span className="text-[15px] font-black text-slate-800 truncate">{profile?.name ?? selected.name}</span>
                        <span className="shrink-0 text-[10px] font-mono px-1.5 py-0.5 rounded-md bg-white border border-slate-200 text-slate-500">
                          {profile?.symbol ?? selected.symbol}
                        </span>
                      </div>
                      <div className="mt-1 flex items-center gap-2 flex-wrap text-[11px]">
                        <span className={`font-mono font-bold ${up ? 'text-red-600' : 'text-emerald-600'}`}>
                          {displayClose != null ? displayClose.toFixed(3) : '--'} {up ? '+' : ''}
                          {(displayPctChange ?? 0).toFixed(2)}%
                        </span>
                        {useLiveQuote && (
                          <span className="rounded-md border border-indigo-100 bg-indigo-50 px-1 py-0.2 text-[10px] font-bold text-indigo-600">
                            实时
                          </span>
                        )}
                        <span className="text-slate-300">·</span>
                        <span className="text-slate-500">{profile?.board ?? selected.board ?? '--'}</span>
                        {profile?.industry && (
                          <>
                            <span className="text-slate-300">·</span>
                            <span className="text-slate-500 truncate">{profile.industry}</span>
                          </>
                        )}
                      </div>
                    </div>
                    {(displayTradeDate || profile?.trade_date) && (
                      <span className="shrink-0 flex items-center gap-1 text-[10px] text-slate-400 bg-white border border-slate-200 rounded-full px-2 py-1">
                        <Layers className="w-3 h-3" />
                        {displayTradeDate || profile?.trade_date}
                      </span>
                    )}
                  </div>
                  {profile && (profile.index_membership.length > 0 || profile.concepts.length > 0) && (
                    <div className="mt-2.5 space-y-1.5 max-w-[400px]">
                      {profile.index_membership.length > 0 && (
                        <div className="flex gap-1.5 items-start">
                          <span className="text-[10px] font-bold text-slate-400 shrink-0 pt-0.5">宽基</span>
                          <div className="flex flex-wrap gap-1.5 min-w-0 flex-1">
                            {profile.index_membership.map((m) => (
                              <span key={m.index_code} className="shrink-0 text-[10px] px-2 py-0.5 rounded-full bg-indigo-50 text-indigo-600 border border-indigo-100 font-bold">
                                {m.index_name}
                              </span>
                            ))}
                          </div>
                        </div>
                      )}
                      {profile.concepts.length > 0 && (
                        <div className="flex gap-1.5 items-start">
                          <span className="text-[10px] font-bold text-slate-400 shrink-0 pt-0.5">概念</span>
                          <div className="flex flex-wrap gap-1.5 min-w-0 flex-1 max-w-[368px]">
                            {profile.concepts.map((c) => (
                              <span key={c} className="shrink-0 text-[10px] px-2 py-0.5 rounded-full bg-amber-50 text-amber-700 border border-amber-100">
                                {c}
                              </span>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </div>
                </div>

              {/* 下方：Tab + 详情体（占剩余全部高度） */}
              <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
                <div className="px-3 py-2 border-b border-slate-100 bg-white shrink-0">
                  <div className="grid grid-cols-5 gap-1.5">
                    {DETAIL_TABS.map((t) => (
                      <button
                        key={t.id}
                        onClick={() => setDetailTab(t.id)}
                        className={`px-2 py-1.5 rounded-full text-[11px] font-bold border transition-colors ${detailTab === t.id ? 'bg-indigo-600 text-white border-indigo-600 shadow-sm' : 'bg-slate-50 text-slate-600 border-slate-200 hover:bg-white hover:border-slate-300'}`}
                      >
                        {t.label}
                      </button>
                    ))}
                  </div>
                </div>
                <div className="flex-1 min-h-0 overflow-y-auto p-3 pb-16 bg-[#f6f8fa] custom-scrollbar">
                  <div className={detailTab === 'overview' ? '[&>div]:!grid-cols-1 [&>div]:!gap-3' : ''}>
                    {detailTab === 'overview' && (
                      <OverviewTab profile={displayProfile} liveSnapshot={useLiveQuote ? liveSnap : null} />
                    )}
                    {detailTab === 'financials' && <FinancialsTab symbol={selected.symbol} asof={signalDate} />}
                    {detailTab === 'valuation' && <ValuationTab symbol={selected.symbol} asof={signalDate} />}
                    {detailTab === 'chipflow' && <ChipFlowTab symbol={selected.symbol} asof={signalDate} />}
                    {detailTab === 'margin' && <MarginTab symbol={selected.symbol} asof={signalDate} />}
                    {detailTab === 'sentiment' && <SentimentTab symbol={selected.symbol} asof={signalDate} />}
                    {detailTab === 'holders' && <HoldersTab symbol={selected.symbol} asof={signalDate} />}
                    {detailTab === 'news' && <NewsTab symbol={selected.symbol} />}
                    {detailTab === 'l2' && <L2FeatureCard l2={profile?.l2_features ?? null} signalDate={profile?.signal_date ?? null} />}
                  </div>
                </div>
              </div>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
