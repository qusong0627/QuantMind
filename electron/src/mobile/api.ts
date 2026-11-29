/** 移动端数据层：只做「取数 + 归一化」，不在这里做业务判断。
 *  全部走现有 services/api-client（自动带 JWT），路径一律写全 `/api/v1/...`。 */

import { keepPreviousData, useInfiniteQuery, useMutation, useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { apiClient } from '../services/api-client';
import { usePrefs } from './prefs';
import { stripHtml } from './htmlText';

export interface IndexQuote {
  symbol: string;
  name: string;
  price: number;
  change: number;
  changePct: number;
  tradeDate: string;
  /** realtime=盘中实时 / last_tick=收盘 tick / eod=日线 */
  source: 'realtime' | 'last_tick' | 'eod';
  quoteTime: string;
}

export interface MarketOverview {
  indices: IndexQuote[];
  lastUpdate: string;
  /** realtime / last_tick / eod（整条指数条的聚合口径） */
  mode: 'realtime' | 'last_tick' | 'eod';
  asOf: string;
}

function num(v: unknown): number | null {
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function str(v: unknown): string {
  return typeof v === 'string' ? v : v == null ? '' : String(v);
}

/** 行情/列表类的刷新间隔：跟随「显示设置」里的刷新频率（0 = 手动） */
function useRefreshMs(): number | false {
  const prefs = usePrefs();
  return prefs.refreshSec > 0 ? prefs.refreshSec * 1000 : false;
}

// ─────────────────────────── 行情概览 ───────────────────────────

export function useMarketOverview() {
  const refresh = useRefreshMs();
  return useQuery({
    queryKey: ['m', 'market-overview'],
    queryFn: async (): Promise<MarketOverview> => {
      const body = await apiClient.get<any>('/api/v1/market/overview', { market: 'CN' });
      const data = body?.data ?? body ?? {};
      const rows: any[] = Array.isArray(data.indices) ? data.indices : [];
      return {
        indices: rows.map((r) => ({
          symbol: str(r.symbol),
          name: str(r.name) || str(r.symbol),
          price: num(r.price) ?? 0,
          change: num(r.change) ?? 0,
          changePct: num(r.change_percent) ?? 0,
          tradeDate: str(r.trade_date),
          source: 'eod' as const,
          quoteTime: str(r.trade_date),
        })),
        lastUpdate: str(data.last_update),
        mode: 'eod' as const,
        asOf: '',
      };
    },
    refetchInterval: refresh,
    staleTime: 15_000,
  });
}

/** 指数行情条（轻量版：/market/quotes，EOD 60s 缓存 + 远端行情总线实时叠加） */
export function useIndexQuotes() {
  return useQuery({
    queryKey: ['m', 'index-quotes'],
    queryFn: async (): Promise<MarketOverview> => {
      const body = await apiClient.get<any>('/api/v1/market/quotes', { market: 'CN' });
      const data = body?.data ?? body ?? {};
      const rows: any[] = Array.isArray(data.quotes) ? data.quotes : [];
      const asOf = str(data.as_of);
      const modeRaw = str(data.mode);
      return {
        indices: rows.map((r) => {
          const src = str(r.source);
          return {
            symbol: str(r.symbol),
            name: str(r.name) || str(r.symbol),
            price: num(r.price) ?? 0,
            change: num(r.change) ?? 0,
            changePct: num(r.change_percent) ?? 0,
            tradeDate: str(r.trade_date),
            source: src === 'realtime' || src === 'last_tick' ? src : 'eod',
            quoteTime: str(r.quote_time),
          };
        }),
        lastUpdate: asOf || str(rows[0]?.quote_time ?? rows[0]?.trade_date ?? ''),
        mode: modeRaw === 'realtime' || modeRaw === 'last_tick' ? modeRaw : 'eod',
        asOf,
      };
    },
    refetchInterval: 15_000,
    staleTime: 10_000,
    retry: 1,
  });
}

// ─────────────────────────── 机构择时 ───────────────────────────

export interface TimingSnapshot {
  mode?: string;
  asOf: string;
  label: string;
  exposure: number;
  exposureAlt: number | null;
  tftZ: number | null;
  mlpZ: number | null;
  staleDays: number;
  sharpe: number | null;
  ann: number | null;
  windowN: number;
  equity: Array<{ date: string; nav: number }>;
  /** 买入持有对照（同日轴） */
  equityBuyHold: Array<{ date: string; nav: number }>;
  /** 月度收益（近 15 个月，小数） */
  monthly: Array<{ month: string; ret: number }>;
}

export function useTiming() {
  const refresh = useRefreshMs();
  return useQuery({
    queryKey: ['m', 'timing'],
    queryFn: async (): Promise<TimingSnapshot | null> => {
      try {
        const d = await apiClient.get<any>('/api/v1/market-analysis/timing-v2');
        const eq = d?.performance?.equity;
        const dates: string[] = eq?.dates && Array.isArray(eq.dates) ? (eq.dates as string[]) : [];
        const curve = (arr: unknown): Array<{ date: string; nav: number }> =>
          dates.map((date, i) => ({ date, nav: Number(Array.isArray(arr) ? arr[i] : 0) }));
        return {
          mode: str(d?.mode) || 'tft_mlp',
          asOf: str(d?.as_of),
          label: str(d?.signal?.label) || '—',
          exposure: num(d?.signal?.exposure) ?? 0,
          exposureAlt: num(d?.signal?.exposure_alt),
          tftZ: num(d?.signal?.tft_z),
          mlpZ: num(d?.signal?.mlp_z),
          staleDays: num(d?.stale_trading_days) ?? 0,
          sharpe: num(d?.performance?.combined?.sharpe),
          ann: num(d?.performance?.combined?.ann),
          windowN: num(d?.performance?.combined?.n) ?? 0,
          equity: curve(eq?.combined),
          equityBuyHold: curve(eq?.buy_hold),
          monthly: (Array.isArray(d?.performance?.monthly) ? d.performance.monthly : []).map((m: any) => ({
            month: str(m.month),
            ret: num(m.ret) ?? 0,
          })),
        };
      } catch {
        return null;
      }
    },
    refetchInterval: refresh,
    staleTime: 60_000,
  });
}

// ─────────────────────────── 推理任务 ───────────────────────────

export interface BackfillJob {
  id: string;
  status: string;
  totalDays: number;
  doneDays: number;
  models: number;
  createdAt: string;
}

export function useBackfillJobs() {
  const refresh = useRefreshMs();
  return useQuery({
    queryKey: ['m', 'backfill-jobs'],
    queryFn: async (): Promise<BackfillJob[]> => {
      const body = await apiClient.get<any>('/api/v1/models/inference/backfill-jobs');
      const rows: any[] = Array.isArray(body) ? body : body?.items ?? body?.jobs ?? body?.data ?? [];
      return rows.map((r) => {
        const totals = r.totals ?? {};
        return {
          id: str(r.job_id ?? r.jobId),
          status: str(r.status),
          totalDays: num(r.total_days ?? totals.days) ?? 0,
          doneDays: num(r.completed_days ?? totals.completed_days) ?? 0,
          models: num(r.total_models ?? totals.models) ?? 0,
          createdAt: str(r.created_at ?? r.createdAt),
        };
      });
    },
    refetchInterval: refresh,
    staleTime: 5_000,
  });
}

export interface BackfillPreview {
  days: number;
  dateFrom: string;
  dateTo: string;
  models: number;
}

export function useBackfillPreview() {
  return useMutation({
    mutationFn: async (modelIds: string[]): Promise<BackfillPreview> => {
      const body = await apiClient.post<any>('/api/v1/models/inference/backfill-jobs/preview', {
        model_ids: modelIds,
      });
      const days = num(body?.total_days ?? body?.missing_days ?? body?.days) ?? 0;
      const dates: string[] = Array.isArray(body?.dates) ? body.dates.map(str) : [];
      return {
        days,
        dateFrom: str(body?.date_from ?? dates[0] ?? ''),
        dateTo: str(body?.date_to ?? dates[dates.length - 1] ?? ''),
        models: modelIds.length,
      };
    },
  });
}

export function useCreateBackfill() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (modelIds: string[]) => {
      const body = await apiClient.post<any>('/api/v1/models/inference/backfill-jobs', {
        model_ids: modelIds,
        mode: 'gaps',
      });
      return str(body?.job_id ?? body?.id ?? '');
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['m', 'backfill-jobs'] });
    },
  });
}

// ─────────────────────────── 模型列表 ───────────────────────────

export interface ModelMetrics {
  valIc: number | null;
  testIc: number | null;
  valIcir: number | null;
  testIcir: number | null;
  valLs: number | null;
  testLs: number | null;
  valAuc: number | null;
  testAuc: number | null;
}

const metricNum = (v: unknown): number | null => {
  const x = Number(v);
  return Number.isFinite(x) ? x : null;
};

/** 从 metrics_json / performance_metrics 里抽「验证/测试」指标（多代口径并存）。
 *
 * 实测三种落库形态：
 *  1) 平铺：``val_rank_ic/test_rank_ic/val_rank_icir/test_rank_icir/val_long_short/...``
 *  2) 嵌套：``{val:{auc,rmse}, test:{auc,rmse}, train:{...}}``（分类模型）
 *  3) 系统模型：``performance_metrics.{valid|test}.{mean_ic, icir}``
 * 抽取顺序按「信息量」排：rank_ic > ic > mean_ic；没有就留 null（绝不填 0）。
 */
export function pickMetrics(raw: unknown): ModelMetrics {
  const m = (raw && typeof raw === 'object' ? raw : {}) as Record<string, any>;
  const sub = (k: string) => (m[k] && typeof m[k] === 'object' ? m[k] : {});
  const t = sub('test');
  const v = sub('val');
  const vd = sub('valid');
  const o = sub('oos');
  const first = (...vals: unknown[]) => vals.map(metricNum).find((x) => x !== null) ?? null;
  return {
    valIc: first(m.val_rank_ic, m.val_ic, v.rank_ic, v.ic, vd.rank_ic, vd.ic, vd.mean_ic),
    testIc: first(m.test_rank_ic, m.test_ic, t.rank_ic, t.ic, t.mean_ic, o.rank_ic, o.ic),
    valIcir: first(
      m.val_rank_icir,
      m.val_icir,
      v.rank_icir,
      v.icir,
      v.ic_ir,
      vd.rank_icir,
      vd.icir,
      vd.mean_icir,
    ),
    testIcir: first(
      m.test_rank_icir,
      m.test_icir,
      t.rank_icir,
      t.icir,
      t.ic_ir,
      t.mean_icir,
      o.rank_icir,
    ),
    valLs: first(m.val_long_short, v.long_short, vd.long_short),
    testLs: first(m.test_long_short, t.long_short),
    valAuc: first(m.val_auc, v.auc, vd.auc),
    testAuc: first(m.test_auc, t.auc),
  };
}

/** 模型展示名：`mdl_cn_qm_ab30_all13_20261127_e3cd5121_mlp` 这类机器名裁成
 *  「ab30_all13 · mlp」——手机列表不露 mdl_ 前缀；正常中文名原样返回。 */
