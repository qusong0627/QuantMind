import * as React from 'react';
import dayjs from 'dayjs';
import { Archive, CheckCircle2, Clock, XCircle } from 'lucide-react';
import { SystemModelRecord, UserModelRecord } from '../services/modelTrainingService';

export function systemModelToUserModel(s: SystemModelRecord): UserModelRecord {
  const perfTest  = s.performance_metrics?.test  ?? {};
  const perfValid = s.performance_metrics?.valid ?? {};
  const perfTrain = s.performance_metrics?.train ?? {};

  // 优先使用 API 已统一的平铺字段，回退旧格式（training_config.label）
  const labelFormula: string =
    (s as any).label_formula ?? String(s.training_config?.label ?? '');

  const targetHorizon: number = (() => {
    if ((s as any).target_horizon_days) return Number((s as any).target_horizon_days);
    const m = labelFormula.match(/-(\d+)/);
    return m ? parseInt(m[1]) : 5;
  })();

  const targetMode: string =
    (s as any).target_mode ??
    (s.model_type?.toLowerCase().includes('classif') ? 'classification' : 'return');

  return {
    tenant_id: 'system',
    user_id: 'system',
    model_id: s.model_id,
    source_run_id: '',
    status: 'active',
    storage_path: `models/production/${s.dir_name}`,
    model_file: s.files?.model_checkpoint ?? 'model.lgb',
    is_default: false,
    market: (s as any).market ?? 'CN',
    created_at: s.created_at ? new Date(s.created_at).toISOString() : undefined,
    updated_at: s.created_at ? new Date(s.created_at).toISOString() : undefined,
    activated_at: s.created_at ? new Date(s.created_at).toISOString() : undefined,
    metadata_json: {
      display_name:        s.display_name,
      model_name:          s.display_name,
      model_type:          s.model_type || s.framework,
      framework:           s.framework,
      market:              (s as any).market ?? 'CN',
      feature_count:       s.feature_count,
      features:            s.feature_columns,
      feature_columns:     s.feature_columns,
      performance_metrics: s.performance_metrics,
      target_horizon_days: targetHorizon,
      target_mode:         targetMode,
      label_formula:       labelFormula,
      data_source:         (s as any).data_source ?? '',
      best_iteration:      (s as any).best_iteration,
      // 统一字段名（val_start/val_end 而非 valid_start/valid_end）
      train_start: s.train_start,
      train_end:   s.train_end,
      val_start:   s.valid_start,   // API 层已统一为 valid_start
      val_end:     s.valid_end,
      test_start:  s.test_start,
      test_end:    s.test_end,
      description: s.description,
      version:     s.version,
      algorithm:   s.algorithm,
      // metrics 平铺（与用户模型 metadata_json.metrics 保持一致）
      metrics: {
        train_ic:       perfTrain.mean_ic,
        train_rank_icir: perfTrain.icir,
        val_ic:         perfValid.mean_ic,
        val_rank_icir:  perfValid.icir,
        test_ic:        perfTest.mean_ic,
        test_rank_icir: perfTest.icir,
      },
    },
    metrics_json: {
      ic:       perfTest.mean_ic  ?? perfValid.mean_ic,
      icir:     perfTest.icir     ?? perfValid.icir,
      rank_ic:  perfTest.mean_ic  ?? perfValid.mean_ic,
      rank_icir: perfTest.icir    ?? perfValid.icir,
    },
  };
}

// ─── 辅助函数 ───────────────────────────────────────────────────────────────

export function getMeta(m: UserModelRecord) {
  return (m.metadata_json ?? {}) as Record<string, any>;
}
export function getMetrics(m: UserModelRecord) {
  const metrics = (m.metrics_json ?? {}) as Record<string, any>;
  const meta = getMeta(m);
  const metaMetrics = meta.metrics && typeof meta.metrics === 'object' ? meta.metrics as Record<string, any> : {};

  // 增加对嵌套 performance_metrics 的提取（针对某些个人模型或系统模型同步数据）
  const perf = meta.performance_metrics as any;
  const nestedMetrics: Record<string, any> = {};
  if (perf && typeof perf === 'object') {
    // 优先级调整：训练集最早进入，测试集最后进入以覆盖前面的键
    ['train', 'val', 'valid', 'test'].forEach(split => {
      if (perf[split] && typeof perf[split] === 'object') {
        Object.entries(perf[split]).forEach(([k, v]) => {
          // 这里的键名统一映射，如 mean_ic, icir, sharpe, annualized_return 等
          nestedMetrics[k] = v;
          nestedMetrics[`${split}_${k}`] = v;
          // 一些常见的别名处理
          if (k === 'ir') nestedMetrics.icir = v;
          if (k === 'return' || k === 'ret') nestedMetrics.annualized_return = v;
        });
      }
    });
  }

  return { ...metaMetrics, ...nestedMetrics, ...metrics };
}