export function prettyModelName(raw: string, id = ''): string {
  const s = (raw || id || '').trim();
  if (!/^mdl[_-]/i.test(s)) return s;
  const m = s.match(/^mdl_[a-z]+_(?:qm_)?(.+?)_(\d{8})_[0-9a-f]{6,8}_(.+)$/i);
  if (m) return `${m[1]} · ${m[3].replace(/_[0-9a-f]{6,8}$/i, '')}`;
  return s.replace(/^mdl_[a-z]+_(?:qm_)?/i, '');
}

export interface ModelSummary {
  id: string;
  name: string;
  market: string;
  type: string;
  period: string;
  lastPredDate: string;
  status: string;
  isDefault: boolean;
  features: number | null;
  /** 系统内置模型（未物化成用户模型时也列出来，和桌面一致） */
  isSystem?: boolean;
  /** 已归档：桌面左侧有「归档」分组，手机端也要能区分 */
  archived: boolean;
  /** 验证/测试指标（列表直接展示，无需再点进详情） */
  metrics?: ModelMetrics;
}

export function useModels() {
  return useQuery({
    queryKey: ['m', 'models'],
    queryFn: async (): Promise<ModelSummary[]> => {
      // 列表接口是 GET /api/v1/models（不是 /models/registry）；老版本兜底一次 registry
      let body: any;
      try {
        // 和桌面一致：包含归档模型，否则「模型库分类不全」
        body = await apiClient.get<any>('/api/v1/models', { include_archived: true });
      } catch (err) {
        const status = (err as { response?: { status?: number } })?.response?.status;
        if (status !== 404) throw err;
        body = await apiClient.get<any>('/api/v1/models/registry', { limit: 200 });
      }
      const rows: any[] = Array.isArray(body) ? body : body?.items ?? body?.data ?? [];
      return rows.map((r) => {
        const meta = (r.metadata_json ?? r.metadata ?? {}) as Record<string, unknown>;
        const last = (r.last_inference ?? {}) as Record<string, unknown>;
        return {
          id: str(r.model_id ?? r.id),
          name: prettyModelName(
            str(meta.display_name ?? meta.model_name ?? r.display_name ?? r.name ?? r.model_id),
            str(r.model_id ?? r.id),
          ),
          market: str(r.market ?? meta.market ?? 'CN').toUpperCase(),
          type: str(meta.model_type ?? r.model_type ?? ''),
          period: str(meta.prediction_period ?? meta.label_horizon ?? ''),
          lastPredDate: str(
            last.last_inference_date ?? last.last_prediction_date ?? r.last_pred_date ?? '',
          ).slice(0, 10),
          status: str(r.status ?? ''),
          isDefault: Boolean(r.is_default),
          features: Number.isFinite(Number(meta.feature_count)) ? Number(meta.feature_count) : null,
          archived: str(r.status).toLowerCase() === 'archived' || Boolean(r.is_archived),
          metrics: pickMetrics(r.metrics_json ?? r.metrics ?? meta.metrics ?? meta.performance_metrics),
        };
      });
    },
    staleTime: 120_000,
  });
}

/** 系统内置模型（未物化的也列出来，和桌面左侧列表一致） */
export function useSystemModels() {
  return useQuery({
    queryKey: ['m', 'system-models'],
    queryFn: async (): Promise<ModelSummary[]> => {
      const body = await apiClient.get<any>('/api/v1/models/system-models');
      const rows: any[] = body?.models ?? body?.items ?? (Array.isArray(body) ? body : []);
      return rows.map((r) => ({
        id: str(r.model_id),
        name: prettyModelName(str(r.display_name ?? r.model_id), str(r.model_id)),
        market: str(r.market ?? 'CN').toUpperCase(),
        type: str(r.model_type ?? r.framework ?? ''),
        period: '',
        lastPredDate: '',
        status: 'system',
        isDefault: false,
        features: Number.isFinite(Number(r.feature_count)) ? Number(r.feature_count) : null,
        isSystem: true,
        archived: false,
        metrics: pickMetrics(r.performance_metrics ?? r.metrics),
      }));
    },
    staleTime: 10 * 60_000,
    retry: 1,
  });
}

export interface ModelMetric {
  key: string;
  value: string;
}

export interface ModelDetail {
  id: string;
  name: string;
  market: string;
  type: string;
  period: string;
  status: string;
  isDefault: boolean;
  createdAt: string;
  updatedAt: string;
  lastInferenceDate: string;
  lastStatus: string;
  metrics: ModelMetric[];
  /** IC/ICIR/多空/超额 这类「排序质量」指标（有就优先展示；没有回落 AUC） */
  ranking?: ModelMetrics;
  assetGaps: string[];
  /** 训练用的特征名（桌面「特征」页签同源） */
  featureNames: string[];
  /** 训练端落库的入模特征分类（Alpha158多窗 / GTJA191价量 …） */
  featureCategories: string[];
  /** 训练 run id：性能指标图表的 IC/RankIC 权威来源（桌面同款） */
  sourceRunId: string;
  /** reversed = 训练 IC 为负、推理分已取反；展示时统一翻正 */
  scoreDirection: 'normal' | 'reversed';
  /** 训练集/验证集/测试集的原始 IC / RankIC / ICIR（性能指标图表用） */
  splits: {
    train: { ic: number | null; rankIc: number | null; icir: number | null };
    valid: { ic: number | null; rankIc: number | null; icir: number | null };
    test: { ic: number | null; rankIc: number | null; icir: number | null };
  };
}

export type SplitEvalMetrics = ModelDetail['splits'];

/** 训练 run 的 fit 指标（result.metrics.{train,val,test}.{ic,rank_ic,icir}）——桌面 IC 评估图同源。
 *  只在详情页模型有 source_run_id 时请求；失败时上层回落到 metadata 的 splits。 */
export function useTrainingRunEval(runId: string, direction: 'normal' | 'reversed') {
  return useQuery({
    queryKey: ['m', 'run-eval', runId, direction],
    queryFn: async (): Promise<SplitEvalMetrics> => {
      const body = await apiClient.get<any>(
        `/api/v1/models/training-runs/${encodeURIComponent(runId)}`,
      );
      const r = body?.data ?? body ?? {};
      const m = (r?.result?.metrics ?? r?.metrics ?? {}) as Record<string, any>;
      const orient = (v: unknown): number | null => {
        const n = Number(v);
        if (!Number.isFinite(n)) return null;
        return direction === 'reversed' ? -n : n;
      };
      const seg = (keys: string[]) => {
        for (const k of keys) {
          const s = m[k];
          if (s && typeof s === 'object') {
            return {
              ic: orient(s.ic ?? s.mean_ic ?? s.IC),
              rankIc: orient(s.rank_ic ?? s.mean_rank_ic ?? s.RankIC),
              icir: orient(s.icir ?? s.rank_icir ?? s.ICIR ?? s.ic_ir),
            };
          }
        }
        return { ic: null, rankIc: null, icir: null };
      };
      return { train: seg(['train']), valid: seg(['val', 'valid']), test: seg(['test']) };
    },
    enabled: Boolean(runId),
    staleTime: 10 * 60_000,
    retry: 0,
  });
}

const METRIC_LABELS: Record<string, string> = {
  ic: 'IC',
  rank_ic: 'RankIC',
  rankic: 'RankIC',
  icir: 'ICIR',
  rank_icir: 'RankICIR',
  auc: 'AUC',
  sharpe: 'Sharpe',
  mse: 'MSE',
  mae: 'MAE',
  rmse: 'RMSE',
  r2: 'R²',
  hit_rate: '胜率',
  win_rate: '胜率',
  precision: '精确率',
  recall: '召回率',
  f1: 'F1',
  accuracy: '准确率',
  macro_f1: 'MacroF1',
  long_short: '多空收益',
  long_only_excess: '多头超额',
  top_bottom_spread: '多空价差',
  train_rows: '训练样本',
  val_rows: '验证样本',
  test_rows: '测试样本',
  elapsed_seconds: '训练耗时(秒)',
  best_iteration: '最优迭代',
  coverage: '覆盖度',
};

/** 指标分组前缀：把 metrics_json 里的 train/val/test 嵌套带出来（否则 6 个 AUC 分不清哪段） */
const SPLIT_LABELS: Record<string, string> = {
  train: '训练',
  val: '验证',
  valid: '验证',
  test: '测试',
  oos: '样本外',
};

/** 排序质量指标优先展示；AUC/RMSE 这类分类指标排后面 */
const METRIC_PRIORITY = [
  'icir',
  'rankic',
  '多空',
  '超额',
  '胜率',
  'ic',
  'auc',
  'rmse',
  'mse',
  'mae',
];

function metricPriority(label: string): number {
  const l = label.toLowerCase();
  const i = METRIC_PRIORITY.findIndex((k) => l.includes(k));
  return i === -1 ? METRIC_PRIORITY.length : i;
}

/** 扁平键里的分段前缀（val_rank_ic / test_ic / train_icir …）→ 中文分段 + 指标名 */
const FLAT_SPLIT_RE = /^(train|val|valid|test|oos)_(.+)$/i;

function flattenMetrics(raw: unknown, out: ModelMetric[], split = '', depth = 0): void {
  if (!raw || typeof raw !== 'object' || depth > 2 || out.length >= 40) return;
  Object.entries(raw as Record<string, unknown>).forEach(([k, v]) => {
    if (out.length >= 40) return;
    const lk = k.toLowerCase();
    if (typeof v === 'number' && Number.isFinite(v)) {
      // 平铺键（val_rank_ic）先拆出分段，否则「全部指标」图表认不出训练/验证/测试
      const flat = lk.match(FLAT_SPLIT_RE);
      const flatSplit = flat ? SPLIT_LABELS[flat[1]] ?? split : split;
      const base = flat ? flat[2] : lk;
      const label = METRIC_LABELS[base] ?? base ?? k;
      out.push({
        key: flatSplit ? `${flatSplit} ${label}` : label,
        value: Math.abs(v) < 1 ? v.toFixed(4) : v.toFixed(3),
      });
    } else if (v && typeof v === 'object') {
      flattenMetrics(v, out, SPLIT_LABELS[lk] ?? split, depth + 1);
    }
  });
}

/** 训练/验证/测试三段 IC/RankIC/ICIR（别名表对齐桌面 modelRegistryUtils.resolveSplitMetrics）。
 *  优先级：performance_metrics.{split} → metadata.metrics.{split}_* 平铺 → metrics_json.{split} 嵌套；
 *  reversed 模型（训练 IC 为负、推理分已取反）统一翻正，取不到一律 null。 */
function resolveSplitMetrics(
  meta: Record<string, any>,
  rawMetrics: Record<string, any>,
): ModelDetail['splits'] {
  const perf =
    meta.performance_metrics && typeof meta.performance_metrics === 'object'
      ? (meta.performance_metrics as Record<string, any>)
      : null;
  const mm = meta.metrics && typeof meta.metrics === 'object' ? (meta.metrics as Record<string, any>) : null;
  const direction =
    String(mm?.score_direction ?? meta.score_direction ?? '').toLowerCase() === 'reversed'
      ? 'reversed'
      : 'normal';
  const orient = (v: number | null): number | null => (v != null && direction === 'reversed' ? -v : v);
  const pick = (obj: Record<string, any> | null, keys: string[]): number | null => {
    if (!obj) return null;
    for (const k of keys) {
      const raw = obj[k];
      if (raw == null || raw === '') continue;
      const n = Number(raw);
      if (Number.isFinite(n)) return n;
    }
    return null;
  };
  const seg = (key: 'train' | 'valid' | 'test') => {
    const aliases = key === 'valid' ? ['valid', 'val'] : [key];
    const sources = [perf, mm, rawMetrics]
      .map((src) => {
        if (!src) return null;
        for (const a of aliases) {
          if (src[a] && typeof src[a] === 'object') return src[a] as Record<string, any>;
        }
        return null;
      })
      .filter((x): x is Record<string, any> => Boolean(x));
    const ic =
      pick(sources[0] ?? null, ['ic', 'mean_ic', 'IC']) ??
      pick(mm, aliases.flatMap((a) => [`${a}_ic`, `${a}_rank_ic`])) ??
      pick(rawMetrics, aliases.flatMap((a) => [`${a}_ic`, `${a}_rank_ic`]));
    const rankIc =
      pick(sources[0] ?? null, ['rank_ic', 'mean_rank_ic', 'RankIC']) ??
      pick(mm, aliases.flatMap((a) => [`${a}_rank_ic`, `rank_ic_${a}`])) ??
      pick(rawMetrics, aliases.flatMap((a) => [`${a}_rank_ic`, `rank_ic_${a}`]));
    const icir =
      pick(sources[0] ?? null, ['icir', 'rank_icir', 'ICIR', 'ic_ir']) ??
      pick(mm, aliases.flatMap((a) => [`${a}_icir`, `${a}_rank_icir`])) ??
      pick(rawMetrics, aliases.flatMap((a) => [`${a}_icir`, `${a}_rank_icir`]));
    return { ic: orient(ic), rankIc: orient(rankIc), icir: orient(icir) };
  };
  return { train: seg('train'), valid: seg('valid'), test: seg('test') };
}

export function useModelDetail(modelId: string) {
  return useQuery({
    queryKey: ['m', 'model-detail', modelId],
    queryFn: async (): Promise<ModelDetail> => {
      const body = await apiClient.get<any>(`/api/v1/models/${encodeURIComponent(modelId)}`);
      const r = body?.data ?? body ?? {};
      const meta = (r.metadata_json ?? r.metadata ?? {}) as Record<string, unknown>;
      const last = (r.last_inference ?? {}) as Record<string, unknown>;
      const metrics: ModelMetric[] = [];
      const rawMetrics = r.metrics_json ?? r.metrics ?? {};
      flattenMetrics(rawMetrics, metrics);
      // 排序质量（IC/ICIR/多空/超额）优先，分类指标（AUC/RMSE）靠后
      metrics.sort((a, b) => metricPriority(a.key) - metricPriority(b.key));
      return {
        id: str(r.model_id ?? modelId),
        name: prettyModelName(
          str(meta.display_name ?? meta.model_name ?? r.display_name ?? r.model_id ?? modelId),
          str(r.model_id ?? modelId),
        ),
        market: str(r.market ?? meta.market ?? 'CN').toUpperCase(),
        type: str(meta.model_type ?? r.model_type ?? ''),
        period: str(meta.prediction_period ?? ''),
        status: str(r.status ?? ''),
        isDefault: Boolean(r.is_default),
        createdAt: str(r.created_at ?? '').slice(0, 16).replace('T', ' '),
        updatedAt: str(r.updated_at ?? '').slice(0, 16).replace('T', ' '),
        lastInferenceDate: str(last.last_inference_date ?? '').slice(0, 10),
        lastStatus: str(last.last_status ?? ''),
        metrics,
        ranking: pickMetrics(rawMetrics),
        assetGaps: Array.isArray(r.asset_gaps) ? r.asset_gaps.map(str) : [],
        featureNames: Array.isArray(meta.requested_features)
          ? (meta.requested_features as unknown[]).map(str)
          : Array.isArray(meta.feature_columns)
            ? (meta.feature_columns as unknown[]).map(str)
            : [],
        featureCategories: Array.isArray((meta as any).feature_categories)
          ? ((meta as any).feature_categories as unknown[]).map(str).filter(Boolean)
          : [],
        sourceRunId: str(r.source_run_id ?? meta.source_run_id ?? ''),
        scoreDirection:
          String(
            (meta.metrics as any)?.score_direction ?? meta.score_direction ?? '',
          ).toLowerCase() === 'reversed'
            ? 'reversed'
            : 'normal',
        splits: resolveSplitMetrics(meta as Record<string, any>, rawMetrics as Record<string, any>),
      };
    },
    enabled: Boolean(modelId),
    staleTime: 60_000,
    retry: 1,
  });
}

export interface InferenceCoverage {
  latest: string;
  min: string;
  max: string;
  count: number;
  gaps: number;
  upToDate: boolean;
}

/** 推理覆盖（桌面「推理管理」页签同源接口） */
export function useInferenceCoverage(modelId: string) {
  return useQuery({
    queryKey: ['m', 'coverage', modelId],
    queryFn: async (): Promise<InferenceCoverage> => {
      const body = await apiClient.get<any>(
        `/api/v1/models/${encodeURIComponent(modelId)}/inference/coverage`,
      );
      const d = body?.data ?? body ?? {};
      return {
        latest: str(d.latest_trade_date ?? '').slice(0, 10),
        min: str(d.min_date ?? '').slice(0, 10),
        max: str(d.max_date ?? '').slice(0, 10),
        count: num(d.count) ?? 0,
        gaps: Array.isArray(d.gap_dates) ? d.gap_dates.length : 0,
        upToDate: Boolean(d.is_up_to_date),
      };
    },
    enabled: Boolean(modelId),
    staleTime: 120_000,
    retry: 1,
  });
}

// ─────────────────────────── 大盘分析（模型均分 × 指数）───────────────────────────

export interface RegimePoint {
  date: string;
  score: number | null;
  median?: number | null;
  count?: number;
  regime?: 'bull' | 'sideways' | 'bear' | string;
}

export interface RegimeIndex {
  code: string;
  name: string;
  scope?: string;
  constituentCount?: number | null;
  points: Array<{
    date: string;
    close: number;
    score?: number | null;
    median?: number | null;
    count?: number | null;
  }>;
  /** 指数在窗口内的涨跌幅（首尾比，%） */
  changePct: number | null;
}

export interface MarketRegime {
  series: RegimePoint[];
  latestScore: number | null;
  latestMedian: number | null;
  latestDate: string;
  latestCount: number;
  latestRegime: string;
  thresholds: { bull: number; bear: number };
  horizonDays: number;
  indexOffset: number;
  indices: RegimeIndex[];
  /** 兼容旧字段（首页/卡片用） */
  indexName: string;
  indexPoints: Array<{ date: string; close: number }>;
  indexChangePct: number | null;
}

const REGIME_OF = (score: number | null, bull: number, bear: number): string =>
  score == null ? '' : score >= bull ? 'bull' : score < bear ? 'bear' : 'sideways';

export function useMarketRegime(modelId: string, window = 90, indexOffset = 1) {
  return useQuery({
    queryKey: ['m', 'market-regime', modelId, window, indexOffset],
    queryFn: async (): Promise<MarketRegime> => {
      const body = await apiClient.get<any>(
        `/api/v1/models/${encodeURIComponent(modelId)}/market-regime`,
        { window, index_offset: indexOffset },
      );
      const bull = num(body?.thresholds?.bull) ?? 0.01;
      const bear = num(body?.thresholds?.bear) ?? 0;
      const series: RegimePoint[] = (body?.series ?? []).map((r: any) => {
        const score = num(r.avg_score ?? r.score);
        return {
          date: str(r.trade_date ?? r.date),
          score,
          median: num(r.median_score),
          count: num(r.count) ?? 0,
          regime: str(r.regime) || REGIME_OF(score, bull, bear),
        };
      });
      const indices: RegimeIndex[] = (body?.indices ?? []).map((idx: any) => {
        const points = (idx.points ?? [])
          .map((p: any) => ({
            date: str(p.trade_date ?? p.date),
            close: num(p.close ?? p.value) ?? 0,
            score: num(p.score ?? p.avg_score),
            median: num(p.median_score ?? p.median),
            count: num(p.count),
          }))
          .filter((p: { close: number }) => p.close > 0);
        const first = points[0];
        const last = points[points.length - 1];
        return {
          code: str(idx.code),
          name: str(idx.name) || str(idx.code),
          scope: str(idx.scope),
          constituentCount: num(idx.constituent_count),
          points,
          changePct: first && last && first.close > 0 ? (last.close / first.close - 1) * 100 : null,
        };
      });
      const cur = body?.current ?? {};
      const latestScore = num(cur.avg_score ?? cur.score) ?? series[series.length - 1]?.score ?? null;
      const primary = indices[0];
      return {
        series,
        latestScore,
        latestMedian: num(cur.median_score) ?? series[series.length - 1]?.median ?? null,
        latestDate: str(cur.trade_date ?? cur.date) || series[series.length - 1]?.date || '',
        latestCount: num(cur.count) ?? series[series.length - 1]?.count ?? 0,
        latestRegime: str(cur.regime) || REGIME_OF(latestScore, bull, bear),
        thresholds: { bull, bear },
        horizonDays: num(body?.horizon_days) ?? 1,
        indexOffset: num(body?.index_offset) ?? indexOffset,
        indices,
        indexName: primary?.name ?? '',
        indexPoints: (primary?.points ?? []).map((p) => ({ date: p.date, close: p.close })),
        indexChangePct: primary?.changePct ?? null,
      };
    },
    enabled: Boolean(modelId),
    staleTime: 120_000,
    retry: 1,
  });
}

// ─────────────────────────── 资讯 ───────────────────────────

export interface NewsItem {
  id: string;
  title: string;
  source: string;
  publishedAt: string;
  sentiment: number | null;
  summary: string;
}

export interface NewsFolder {
  id: number;
  name: string;
  unread: number;
  count: number;
}

export interface NewsSource {
  id: number;
  name: string;
  folderId: number;
  unread: number;
}

export function useNewsSubscriptions() {
  return useQuery({
    queryKey: ['m', 'news-subs'],
    queryFn: async (): Promise<{ folders: NewsFolder[]; sources: NewsSource[] }> => {
      const body = await apiClient.get<any>('/api/v1/news/sources');
      const folders = (body?.folders ?? []).map((f: any) => ({
        id: Number(f.folder_id ?? 0),
        name: str(f.folder_name ?? '未分组'),
        unread: num(f.unread_count) ?? 0,
        count: num(f.source_count) ?? 0,
      }));
      const sources = (body?.sources ?? []).map((s: any) => ({
        id: Number(s.source_id ?? 0),
        name: str(s.source_name ?? ''),
        folderId: Number(s.folder_id ?? 0),
        unread: num(s.unread_count) ?? 0,
      }));
      return { folders, sources };
    },
    staleTime: 5 * 60_000,
    retry: 1,
  });
}

export interface NewsFilter {
  folderId?: number | null;
  sourceId?: number | null;
  keyword?: string;
  tickers?: string;
  since?: string;
  until?: string;
  /** 按文中提及股票所属市场过滤：CN / HK / US / FUTURES（期货走关键词） */
  market?: string;
}