/** 模型实际入模特征清单：兼容 features / feature_columns（系统模型只带后者）。 */
export function modelFeatureList(m: UserModelRecord): string[] {
  const meta = getMeta(m);
  const preferred = Array.isArray(meta.features) && meta.features.length > 0 ? meta.features : meta.feature_columns;
  if (!Array.isArray(preferred)) return [];
  return preferred.map((item) => String(item));
}

export function resolveMetricNumber(source: Record<string, any> | null | undefined, keys: string[]) {
  if (!source) return null;
  for (const key of keys) {
    const value = source[key];
    if (value === null || value === undefined || value === '') continue;
    const num = Number(value);
    if (Number.isFinite(num)) return num;
  }
  return null;
}

export type ModelSplitKey = 'train' | 'valid' | 'test';

export interface SplitMetricNumbers {
  ic: number | null;
  rankIc: number | null;
  icir: number | null;
}

const SPLIT_IC_KEYS = ['ic', 'test_ic', 'val_ic', 'IC', 'mean_ic', 'rank_ic', 'train_ic'];
// RankIC 单独取值：训练端 metadata.metrics 同时落 test_ic 与 test_rank_ic（两者不同），
// 详情页六格（IC/RankIC/IR × 三段）必须分开取，不能拿 IC 顶替。
const SPLIT_RANK_IC_KEYS = ['rank_ic', 'mean_rank_ic', 'RankIC', 'ic_rank', 'rank_ic_mean'];
const SPLIT_ICIR_KEYS = [
  'icir', 'test_rank_icir', 'val_rank_icir', 'test_icir', 'val_icir',
  'ICIR', 'IC_IR', 'rank_icir', 'train_rank_icir',
];
const splitAliases = (key: ModelSplitKey): string[] => (key === 'valid' ? ['valid', 'val'] : [key]);

/**
 * 训练/验证/测试集指标口径（模型卡片与详情面板共用，别名表唯一出处）。
 * 优先 performance_metrics.{split}，再回退 metadata.metrics 的 {split}_ic / {split}_rank_icir
 * 平铺字段；取不到一律 null（展示层写「—」，绝不伪造 0）。
 */
export function resolveScoreDirection(meta: Record<string, any>): 'normal' | 'reversed' {
  const metrics = meta.metrics && typeof meta.metrics === 'object' ? meta.metrics : {};
  const raw = metrics.score_direction ?? meta.score_direction;
  return String(raw || '').toLowerCase() === 'reversed' ? 'reversed' : 'normal';
}

/** 训练指标是翻转前的原始方向；reversed 模型的实际推理分已取反，展示时统一翻正。 */
export function orientMetric(
  value: number | null,
  direction: 'normal' | 'reversed',
): number | null {
  if (value === null || !Number.isFinite(value) || direction !== 'reversed') return value;
  return -value;
}

export function resolveSplitMetrics(meta: Record<string, any>): Record<ModelSplitKey, SplitMetricNumbers> {
  const performance = meta.performance_metrics && typeof meta.performance_metrics === 'object'
    ? meta.performance_metrics as Record<string, any>
    : null;
  const metadataMetrics = meta.metrics && typeof meta.metrics === 'object'
    ? meta.metrics as Record<string, any>
    : null;
  const sourceOf = (key: ModelSplitKey): Record<string, any> | null => {
    if (!performance) return null;
    for (const alias of splitAliases(key)) {
      const source = performance[alias];
      if (source && typeof source === 'object') return source as Record<string, any>;
    }
    return null;
  };
  const result = {} as Record<ModelSplitKey, SplitMetricNumbers>;
  const direction = resolveScoreDirection(meta);
  for (const key of ['train', 'valid', 'test'] as const) {
    const source = sourceOf(key);
    const aliases = splitAliases(key);
    const ic = resolveMetricNumber(source, SPLIT_IC_KEYS)
      ?? resolveMetricNumber(metadataMetrics, aliases.flatMap((alias) => [`${alias}_ic`, `${alias}_rank_ic`]));
    const rankIc = resolveMetricNumber(source, SPLIT_RANK_IC_KEYS)
      ?? resolveMetricNumber(metadataMetrics, aliases.flatMap((alias) => [`${alias}_rank_ic`, `rank_ic_${alias}`]));
    const icir = resolveMetricNumber(source, SPLIT_ICIR_KEYS)
      ?? resolveMetricNumber(metadataMetrics, aliases.flatMap((alias) => [`${alias}_icir`, `${alias}_rank_icir`]));
    result[key] = {
      ic: orientMetric(ic, direction),
      rankIc: orientMetric(rankIc, direction),
      icir: orientMetric(icir, direction),
    };
  }
  return result;
}

export function formatSignedValue(value: number | null, digits = 4) {
  if (value === null) return '—';
  const rounded = value.toFixed(digits);
  return value > 0 ? `+${rounded}` : rounded;
}

export function formatTrendLabel(current: number | null, previous: number | null, digits = 4) {
  if (current === null) return '—';
  if (previous === null) return '基线';
  if (previous === 0) return '基线';
  const deltaPct = ((current - previous) / previous) * 100;
  const deltaLabel = formatSignedValue(deltaPct, digits);
  return `较上段 ${deltaLabel}%`;
}

// 全局模型 ID -> 友好名称映射（在此添加更多条目以支持特殊显示）
export const MODEL_ID_NAME_MAP: Record<string, string> = {
  'mdl_train_20260426163638_c40ed8ff_314e9cfc': '26_T5_Alpha51_Base',
};

export function modelIdToDisplayName(modelId?: string | null, fallback?: string) {
  if (!modelId) return fallback || '—';
  return MODEL_ID_NAME_MAP[modelId] || fallback || modelId;
}

/** 返回算法短标签（用于名称前缀），如 LightGBM、GRU */
export function extractModelTypeShort(m: UserModelRecord): string {
  const raw = String(getMeta(m).model_type ?? '').toLowerCase();
  if (raw === 'ensemble' || getMeta(m).is_ensemble) return '融合';
  if (raw.includes('lightgbm') || raw.includes('lgb')) return 'LightGBM';
  if (raw.includes('xgboost') || raw.includes('xgb')) return 'XGBoost';
  if (raw.includes('catboost')) return 'CatBoost';
  if (raw === 'linear') return 'Linear';
  if (raw === 'gru') return 'GRU';
  if (raw === 'lstm') return 'LSTM';
  if (raw === 'alstm') return 'ALSTM';
  if (raw === 'transformer') return 'Transformer';
  if (raw === 'tcn') return 'TCN';
  if (raw === 'tabnet') return 'TabNet';
  if (raw.includes('tft')) return 'TFT';
  return '';
}

/** 无显式展示名时的可读兜底：市场 · 算法 · T+N · 特征数 · 短 ID。
 *
 * 2026-11-24 美股一批模型的 metadata 只有 job_name='unnamed'，没有 display_name，
 * 列表里只剩一长串 model_id（或空白）——用元数据拼一个稳定、可区分的名字。
 */
export function buildFallbackModelName(m: UserModelRecord): string {
  const meta = getMeta(m) as Record<string, any>;
  const context = meta.context && typeof meta.context === 'object' ? meta.context : {};
  const market = String(meta.market || context.market || '').toUpperCase();
  const marketLabels: Record<string, string> = {
    CN: 'A股', HK: '港股', US: '美股', CRYPTO: '加密', FUTURES: '期货', CUSTOM: '自定义',
  };
  const algo = extractModelTypeShort(m);
  const rawType = String(meta.model_type || meta.primary_model_type || '').trim();
  const typeLabel = algo || (rawType ? rawType.toUpperCase() : '模型');
  const horizon = Number(meta.target_horizon_days ?? meta.horizon_days ?? 0);
  const featureCount = Number(
    meta.feature_count ?? (Array.isArray(meta.features) ? meta.features.length : 0),
  );
  const suffix = String(m.model_id || '').split('_').filter(Boolean).slice(-1)[0] || '';
  const parts = [marketLabels[market] || market, typeLabel];
  if (Number.isFinite(horizon) && horizon > 0) parts.push(`T+${horizon}`);
  if (Number.isFinite(featureCount) && featureCount > 0) parts.push(`${featureCount}特征`);
  if (suffix) parts.push(suffix.slice(0, 6));
  return parts.filter(Boolean).join(' · ') || m.model_id || '—';
}