/** 资讯列表单页抓取（分页 hook 与无限滚动 hook 共用一份解析） */
async function fetchNewsPage(
  page: number,
  pageSize: number,
  filter: NewsFilter,
  signal?: AbortSignal,
): Promise<{ items: NewsItem[]; total: number; page: number }> {
  const sourceId = filter.sourceId ?? null;
  const folderId = filter.folderId ?? null;
  const keyword = (filter.keyword ?? '').trim();
  const tickers = (filter.tickers ?? '').trim();
  const since = (filter.since ?? '').trim();
  const until = (filter.until ?? '').trim();
  const market = (filter.market ?? '').trim();
  // 后端列表字段叫 page_size，返回体是 { articles, page, page_size, total }
  const body = await apiClient.get<any>(
    '/api/v1/news/articles',
    {
      page,
      page_size: pageSize,
      ...(sourceId != null ? { source_id: sourceId } : {}),
      ...(folderId != null && sourceId == null ? { folder_id: folderId } : {}),
      ...(keyword ? { keyword } : {}),
      ...(tickers ? { tickers } : {}),
      ...(since ? { since } : {}),
      ...(until ? { until } : {}),
      ...(market ? { market } : {}),
    },
    { signal },
  );
  const rows: any[] = Array.isArray(body)
    ? body
    : body?.articles ?? body?.items ?? body?.data ?? [];
  const items: NewsItem[] = rows.map((r) => {
    const enr = (r.enrichment ?? {}) as Record<string, unknown>;
    return {
      id: str(r.id ?? r.article_id),
      title: stripHtml(str(r.title)),
      source: str(r.source_name ?? r.source ?? r.sources ?? ''),
      publishedAt: str(r.published_at ?? r.publish_date ?? r.created_at ?? ''),
      sentiment: num(enr.sentiment_score ?? r.sentiment ?? r.sentiment_score),
      summary: stripHtml(str(r.summary ?? r.description ?? '')),
    };
  });
  const total = num(body?.total ?? body?.matched_total) ?? items.length;
  return { items, total, page };
}

/** 资讯无限滚动：滚到底自动加载下一页（append）；到底后 getNextPageParam 返回 undefined */
export function useNewsInfinite(pageSize = 20, filter?: NewsFilter) {
  const refresh = useRefreshMs();
  const sourceId = filter?.sourceId ?? null;
  const folderId = filter?.folderId ?? null;
  const keyword = (filter?.keyword ?? '').trim();
  const tickers = (filter?.tickers ?? '').trim();
  const since = (filter?.since ?? '').trim();
  const until = (filter?.until ?? '').trim();
  const market = (filter?.market ?? '').trim();
  return useInfiniteQuery({
    queryKey: [
      'm',
      'news-infinite',
      pageSize,
      folderId,
      sourceId,
      keyword,
      tickers,
      since,
      until,
      market,
    ],
    initialPageParam: 1,
    queryFn: ({ pageParam, signal }) =>
      fetchNewsPage(
        Number(pageParam) || 1,
        pageSize,
        { folderId, sourceId, keyword, tickers, since, until, market },
        signal,
      ),
    getNextPageParam: (last, allPages) => {
      if (last.items.length < pageSize) return undefined;
      const loaded = allPages.reduce((n, p) => n + p.items.length, 0);
      if (last.total > 0 && loaded >= last.total) return undefined;
      return last.page + 1;
    },
    // 搜索时不自动刷新（全库 ILIKE 慢），其余按偏好周期刷新
    refetchInterval: keyword || tickers ? false : refresh,
    staleTime: 60_000,
  });
}

export function useNews(
  page = 1,
  pageSize = 20,
  filter?: NewsFilter,
) {
  const refresh = useRefreshMs();
  const folderId = filter?.folderId ?? null;
  const sourceId = filter?.sourceId ?? null;
  const keyword = (filter?.keyword ?? '').trim();
  const tickers = (filter?.tickers ?? '').trim();
  const since = (filter?.since ?? '').trim();
  const until = (filter?.until ?? '').trim();
  const market = (filter?.market ?? '').trim();
  return useQuery({
    queryKey: ['m', 'news', page, pageSize, folderId, sourceId, keyword, tickers, since, until, market],
    queryFn: ({ signal }) =>
      fetchNewsPage(
        page,
        pageSize,
        { folderId, sourceId, keyword, tickers, since, until, market },
        signal,
      ),
    // 搜索/翻页时不闪空列表：先保留上一页数据，新数据到了再替换
    placeholderData: keepPreviousData,
    refetchInterval: keyword || tickers ? false : refresh,
    staleTime: 60_000,
  });
}

// ─────────────────────────── 信号（形状自适应）───────────────────────────

export interface SignalRow {
  symbol: string;
  name: string;
  score: number | null;
}

const SYMBOL_KEYS = ['symbol', 'stock_code', 'ts_code', 'instrument', 'code'];
const NAME_KEYS = ['stock_name', 'name', 'display_name', 'title'];
const SCORE_KEYS = ['score', 'pred', 'rank_pct', 'position_score', 'signal_score', 'value'];

/** 在任意 JSON 里找「像信号列表」的数组：元素带股票代码，按长度取最大的那个。
 *  这样后端调字段名/包一层 data 都不用改前端。 */
function extractSignalRows(body: unknown, limit: number): SignalRow[] {
  const candidates: any[][] = [];
  const seen = new Set<unknown>();
  const walk = (node: unknown, depth: number) => {
    if (depth > 5 || node === null || typeof node !== 'object' || seen.has(node)) return;
    seen.add(node);
    if (Array.isArray(node)) {
      if (node.length && node.every((x) => x && typeof x === 'object')) candidates.push(node);
      node.slice(0, 5).forEach((x) => walk(x, depth + 1));
      return;
    }
    Object.values(node as Record<string, unknown>).forEach((v) => walk(v, depth + 1));
  };
  walk(body, 0);

  const pick = (o: Record<string, unknown>, keys: string[]): unknown => {
    for (const k of keys) if (o[k] !== undefined && o[k] !== null) return o[k];
    return undefined;
  };

  const scored = candidates
    .map((arr) => {
      const first = arr[0] as Record<string, unknown>;
      const hasSymbol = SYMBOL_KEYS.some((k) => first[k] !== undefined);
      return { arr, hasSymbol };
    })
    .filter((c) => c.hasSymbol)
    .sort((a, b) => b.arr.length - a.arr.length);

  const best = scored[0]?.arr ?? [];
  return best.slice(0, limit).map((raw) => {
    const o = raw as Record<string, unknown>;
    const sym = String(pick(o, SYMBOL_KEYS) ?? '');
    const score = pick(o, SCORE_KEYS);
    return {
      symbol: sym.includes('.') ? `${sym.split('.')[1]}${sym.split('.')[0]}` : sym,
      name: String(pick(o, NAME_KEYS) ?? ''),
      score: Number.isFinite(Number(score)) ? Number(score) : null,
    };
  });
}

/** 某模型 + 某数据日的全市场推理分数（直读 pred.parquet，比 research/overview 快得多） */
export function useModelSignals(modelId: string, date: string, limit = 100) {
  return useQuery({
    queryKey: ['m', 'model-signals', modelId, date, limit],
    queryFn: async ({ signal }): Promise<SignalRow[]> => {
      const body = await apiClient.get<any>(
        '/api/v1/research/universe',
        { model_id: modelId, date, limit },
        { signal },
      );
      const rows = extractSignalRows(body, limit);
      return [...rows].sort((a, b) => (b.score ?? -Infinity) - (a.score ?? -Infinity));
    },
    enabled: Boolean(modelId && date),
    staleTime: 5 * 60_000,
    retry: 0,
  });
}
// 注：research/universe 单模型单日是直读 pred.parquet 的分片，秒级；
// 而 research/overview（全模型聚合）实测 800+ 秒，手机端不使用。

// ─────────────────────────── 市场阶段 / 大盘情绪 ───────────────────────────

export interface RegimeLayer {
  key: string;
  label: string;
  stage: string;
  score: number | null;
}

export interface RegimeDigest {
  date: string;
  score: number | null;
  state: string;
  oneLiner: string;
  /** 长期/中期/短期/当日/个股 五层打分（-2..+2） */
  layers: RegimeLayer[];
}

export function useRegimeDigest() {
  const refresh = useRefreshMs();
  return useQuery({
    queryKey: ['m', 'regime-digest'],
    queryFn: async (): Promise<RegimeDigest> => {
      const body = await apiClient.get<any>('/api/v1/market-analysis/regime');
      const r = body?.data ?? body ?? {};
      const s = r.summary ?? {};
      return {
        date: str(r.date),
        score: num(s.score),
        state: str(s.state),
        oneLiner: str(s.one_liner),
        layers: (Array.isArray(r.layers) ? r.layers : []).map((l: any) => ({
          key: str(l.key),
          label: str(l.label) || str(l.key),
          stage: str(l.stage),
          score: num(l.score),
        })),
      };
    },
    refetchInterval: refresh,
    staleTime: 120_000,
    retry: 1,
  });
}

export interface SentimentDigest {
  score: number | null;
  zoneLabel: string;
  phase: string;
  detail: string;
  percentile: number | null;
  /** 情绪压力近 250 个交易日（0-100，越高越承压） */
  stressHistory: Array<{ date: string; stress: number | null; breadth20: number | null }>;
}

export function useSentimentDigest() {
  const refresh = useRefreshMs();
  return useQuery({
    queryKey: ['m', 'sentiment-digest'],
    queryFn: async (): Promise<SentimentDigest> => {
      const body = await apiClient.get<any>('/api/v1/market-analysis/sentiment');
      const r = body?.data ?? body ?? {};
      const s = r.stress ?? {};
      return {
        score: num(s.score),
        zoneLabel: str(s.zone_label ?? s.zone),
        phase: str(s.phase ?? ''),
        detail: str(s.phase_detail ?? s.zone_note ?? ''),
        percentile: num(s.percentile),
        stressHistory: (Array.isArray(r.stress_history) ? r.stress_history : []).map((h: any) => ({
          date: str(h.date),
          stress: num(h.stress),
          breadth20: num(h.breadth20),
        })),
      };
    },
    refetchInterval: refresh,
    staleTime: 120_000,
    retry: 1,
  });
}

// ─────────────── 市场阶段详情（六块雷达 / 五层明细 / 大盘情绪 / 板块热力） ───────────────

export interface RegimeMetricRow {
  label: string;
  value: string | number | null;
  unit: string;
}

export interface RegimeLayerDetail {
  key: string;
  label: string;
  stage: string;
  score: number | null;
  color: string;
  metrics: RegimeMetricRow[];
  action: string;
}

export interface RegimeBlockRow {
  key: string;
  label: string;
  score: number;
  read: string;
  value: string;
  unit: string;
}

export interface RegimeSectorRow {
  name: string;
  n: number | null;
  ret: number | null;
  upShare: number | null;
  median: number | null;
  amountYi: number | null;
}

export interface MarketRegimeDetail {
  date: string;
  summary: { score: number | null; state: string; oneLiner: string };
  exposure: { ceiling: number | null; actual: number | null; label: string };
  topRisk: { flag: boolean; text: string };
  bottom: { flag: boolean; text: string };
  layers: RegimeLayerDetail[];
  blocks: RegimeBlockRow[];
  /** 每块 20 日前的分数（雷达灰虚线用）；取 block_history 倒数第 21 个点 */
  blocksPrev: Record<string, number | null>;
  sector: { upShare: number | null; dispersion: number | null; list: RegimeSectorRow[] };
  universeLabel: string;
}

export function useMarketRegimeDetail() {
  const refresh = useRefreshMs();
  return useQuery({
    queryKey: ['m', 'regime-detail'],
    queryFn: async (): Promise<MarketRegimeDetail> => {
      const body = await apiClient.get<any>('/api/v1/market-analysis/regime');
      const r = body?.data ?? body ?? {};
      const s = r.summary ?? {};
      const blocks: RegimeBlockRow[] = (Array.isArray(r.blocks) ? r.blocks : []).map((b: any) => ({
        key: str(b.key),
        label: str(b.label) || str(b.key),
        score: num(b.score) ?? 0,
        read: str(b.read),
        value: b.value == null ? '—' : str(b.value),
        unit: str(b.unit),
      }));
      // 20 日前：block_history 是 [{date, scores:[..]}]，scores 与 blocks 同序
      const hist = Array.isArray(r.block_history) ? r.block_history : [];
      const prevPoint = hist.length > 21 ? hist[hist.length - 21] : null;
      const blocksPrev: Record<string, number | null> = {};
      blocks.forEach((b, i) => {
        const v = Number(prevPoint?.scores?.[i]);
        blocksPrev[b.key] = Number.isFinite(v) ? v : null;
      });
      return {
        date: str(r.date),
        summary: { score: num(s.score), state: str(s.state), oneLiner: str(s.one_liner) },
        exposure: {
          ceiling: num(r.exposure?.ceiling),
          actual: num(r.exposure?.actual),
          label: str(r.exposure?.label),
        },
        topRisk: { flag: Boolean(r.top_risk?.flag), text: str(r.top_risk?.text) },
        bottom: { flag: Boolean(r.bottom?.flag), text: str(r.bottom?.text) },
        layers: (Array.isArray(r.layers) ? r.layers : []).map((l: any) => ({
          key: str(l.key),
          label: str(l.label) || str(l.key),
          stage: str(l.stage),
          score: num(l.score),
          color: str(l.color),
          metrics: (Array.isArray(l.metrics) ? l.metrics : []).map((m: any) => ({
            label: str(m.label),
            value: m.value ?? null,
            unit: str(m.unit),
          })),
          action: str(l.action),
        })),
        blocks,
        blocksPrev,
        sector: {
          upShare: num(r.sector?.up_share),
          dispersion: num(r.sector?.dispersion),
          list: (Array.isArray(r.sector?.list) ? r.sector.list : []).map((x: any) => ({
            name: str(x.name),
            n: num(x.n),
            ret: num(x.ret),
            upShare: num(x.up_share),
            median: num(x.median),
            amountYi: num(x.amount_yi),
          })),
        },
        universeLabel: str(r.universe_label),
      };
    },
    refetchInterval: refresh,
    staleTime: 120_000,
    retry: 1,
  });
}

export interface SentimentIndicatorRow {
  key: string;
  label: string;
  value: number | null;
  unit: string;
  pct: number | null;
  zone: string;
}

export interface SentimentIndexRow {
  key: string;
  name: string;
  last: number | null;
  changePct: number | null;
  stress: {
    score: number | null;
    zone: string;
    zoneLabel: string;
    percentile: number | null;
    phase: string;
  };
  forecasts: Array<{ h: string; pred: number | null; probUp: number | null }>;
  /** 该指数自己宇宙的七档涨跌分布（旧快照没有 → 空对象，前端按缺失隐藏） */
  distribution: Record<string, number>;
  /** 该指数自己宇宙的广度分项 */
  indicators: SentimentIndicatorRow[];
  dispersion: { value: number | null; pct: number | null } | null;
}

export interface MarketSentimentDetail {
  tradeDate: string;
  stress: {
    score: number | null;
    zone: string;
    zoneLabel: string;
    zoneNote: string;
    percentile: number | null;
    phase: string;
    phaseDetail: string;
  };
  dispersion: { value: number | null; pct: number | null } | null;
  distribution: Record<string, number>;
  indicators: SentimentIndicatorRow[];
  mainForce: {
    available: boolean;
    score: number | null;
    pressure: number | null;
    indicators: SentimentIndicatorRow[];
  } | null;
  retail: {
    available: boolean;
    score: number | null;
    verdict: { label: string; tone: string; hint: string };
    thresholds: { hot: number; cold: number } | null;
    indicators: SentimentIndicatorRow[];
  } | null;
  indices: SentimentIndexRow[];
  stressHistory: Array<{ date: string; stress: number | null; breadth20: number | null }>;
}

const mapIndicators = (raw: unknown): SentimentIndicatorRow[] =>
  (Array.isArray(raw) ? raw : []).map((i: any) => ({
    key: str(i.key),
    label: str(i.label) || str(i.key),
    value: num(i.value),
    unit: str(i.unit),
    pct: num(i.pct),
    zone: str(i.zone),
  }));

export function useMarketSentimentDetail() {
  const refresh = useRefreshMs();
  return useQuery({
    queryKey: ['m', 'sentiment-detail'],
    queryFn: async (): Promise<MarketSentimentDetail> => {
      const body = await apiClient.get<any>('/api/v1/market-analysis/sentiment');
      const r = body?.data ?? body ?? {};
      const s = r.stress ?? {};
      const idx = r.indices && typeof r.indices === 'object' ? r.indices : {};
      const indices: SentimentIndexRow[] = Object.entries(idx).map(([key, v]: [string, any]) => ({
        key,
        name: str(v?.name) || key,
        last: num(v?.last),
        changePct: num(v?.change_pct),
        stress: {
          score: num(v?.stress?.score),
          zone: str(v?.stress?.zone),
          zoneLabel: str(v?.stress?.zone_label),
          percentile: num(v?.stress?.percentile),
          phase: str(v?.stress?.phase),
        },
        forecasts: ['5', '10', '20'].map((h) => ({
          h,
          pred: num(v?.forecast?.[h]?.pred),
          probUp: num(v?.forecast?.[h]?.prob_up),
        })),
        distribution: (v?.distribution && typeof v.distribution === 'object'
          ? v.distribution
          : {}) as Record<string, number>,
        indicators: mapIndicators(v?.indicators),
        dispersion: v?.dispersion
          ? { value: num(v.dispersion.value), pct: num(v.dispersion.pct) }
          : null,
      }));
      return {
        tradeDate: str(r.trade_date),
        stress: {
          score: num(s.score),
          zone: str(s.zone),
          zoneLabel: str(s.zone_label ?? s.zone),
          zoneNote: str(s.zone_note),
          percentile: num(s.percentile),
          phase: str(s.phase),
          phaseDetail: str(s.phase_detail),
        },
        dispersion: r.dispersion
          ? { value: num(r.dispersion.value), pct: num(r.dispersion.pct) }
          : null,
        distribution: (r.distribution && typeof r.distribution === 'object' ? r.distribution : {}) as Record<
          string,
          number
        >,
        indicators: mapIndicators(r.indicators),
        mainForce: r.main_force
          ? {
              available: r.main_force.available !== false,
              score: num(r.main_force.score),
              pressure: num(r.main_force.pressure),
              indicators: mapIndicators(r.main_force.indicators),
            }
          : null,
        retail: r.retail
          ? {
              available: r.retail.available !== false,
              score: num(r.retail.score),
              verdict: {
                label: str(r.retail.verdict?.label),
                tone: str(r.retail.verdict?.tone),
                hint: str(r.retail.verdict?.hint),
              },
              thresholds: r.retail.thresholds
                ? { hot: num(r.retail.thresholds.hot) ?? 0, cold: num(r.retail.thresholds.cold) ?? 0 }
                : null,
              indicators: mapIndicators(r.retail.indicators),
            }
          : null,
        indices,
        stressHistory: (Array.isArray(r.stress_history) ? r.stress_history : []).map((h: any) => ({
          date: str(h.date),
          stress: num(h.stress),
          breadth20: num(h.breadth20),
        })),
      };
    },
    refetchInterval: refresh,
    staleTime: 120_000,
    retry: 1,
  });
}

// ── 板块热力矩形图谱（/market-analysis/heatmap，实时全量） ──

export interface HeatmapSectorRow {
  name: string;
  value: number;
  pct: number;
  flowNet: number | null;
}

export interface HeatmapStockRow {
  symbol: string;
  name: string;
  value: number;
  pct: number;
  flowNet: number | null;
  isLeader: boolean;
}

export function useHeatmapTop(category: string, period: string) {
  return useQuery({
    queryKey: ['m', 'heatmap-top', category, period],
    queryFn: async (): Promise<HeatmapSectorRow[]> => {
      const body = await apiClient.get<any>('/api/v1/market-analysis/heatmap', {
        category,
        period,
        realtime: 1,
      });
      const items = Array.isArray(body?.items) ? body.items : [];
      return items
        .map((x: any) => ({
          name: str(x.name),
          value: num(x.value) ?? 0,
          pct:
            num(x.pct_period) ??
            num(x.pct_change) ??
            0,
          flowNet: num(x.flow_net),
        }))
        .filter((x: HeatmapSectorRow) => x.name && x.value > 0);
    },
    staleTime: 5 * 60_000,
    retry: 1,
  });
}

export function useHeatmapDrill(category: string, name: string | null) {
  return useQuery({
    queryKey: ['m', 'heatmap-drill', category, name],
    queryFn: async (): Promise<HeatmapStockRow[]> => {
      const body = await apiClient.get<any>('/api/v1/market-analysis/heatmap/drill', {
        category,
        name,
      });
      const items = Array.isArray(body?.items) ? body.items : [];
      return items
        .map((x: any) => ({
          symbol: str(x.symbol),
          name: str(x.name),
          value: num(x.value) ?? 0,
          pct: num(x.pct_change) ?? 0,
          flowNet: num(x.flow_net),
          isLeader: Boolean(x.is_leader),
        }))
        .filter((x: HeatmapStockRow) => x.name && x.value > 0);
    },
    enabled: Boolean(name),
    staleTime: 5 * 60_000,
    retry: 1,
  });
}

// ─────────────────────────── 系统 / 数据同步 ───────────────────────────

export interface SystemLoad {
  cpu: number | null;
  memUsed: number | null;
  memTotal: number | null;
  disk: number | null;
  gpuUtil: number | null;
  gpuName: string;
  gpuTemp: number | null;
}

export function useSystemLoad() {
  const prefs = usePrefs();
  return useQuery({
    queryKey: ['m', 'system-load'],
    queryFn: async (): Promise<SystemLoad> => {
      const d = await apiClient.get<any>('/api/v1/system/load');
      return {
        cpu: num(d?.cpu_pct),
        memUsed: num(d?.mem_used_gb),
        memTotal: num(d?.mem_total_gb),
        disk: num(d?.disk_used_pct),
        gpuUtil: num(d?.gpu?.util_pct),
        gpuName: str(d?.gpu?.name),
        gpuTemp: num(d?.gpu?.temp_c),
      };
    },
    refetchInterval: prefs.refreshSec > 0 ? prefs.refreshSec * 1000 : false,
    staleTime: 3_000,
  });
}