export function modelDisplayName(m: UserModelRecord): string {
  const meta = getMeta(m);
  const explicit = String(meta.display_name || meta.model_name || '').trim();
  const isPlaceholder = !explicit || explicit.toLowerCase() === 'unnamed';
  if (isPlaceholder) return buildFallbackModelName(m);
  const base = modelIdToDisplayName(m.model_id, explicit);
  const algo = extractModelTypeShort(m);
  if (algo && !base.toLowerCase().startsWith(algo.toLowerCase())) {
    return `${algo} - ${base}`;
  }
  return base;
}
export function extractModelType(m: UserModelRecord): string {
  const raw = String(getMeta(m).model_type ?? '').toLowerCase();
  if (raw === 'ensemble' || getMeta(m).is_ensemble) return '多模型融合';
  if (raw.includes('lgb') || raw.includes('lightgbm')) return '轻量级GBDT';
  if (raw.includes('xgb') || raw.includes('xgboost')) return '极端梯度提升';
  if (raw.includes('catboost')) return 'CatBoost 梯度提升';
  if (raw === 'linear') return '线性回归';
  if (raw === 'gru') return '门控循环单元';
  if (raw === 'lstm') return '长短期记忆网络';
  if (raw === 'alstm') return '注意力 LSTM';
  if (raw === 'transformer') return 'Transformer';
  if (raw === 'tcn') return '时序卷积网络';
  if (raw === 'tabnet') return 'TabNet';
  if (raw.includes('tft')) return '时序融合变换器';
  if (raw) return '自定义模型';
  return '模型';
}
/** 训练周期（T+N）：优先 metadata.target_horizon_days，回退 horizon_days；无效返回 null。 */
export function modelHorizonDays(m: UserModelRecord): number | null {
  const meta = getMeta(m);
  const raw = Number(meta.target_horizon_days ?? meta.horizon_days);
  return Number.isFinite(raw) && raw > 0 ? raw : null;
}

/**
 * 模型筛选标签：覆盖 13 个训练模型 + 融合/未知。
 *
 * 与 extractModelTypeShort 分开：后者用于展示名前缀，保持既有文案；
 * 这里用训练页同款名称（Ridge 线性、随机森林、NativeTFT），让筛选列表可读。
 */
export function modelTypeFilterLabel(m: UserModelRecord): string {
  const meta = getMeta(m);
  const raw = String(
    meta.model_type ?? meta.primary_model_type ?? meta.algorithm ?? '',
  ).toLowerCase();
  if (raw.includes('ensemble') || raw.includes('stacking') || meta.is_ensemble) return '融合模型';
  if (raw.includes('lightgbm') || raw.includes('lgb')) return 'LightGBM';
  if (raw.includes('xgboost') || raw.includes('xgb')) return 'XGBoost';
  if (raw.includes('catboost')) return 'CatBoost';
  if (raw.includes('random_forest') || raw.includes('randomforest') || raw === 'rf') return '随机森林';
  if (raw === 'linear' || raw.includes('ridge')) return 'Ridge 线性';
  if (raw === 'mlp') return 'MLP';
  if (raw.includes('alstm')) return 'ALSTM';
  if (raw === 'gru') return 'GRU';
  if (raw === 'lstm') return 'LSTM';
  if (raw.includes('transformer')) return 'Transformer';
  if (raw.includes('tabnet')) return 'TabNet';
  if (raw === 'tcn') return 'TCN';
  if (raw.includes('nativetft') || raw.includes('native_tft') || raw === 'tft') return 'NativeTFT';
  if (raw) return raw.toUpperCase();
  return '其他';
}

/** 列表筛选：搜索 + 模型类型 + 训练周期，三者取交集。 */
export function matchesModelListFilters(
  m: UserModelRecord,
  filters: { search?: string; modelType?: string; horizon?: string },
): boolean {
  const query = String(filters.search ?? '').trim().toLowerCase();
  const matchesSearch = !query
    || m.model_id.toLowerCase().includes(query)
    || modelDisplayName(m).toLowerCase().includes(query);
  const modelType = String(filters.modelType ?? 'all');
  const matchesType = modelType === 'all' || modelTypeFilterLabel(m) === modelType;
  const horizonFilter = String(filters.horizon ?? 'all');
  const horizon = modelHorizonDays(m);
  const matchesHorizon = horizonFilter === 'all'
    || (horizonFilter === 'unknown' ? horizon === null : String(horizon) === horizonFilter);
  return matchesSearch && matchesType && matchesHorizon;
}