export interface SyncProgress {
  step: string;
  pct: number | null;
  detail: string;
}

export function useSyncProgress() {
  const refresh = useRefreshMs();
  return useQuery({
    queryKey: ['m', 'sync-progress'],
    queryFn: async (): Promise<SyncProgress | null> => {
      const body = await apiClient.get<any>('/api/v1/admin/data-platform/sync-progress');
      const p = body?.data ?? body;
      if (!p) return null;
      return { step: str(p.step ?? 'idle'), pct: num(p.pct), detail: str(p.detail ?? '') };
    },
    refetchInterval: refresh,
    staleTime: 5_000,
  });
}

// ─────────────────────── 各市场数据日 ───────────────────────

export interface MarketDateRow {
  market: string;
  label: string;
  latest: string; // YYYYMMDD
  prev: string;
  partitions: number;
  lagDays: number | null;
  root: string;
  exists: boolean;
}

/** 各市场本地日线最新数据日（CN/HK/US/FUTURES/CRYPTO 一次全覆盖，0.2s 级） */
export function useMarketDates() {
  return useQuery({
    queryKey: ['m', 'market-dates'],
    queryFn: async (): Promise<MarketDateRow[]> => {
      const body = await apiClient.get<any>('/api/v1/admin/data-platform/market-dates');
      const rows: any[] = Array.isArray(body?.data?.markets) ? body.data.markets : [];
      return rows.map((r) => ({
        market: str(r.market),
        label: str(r.label) || str(r.market),
        latest: str(r.latest),
        prev: str(r.prev),
        partitions: num(r.partitions) ?? 0,
        lagDays: num(r.lag_days),
        root: str(r.root),
        exists: Boolean(r.exists),
      }));
    },
    staleTime: 60_000,
    retry: 1,
  });
}

// ─────────────────────── QuantDB 数据集同步看板 ───────────────────────

export type SyncDatasetStatus =
  | 'up_to_date'
  | 'updates_available'
  | 'not_synced'
  | 'no_meta'
  | 'local_only'
  | 'unknown';

export interface SyncDatasetRow {
  dataset: string;
  name: string;
  group: string;
  layout: string;
  note: string;
  syncMode: string;
  status: SyncDatasetStatus;
  newDays: number | null;
  newFiles: number | null;
  local: {
    synced: boolean;
    files: number;
    sizeMb: number;
    endDate: string;
    partitions: number | null;
    updatedAt: string;
  };
  remote: {
    category: string;
    minDate: string;
    maxDate: string;
    fileCount: number;
    fileSize: number;
    updatedAt: string;
  } | null;
}

export interface SyncBoard {
  groups: Array<{ id: string; name: string; datasetCount: number; updates: number; notSynced: number }>;
  datasets: SyncDatasetRow[];
  summary: { total: number; upToDate: number; updates: number; notSynced: number; noMeta: number };
  generatedAt: string;
  cached: boolean;
}

const STATUS_MAP: Record<string, SyncDatasetStatus> = {
  up_to_date: 'up_to_date',
  updates_available: 'updates_available',
  not_synced: 'not_synced',
  no_meta: 'no_meta',
  unknown: 'unknown',
};

/** 数据集同步看板：云端最新 vs 本地最新（服务端 5 分钟缓存；refreshKey>0 强制重扫） */
export function useSyncBoard(refreshKey = 0, enabled = true) {
  return useQuery({
    queryKey: ['m', 'sync-board', refreshKey],
    enabled,
    queryFn: async (): Promise<SyncBoard> => {
      const body = await apiClient.get<any>('/api/v1/admin/data-platform/quantdb/sync-board', {
        ...(refreshKey ? { refresh: true } : {}),
      });
      const d = body?.data ?? body ?? {};
      const rows: any[] = Array.isArray(d.datasets) ? d.datasets : [];
      const s = d.summary ?? {};
      return {
        groups: (Array.isArray(d.groups) ? d.groups : []).map((g: any) => ({
          id: str(g.id),
          name: str(g.name),
          datasetCount: num(g.dataset_count) ?? 0,
          updates: num(g.updates) ?? 0,
          notSynced: num(g.not_synced) ?? 0,
        })),
        datasets: rows.map((r) => ({
          dataset: str(r.dataset),
          name: str(r.name) || str(r.dataset),
          group: str(r.group),
          layout: str(r.layout),
          note: str(r.note),
          syncMode: str(r.sync_mode),
          status: STATUS_MAP[str(r.status)] ?? 'unknown',
          newDays: num(r.new_days),
          newFiles: num(r.new_files),
          local: {
            synced: Boolean(r.local?.synced),
            files: num(r.local?.files) ?? 0,
            sizeMb: num(r.local?.size_mb) ?? 0,
            endDate: str(r.local?.end_date),
            partitions: num(r.local?.partitions),
            updatedAt: str(r.local?.updated_at),
          },
          remote: r.remote
            ? {
                category: str(r.remote.category),
                minDate: str(r.remote.min_date),
                maxDate: str(r.remote.max_date),
                fileCount: num(r.remote.file_count) ?? 0,
                fileSize: num(r.remote.file_size) ?? 0,
                updatedAt: str(r.remote.updated_at),
              }
            : null,
        })),
        summary: {
          total: num(s.total) ?? rows.length,
          upToDate: num(s.up_to_date) ?? 0,
          updates: num(s.updates_available) ?? 0,
          notSynced: num(s.not_synced) ?? 0,
          noMeta: num(s.no_meta) ?? 0,
        },
        generatedAt: str(d.generated_at),
        cached: Boolean(d.cached),
      };
    },
    staleTime: 60_000,
    retry: 1,
  });
}

export interface SyncJobInfo {
  id: string;
  status: string;
  stage: string;
  total: number;
  done: number;
  current: string;
  results: Array<{ dataset: string; status: string; downloaded: number; reason?: string; error?: string }>;
}

function parseSyncJob(job: any): SyncJobInfo {
  return {
    id: str(job?.job_id),
    status: str(job?.status),
    stage: str(job?.stage),
    total: num(job?.total) ?? 0,
    done: num(job?.done) ?? 0,
    current: str(job?.current),
    results: (Array.isArray(job?.results) ? job.results : []).map((r: any) => ({
      dataset: str(r.dataset),
      status: str(r.status),
      downloaded: num(r.downloaded) ?? 0,
      reason: r.reason ? str(r.reason) : undefined,
      error: r.error ? str(r.error) : undefined,
    })),
  };
}

/** 市场 → 管理台 console 路径（A 股=quantdb，其余四市场同名路由） */
const CONSOLE_PATH: Record<string, string> = {
  CN: 'quantdb',
  HK: 'quanthk',
  US: 'quantus',
  FUTURES: 'quantfutures',
  CRYPTO: 'quantbc',
};

export function consolePath(market: string): string {
  return CONSOLE_PATH[market] ?? 'quantdb';
}

/** 非 A 股市场的本地数据集目录（云端不提供日期元信息，只有本地落盘统计） */
export function useMarketCatalog(market: string) {
  const path = CONSOLE_PATH[market];
  return useQuery({
    queryKey: ['m', 'market-catalog', market],
    enabled: Boolean(path) && market !== 'CN',
    queryFn: async (): Promise<SyncBoard> => {
      const body = await apiClient.get<any>(`/api/v1/admin/data-platform/${path}/catalog`);
      const d = body?.data ?? body ?? {};
      const rows: any[] = Array.isArray(d.datasets) ? d.datasets : [];
      const datasets: SyncDatasetRow[] = rows.map((r) => ({
        dataset: str(r.dataset),
        name: str(r.name) || str(r.dataset),
        group: str(r.group),
        layout: str(r.layout),
        note: str(r.note),
        syncMode: '',
        status: r.synced ? 'local_only' : 'not_synced',
        newDays: null,
        newFiles: null,
        local: {
          synced: Boolean(r.synced),
          files: num(r.files) ?? 0,
          sizeMb: num(r.size_mb) ?? 0,
          endDate: str(r.end_date),
          partitions: num(r.partitions),
          updatedAt: str(r.updated_at),
        },
        remote: null,
      }));
      return {
        groups: (Array.isArray(d.groups) ? d.groups : []).map((g: any) => ({
          id: str(g.id),
          name: str(g.name),
          datasetCount: num(g.dataset_count) ?? 0,
          updates: 0,
          notSynced: 0,
        })),
        datasets,
        summary: {
          total: datasets.length,
          upToDate: datasets.filter((x) => x.local.synced).length,
          updates: 0,
          notSynced: datasets.filter((x) => !x.local.synced).length,
          noMeta: 0,
        },
        generatedAt: str(d.timestamp),
        cached: false,
      };
    },
    staleTime: 60_000,
    retry: 1,
  });
}

/** 触发按数据集同步（按市场路由到各自 console；A 股支持 PG 回填，其余支持天数窗口） */
export function useSyncDatasets() {
  return useMutation({
    mutationFn: async (args: {
      market?: string;
      datasets: string[];
      withPg?: boolean;
      withQlib?: boolean;
      forceBudget?: boolean;
      days?: number;
    }) => {
      const market = args.market ?? 'CN';
      const path = consolePath(market);
      const payload: Record<string, unknown> =
        market === 'CN'
          ? {
              datasets: args.datasets,
              with_pg: Boolean(args.withPg),
              with_qlib: Boolean(args.withQlib),
              force_budget: Boolean(args.forceBudget),
            }
          : {
              datasets: args.datasets,
              days: args.days ?? 5,
              with_qlib: Boolean(args.withQlib),
            };
      const body = await apiClient.post<any>(`/api/v1/admin/data-platform/${path}/sync-datasets`, payload);
      return parseSyncJob(body?.data?.job);
    },
  });
}

/** 轮询数据集同步任务进度（running 时 3 秒一次；按市场路由） */
export function useSyncJob(market: string, jobId: string | null) {
  const path = consolePath(market);
  return useQuery({
    queryKey: ['m', 'sync-job', market, jobId],
    enabled: Boolean(jobId),
    queryFn: async (): Promise<SyncJobInfo | null> => {
      const body = await apiClient.get<any>(
        `/api/v1/admin/data-platform/${path}/sync-jobs/${encodeURIComponent(jobId ?? '')}`,
      );
      return body?.data?.job ? parseSyncJob(body.data.job) : null;
    },
    refetchInterval: (q) => (q.state.data?.status === 'running' ? 3000 : false),
    retry: 0,
  });
}

// ─────────────────────── 股票字段查询 ───────────────────────

export interface StockField {
  key: string;
  value: string | number | boolean | null;
  /** 中文名（后端字段字典；未登记的字段没有，回退显示 key） */
  label?: string;
  /** 单位：元 / % / 股 / 手 / 倍 … */
  unit?: string;
  /** 值类型：num / money / pct / ratio / bool / int / text / date */
  kind?: string;
}

export interface StockFieldSection {
  id: string;
  name: string;
  dataDate: string;
  missing?: boolean;
  fields: StockField[];
}

export interface StockFieldsResult {
  symbol: string;
  name: string;
  fieldCount: number;
  sections: StockFieldSection[];
}

export interface StockSuggestion {
  symbol: string;
  name: string;
  market: string;
}

/** 股票联想：中文名 / 代码 / 拼音首字母（gzmt → 贵州茅台），走网关本地索引 */
export function useStockSearch(query: string) {
  const q = query.trim();
  return useQuery({
    queryKey: ['m', 'stock-search', q],
    enabled: q.length >= 1,
    queryFn: async (): Promise<StockSuggestion[]> => {
      const body = await apiClient.get<any>('/api/v1/stocks/search', { q, limit: 8 });
      const rows: any[] = Array.isArray(body?.results)
        ? body.results
        : Array.isArray(body?.data?.results)
          ? body.data.results
          : [];
      return rows.map((r) => ({
        symbol: str(r.symbol || r.code),
        name: str(r.name),
        market: str(r.market),
      }));
    },
    staleTime: 120_000,
    retry: 0,
  });
}

export interface SignalHistoryDay {
  date: string;
  total: number;
  avgScore: number | null;
  top: Array<{ symbol: string; name: string; industry: string; score: number; rank: number }>;
}

export interface SignalHistory {
  dates: string[];
  days: SignalHistoryDay[];
}

/** 模型最近 N 个交易日的信号截面（每天前 top 只，直读 pred.parquet 分片） */
export function useSignalHistory(modelId: string, days = 3, top = 20, endDate = '') {
  return useQuery({
    queryKey: ['m', 'signal-history', modelId, days, top, endDate],
    enabled: Boolean(modelId),
    queryFn: async (): Promise<SignalHistory> => {
      const body = await apiClient.get<any>('/api/v1/research/signal-history', {
        model_id: modelId,
        days,
        top,
        ...(endDate ? { date: endDate } : {}),
      });
      const d = body?.data ?? body ?? {};
      const rows: any[] = Array.isArray(d.days) ? d.days : [];
      return {
        dates: (Array.isArray(d.dates) ? d.dates : []).map((x: any) => str(x)),
        days: rows.map((x) => ({
          date: str(x.date),
          total: num(x.total) ?? 0,
          avgScore: num(x.avg_score),
          top: (Array.isArray(x.top) ? x.top : []).map((r: any) => ({
            symbol: str(r.symbol),
            name: str(r.name),
            industry: str(r.industry),
            score: num(r.score) ?? 0,
            rank: num(r.rank) ?? 0,
          })),
        })),
      };
    },
    staleTime: 60_000,
    retry: 1,
  });
}

// ─────────────────────── 模拟盘 ───────────────────────

export interface SimPosition {
  symbol: string;
  name: string;
  volume: number;
  availableVolume: number;
  costPrice: number;
  price: number;
  marketValue: number;
  pnl: number | null;
  pnlRatio: number | null;
  side: string;
}

export interface SimBenchmark {
  symbol: string;
  name: string;
  startDate: string;
  endDate: string;
  returnRatio: number;
}

export interface SimNextRebalance {
  when: string;
  date: string;
  time: string;
  phase: string;
  strategy: string;
  scheduleType: string;
  rebalanceDays: number;
}

export interface SimSummary {
  initialized: boolean;
  market: string;
  cash: number;
  /** 冻结资金（挂单占用） */
  frozenCash: number;
  marketValue: number;
  totalAsset: number;
  initialEquity: number;
  floatingPnl: number | null;
  /** 浮动盈亏率（分母=全部持仓成本） */
  floatingPnlRatio: number | null;
  /** 持仓成本合计（浮动盈亏率分母） */
  positionCost: number | null;
  /** 仓位 = 持仓市值 / 总资产 */
  positionRatio: number | null;
  totalPnl: number;
  todayPnl: number;
  monthlyPnl: number;
  totalReturnRatio: number;
  dailyReturnRatio: number;
  positionCount: number;
  positionTotal: number;
  positions: SimPosition[];
  topGainers: SimPosition[];
  topLosers: SimPosition[];
  /** 账户起点（首条日快照日） */
  inceptionDate: string;
  /** 同窗口基准（沪深300）收益；任一端缺失为 null */
  benchmark: SimBenchmark | null;
  /** 超额收益 = 账户累计收益 − 基准收益 */
  excessReturnRatio: number | null;
  /** 下一次调仓（读活跃策略的 live_trade_config 推算）；无活跃策略为 null */
  nextRebalance: SimNextRebalance | null;
}

function mapSimPosition(r: any): SimPosition {
  return {
    symbol: str(r.symbol),
    name: str(r.name),
    volume: num(r.volume) ?? 0,
    availableVolume: num(r.available_volume) ?? 0,
    costPrice: num(r.cost_price) ?? 0,
    price: num(r.price) ?? 0,
    marketValue: num(r.market_value) ?? 0,
    pnl: num(r.pnl),
    pnlRatio: num(r.pnl_ratio),
    side: str(r.side) || 'long',
  };
}

/** 模拟盘摘要：账户总览 + 持仓（含中文名/浮盈亏）+ 盈亏榜（trade 服务） */
export function useSimSummary(limit = 20) {
  return useQuery({
    queryKey: ['m', 'sim-summary', limit],
    queryFn: async (): Promise<SimSummary> => {
      const body = await apiClient.get<any>('/api/v1/simulation/mobile-summary', { market: 'CN', limit });
      const d = body?.data ?? body ?? {};
      const list = (rows: any) => (Array.isArray(rows) ? rows : []).map(mapSimPosition);
      return {
        initialized: !d.account_not_initialized,
        market: str(d.market) || 'CN',
        cash: num(d.cash) ?? 0,
        frozenCash: num(d.frozen_cash) ?? 0,
        marketValue: num(d.market_value) ?? 0,
        totalAsset: num(d.total_asset) ?? 0,
        initialEquity: num(d.initial_equity) ?? 0,
        floatingPnl: num(d.floating_pnl),
        floatingPnlRatio: num(d.floating_pnl_ratio),
        positionCost: num(d.position_cost),
        positionRatio: num(d.position_ratio),
        totalPnl: num(d.total_pnl) ?? 0,
        todayPnl: num(d.today_pnl) ?? 0,
        monthlyPnl: num(d.monthly_pnl) ?? 0,
        totalReturnRatio: num(d.total_return_ratio) ?? 0,
        dailyReturnRatio: num(d.daily_return_ratio) ?? 0,
        positionCount: num(d.position_count) ?? 0,
        positionTotal: num(d.position_total) ?? num(d.position_count) ?? 0,
        positions: list(d.positions),
        topGainers: list(d.top_gainers),
        topLosers: list(d.top_losers),
        inceptionDate: str(d.inception_date),
        benchmark: d.benchmark
          ? {
              symbol: str(d.benchmark.symbol),
              name: str(d.benchmark.name),
              startDate: str(d.benchmark.start_date),
              endDate: str(d.benchmark.end_date),
              returnRatio: num(d.benchmark.return_ratio) ?? 0,
            }
          : null,
        excessReturnRatio: num(d.excess_return_ratio),
        nextRebalance: d.next_rebalance
          ? {
              when: str(d.next_rebalance.when),
              date: str(d.next_rebalance.date),
              time: str(d.next_rebalance.time),
              phase: str(d.next_rebalance.phase),
              strategy: str(d.next_rebalance.strategy),
              scheduleType: str(d.next_rebalance.schedule_type),
              rebalanceDays: num(d.next_rebalance.rebalance_days) ?? 0,
            }
          : null,
      };
    },
    refetchInterval: 30_000,
    staleTime: 15_000,
    retry: 1,
  });
}

// ─────────────────────── 提醒（哨兵持仓预警） ───────────────────────

export interface HoldingAlert {
  id: number;
  symbol: string;
  stockName: string;
  kind: string;
  severity: 'info' | 'warn' | 'critical' | string;
  title: string;
  content: string;
  createdAt: string;
  status: string;
  scorePrev: number | null;
  scoreNow: number | null;
  scoreAsOf: string | null;
}

export interface HoldingAlerts {
  items: HoldingAlert[];
  counts: { active?: number; dismissed?: number; executed?: number; total?: number };
}

/** 哨兵持仓提醒（/api/v1/trading/holding-alerts；默认只看待处理） */
export function useHoldingAlerts(status: 'active' | 'dismissed' | 'executed' | 'all' = 'active', limit = 20) {
  return useQuery({
    queryKey: ['m', 'holding-alerts', status, limit],
    queryFn: async (): Promise<HoldingAlerts> => {
      const body = await apiClient.get<any>('/api/v1/trading/holding-alerts', { status, limit });
      const d = body?.data ?? body ?? {};
      const rows: any[] = Array.isArray(d.items) ? d.items : [];
      return {
        items: rows.map((r) => ({
          id: num(r.id) ?? 0,
          symbol: str(r.symbol),
          stockName: str(r.stockName ?? r.stock_name),
          kind: str(r.kind),
          severity: str(r.severity) || 'info',
          title: str(r.title),
          content: str(r.content),
          createdAt: str(r.createdAt ?? r.created_at),
          status: str(r.status),
          scorePrev: num(r.scorePrev),
          scoreNow: num(r.scoreNow),
          scoreAsOf: str(r.scoreAsOf) || null,
        })),
        counts: (d.counts && typeof d.counts === 'object' ? d.counts : {}) as HoldingAlerts['counts'],
      };
    },
    refetchInterval: 60_000,
    staleTime: 30_000,
    retry: 1,
  });
}

/** 忽略一条提醒（留痕不删） */
export function useDismissAlert() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => {
      const body = await apiClient.post<any>(`/api/v1/trading/holding-alerts/${id}/dismiss`);
      return body?.data ?? body ?? {};
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['m', 'holding-alerts'] });
    },
  });
}

// ─────────────────────── 推理收益（T+N 兑现）───────────────────────

export interface SignalReturnRow {
  date: string;
  entryDate: string;
  exitDate: string;
  count: number;
  avg: number | null;
  median: number | null;
  winRate: number | null;
  benchmark: number | null;
  excess: number | null;
}

export interface SignalReturns {
  horizonDays: number;
  topN: number;
  days: number;
  entry: string;
  exit: string;
  rows: SignalReturnRow[];
  pending: Array<{ date: string; entryDate: string }>;
}

/** 最近若干期推理的 T+N 兑现收益（T+1 开盘买 → T+N 收盘卖，对标沪深300）。
 *  days 缺省 = 模型训练周期（后端按 metadata.target_horizon_days）。 */
export function useSignalReturns(modelId: string, days?: number, topN = 20) {
  return useQuery({
    queryKey: ['m', 'signal-returns', modelId, days ?? 0, topN],
    enabled: Boolean(modelId),
    queryFn: async (): Promise<SignalReturns> => {
      const body = await apiClient.get<any>('/api/v1/research/signal-returns', {
        model_id: modelId,
        top_n: topN,
        ...(days ? { days } : {}),
      });
      const d = body?.data ?? body ?? {};
      const rows: any[] = Array.isArray(d.rows) ? d.rows : [];
      const pending: any[] = Array.isArray(d.pending) ? d.pending : [];
      return {
        horizonDays: num(d.horizon_days) ?? 0,
        topN: num(d.top_n) ?? topN,
        days: num(d.days) ?? 0,
        entry: str(d.entry) || 'T+1 开盘',
        exit: str(d.exit) || '',
        rows: rows.map((r) => ({
          date: str(r.date),
          entryDate: str(r.entry_date),
          exitDate: str(r.exit_date),
          count: num(r.count) ?? 0,
          avg: num(r.avg_return),
          median: num(r.median_return),
          winRate: num(r.win_rate),
          benchmark: num(r.benchmark_return),
          excess: num(r.excess),
        })),
        pending: pending.map((p) => ({ date: str(p.date), entryDate: str(p.entry_date) })),
      };
    },
    staleTime: 120_000,
    retry: 1,
  });
}