export function isSystemModel(m: UserModelRecord) {
  return m.tenant_id === 'system';
}

export function parseTrainingWindowRanges(raw: unknown): Array<[string, string]> {
  if (typeof raw !== 'string' || !raw.trim()) return [];
  const text = raw.replaceAll('→', '->').replaceAll('—', '-');
  const segments = text.split('|').map((item) => item.trim()).filter(Boolean);
  const ranges: Array<[string, string]> = [];
  for (const segment of segments) {
    const matched = segment.match(/(\d{4}-\d{2}-\d{2})\s*->\s*(\d{4}-\d{2}-\d{2})/);
    if (matched) {
      ranges.push([matched[1], matched[2]]);
    }
  }
  return ranges;
}

export function getStatusConfig(status: string) {
  switch (status) {
    case 'active':
    case 'ready':
      return { color: 'text-emerald-600', bg: 'bg-emerald-50', border: 'border-emerald-200', label: '已就绪', icon: React.createElement(CheckCircle2, { size: 9 }) };
    case 'candidate':
      return { color: 'text-blue-600', bg: 'bg-blue-50', border: 'border-blue-200', label: '候选', icon: React.createElement(Clock, { size: 9 }) };
    case 'syncing':
      return { color: 'text-indigo-600', bg: 'bg-indigo-50', border: 'border-indigo-200', label: '同步中', icon: React.createElement(Clock, { size: 9 }) };
    case 'failed':
      return { color: 'text-red-500', bg: 'bg-red-50', border: 'border-red-200', label: '失败', icon: React.createElement(XCircle, { size: 9 }) };
    case 'archived':
      return { color: 'text-slate-400', bg: 'bg-slate-100', border: 'border-slate-200', label: '已归档', icon: React.createElement(Archive, { size: 9 }) };
    default:
      return { color: 'text-slate-400', bg: 'bg-slate-100', border: 'border-slate-200', label: status || '未知', icon: React.createElement(Clock, { size: 9 }) };
  }
}

export function extractTimePeriods(meta: Record<string, any>) {
  const windowRanges = parseTrainingWindowRanges(meta.training_window ?? meta.trainingWindow);
  const ts = meta.train_start ?? meta.trainStart ?? windowRanges[0]?.[0];
  const te = meta.train_end ?? meta.trainEnd ?? windowRanges[0]?.[1];
  if (!ts || !te) return null;
  const vs = meta.val_start ?? meta.valStart ?? windowRanges[1]?.[0];
  const ve = meta.val_end ?? meta.valEnd ?? windowRanges[1]?.[1];
  const xs = meta.test_start ?? meta.testStart ?? windowRanges[2]?.[0];
  const xe = meta.test_end ?? meta.testEnd ?? windowRanges[2]?.[1];
  return {
    train: [String(ts).slice(0, 10), String(te).slice(0, 10)] as [string, string],
    val: vs && ve ? [String(vs).slice(0, 10), String(ve).slice(0, 10)] as [string, string] : null,
    test: xs && xe ? [String(xs).slice(0, 10), String(xe).slice(0, 10)] as [string, string] : null,
  };
}

export function calcTimeSplitStats(p: NonNullable<ReturnType<typeof extractTimePeriods>>) {
  const duration = (a: string, b: string) => Math.max(dayjs(b).diff(dayjs(a), 'day'), 1);
  const trainDays = duration(p.train[0], p.train[1]);
  const valDays = p.val ? duration(p.val[0], p.val[1]) : 0;
  const testDays = p.test ? duration(p.test[0], p.test[1]) : 0;
  const totalDays = trainDays + valDays + testDays || 1;
  const percentOf = (days: number) => Math.round((days / totalDays) * 100);

  return {
    totalDays,
    train: {
      days: trainDays,
      percent: percentOf(trainDays),
    },
    val: p.val
      ? {
          days: valDays,
          percent: percentOf(valDays),
        }
      : null,
    test: p.test
      ? {
          days: testDays,
          percent: percentOf(testDays),
        }
      : null,
  };
}