// ─────────────────────── 测试集实盘力（signal-eval）───────────────────────

export interface SignalEval {
  status: 'ready' | 'stale' | 'running' | 'missing' | 'unavailable' | string;
  reason: string;
  progress: number;
  step: string;
  message: string;
  report: any | null;
  /** running 时后端带出的上一次结果：重算期间继续显示旧报告，不把页面清空 */
  cachedReport: any | null;
  admission: any | null;
  stale: boolean;
}

/** 测试集实盘力（滚动 3 个月）：ready/stale 时有 report；running 时 4 秒轮询进度。 */
export function useSignalEval(modelId: string) {
  return useQuery({
    queryKey: ['m', 'signal-eval', modelId],
    enabled: Boolean(modelId),
    queryFn: async (): Promise<SignalEval> => {
      const body = await apiClient.get<any>(
        `/api/v1/models/${encodeURIComponent(modelId)}/signal-eval`,
      );
      const d = body?.data ?? body ?? {};
      return {
        status: str(d.status) || 'missing',
        reason: str(d.reason),
        progress: num(d.progress) ?? 0,
        step: str(d.step),
        message: str(d.message),
        report: d.report ?? null,
        cachedReport: d.cached_report ?? null,
        admission: d.admission ?? null,
        stale: Boolean(d.stale),
      };
    },
    refetchInterval: (q) => (q.state.data?.status === 'running' ? 4000 : false),
    staleTime: 60_000,
    retry: 1,
  });
}

/** 触发重算（后台任务；随后 useSignalEval 会自动轮询进度） */
export function useRefreshSignalEval(modelId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async () => {
      const body = await apiClient.post<any>(
        `/api/v1/models/${encodeURIComponent(modelId)}/signal-eval/refresh`,
      );
      return body?.data ?? body ?? {};
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['m', 'signal-eval', modelId] });
    },
  });
}

// ─────────────────────── 实盘开关 / 实盘账户（只读） ───────────────────────

export interface TradingFlags {
  realTradingEnabled: boolean;
  simulationEnabled: boolean;
}

/** 运行时交易开关：实盘是否开启以后端闸门 ENABLE_REAL_TRADING 为准（手机构建拿不到 VITE 变量）。 */
export function useTradingFlags() {
  return useQuery({
    queryKey: ['m', 'trading-flags'],
    queryFn: async (): Promise<TradingFlags> => {
      const body = await apiClient.get<any>('/api/v1/system/trading-flags');
      const d = body?.data ?? body ?? {};
      return {
        realTradingEnabled: Boolean(d.real_trading_enabled),
        simulationEnabled: d.simulation_enabled !== false,
      };
    },
    staleTime: 10 * 60_000,
    retry: 1,
  });
}

export interface LivePosition {
  symbol: string;
  name: string;
  volume: number;
  marketValue: number;
  price: number;
  costPrice: number;
  pnl: number | null;
  pnlRatio: number | null;
}

export interface LiveAccount {
  available: boolean;
  reason: string;
  totalAsset: number | null;
  cash: number | null;
  frozenCash: number | null;
  marketValue: number | null;
  positionCount: number | null;
  todayPnl: number | null;
  dailyReturnRatio: number | null;
  totalPnl: number | null;
  totalReturnRatio: number | null;
  floatingPnl: number | null;
  initialEquity: number | null;
  isOnline: boolean | null;
  updatedAt: string;
  positions: LivePosition[];
}

/** 实盘账户（只读展示）：/api/v1/real-trading/account，未绑定/未上报按不可用呈现。 */
export function useLiveAccount(enabled: boolean) {
  return useQuery({
    queryKey: ['m', 'live-account'],
    enabled,
    queryFn: async (): Promise<LiveAccount> => {
      const empty: LiveAccount = {
        available: false,
        reason: '',
        totalAsset: null,
        cash: null,
        frozenCash: null,
        marketValue: null,
        positionCount: null,
        todayPnl: null,
        dailyReturnRatio: null,
        totalPnl: null,
        totalReturnRatio: null,
        floatingPnl: null,
        initialEquity: null,
        isOnline: null,
        updatedAt: '',
        positions: [],
      };
      try {
        const body = await apiClient.get<any>('/api/v1/real-trading/account', { live_overlay: 0 });
        const a = body?.data ?? body ?? {};
        const rawPos = a.positions;
        const list: any[] = Array.isArray(rawPos)
          ? rawPos
          : rawPos && typeof rawPos === 'object'
            ? Object.entries(rawPos).map(([symbol, v]) => ({ symbol, ...(v as object) }))
            : [];
        const positions: LivePosition[] = list
          .map((p) => {
            const volume = num(p.volume) ?? 0;
            const price = num(p.price) ?? num(p.last_price) ?? 0;
            const cost = num(p.cost_price) ?? 0;
            const marketValue = num(p.market_value) ?? (price > 0 ? price * volume : 0);
            const pnl = price > 0 && cost > 0 ? (price - cost) * volume : null;
            const costValue = cost * volume;
            return {
              symbol: str(p.symbol),
              name: str(p.name),
              volume,
              marketValue,
              price,
              costPrice: cost,
              pnl,
              pnlRatio: pnl != null && costValue > 0 ? pnl / costValue : null,
            };
          })
          .filter((p) => p.symbol && p.volume > 0)
          .sort((x, y) => y.marketValue - x.marketValue);
        const reason = str(a.account_unavailable_reason);
        return {
          ...empty,
          available: !reason,
          reason,
          totalAsset: num(a.total_asset),
          cash: num(a.available_cash) ?? num(a.cash),
          frozenCash: num(a.frozen_cash) ?? num(a.frozen),
          marketValue: num(a.market_value),
          positionCount: num(a.position_count) ?? positions.length,
          todayPnl: num(a.today_pnl) ?? num(a.daily_pnl),
          dailyReturnRatio: num(a.daily_return_ratio) ?? num(a.daily_return_pct),
          totalPnl: num(a.total_pnl),
          totalReturnRatio: num(a.total_return_ratio) ?? num(a.total_return_pct),
          floatingPnl: num(a.floating_pnl),
          initialEquity: num(a.initial_equity) ?? num(a.baseline?.initial_equity),
          isOnline: a.is_online == null ? null : Boolean(a.is_online),
          updatedAt: str(a.timestamp),
          positions,
        };
      } catch (err) {
        const status = (err as { response?: { status?: number } })?.response?.status;
        return {
          ...empty,
          reason:
            status === 404
              ? 'unbound'
              : status === 401 || status === 403
                ? 'forbidden'
                : 'unavailable',
        };
      }
    },
    refetchInterval: 30_000,
    staleTime: 15_000,
    retry: 0,
  });
}

// ─────────────────────── 模型列表偏好（桌面置顶/收藏/文件夹）───────────────────────

export interface ModelFolder {
  id: string;
  name: string;
  market: string;
}

export interface ModelListPrefs {
  /** 置顶（人工顺序） */
  pinned: string[];
  /** 收藏 */
  favorites: string[];
  /** 桌面上的文件夹（含所属市场） */
  folders: ModelFolder[];
  /** model_id → folder_id */
  modelFolders: Record<string, string>;
}

const PREF_MARKETS = ['CN', 'HK', 'US', 'FUTURES', 'CRYPTO'];

/** 桌面模型管理里的置顶/收藏/文件夹（按市场存服务端；这里把 5 个市场合并回来，
 *  手机列表就能按「置顶 → 收藏 → 其它」排，并能按桌面文件夹筛选。 */
export function useModelListPrefs() {
  const results = useQueries({
    queries: PREF_MARKETS.map((market) => ({
      queryKey: ['m', 'model-list-prefs', market],
      queryFn: async () => {
        const body = await apiClient.get<any>('/api/v1/models/list-prefs', { market });
        const d = body?.data ?? body ?? {};
        return {
          market,
          pinned: Array.isArray(d.pinned) ? (d.pinned as unknown[]).map((x) => String(x)) : [],
          favorites: Array.isArray(d.favorites) ? (d.favorites as unknown[]).map((x) => String(x)) : [],
          folders: Array.isArray(d.folders)
            ? (d.folders as any[])
                .filter((f) => f && f.id && f.name)
                .map((f) => ({ id: String(f.id), name: String(f.name), market }))
            : [],
          modelFolders:
            d.model_folders && typeof d.model_folders === 'object'
              ? (Object.fromEntries(
                  Object.entries(d.model_folders as Record<string, unknown>).map(([k, v]) => [String(k), String(v)]),
                ) as Record<string, string>)
              : {},
        };
      },
      staleTime: 5 * 60_000,
      retry: 1,
    })),
  });

  const merged = mergePrefs(results);
  return merged;
}

/** useQueries 结果合并（保持 hook 数量固定，避免在组件里做动态 hooks） */
function mergePrefs(
  results: Array<{ data?: { pinned: string[]; favorites: string[]; folders: ModelFolder[]; modelFolders: Record<string, string> } }>,
): { data: ModelListPrefs; isLoading: boolean } {
  const data: ModelListPrefs = { pinned: [], favorites: [], folders: [], modelFolders: {} };
  let loading = false;
  results.forEach((r) => {
    if (!r.data) {
      loading = true;
      return;
    }
    data.pinned.push(...r.data.pinned);
    data.favorites.push(...r.data.favorites);
    data.folders.push(...r.data.folders);
    Object.assign(data.modelFolders, r.data.modelFolders);
  });
  return { data, isLoading: loading };
}

/** 单只股票的字段快照（基础信息 + 行情/估值/技术/ML 特征最新一行，本地 parquet 直读） */
export function useStockFields(symbol: string) {
  const s = symbol.trim();
  return useQuery({
    queryKey: ['m', 'stock-fields', s],
    enabled: Boolean(s),
    queryFn: async (): Promise<StockFieldsResult> => {
      const body = await apiClient.get<any>('/api/v1/admin/data-platform/quantdb/stock-fields', {
        symbol: s,
      });
      const d = body?.data ?? body ?? {};
      return {
        symbol: str(d.symbol) || s,
        name: str(d.name),
        fieldCount: num(d.field_count) ?? 0,
        sections: (Array.isArray(d.sections) ? d.sections : []).map((sec: any) => ({
          id: str(sec.id),
          name: str(sec.name) || str(sec.id),
          dataDate: str(sec.data_date),
          missing: Boolean(sec.missing),
          fields: (Array.isArray(sec.fields) ? sec.fields : []).map((f: any) => ({
            key: str(f.key),
            value: f.value === null || f.value === undefined ? null : (f.value as string | number | boolean),
            label: f.label ? str(f.label) : undefined,
            unit: f.unit ? str(f.unit) : undefined,
            kind: f.kind ? str(f.kind) : undefined,
          })),
        })),
      };
    },
    staleTime: 60_000,
    retry: 1,
  });
}
