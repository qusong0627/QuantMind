import React from 'react';
import dayjs, { Dayjs } from 'dayjs';
import { parse as parseYaml, stringify as stringifyYaml } from 'yaml';
import { 
  Zap, Activity, BarChart, Database, ListFilter, Filter, LayoutGrid, CheckCircle2, Clock, Archive, XCircle
} from 'lucide-react';
import {
  AdminModelFeatureCatalog,
  AdminModelFeatureSuggestedPeriods,
  QuantDBTrainingSource,
} from '../../features/admin/types';
import { isMarketEnabled } from '../../config/marketFlags';
import { buildTargetOverrides } from './trainingTargetCapabilities';

// ─── TYPES ───────────────────────────────────────────────────────────────────

export type TrainingStatus = 'draft' | 'running' | 'completed';
export type TargetMode = 'return' | 'classification';
export type SplitKey = 'train' | 'val' | 'test';
export type DealPrice = 'open' | 'close';
export type TimePeriodMap = Record<SplitKey, [Dayjs, Dayjs]>;

// 模型类型定义（hybrid_gru_tree：QLIB map 无实现，已剔除）
export type ModelType = 'lightgbm' | 'xgboost' | 'catboost' | 'linear' | 'random_forest' | 'gru' | 'lstm' | 'alstm' | 'transformer' | 'tabnet' | 'tcn' | 'nativetft' | 'mlp';
export type ModelCategory = 'tree' | 'linear' | 'deep_learning';

export interface ModelTypeOption {
  value: ModelType;
  label: string;
  category: ModelCategory;
  description: string;
  framework: string;
  tooltip: string;
}

export const MODEL_TYPE_OPTIONS: ModelTypeOption[] = [
  // 树模型
  { value: 'lightgbm', label: 'LightGBM', category: 'tree', description: '速度快、效果稳，基线必备', framework: 'lightgbm',
    tooltip: 'QuantMind 实证 IC 最稳定的模型。对动量因子（mom_ret_*）和换手率（liq_turnover_os）敏感，训练 3 分钟内完成。建议作为首个基线，再与 XGBoost 做 Stacking 集成可提升 10-15% ICIR。' },
  { value: 'xgboost', label: 'XGBoost', category: 'tree', description: '与LGB异构，集成提升明显', framework: 'xgboost',
    tooltip: '分裂策略与 LightGBM 不同（level-wise vs leaf-wise），集成时互补性强。对资金流因子（flow_vpin、flow_pressure_index）捕获能力略优于 LGB。单模型训练比 LGB 慢约 30%。' },
  { value: 'catboost', label: 'CatBoost', category: 'tree', description: '类别特征友好，自带有序提升', framework: 'catboost',
    tooltip: '开启"行业作为特征"（ind_code_l1）时优势最大——CatBoost 原生支持类别特征，无需 one-hot。对风格因子（style_bp、style_ep_ttm）的交互捕捉较好。训练速度三者最慢，但过拟合风险最低。' },
  // 线性基线模型
  { value: 'linear', label: 'Ridge 线性', category: 'linear', description: '简单线性回归基线，sanity check 用', framework: 'sklearn',
    tooltip: '重要诊断工具：如果 Ridge 的 IC > 0.03，说明特征集有线性可分信号，树模型应该表现更好；如果 Ridge IC ≈ 0 但树模型 IC 很高，说明信号在非线性交互中。IC 应显著低于树模型，否则树模型可能过拟合。' },
  { value: 'random_forest', label: '随机森林', category: 'tree', description: 'Bagging 基线，对比 Boosting 是否真优', framework: 'sklearn',
    tooltip: 'Bagging 思想的多树集成，通过自助采样+特征随机选择降低方差。作为 Boosting（LGB/XGB）的对照基线：若 RF IC 接近 LGB，说明信号主要是线性/低阶交互，无需深树；若 LGB 显著优于 RF，则非线性交互重要。训练比 LGB 慢但无需调 learning_rate。' },
  { value: 'mlp', label: 'MLP', category: 'deep_learning', description: '神经网络最简基线，验证 RNN 是否真优于全连接', framework: 'sklearn',
    tooltip: '多层感知机基线：验证 GRU/LSTM/Transformer 的时序建模是否真的带来增益。若 MLP 在扁平特征上 IC 已接近 GRU，说明时序结构不重要，可直接用树模型。默认结构 [64,32]，L2 正则，早停。' },
  // 深度学习模型
  { value: 'gru', label: 'GRU', category: 'deep_learning', description: '门控循环单元，时序建模性价比最高', framework: 'pytorch',
    tooltip: '默认 20 日滚动窗口（dl_step_len=20），捕捉动量反转模式。对波动率因子（vol_std_*、vol_parkinson_*）时序衰减敏感。GPU 训练约 10-20 分钟，是最推荐的 DL 入门模型。数据量 < 50 万行时慎用，容易过拟合。' },
  { value: 'lstm', label: 'LSTM', category: 'deep_learning', description: '长短期记忆网络', framework: 'pytorch',
    tooltip: '比 GRU 多一个门控单元，理论记忆更长，但 QuantMind A 股数据实测 IC 提升有限（<5%），训练慢约 40%。适合训练窗口 > 5 年的大数据集。如果 GRU 已经效果好，LSTM 通常不会明显更好。' },
  { value: 'alstm', label: 'ALSTM', category: 'deep_learning', description: '带注意力的LSTM', framework: 'pytorch',
    tooltip: '在 LSTM 基础上加注意力机制，自动学习哪些时间步更重要。对事件驱动行情（如业绩公告前后）有更好的捕捉。QuantMind 实测中 ALSTM 偶尔优于 LSTM，但不稳定——建议先跑 GRU，如果 IC > 0.05 再尝试 ALSTM。' },
  { value: 'transformer', label: 'Transformer', category: 'deep_learning', description: '标准Transformer', framework: 'pytorch',
    tooltip: '自注意力机制可捕捉任意时间步依赖，不局限于近邻。对跨周期因子组合（如短期动量 + 长期风格）有独特优势。但参数量大，需至少 100 万行训练数据才能收敛。d_model 默认 64，可调至 128 但需更多数据防过拟合。' },
  { value: 'tabnet', label: 'TabNet', category: 'deep_learning', description: 'Google表格数据SOTA，自带特征选择', framework: 'pytorch',
    tooltip: '唯一不需要滚动窗口的 DL 模型——直接吃扁平特征，类似"可学习的树模型"。自带 mask 机制做特征选择，适合不确定哪些因子有效时探索。对资金流因子（flow_*）和微结构因子有独特偏好。训练需预训练阶段，总时间约为 GRU 的 2 倍。' },
  { value: 'tcn', label: 'TCN', category: 'deep_learning', description: '时间卷积网络，比RNN快', framework: 'pytorch',
    tooltip: '用因果卷积替代循环，训练速度比 GRU/LSTM 快约 50%，推理更快。对波动率突变（如 vol_jump_zadj）和成交量异动（liq_volume_ratio_*）的检测能力较强。适合需要频繁重训模型的场景。kernel_size 默认 5，增大到 7 可捕捉更长期依赖。' },
  { value: 'nativetft', label: 'NativeTFT', category: 'deep_learning', description: '轻量TFT变体，GRU+注意力+门控残差', framework: 'pytorch',
    tooltip: 'QuantMind 自研轻量 TFT：GRU 时序编码 + MultiheadAttention + 门控残差网络(GRN)。比 pytorch_forecasting TFT 轻量 10 倍，无需额外依赖。hidden_dim 默认 64，num_heads 默认 4。适合 GRU 效果好但想尝试注意力机制的场景。' },
];

export type ExecutionPrice = 'open' | 'close';
export type LabelTransform =
  | 'rank'
  | 'zscore'
  | 'raw'
  | 'top_tail'
  | 'size_excess_rank'
  | 'size_excess_zscore'
  | 'industry_excess_rank'
  | 'industry_excess_zscore';

export interface TrainingTarget {
  mode: TargetMode;
  horizonDays: number;
  /** 执行价：open = T+1 开盘买（严格实盘口径）；close = T+1 收盘买（旧口径） */
  executionPrice: ExecutionPrice;
  /** 截面标签变换：rank/zscore/raw/top_tail/size_excess_* */
  labelTransform: LabelTransform;
  /** top_tail 的尾部比例（0.05~0.5） */
  labelTopPct: number;
  /** MASTER 式极端标签清洗：只对训练段按日剔除两端比例（0 关闭，0~0.2） */
  labelDropExtremePct: number;
  /** P2.2：训练标签扣往返成本（bp）；0=不扣 */
  executionCostBps?: number;
  /** Target Contract：注册表目标引用；null/缺省 = legacy 自定义平铺口径 */
  targetRef?: { id: string; version: number } | null;
  /** 选中目标的冻结 spec（用于计算 overrides 与表单锁定；不进请求） */
  targetSpec?: Record<string, unknown> | null;
  /** 原训练相对 base target 的 overrides（重训时保留；新选目标为 null） */
  targetOverrides?: Record<string, unknown> | null;
  /** 原模型 metadata 的 target_hash（重训复现凭证；允许 deprecated 目标） */
  expectedTargetHash?: string | null;
}

const LABEL_TRANSFORMS: LabelTransform[] = [
  'rank',
  'zscore',
  'raw',
  'top_tail',
  'size_excess_rank',
  'size_excess_zscore',
  'industry_excess_rank',
  'industry_excess_zscore',
];
const EXECUTION_PRICES: ExecutionPrice[] = ['open', 'close'];

const clampNumber = (value: unknown, fallback: number, min: number, max: number): number => {
  const num = Number(value);
  if (!Number.isFinite(num)) return fallback;
  return Math.min(max, Math.max(min, num));
};

/** 旧草稿 / 旧配置文件没有标签口径字段：统一补默认值并做范围钳制。 */
export const normalizeTrainingTarget = (raw?: Partial<TrainingTarget> | null): TrainingTarget => {
  const source = raw ?? {};
  const executionPrice = EXECUTION_PRICES.includes(source.executionPrice as ExecutionPrice)
    ? (source.executionPrice as ExecutionPrice)
    : DEFAULT_TARGET.executionPrice;
  const labelTransform = LABEL_TRANSFORMS.includes(source.labelTransform as LabelTransform)
    ? (source.labelTransform as LabelTransform)
    : DEFAULT_TARGET.labelTransform;
  return {
    mode: source.mode === 'classification' ? 'classification' : 'return',
    horizonDays: clampNumber(source.horizonDays, DEFAULT_TARGET.horizonDays, 1, 30),
    executionPrice,
    labelTransform,
    labelTopPct: clampNumber(source.labelTopPct, DEFAULT_TARGET.labelTopPct, 0.05, 0.5),
    labelDropExtremePct: clampNumber(source.labelDropExtremePct, DEFAULT_TARGET.labelDropExtremePct, 0, 0.2),
    executionCostBps: clampNumber(source.executionCostBps, DEFAULT_TARGET.executionCostBps ?? 0, 0, 200),
    targetRef:
      source.targetRef && typeof source.targetRef.id === 'string' && Number(source.targetRef.version) >= 1
        ? { id: source.targetRef.id, version: Number(source.targetRef.version) }
        : null,
    targetSpec:
      source.targetSpec && typeof source.targetSpec === 'object' ? source.targetSpec : null,
    targetOverrides:
      source.targetOverrides && typeof source.targetOverrides === 'object'
        ? source.targetOverrides
        : null,
    expectedTargetHash:
      typeof source.expectedTargetHash === 'string' && source.expectedTargetHash
        ? source.expectedTargetHash
        : null,
  };
};

export type EnsembleMethod = 'none' | 'stacking';

export interface TrainingParams {
  model_type: ModelType;
  model_types: ModelType[];
  ensemble_method: EnsembleMethod;
  learning_rate: number;
  num_leaves: number;
  max_depth: number;
  min_data_in_leaf: number;
  lambda_l1: number;
  lambda_l2: number;
  feature_fraction: number;
  bagging_fraction: number;
  num_boost_round: number;
  early_stopping_rounds: number;
  objective:
    | 'regression'
    | 'binary'
    | 'rank_xendcg'
    | 'lambdarank';
  metric:
    | 'l2'
    | 'rmse'
    | 'mae'
    | 'auc'
    | 'binary_logloss'
    | 'ndcg'
    | 'map';
  /** 随机种子（WP4/WP5）：GBDT 三棵树共用一个入口 */
  seed?: number;
  // LightGBM specific (optional, falls back to shared learning_rate/max_depth)
  lgb_learning_rate?: number;
  lgb_max_depth?: number;
  path_smooth?: number;
  bagging_freq?: number;
  // XGBoost specific
  xgb_learning_rate?: number;
  xgb_max_depth?: number;
  xgb_subsample?: number;
  xgb_colsample_bytree?: number;
  xgb_reg_alpha?: number;
  xgb_reg_lambda?: number;
  xgb_min_child_weight?: number;
  // CatBoost specific
  cb_learning_rate?: number;
  cb_depth?: number;
  cb_l2_leaf_reg?: number;
  cb_random_strength?: number;
  cb_bagging_temperature?: number;
  cb_od_wait?: number;
  cb_iterations?: number;
  // Linear specific
  linear_alpha?: number;
  // RandomForest specific（后端从 dl_params 直读 n_estimators/max_depth/max_features）
  rf_n_estimators?: number;
  rf_max_depth?: number;
  rf_max_features?: string;
  // DL specific
  dl_hidden_size?: number;
  dl_num_layers?: number;
  dl_dropout?: number;
  dl_n_epochs?: number;
  dl_batch_size?: number;
  dl_lr?: number;
  dl_step_len?: number;
  tcn_kernel_size?: number;
  tft_num_heads?: number;
  /** 截面预处理：按 (交易日, 特征) 中位数填充缺失 + 分位缩尾 + 截面 Z-score */
  preprocessingEnabled?: boolean;
  /** 缩尾分位 [lo, hi]，默认 [0.01, 0.99]（0.5% / 2.5% / 5% 可选） */
  preprocessingWinsorQ?: [number, number];
  /** 标准化口径：zscore（默认，缩尾 + 截面 Z-score）| rank（截面百分位秩） */
  preprocessingStandardize?: 'zscore' | 'rank';
  /** 缺失填充：median（默认，截面中位数）| zero（直接填 0） */
  preprocessingFill?: 'median' | 'zero';
  /** 缺失哨兵：把这些数值视为缺失（如 0/-1）；默认空，opt-in */
  preprocessingMissingSentinels?: number[];
  /** WP3 样本权重：不可交易（涨停/停牌）样本权重置 0 */
  sampleTradeableMask?: boolean;
  /** WP3 样本权重：ST 样本权重置 0（PIT） */
  sampleExcludeST?: boolean;
  /** WP3 样本权重：时间衰减半衰期（天），0=不衰减 */
  sampleDecayHalfLifeDays?: number;
  /** WP3 样本权重：按交易日等权（每个交易日总权重相同，避免后期股票数主导） */
  sampleDateEqual?: boolean;
  /** WP3 样本权重：剔除上市不足 N 天的新股（0=不过滤，CN 可用） */
  sampleNewListingDays?: number;
  /** P2.3 容量/手数：单票资金、最大参与率、最小手数 */
  sampleCapacity?: boolean;
  sampleCapitalPerName?: number;
  sampleMaxParticipationPct?: number;
  sampleMinLot?: number;
  /** P3.2 多种子稳定性审计（仅树/线性；验证集 IC 离散度） */
  seedAuditEnabled?: boolean;
  seedAuditSeeds?: number;
  /** 树模型 GPU（XGBoost device=cuda / CatBoost task_type=GPU；失败自动回退 CPU） */
  gbdtGpu?: boolean;
  /** P3.3 Optuna 自动调参（训练段 purged CV；不碰 val/test） */
  optunaEnabled?: boolean;
  optunaTrials?: number;
  optunaFolds?: number;
  optunaMetric?: 'rank_ic' | 'ic' | 'rank_icir' | 'auc';
  optunaTimeoutSeconds?: number;
  /** NativeTFT 训练损失：mse（默认）/ ic（批内 Pearson）/ rank_ic（批内 Spearman） */
  dl_loss?: 'mse' | 'ic' | 'rank_ic';
  /** NativeTFT 混合精度（仅 CUDA） */
  dl_amp?: boolean;
  /** Stacking 集成参数 */
  n_folds?: number;
  meta_alpha?: number;
  /** 点预测（默认）或 P10/P50/P90 收益率分位推理。 */
  prediction_mode?: 'point' | 'quantile';
}

/**
 * 训练页可选市场 = 全局五市场 + 自定义数据市场（CUSTOM）。
 *
 * CUSTOM 只服务训练数据域（`data/quantcustom/6_ml_datasets/`，如 rd_mined
 * 挖掘因子库），没有行情/交易语义，因此**不进全局 AppMarket**（各页面市场
 * 切换器、交易时段表都不该出现它）；训练页用页面级覆盖选它。
 */
export type TrainingMarket = 'CN' | 'US' | 'HK' | 'CRYPTO' | 'FUTURES' | 'CUSTOM';

export interface TrainingContext {
  initialCapital: number;
  benchmark: string;
  commissionRate: number;
  slippage: number;
  dealPrice: DealPrice;
  market?: TrainingMarket;
  industry_as_feature?: boolean;
}

/** 训练页市场下拉的选项（顺序即展示顺序；CUSTOM 排在最后，与全局五市场并列无分隔）。 */
export const TRAINING_MARKET_OPTIONS: { value: TrainingMarket; label: string }[] = [
  { value: 'CN', label: 'A股' },
  { value: 'HK', label: '港股' },
  { value: 'US', label: '美股' },
  { value: 'CRYPTO', label: '区块链' },
  { value: 'FUTURES', label: '期货' },
  { value: 'CUSTOM', label: '自定义市场（自传数据）' },
];

/**
 * 解析训练页的有效市场：页面级覆盖（CUSTOM）优先于全局市场。
 * 纯函数，供页面与测试共用；非法覆盖值一律回落到全局市场。
 */
export function resolveTrainingMarket(
  override: TrainingMarket | null | undefined,
  globalMarket: string | undefined,
): TrainingMarket {
  if (override && TRAINING_MARKET_OPTIONS.some(option => option.value === override)) {
    return override;
  }
  const upper = String(globalMarket || 'CN').toUpperCase();
  return (TRAINING_MARKET_OPTIONS.some(option => option.value === upper) ? upper : 'CN') as TrainingMarket;
}

/**
 * 训练页股票池查询的市场口径。
 *
 * 股票池表 `qm_stock_pool` 按市场分行（CN 9 池 / HK 1 / US 1 / FUTURES 0），后端
 * `pool_binding` 对「池 × 市场」不做任何校验——传错池就是静默错配（A 股成分混进
 * 港股/美股训练）。CUSTOM 自传数据走 A 股供给（`CUSTOM_DATA_MARKET_CONFIG` 镜像
 * CN），故映射回 CN；其余市场原样透传，绝不回落（undefined 在弹窗里会默认成 CN）。
 */
export function resolveTrainingPoolMarket(market: TrainingMarket): string {
  return market === 'CUSTOM' ? 'CN' : market;
}

/**
 * 训练页市场下拉的实际选项：与全局市场选择器（MarketSelector/uiSlice）共用
 * 同一把开关 `isMarketEnabled`（生产构建隐藏 CRYPTO）。词表 `TRAINING_MARKET_OPTIONS`
 * 保持全集不动，只在下拉渲染处收敛；配置导入另走同一开关做拒绝
 * （见 `parseTrainingConfig`），两处口径必须一致。
 */
export function getEnabledTrainingMarketOptions(): { value: TrainingMarket; label: string }[] {
  return TRAINING_MARKET_OPTIONS.filter((option) => isMarketEnabled(option.value));
}

export interface WfaConfig {
  enabled: boolean;
  strategy: 'rolling' | 'expanding';
  nWindows: number;
  trainYears: number;
  valMonths: number;
  stepMonths: number;
}

export interface WfaWindowResult {
  window_idx: number;
  strategy: string;
  train_start: string;
  train_end: string;
  val_start: string;
  val_end: string;
  train_rows: number;
  val_rows: number;
  ic: number;
  rank_ic: number;
  rank_icir: number;
  rmse: number;
  auc: number;
}

export interface WfaDiagnosticResult {
  enabled: boolean;
  strategy: string;
  n_windows: number;
  ic_mean: number;
  ic_std: number;
  ic_min: number;
  ic_max: number;
  rank_ic_mean: number;
  rank_ic_std: number;
  positive_rate: number;
  stability: string;
  model_type: string;
  overall_icir: number;
  windows: WfaWindowResult[];
  error?: string;
}

export interface PsiDriftResult {
  enabled: boolean;
  train_start?: string;
  train_end?: string;
  recent_start?: string;
  recent_end?: string;
  drift?: { stable: number; medium: number; severe: number };
  top_drift_features?: Array<{ feature: string; psi: number; rank_disp?: number; level: string; benign_scale?: boolean; rank_reliable?: boolean }>;
  max_psi?: number;
  overall?: 'stable' | 'warning' | 'severe';
  reason?: string;
}

export interface TrainingRequestPayload {
  displayName: string;
  selectedFeatures: string[];
  featureCategories: string[];
  target: TrainingTarget;
  timePeriods: {
    train: [string, string];
    val: [string, string];
    test: [string, string];
  };
  params: TrainingParams;
  context: TrainingContext;
  generatedAt: string;
  labelFormula: string;
  effectiveTradeDate: string;
  trainingWindow: string;
  wfa?: WfaConfig;
  /** 全局股票池引用（如 pool:csi300），为空表示全市场训练 */
  pool_id?: string | null;
}

/** 训练完成后的模型评估报告（train.py compute_eval_report 产出，预测强弱诊断） */
export interface EvalReport {
  version?: number;
  /** 收益口径：label_return=真实未来收益（分层/多空可看真实口径）；label_rank=秩标签退化口径 */
  return_basis?: string;
  n_rows?: number;
  n_days?: number;
  rank_ic?: { mean?: number | null; std?: number | null; icir?: number | null; win_rate?: number | null; t_stat?: number | null };
  ic_curve?: Array<[string, number]>;
  yearly?: Array<{ year: number; mean?: number | null; std?: number | null; icir?: number | null; win_rate?: number | null; t_stat?: number | null }>;
  groups?: { n_groups?: number; mean_returns?: Array<number | null>; monotonicity?: number | null };
  long_short?: {
    mean?: number | null;
    icir?: number | null;
    win_rate?: number | null;
    t_stat?: number | null;
    ann_return?: number | null;
    ann_vol?: number | null;
    sharpe?: number | null;
    max_drawdown?: number | null;
    curve?: Array<[string, number]>;
  };
  by_split?: Record<string, { mean: number | null; icir: number | null; win_rate: number | null; t_stat: number | null; n_days?: number; n_rows?: number }>;
  /** 可交易性过滤（2026-11-23 起）：真实收益口径剔除次日涨跌停样本 */
  tradability?: {
    applied?: boolean;
    method?: string;
    excluded_rows?: number;
    excluded_limit_up?: number;
    excluded_limit_down?: number;
    note?: string;
    reason?: string;
  };
  error?: string;
}

/** 评估报告磁贴的主展示口径：优先测试段（样本外）。
 *
 * headline（`rank_ic`）是全窗合计、含训练段，约虚高 1.5×（2026-09-24 实测：
 * 49 份 CN 报告 test 段 IC 中位 0.085 vs 全窗 0.127）；无 test 段的老报告回落
 * 全窗，调用方必须用 `tag` 在标签上如实标注口径——不许静默拿全窗冒充样本外。
 */
export interface EvalIcHeadline {
  /** 磁贴标签后缀（'测试段' / '全窗含训练'） */
  tag: string;
  /** 是否样本外（测试段）口径 */
  isTest: boolean;
  mean: number | null | undefined;
  icir: number | null | undefined;
  winRate: number | null | undefined;
}

export function resolveEvalIcHeadline(report: EvalReport): EvalIcHeadline {
  const testSeg = report.by_split?.test;
  if (testSeg && testSeg.mean != null) {
    return {
      tag: '测试段',
      isTest: true,
      mean: testSeg.mean,
      icir: testSeg.icir,
      winRate: testSeg.win_rate,
    };
  }
  const ric = report.rank_ic || {};
  return { tag: '全窗含训练', isTest: false, mean: ric.mean, icir: ric.icir, winRate: ric.win_rate };
}

export interface TrainingResult {
  modelId: string;
  modelName: string;
  /** 模型评估报告（训练产物 eval_report.json，老模型可能没有） */
  eval_report?: EvalReport;
  request: TrainingRequestPayload;
  metadata: {
    display_name: string;
    target_horizon_days: number;
    target_mode: TargetMode;
    /** Target Contract：注册表目标身份/冻结 hash（legacy 模型为 legacy+合成 hash） */
    target_id?: string;
    target_version?: number;
    target_hash?: string;
    target_base_hash?: string;
    target_status?: string;
    target_overrides?: Record<string, unknown>;
    label_contract_version?: number;
    label_stats?: Record<string, unknown>;
    contract_flags?: Record<string, string>;
    label_formula: string;
    training_window: string;
    feature_count: number;
    requested_feature_count: number;
    requested_features: string[];
    /** WP1 输入可审计：请求原文（可能含目录解析前就被过滤的项） */
    requested_features_original?: string[];
    requested_feature_count_original?: number;
    /** 目录解析后进入训练配置的特征 */
    resolved_features?: string[];
    resolved_feature_count?: number;
    /** 目录有映射但物理列缺失 / 物理核对被丢弃的特征 */
    missing_features?: string[];
    /** 训练血缘：代码、镜像、配置哈希、目录版本、seed */
    lineage?: {
      git_commit?: string;
      app_image?: string;
      config_hash?: string;
      factor_catalog_versions?: Record<string, string>;
      factor_schema_hash?: string;
      seed?: number;
    };
    auto_appended_feature_count: number;
    auto_appended_features: string[];
    feature_categories: string[];
    benchmark: string;
    objective: string;
    metric: string;
    market?: string;
    /** 模型评估报告（B2 起训练产物携带；老模型可能没有） */
    eval_report?: EvalReport;
    /** 样本权重审计（P1）：过滤比例/均值/日期数 */
    sample_weight?: {
      enabled?: boolean;
      config?: Record<string, boolean | number>;
      train?: { rows?: number; zero_rows?: number; zero_pct?: number; mean?: number; date_count?: number };
      val?: { rows?: number; zero_rows?: number; zero_pct?: number; mean?: number };
    };
    /** P3.3 Optuna purged CV 搜索报告 */
    optuna?: {
      enabled?: boolean;
      supported?: boolean;
      objective?: string;
      cv_folds?: number;
      n_trials?: number;
      completed_trials?: number;
      best_trial?: number;
      best_value?: number;
      best_params?: Record<string, number>;
      reason?: string;
    };
    /** P3.2 多种子稳定性审计（验证集 IC 离散度；不读测试集） */
    seed_stability?: {
      enabled?: boolean;
      supported?: boolean;
      model_type?: string;
      reason?: string;
      trials?: { seed?: number; ic?: number; rank_ic?: number }[];
      summary?: {
        n?: number;
        ic_mean?: number | null;
        ic_std?: number | null;
        ic_min?: number | null;
        ic_max?: number | null;
        positive_rate?: number | null;
        stable?: boolean;
      };
    };
    generated_at: string;
    // 因子筛选报告（train.py select_top_factors 产出）：漏斗 + 每特征 IC/ICIR/覆盖/PFS/原因
    factor_selection?: {
      method?: string;
      thresholds?: Record<string, number>;
      stage_counts?: Record<string, number>;
      train_rows?: number;
      /** 入选集合多样性：N_eff = exp(熵)，相当于几个独立因子 */
      diversity?: { n_factors: number; n_eff: number; entropy: number } | null;
      /** PFS 淘汰过多时回退原名单（fail-safe），此时 PFS 仅作标注 */
      pfs_fallback?: boolean;
      features?: Array<{
        name: string;
        ic: number | null;
        icir: number | null;
        ic_positive_rate: number | null;
        n_days: number;
        coverage: number;
        status: string;
        reason: string;
        /** 扰动保真度：截面 z 分加噪后排名保真度（0-1，< 0.9 视为脆弱） */
        pfs?: number | null;
        pfs_gauss?: number | null;
        pfs_t?: number | null;
        /** 入选时的多样性增益（有效因子数增量） */
        dh_gain?: number | null;
        /** 由 PFS 淘汰后的回填补位进入 */
        pfs_backfilled?: boolean;
      }>;
      selected?: string[];
    };
  };
  metrics?: {
    train: { rmse: number; auc: number; ic: number; rank_ic: number; rank_icir: number };
    val: { rmse: number; auc: number; ic: number; rank_ic: number; rank_icir: number };
    test: { rmse: number; auc: number; ic: number; rank_ic: number; rank_icir: number };
    score_direction?: 'normal' | 'reversed';
  };
  artifacts: string[];
  summary: {
    status: string;
    notes: string;
  };
  modelRegistration?: {
    modelId: string;
    status: string;
    error: string;
    storagePath: string;
    modelFile: string;
  };
  wfa?: WfaDiagnosticResult;
  drift?: PsiDriftResult;
  completedAt: string;
}

export interface TrainingDraft {
  displayName: string;
  displayNameMode: 'auto' | 'manual';
  selectedFeatures: string[];
  timePeriods: {
    train: [string, string];
    val: [string, string];
    test: [string, string];
  };
  target: TrainingTarget;
  params: TrainingParams;
  context: TrainingContext;
  wfa?: WfaConfig;
  /** 股票池引用（如 pool:csi300），为空表示全市场 */
  poolRef?: string | null;
  poolName?: string | null;
  poolId?: string | null;
  /** 附加因子库（跨源训练）；锚库不在其中，锚库由 factor_source 承载 */
  extraFactorSources?: string[];
  lastSavedAt: string;
}

/** 可分享的模型训练配置文件。运行记录、训练节点和模型产物均不写入文件。 */
export interface TrainingConfigFile {
  schema_version: 1;
  kind: 'quantmind-model-training-config';
  exported_at: string;
  market: TrainingContext['market'];
  factor_source?: string;
  factor_catalog_version?: string | null;
  /** 附加因子库清单（跨源训练）。顶层唯一出处，configuration 里不重复一份。 */
  extra_factor_sources?: string[];
  /** 附加库的目录版本 pin（只含附加库，与后端 factor_catalog_versions 同义） */
  extra_factor_catalog_versions?: Record<string, string>;
  configuration: Omit<TrainingDraft, 'lastSavedAt' | 'extraFactorSources'>;
}

export interface ImportedTrainingConfig {
  draft: TrainingDraft;
  market: TrainingContext['market'];
  factorSource?: string;
  factorCatalogVersion?: string | null;
  /** 配置里声明的附加因子库（已去重；是否可用于当前市场由调用方按来源列表过滤） */
  extraFactorSources: string[];
  /** 附加库的目录版本 pin；导入端只用于对账提示，实际版本按当前已发布目录重新解析 */
  extraFactorCatalogVersions: Record<string, string>;
}

export interface FeatureOption {
  key: string;
  label: string;
  /** 后端 catalog 标记的默认勾选状态。新 schema 才有，老前端兼容性为可选。*/
  defaultSelected?: boolean;
  /** B 特征字典用户编辑的长描述（A 目录回退合并后透出），缺省为空。*/
  explanation?: string;
  /** 该特征来自哪个因子库（跨源训练时用于标注来源） */
  sourceId?: string;
  /** 来源库显示名 */
  sourceName?: string;
  /** 跨库同名时被其他库占用的副本：不可勾选（后端按裸名去重，同名必然 422） */
  disabled?: boolean;
  /** 不可勾选的原因（点明是与哪个库同名） */
  disabledReason?: string;
}

export interface FeatureCategory {
  id: string;
  name: string;
  icon: React.ReactNode;
  features: FeatureOption[];
}

// ─── CONSTANTS ────────────────────────────────────────────────────────────────

export const STORAGE_KEY = 'qm:model-training:draft';
/** 模型管理「重新训练」带入的配置（sessionStorage，消费一次即删）。 */
export const RETRAIN_SEED_STORAGE_KEY = 'qm:model-training:seed-from-model';
export const TRAINING_CONFIG_KIND = 'quantmind-model-training-config';
export const TRAINING_CONFIG_SCHEMA_VERSION = 1 as const;
export const DEFAULT_MODEL_VERSION = 'Base';

export const DEFAULT_FEATURE_CATEGORIES: FeatureCategory[] = [
  {
    id: 'momentum',
    name: '动量',
    icon: <Zap size={14} />,
    features: [
      { key: 'mom_ret_1d', label: '1日收益率动量' },
      { key: 'mom_ret_3d', label: '3日收益率动量' },
      { key: 'mom_ret_5d', label: '5日收益率动量' },
      { key: 'mom_ret_10d', label: '10日收益率动量' },
      { key: 'mom_ret_20d', label: '20日收益率动量' },
      { key: 'mom_ret_60d', label: '60日收益率动量' },
      { key: 'mom_ma_gap_5', label: '收盘偏离5日均线' },
      { key: 'mom_ma_gap_10', label: '收盘偏离10日均线' },
      { key: 'mom_ma_gap_20', label: '收盘偏离20日均线' },
      { key: 'mom_macd_dif', label: 'MACD-DIF' },
      { key: 'mom_macd_dea', label: 'MACD-DEA' },
      { key: 'mom_macd_hist', label: 'MACD柱值' },
    ],
  },
  {
    id: 'volatility',
    name: '波动率',
    icon: <Activity size={14} />,
    features: [
      { key: 'vol_std_5', label: '5日收益率标准差' },
      { key: 'vol_std_10', label: '10日收益率标准差' },
      { key: 'vol_std_20', label: '20日收益率标准差' },
      { key: 'vol_atr_14', label: 'ATR(14)' },
      { key: 'vol_atr_20', label: 'ATR(20)' },
      { key: 'vol_parkinson_20', label: 'Parkinson波动率20日' },
      { key: 'vol_gk_20', label: 'Garman-Klass波动率20日' },
      { key: 'vol_rs_20', label: 'Rogers-Satchell波动率20日' },
      { key: 'vol_realized_rv', label: '已实现波动率RV' },
      { key: 'vol_realized_rrv', label: '稳健已实现波动率RRV' },
    ],
  },
  {
    id: 'volume',
    name: '成交量',
    icon: <BarChart size={14} />,
    features: [
      { key: 'open', label: '开盘价（复权）' },
      { key: 'high', label: '最高价（复权）' },
      { key: 'low', label: '最低价（复权）' },
      { key: 'close', label: '收盘价（复权）' },
      { key: 'volume', label: '成交量' },
      { key: 'factor', label: '复权因子' },
      { key: 'liq_volume', label: '成交量' },
      { key: 'liq_amount', label: '成交额' },
      { key: 'liq_turnover_os', label: '流通换手率' },
      { key: 'liq_volume_ma_5', label: '5日平均成交量' },
      { key: 'liq_volume_ma_10', label: '10日平均成交量' },
      { key: 'liq_volume_ma_20', label: '20日平均成交量' },
      { key: 'liq_volume_ratio_5', label: '量比(5日)' },
      { key: 'liq_volume_ratio_20', label: '量比(20日)' },
      { key: 'liq_amount_ma_5', label: '5日平均成交额' },
      { key: 'liq_amount_ma_20', label: '20日平均成交额' },
      { key: 'liq_amount_ratio_5', label: '额比(5日)' },
      { key: 'liq_amihud_20', label: 'Amihud非流动性20日' },
    ],
  },
  {
    id: 'fund_flow',
    name: '资金流',
    icon: <Database size={14} />,
    features: [
      { key: 'flow_net_amount_ratio', label: '总净流入占比' },
      { key: 'flow_large_net_ratio', label: '大单净流入占比' },
      { key: 'flow_medium_net_ratio', label: '中单净流入占比' },
      { key: 'flow_small_net_ratio', label: '小单净流入占比' },
      { key: 'flow_net_order_ratio', label: '净买入委托占比' },
      { key: 'flow_vpin', label: 'VPIN当日值' },
      { key: 'flow_esp', label: '有效价差Esp' },
      { key: 'flow_pressure_index', label: '资金压力指数' },
    ],
  },
  {
    id: 'style',
    name: '风格因子',
    icon: <ListFilter size={14} />,
    features: [
      { key: 'style_ln_mv_total', label: '总市值对数' },
      { key: 'style_ln_mv_float', label: '流通市值对数' },
      { key: 'style_bp', label: '账面市净率倒数(B/P)' },
      { key: 'style_ep_ttm', label: '盈利收益率(E/P)' },
      { key: 'style_beta_60', label: '60日市场Beta' },
      { key: 'style_idio_vol_60', label: '60日特质波动' },
      { key: 'style_valuation_composite', label: '估值复合分' },
      { key: 'style_size_percentile', label: '规模分位数' },
    ],
  },
];

// PRESET：fallback 列表，当 catalog 没下发 default_selected 时使用
// 数据驱动：基于 baseline_56 模型的 SHAP top-35（覆盖 96% 累积重要性）
// 实证依据：data/training_jobs/train_baseline_56_v1/shap_summary.csv
export const PRESET_DEFAULT_FEATURES = [
  // 极强 (top 5)
  'liq_turnover_os', 'liq_amount', 'style_idio_vol_20',
  'ind_strength_20', 'mom_kdj_k',
  // 强 (6-10)
  'style_size_percentile', 'liq_volume_ratio_5', 'vol_upside_20',
  'ind_ret_20d', 'vol_parkinson_20',
  // 中强 (11-15)
  'liq_amount_ma_5', 'style_bp', 'style_beta_20',
  'flow_qsp', 'mom_ret_60d',
  // 中 (16-20)
  'style_ep_ttm', 'flow_vpin_ma_20', 'style_ln_mv_float',
  'vol_downside_20', 'ind_relative_volume_20',
  // 中弱 (21-25)
  'liq_volume', 'ind_strength_60', 'ind_momentum_rank_20',
  'mom_ma_gap_5', 'mom_ret_1d',
  // 防御深度 (26-35)
  'volume', 'mom_ret_20d', 'vol_realized_rv', 'liq_amihud_20',
  'style_ln_mv_total', 'ind_ret_1d', 'liq_volume_ma_5',
  'mom_breakout_20d', 'mom_rsi_14', 'vol_realized_rrv',
];

export const TRAINING_BASE_FEATURES = [
  'mom_ret_1d', 'mom_ret_5d', 'mom_ret_20d', 'liq_volume', 'liq_amount', 'liq_turnover_os',
];

// Market-specific default feature sets
export const MARKET_DEFAULT_FEATURES: Record<string, string[]> = {
  CN: PRESET_DEFAULT_FEATURES,
  HK: [
    // 基本面因子
    'pe_ttm', 'pb', 'roe', 'ep_ttm', 'bp',
    // 技术面 - Top 15 from LightGBM gain
    'volume_ma_5', 'flow_vpin_ma_20', 'flow_vpin_ma_5',
    'vol_atr_20', 'ma_gap_20', 'style_idio_vol_60',
    'mom_ma_gap_20', 'liq_amihud_20', 'style_beta_60',
    'mom_ma_gap_5', 'vol_parkinson_10', 'return_20d',
    'mom_ret_60d', 'liq_volume_ma_10', 'vol_downside_20',
  ],
  US: [
    // 基本面因子
    'pe_ttm', 'pb', 'roe', 'ep_ttm', 'bp',
    // 技术面 - 动量+波动+流动性
    'mom_ret_20d', 'mom_ma_gap_20', 'mom_rsi_14',
    'vol_std_20', 'vol_atr_20', 'style_idio_vol_60',
    'style_beta_60', 'liq_amihud_20', 'flow_vpin_ma_20',
    'volume_ma_5', 'ma_gap_20', 'vol_downside_20',
    'mom_ret_60d', 'liq_volume_ma_10', 'style_ln_mv_total',
  ],
  CRYPTO: [
    // 加密货币没有基本面，纯技术+资金流
    'mom_ret_1d', 'mom_ret_5d', 'mom_ret_20d',
    'mom_ma_gap_5', 'mom_ma_gap_20', 'mom_rsi_14',
    'vol_std_20', 'vol_atr_20', 'vol_parkinson_20',
    'flow_vpin', 'flow_vpin_ma_5', 'flow_vpin_ma_20',
    'liq_volume_ma_5', 'liq_amihud_20', 'ma_gap_20',
    'volume_ma_5', 'vol_downside_20', 'style_beta_20',
    'mom_breakout_20d', 'vol_jump_zadj',
  ],
  FUTURES: [
    // 期货无基本面，纯技术+波动率+流动性
    'mom_ret_1d', 'mom_ret_5d', 'mom_ret_20d',
    'mom_ma_gap_5', 'mom_ma_gap_20', 'mom_rsi_14',
    'vol_std_20', 'vol_atr_20', 'vol_parkinson_20',
    'flow_vpin', 'flow_vpin_ma_5', 'flow_vpin_ma_20',
    'liq_volume_ma_5', 'liq_amihud_20', 'ma_gap_20',
    'volume_ma_5', 'vol_downside_20', 'style_beta_20',
    'mom_breakout_20d', 'vol_jump_zadj',
  ],
  // 自定义数据市场的特征名由上传者定义（如 rd_mined 的挖掘因子列），
  // 任何预设都是在猜——一律留空，默认勾选只认目录下发的 default_selected。
  CUSTOM: [],
};

export const getDefaultFeaturesForMarket = (market: string): string[] => {
  return MARKET_DEFAULT_FEATURES[market?.toUpperCase()] || PRESET_DEFAULT_FEATURES;
};

export const EXTRA_FEATURE_LABELS: Record<string, string> = {
  liq_volume: '当日成交量',
  liq_amount: '当日成交额',
  mom_rsi_14: 'RSI(14)',
  mom_kdj_k: 'KDJ-K值',
  mom_breakout_20d: '20日突破强度',
  vol_downside_20: '下行波动率20日',
  vol_jump_zadj: '跳跃波动Z值',
  liq_mfi_14: '资金流量指标MFI(14)',
  liq_amihud_60: 'Amihud非流动性60日',
  liq_accdist_20: '20日累积派发指标',
  flow_net_amount: '总净流入金额',
  flow_large_net_amount: '大单净流入金额',
  flow_vpin_ma_5: '5日平均VPIN',
  flow_vpin_ma_20: '20日平均VPIN',
  style_beta_20: '20日市场Beta',
  style_idio_vol_20: '20日特质波动',
  style_residual_ret_20: '20日残差收益',
  ind_ret_1d: '所属行业1日收益',
  ind_ret_20d: '所属行业20日收益',
  ind_strength_20: '20日行业强度',
  ind_momentum_rank_20: '20日行业动量排名',
};

export const FEATURE_CATEGORY_ICON_MAP: Record<string, React.ReactNode> = {
  momentum: <Zap size={14} />,
  volatility: <Activity size={14} />,
  volume: <BarChart size={14} />,
  fund_flow: <Database size={14} />,
  style: <ListFilter size={14} />,
  industry: <Filter size={14} />,
  microstructure: <LayoutGrid size={14} />,
  ohlcv: <BarChart size={14} />,
  index_membership: <LayoutGrid size={14} />,
  concept_tags: <Filter size={14} />,
  fundamental: <Activity size={14} />,
};

export const TARGET_PRESETS = [1, 3, 5, 10];

export const DEFAULT_TIME_PERIODS: TimePeriodMap = {
  train: [dayjs('2016-01-01'), dayjs('2023-12-31')],
  val: [dayjs('2024-01-01'), dayjs('2024-12-31')],
  test: [dayjs('2025-01-01'), dayjs('2025-12-31')],
};

export const LEGACY_DEFAULT_TIME_PERIODS: TimePeriodMap = {
  train: [dayjs('2020-01-01'), dayjs('2024-12-31')],
  val: [dayjs('2025-01-01'), dayjs('2025-06-30')],
  test: [dayjs('2025-07-01'), dayjs('2025-12-31')],
};

export const DEFAULT_PARAMS: TrainingParams = {
  model_type: 'lightgbm',
  model_types: ['lightgbm'],
  prediction_mode: 'point',
  ensemble_method: 'none',
  // 机构基准（2026-11-27）：与训练容器
  // docker/training/model_trainers/defaults.py 的 DEFAULT_* 对齐。
  // 注意：本页会把这些键全量写进载荷，后端 DEFAULT_* 只在缺键时兜底——
  // 这里就是实际生效值，改这里等于改所有新建草稿的训练默认。
  learning_rate: 0.03,
  num_leaves: 31,
  max_depth: 6,
  min_data_in_leaf: 500,
  path_smooth: 1.0,
  bagging_freq: 1,
  lambda_l1: 0.5,
  lambda_l2: 5.0,
  feature_fraction: 0.7,
  bagging_fraction: 0.8,
  num_boost_round: 1000,
  early_stopping_rounds: 50,
  objective: 'regression',
  metric: 'l2',
  // 随机种子：显式下发，保证同一配置可复现（后端默认也是 42）
  seed: 42,
  // 特征截面预处理（精细口径，未启用时不进载荷）
  preprocessingEnabled: false,
  preprocessingWinsorQ: [0.01, 0.99],
  preprocessingStandardize: 'zscore',
  preprocessingFill: 'median',
  preprocessingMissingSentinels: [],
  // 样本卫生（WP3）：默认关闭，显式开启才进载荷
  sampleTradeableMask: false,
  sampleExcludeST: false,
  sampleDecayHalfLifeDays: 0,
  sampleDateEqual: false,
  sampleNewListingDays: 0,
  sampleCapacity: false,
  sampleCapitalPerName: 50000,
  sampleMaxParticipationPct: 10,
  sampleMinLot: 100,
  seedAuditEnabled: false,
  seedAuditSeeds: 3,
  gbdtGpu: false,
  optunaEnabled: false,
  optunaTrials: 20,
  optunaFolds: 3,
  optunaMetric: 'rank_ic',
  optunaTimeoutSeconds: 1800,
  dl_loss: 'mse',
  dl_amp: false,
  // XGBoost（与后端 DEFAULT_XGB_PARAMS 对齐；min_child_weight 与 LGB
  // min_data_in_leaf=500 同口径：平方损失下 hessian≈1/样本）
  xgb_max_depth: 5,
  xgb_subsample: 0.8,
  xgb_colsample_bytree: 0.8,
  xgb_reg_alpha: 0.5,
  xgb_reg_lambda: 10.0,
  xgb_min_child_weight: 500,
  // CatBoost（与后端 DEFAULT_CATBOOST_PARAMS 对齐；iterations 独立于
  // LGB/XGB 的 num_boost_round，保持后端 2000 起点）
  cb_depth: 5,
  cb_l2_leaf_reg: 10.0,
  cb_random_strength: 2.0,
  cb_bagging_temperature: 1.0,
  cb_od_wait: 100,
  cb_iterations: 2000,
  // Linear
  linear_alpha: 3.0,
  // RandomForest
  rf_n_estimators: 300,
  rf_max_depth: 12,
  rf_max_features: 'sqrt',
  // DL
  dl_hidden_size: 64,
  dl_num_layers: 2,
  dl_dropout: 0.2,
  dl_n_epochs: 200,
  dl_batch_size: 4000,
  dl_lr: 0.0001,
  dl_step_len: 20,
  tcn_kernel_size: 5,
  tft_num_heads: 4,
  // Stacking 集成
  n_folds: 3,
  meta_alpha: 1.0,
};

/** 各 DL 模型的推荐默认参数，切换模型时自动填充 */
export const MODEL_DL_DEFAULTS: Record<string, Partial<TrainingParams>> = {
  gru: {
    dl_hidden_size: 64,
    dl_num_layers: 2,
    dl_dropout: 0.2,
    dl_lr: 0.0003,
    dl_batch_size: 4000,
    dl_n_epochs: 200,
    dl_step_len: 20,
  },
  lstm: {
    dl_hidden_size: 64,
    dl_num_layers: 2,
    dl_dropout: 0.2,
    dl_lr: 0.0003,
    dl_batch_size: 4000,
    dl_n_epochs: 200,
    dl_step_len: 20,
  },
  alstm: {
    dl_hidden_size: 64,
    dl_num_layers: 2,
    dl_dropout: 0.2,
    dl_lr: 0.0003,
    dl_batch_size: 4000,
    dl_n_epochs: 200,
    dl_step_len: 20,
  },
  transformer: {
    dl_hidden_size: 64,
    dl_num_layers: 2,
    dl_dropout: 0.2,
    dl_lr: 0.0001,
    dl_batch_size: 4000,
    dl_n_epochs: 200,
    dl_step_len: 20,
  },
  tabnet: {
    dl_hidden_size: 64,
    dl_num_layers: 5,
    dl_dropout: 0.2,
    dl_lr: 0.005,
    dl_batch_size: 4000,
    dl_n_epochs: 200,
    dl_step_len: 20,
  },
  tcn: {
    dl_hidden_size: 128,
    dl_num_layers: 2,
    dl_dropout: 0.2,
    dl_lr: 0.0001,
    dl_batch_size: 4000,
    dl_n_epochs: 200,
    dl_step_len: 20,
  },
  nativetft: {
    dl_hidden_size: 64,
    dl_num_layers: 2,
    dl_dropout: 0.2,
    dl_lr: 0.0005,
    dl_batch_size: 4000,
    dl_n_epochs: 200,
    dl_step_len: 20,
  },
  // MLP 走 sklearn MLPRegressor/MLPClassifier（非 pytorch）：hidden_size 128 →
  // 后端展开为 [128, 64]；lr/epochs 与后端实现默认一致（1e-3 / 500）。
  mlp: {
    dl_hidden_size: 128,
    dl_num_layers: 2,
    dl_dropout: 0.2,
    dl_lr: 0.001,
    dl_batch_size: 4000,
    dl_n_epochs: 500,
    dl_step_len: 20,
  },
};

export const DEFAULT_CONTEXT: TrainingContext = {
  initialCapital: 1000000,
  benchmark: 'SH000300',
  commissionRate: 0.00025,
  slippage: 0.0005,
  dealPrice: 'open',
  market: 'CN',
};

export const DEFAULT_TARGET: TrainingTarget = {
  mode: 'return',
  horizonDays: 5,
  // 默认严格实盘口径：T+1 开盘成交；选 close 可退回旧口径
  executionPrice: 'open',
  labelTransform: 'rank',
  labelTopPct: 0.2,
  labelDropExtremePct: 0,
  executionCostBps: 0,
  targetRef: null,
  targetSpec: null,
  targetOverrides: null,
  expectedTargetHash: null,
};

// ─── HELPERS ─────────────────────────────────────────────────────────────────

export const formatRange = ([start, end]: [Dayjs, Dayjs]) => 
  `${start.format('YYYY-MM-DD')} → ${end.format('YYYY-MM-DD')}`;

export const daysBetween = ([start, end]: [Dayjs, Dayjs]) => 
  Math.max(1, end.diff(start, 'day'));

export const toISOStringRange = ([start, end]: [Dayjs, Dayjs]) => 
  [start.toISOString(), end.toISOString()] as [string, string];

export const restoreRange = (range: [string, string] | undefined, fallback: [Dayjs, Dayjs]): [Dayjs, Dayjs] => {
  if (!range?.[0] || !range?.[1]) return fallback;
  const start = dayjs(range[0]);
  const end = dayjs(range[1]);
  if (!start.isValid() || !end.isValid()) return fallback;
  return [start, end];
};

const CONFIG_MARKETS: NonNullable<TrainingContext['market']>[] = ['CN', 'US', 'HK', 'CRYPTO', 'FUTURES', 'CUSTOM'];

const isRecord = (value: unknown): value is Record<string, unknown> => (
  typeof value === 'object' && value !== null && !Array.isArray(value)
);

const readStringArray = (value: unknown, label: string): string[] => {
  if (!Array.isArray(value) || value.some((item) => typeof item !== 'string' || !item.trim())) {
    throw new Error(`${label} 必须是字符串数组`);
  }
  return Array.from(new Set(value.map((item) => item.trim())));
};

/**
 * 归一附加因子库清单：去重、剔除空值与非字符串，并剔除锚库自身
 * （后端会忽略与锚库同名的声明，但前端不该给出「自己配自己」的重复源）。
 * 用于草稿恢复/导入/切换锚库等所有进入 state 的入口，容忍脏数据。
 */
export const sanitizeExtraFactorSources = (
  value: unknown,
  anchorSource: string,
): string[] => {
  if (!Array.isArray(value)) return [];
  const result: string[] = [];
  value.forEach((item) => {
    if (typeof item !== 'string') return;
    const id = item.trim();
    if (!id || id === anchorSource || result.includes(id)) return;
    result.push(id);
  });
  return result;
};

const readStringMap = (value: unknown, label: string): Record<string, string> => {
  if (value === undefined || value === null) return {};
  if (!isRecord(value)) throw new Error(`${label} 必须是 {库: 版本} 映射`);
  const entries = Object.entries(value);
  if (entries.some(([, item]) => typeof item !== 'string' || !item.trim())) {
    throw new Error(`${label} 的版本号必须是非空字符串`);
  }
  return Object.fromEntries(entries.map(([key, item]) => [key.trim(), (item as string).trim()]));
};

const readDateRange = (value: unknown, label: string): [string, string] => {
  if (!Array.isArray(value) || value.length !== 2 || value.some((item) => typeof item !== 'string')) {
    throw new Error(`${label} 必须包含起止日期`);
  }
  const [start, end] = value as [string, string];
  if (!dayjs(start).isValid() || !dayjs(end).isValid() || dayjs(start).isAfter(dayjs(end), 'day')) {
    throw new Error(`${label} 日期无效或起止顺序错误`);
  }
  return [start, end];
};

/** 将当前前端草稿转换为可在其他设备导入的 YAML 配置。 */
export const buildTrainingConfigFile = (
  draft: Omit<TrainingDraft, 'lastSavedAt'>,
  options: Pick<
    TrainingConfigFile,
    'market' | 'factor_source' | 'factor_catalog_version' | 'extra_factor_catalog_versions'
  >,
): TrainingConfigFile => {
  // 附加库清单在顶层，configuration 里不再重复（两个出处迟早不一致）
  const { extraFactorSources, ...configuration } = draft;
  const extraSources = sanitizeExtraFactorSources(extraFactorSources, options.factor_source || '');
  const extraVersions = options.extra_factor_catalog_versions || {};
  return {
    schema_version: TRAINING_CONFIG_SCHEMA_VERSION,
    kind: TRAINING_CONFIG_KIND,
    exported_at: new Date().toISOString(),
    market: options.market,
    ...(options.factor_source ? { factor_source: options.factor_source } : {}),
    ...(options.factor_catalog_version ? { factor_catalog_version: options.factor_catalog_version } : {}),
    ...(extraSources.length > 0 ? { extra_factor_sources: extraSources } : {}),
    ...(Object.keys(extraVersions).length > 0 ? { extra_factor_catalog_versions: extraVersions } : {}),
    configuration,
  };
};

export const serializeTrainingConfig = (config: TrainingConfigFile): string =>
  stringifyYaml(config, { lineWidth: 0 });

/**
 * 读取并校验 YAML / TXT 配置。未知的超参数会被忽略，缺失字段以当前默认值补齐，
 * 以保证旧配置在升级后仍可安全导入。
 */
export const parseTrainingConfig = (source: string): ImportedTrainingConfig => {
  let raw: unknown;
  try {
    raw = parseYaml(source);
  } catch (error) {
    throw new Error(`无法解析 YAML：${error instanceof Error ? error.message : '文件格式错误'}`);
  }
  if (!isRecord(raw) || raw.kind !== TRAINING_CONFIG_KIND || raw.schema_version !== TRAINING_CONFIG_SCHEMA_VERSION) {
    throw new Error('不是受支持的 QuantMind 模型训练配置文件');
  }
  if (
    !CONFIG_MARKETS.includes(raw.market as TrainingContext['market'])
    || !isMarketEnabled(String(raw.market))
  ) {
    // 市场标识既要在训练词表内，也要在当前构建实际启用（生产构建隐藏 CRYPTO：
    // 顶栏都选不到的市场，不能靠一份配置文件绕过开关进训练）
    throw new Error('配置中的市场标识无效或当前构建未启用该市场');
  }
  if (!isRecord(raw.configuration)) throw new Error('配置缺少 configuration 节点');
  const config = raw.configuration;
  if (!isRecord(config.timePeriods) || !isRecord(config.target) || !isRecord(config.params) || !isRecord(config.context)) {
    throw new Error('配置缺少时间切分、训练目标、超参数或训练上下文');
  }

  const targetMode = config.target.mode;
  const horizonDays = Number(config.target.horizonDays);
  if ((targetMode !== 'return' && targetMode !== 'classification') || !Number.isInteger(horizonDays) || horizonDays < 1) {
    throw new Error('训练目标无效');
  }
  const modelType = config.params.model_type;
  const knownModelTypes = MODEL_TYPE_OPTIONS.map((item) => item.value);
  if (typeof modelType !== 'string' || !knownModelTypes.includes(modelType as ModelType)) {
    throw new Error('配置中的模型类型不受支持');
  }
  const requestedModelTypes = Array.isArray(config.params.model_types)
    ? config.params.model_types.filter((item): item is ModelType => typeof item === 'string' && knownModelTypes.includes(item as ModelType))
    : [];
  const timePeriods = {
    train: readDateRange(config.timePeriods.train, '训练集'),
    val: readDateRange(config.timePeriods.val, '验证集'),
    test: readDateRange(config.timePeriods.test, '测试集'),
  };
  if (dayjs(timePeriods.train[1]).isAfter(dayjs(timePeriods.val[0]), 'day') || dayjs(timePeriods.val[1]).isAfter(dayjs(timePeriods.test[0]), 'day')) {
    throw new Error('训练、验证、测试时间段必须按先后顺序排列');
  }
  const rawWfa = isRecord(config.wfa) ? config.wfa : {};
  const wfa: WfaConfig = {
    enabled: typeof rawWfa.enabled === 'boolean' ? rawWfa.enabled : false,
    strategy: rawWfa.strategy === 'expanding' ? 'expanding' : 'rolling',
    nWindows: Number.isInteger(rawWfa.nWindows) && Number(rawWfa.nWindows) > 0 ? Number(rawWfa.nWindows) : 4,
    trainYears: Number.isFinite(Number(rawWfa.trainYears)) && Number(rawWfa.trainYears) > 0 ? Number(rawWfa.trainYears) : 3,
    valMonths: Number.isFinite(Number(rawWfa.valMonths)) && Number(rawWfa.valMonths) > 0 ? Number(rawWfa.valMonths) : 12,
    stepMonths: Number.isFinite(Number(rawWfa.stepMonths)) && Number(rawWfa.stepMonths) > 0 ? Number(rawWfa.stepMonths) : 12,
  };
  const supportedParamValues = Object.fromEntries(
    Object.entries(config.params).filter(([key]) => key in DEFAULT_PARAMS),
  );
  const params = {
    ...DEFAULT_PARAMS,
    ...supportedParamValues,
    model_type: modelType as ModelType,
    model_types: requestedModelTypes.length > 0 ? requestedModelTypes : [modelType as ModelType],
  } as TrainingParams;
  const rawTarget = config.target as Record<string, unknown>;
  const target = normalizeTrainingTarget({
    mode: targetMode,
    horizonDays,
    executionPrice: (config.target.executionPrice ?? config.target.execution_price) as ExecutionPrice | undefined,
    labelTransform: (config.target.labelTransform ?? config.target.label_transform) as LabelTransform | undefined,
    labelTopPct: (config.target.labelTopPct ?? config.target.label_top_pct) as number | undefined,
    labelDropExtremePct: (config.target.labelDropExtremePct ?? config.target.label_drop_extreme_pct) as number | undefined,
    executionCostBps: Number(config.target.executionCostBps ?? config.target.execution_cost_bps ?? 0),
    targetRef: isRecord(rawTarget.targetRef) && typeof rawTarget.targetRef.id === 'string'
      ? { id: rawTarget.targetRef.id, version: Number(rawTarget.targetRef.version) || 1 }
      : null,
    targetSpec: isRecord(rawTarget.targetSpec) ? rawTarget.targetSpec : null,
    targetOverrides: isRecord(rawTarget.targetOverrides) ? rawTarget.targetOverrides : null,
    expectedTargetHash: typeof rawTarget.expectedTargetHash === 'string' ? rawTarget.expectedTargetHash : null,
  });
  const context = { ...DEFAULT_CONTEXT, ...config.context } as TrainingContext;
  const displayName = typeof config.displayName === 'string' ? config.displayName : '';
  const displayNameMode = config.displayNameMode === 'manual' ? 'manual' : 'auto';

  return {
    draft: {
      displayName,
      displayNameMode,
      selectedFeatures: readStringArray(config.selectedFeatures, 'selectedFeatures'),
      timePeriods,
      target,
      params,
      context,
      wfa,
      poolRef: typeof config.poolRef === 'string' ? config.poolRef : null,
      poolName: typeof config.poolName === 'string' ? config.poolName : null,
      poolId: typeof config.poolId === 'string' ? config.poolId : null,
      lastSavedAt: new Date().toISOString(),
    },
    market: raw.market as TrainingContext['market'],
    factorSource: typeof raw.factor_source === 'string' ? raw.factor_source : undefined,
    factorCatalogVersion: typeof raw.factor_catalog_version === 'string' ? raw.factor_catalog_version : null,
    // 旧配置没有这两个字段：缺省即「单库训练」，不是错误
    extraFactorSources: raw.extra_factor_sources === undefined || raw.extra_factor_sources === null
      ? []
      : readStringArray(raw.extra_factor_sources, 'extra_factor_sources'),
    extraFactorCatalogVersions: readStringMap(raw.extra_factor_catalog_versions, 'extra_factor_catalog_versions'),
  };
};

export const isSameRange = (left: [Dayjs, Dayjs], right: [Dayjs, Dayjs]) => {
  return left[0].format('YYYY-MM-DD') === right[0].format('YYYY-MM-DD') && 
         left[1].format('YYYY-MM-DD') === right[1].format('YYYY-MM-DD');
};

export const shouldMigrateLegacyDraftPeriods = (draftPeriods?: TrainingDraft['timePeriods']) => {
  if (!draftPeriods) return false;
  const restoredLegacy = {
    train: restoreRange(draftPeriods.train, LEGACY_DEFAULT_TIME_PERIODS.train),
    val: restoreRange(draftPeriods.val, LEGACY_DEFAULT_TIME_PERIODS.val),
    test: restoreRange(draftPeriods.test, LEGACY_DEFAULT_TIME_PERIODS.test),
  };
  return (
    isSameRange(restoredLegacy.train, LEGACY_DEFAULT_TIME_PERIODS.train) &&
    isSameRange(restoredLegacy.val, LEGACY_DEFAULT_TIME_PERIODS.val) &&
    isSameRange(restoredLegacy.test, LEGACY_DEFAULT_TIME_PERIODS.test)
  );
};

export const parseSuggestedTimePeriods = (
  suggested?: AdminModelFeatureSuggestedPeriods | null
): TimePeriodMap | null => {
  if (!suggested?.train || !suggested?.val || !suggested?.test) return null;
  const train = [dayjs(suggested.train[0]), dayjs(suggested.train[1])] as [Dayjs, Dayjs];
  const val = [dayjs(suggested.val[0]), dayjs(suggested.val[1])] as [Dayjs, Dayjs];
  const test = [dayjs(suggested.test[0]), dayjs(suggested.test[1])] as [Dayjs, Dayjs];
  if (!train[0].isValid() || !train[1].isValid() || !val[0].isValid() || !val[1].isValid() || !test[0].isValid() || !test[1].isValid()) {
    return null;
  }
  return { train, val, test };
};

export const buildLabelFormula = (target: TrainingTarget) => {
  const horizon = Math.max(1, target.horizonDays);
  const entry = target.executionPrice === 'open' ? `open(T+1)` : `close(T+1)`;
  const exit = `close(T+${horizon + 1})`;
  if (target.mode === 'classification') {
    return `label = 1[ ${exit} / ${entry} - 1 > 0 ]`;
  }
  return `label = ${exit} / ${entry} - 1`;
};

/** 标签截面变换的人读摘要（标签预览区展示）。 */
export const buildLabelTransformSummary = (target: TrainingTarget) => {
  switch (target.labelTransform) {
    case 'zscore':
      return '截面 zscore（每日 (x-mean)/std）';
    case 'raw':
      return '原始收益（不做截面变换）';
    case 'top_tail':
      return `top-tail：只学当日最强 ${Math.round(target.labelTopPct * 100)}%，其余置 0`;
    case 'size_excess_rank':
      return '同市值桶内超额 → 截面 rank（需 total_cap 特征）';
    case 'size_excess_zscore':
      return '同市值桶内超额 → 截面 zscore（需 total_cap / fun_total_mv）';
    case 'industry_excess_rank':
      return '同行业超额 → 截面 rank（需 CN 行业分类）';
    case 'industry_excess_zscore':
      return '同行业超额 → 截面 zscore（需 CN 行业分类）';
    default:
      return '截面 rank（每日 pct rank − 0.5）';
  }
};

export const buildEffectiveTradeDate = (target: TrainingTarget, referenceDate: Dayjs) => {
  return referenceDate.add(target.horizonDays, 'day').format('YYYY-MM-DD');
};

/** 模型短码（自动命名前缀），与后端 MODEL_FRAMEWORK 口径一致，按 model_type 取 */
export const MODEL_SHORT_NAMES: Record<string, string> = {
  lightgbm: 'LGB',
  xgboost: 'XGB',
  catboost: 'CB',
  linear: 'Ridge',
  random_forest: 'RF',
  mlp: 'MLP',
  gru: 'GRU',
  lstm: 'LSTM',
  alstm: 'ALSTM',
  transformer: 'TF',
  tabnet: 'TabNet',
  tcn: 'TCN',
  nativetft: 'TFT',
};

export const buildAutoDisplayName = (referenceDate: Dayjs, target: TrainingTarget, featureCount: number, version = DEFAULT_MODEL_VERSION, market?: string, modelType?: string | string[]) => {
  const dateToken = referenceDate.format('DD');
  const returnToken = `T${target.horizonDays}`;
  const dimensionToken = `Alpha${Math.max(1, featureCount)}`;
  const marketSuffix = market ? `_${market.toUpperCase()}` : '';
  // 集合训练（多模型）短码用 + 连接：LGB+XGB_…
  const modelTypes = Array.isArray(modelType) ? modelType.filter(Boolean) : modelType ? [modelType] : [];
  const modelPrefix = modelTypes.length > 0
    ? `${modelTypes.map((mt) => MODEL_SHORT_NAMES[mt] ?? mt.toUpperCase()).join('+')}_`
    : '';
  return `${modelPrefix}${dateToken}_${returnToken}_${dimensionToken}_${version}${marketSuffix}`;
};

export const summarizeFeatureCategories = (features: string[], categories: FeatureCategory[]) => {
  return categories
    // 跨库同名的影子副本（disabled）不算归属：否则一个纯锚库特征会把
    // 副库的同名分类也写进 feature_categories，来源标注凭空多一个库
    .filter((category) => features.some((featureKey) => category.features.some((feature) => feature.key === featureKey && !feature.disabled)))
    .map((category) => category.name);
};

export const buildFeatureLabelMap = (categories: FeatureCategory[] = DEFAULT_FEATURE_CATEGORIES) => {
  const labels: Record<string, string> = { ...EXTRA_FEATURE_LABELS };
  categories.forEach((category) => {
    category.features.forEach((feature) => {
      if (feature.key && feature.label) labels[feature.key] = feature.label;
    });
  });
  return labels;
};

/**
 * Early published QuantDB catalogs mistakenly persisted the long dictionary
 * explanation as a feature name.  The selector and its preview must remain
 * compact even while an old immutable catalog is still in use.
 */
const compactCatalogFeatureLabel = (label: string, fallback: string): string => {
  if (!label.includes('具体计算口径')) return label;
  const summary = label.split(/[。．]/, 1)[0]?.trim() || '';
  const colonIndex = Math.max(summary.lastIndexOf('：'), summary.lastIndexOf(':'));
  return (colonIndex >= 0 ? summary.slice(colonIndex + 1) : summary) || fallback;
};

export const toDynamicCategories = (catalog: AdminModelFeatureCatalog): FeatureCategory[] => {
  return (catalog.categories || [])
    .slice()
    .sort((a, b) => (a.order || 0) - (b.order || 0))
    .map((category) => ({
      id: category.id,
      name: category.name,
      icon: FEATURE_CATEGORY_ICON_MAP[category.id] ?? <Database size={14} />,
      features: (category.features || [])
        .filter((feature) => feature.enabled !== false && feature.key)
        .sort((a, b) => (a.order_no || 0) - (b.order_no || 0))
        .map((feature) => ({
          key: feature.key,
          label: compactCatalogFeatureLabel(feature.feature_name || feature.key, feature.key),
          explanation:
            typeof (feature as { explanation?: unknown }).explanation === 'string'
              ? ((feature as { explanation?: string }).explanation || undefined)
              : undefined,
          // catalog 透传 default_selected（缺失/null 时按 undefined 处理，
          // 由调用方决定 fallback 行为）
          defaultSelected:
            typeof (feature as { default_selected?: boolean }).default_selected === 'boolean'
              ? (feature as { default_selected?: boolean }).default_selected
              : undefined,
        })),
    }))
    .filter((category) => category.features.length > 0);
};

/**
 * 从 catalog（已转 dynamic categories）算默认勾选列表。
 *
 * 优先用 catalog 自带的 `default_selected` flag（truth source）；当后端老版本不返
 * 回该字段时，回落到硬编码的 PRESET 列表，并 console.warn 提示。
 * CN 与 CUSTOM 例外：这两类市场的特征名单只认 catalog flag，绝不用 PRESET 猜。
 */
export const resolveDefaultSelectedFeatures = (
  categories: FeatureCategory[],
  market: string,
): string[] => {
  const allFeatures = categories.flatMap((c) => c.features);
  // 空目录（目录未发布 / 未就绪，如期货未发布时 catalog_status='unpublished'）
  // 是显式答案：没有任何特征可勾。此时落 PRESET 会把「数据契约里不存在的字段」
  // 凭空勾上（期货 20 个预设键就是这么漏出去的）——空目录绝不猜。
  if (allFeatures.length === 0) return [];
  const hasAnyFlag = allFeatures.some((f) => typeof f.defaultSelected === 'boolean');

  if (hasAnyFlag) {
    return allFeatures.filter((f) => f.defaultSelected === true).map((f) => f.key);
  }

  // QuantDB 目录必须完整下发默认选择；A 股直读模式禁止以旧前端预设
  // 猜测字段，防止展示的特征与已发布数据契约不一致。CUSTOM（自传数据，
  // 如 rd_mined 挖掘因子）按控制流同样空返回：其特征名由数据方定义，
  // 不在 PRESET 里，落兜底只会白过滤一场。
  const normalizedMarket = String(market).toUpperCase();
  if (normalizedMarket === 'CN' || normalizedMarket === 'CUSTOM') return [];

  // 兜底：后端没下发 default_selected，使用 PRESET 并过滤掉 catalog 没有的 key
  const availableKeys = new Set(allFeatures.map((f) => f.key));
  const preset = getDefaultFeaturesForMarket(market);
  const valid = preset.filter((k) => availableKeys.has(k));
  const missing = preset.filter((k) => !availableKeys.has(k));
  if (missing.length > 0) {
    console.warn(
      `[trainingUtils] PRESET 默认特征中有 ${missing.length} 个在 catalog 里不存在，已过滤:`,
      missing,
    );
  }
  return valid.length > 0 ? valid : preset;
};

// ─── 跨源因子库（锚库 + 附加库） ──────────────────────────────────────────────
//
// 后端 `_resolve_quantdb_factor_payload` 的跨库契约：
// - `factor_source` = 锚库，`factor_catalog_version` = 锚库已发布版本；
// - `factor_catalog_versions` = 附加库 {库: 已发布版本 id}（后端显式排除锚库）；
// - features 裸名按「锚库 → 声明序」首个命中者胜，`"库:feature_key"` 显式限定；
// - 去重键是**裸 feature_key**：同一个 key 从两个库被请求 → 直接 422；
// - 后端会把 features 重写成裸 feature_key 再做 allowed 校验。
//
// 因此「哪个库拥有这个 key」必须在前端单选定死，且锚库发裸名、附加库发限定名：
// 归属一旦算错，失败形态不是报错而是静默换源（列名相同、日志无痕）。

export type FeatureOwnershipMap = Record<string, string>;

export interface CrossSourceFeatureConflict {
  featureKey: string;
  /** 暴露该 key 的库 id，按「锚库 → 附加库声明序」排列（≥2 项） */
  sources: string[];
}

export interface CrossSourceFeaturePlan {
  /** 锚库特征为裸名，附加库特征为 `库:feature_key` */
  features: string[];
  /** 仅附加库：库 id → 目录版本 id，且只含被选中特征真正用到的库 */
  factorCatalogVersions: Record<string, string>;
  /** 归属表里查不到的选中键；调用方必须阻断提交，绝不能当锚库裸名发出去 */
  unresolved: string[];
  /** 有特征被选中、却没有 pin 目录版本的附加库；调用方应阻断提交 */
  unversionedSources: string[];
}

const collectFeatureKeys = (categories: FeatureCategory[]): string[] =>
  categories.flatMap((category) => category.features.map((feature) => feature.key));

/**
 * feature_key → 归属库：锚库优先，其次按附加库声明序，首个命中者胜
 * —— 与后端裸名解析同序，保证前端认定的来源就是后端实际取到的来源。
 */
export const buildFeatureOwnershipMap = (
  anchorSource: string,
  anchorCategories: FeatureCategory[],
  extraCategories: Record<string, FeatureCategory[]>,
): FeatureOwnershipMap => {
  const ownership: FeatureOwnershipMap = {};
  const claim = (lib: string, categories: FeatureCategory[]) => {
    collectFeatureKeys(categories).forEach((key) => {
      if (ownership[key] === undefined) ownership[key] = lib;
    });
  };
  claim(anchorSource, anchorCategories);
  Object.entries(extraCategories).forEach(([lib, categories]) => claim(lib, categories));
  return ownership;
};

/**
 * 跨库同名 feature_key（锚库 vs 附加库、附加库之间）。后端按裸 key 去重，
 * 同名必然 422，所以要在选择阶段就拦住而不是等提交。
 * 同一个库内部的重名不算冲突（后端同来源重复是静默去重）。
 */
export const findCrossSourceFeatureConflicts = (
  anchorSource: string,
  anchorCategories: FeatureCategory[],
  extraCategories: Record<string, FeatureCategory[]>,
): CrossSourceFeatureConflict[] => {
  const sourcesByKey = new Map<string, string[]>();
  const record = (lib: string, categories: FeatureCategory[]) => {
    collectFeatureKeys(categories).forEach((key) => {
      const libs = sourcesByKey.get(key);
      if (!libs) {
        sourcesByKey.set(key, [lib]);
        return;
      }
      if (!libs.includes(lib)) libs.push(lib);
    });
  };
  record(anchorSource, anchorCategories);
  Object.entries(extraCategories).forEach(([lib, categories]) => record(lib, categories));

  return Array.from(sourcesByKey.entries())
    .filter(([, libs]) => libs.length > 1)
    .map(([featureKey, sources]) => ({ featureKey, sources }));
};

/** 冲突的用户可读文案：点名是哪两个库，不用裸 id 让人猜。 */
export const formatCrossSourceConflictMessage = (
  conflict: CrossSourceFeatureConflict,
  sourceLabels: Record<string, string>,
): string => {
  const labels = conflict.sources.map((id) => sourceLabels[id] || id);
  return `特征「${conflict.featureKey}」同时来自 ${labels.join('、')}：后端按裸特征名去重，`
    + '同一特征只能来自一个库，请在其中一处取消选择。';
};

/**
 * 把选中的（裸）feature_key 组装成后端载荷：
 * 锚库裸名 + 附加库 `库:feature_key`，并给出只含附加库的版本映射。
 */
export const buildCrossSourceFeaturePlan = (
  selectedFeatures: string[],
  anchorSource: string,
  ownership: FeatureOwnershipMap,
  extraCatalogVersions: Record<string, string>,
): CrossSourceFeaturePlan => {
  const features: string[] = [];
  const factorCatalogVersions: Record<string, string> = {};
  const unresolved: string[] = [];
  const unversionedSources: string[] = [];
  const emitted = new Set<string>();
  const reportedUnresolved = new Set<string>();

  selectedFeatures.forEach((rawKey) => {
    const featureKey = String(rawKey).trim();
    if (!featureKey || emitted.has(featureKey)) return;
    const owner = ownership[featureKey];
    if (!owner) {
      // 归属未知：不猜。裸名发出去可能被后端解析成别的库的同名因子（静默换源）
      if (!reportedUnresolved.has(featureKey)) {
        reportedUnresolved.add(featureKey);
        unresolved.push(featureKey);
      }
      return;
    }
    emitted.add(featureKey);
    if (owner === anchorSource) {
      features.push(featureKey);
      return;
    }
    const version = extraCatalogVersions[owner];
    if (!version) {
      // 未声明版本时后端会取该库当前 active 发布版本：能跑，但没有 pin，提交前应阻断
      if (!unversionedSources.includes(owner)) unversionedSources.push(owner);
      features.push(`${owner}:${featureKey}`);
      return;
    }
    features.push(`${owner}:${featureKey}`);
    factorCatalogVersions[owner] = version;
  });

  return { features, factorCatalogVersions, unresolved, unversionedSources };
};

export interface ExtraFactorSourceOption {
  value: string;
  label: string;
  disabled: boolean;
  /** 不可选时的原因（未发布目录 / 没有目录版本），可选时为空 */
  reason: string | null;
}

/**
 * 把锚库与附加库目录合并成一份可渲染的分类表：
 * - 附加库分类 id 加 `库::` 前缀，避免与锚库同名分类撞 React key / 折叠状态；
 * - 附加库分类名后缀来源库显示名，让用户一眼看出特征来自哪个库；
 * - 跨库同名的副本（非归属库那一份）标记 disabled，点明与哪个库同名。
 */
export const mergeSourceFeatureCategories = (
  anchorSource: string,
  anchorCategories: FeatureCategory[],
  extraCategories: Record<string, FeatureCategory[]>,
  sourceLabels: Record<string, string>,
): FeatureCategory[] => {
  const labelOf = (lib: string) => sourceLabels[lib] || lib;
  const ownership = buildFeatureOwnershipMap(anchorSource, anchorCategories, extraCategories);

  const decorate = (lib: string, categories: FeatureCategory[], namespaced: boolean): FeatureCategory[] =>
    categories.map((category) => ({
      id: namespaced ? `${lib}::${category.id}` : category.id,
      name: namespaced ? `${category.name} · ${labelOf(lib)}` : category.name,
      icon: category.icon,
      features: category.features.map((feature) => {
        const owner = ownership[feature.key];
        const shadowed = owner !== undefined && owner !== lib;
        return {
          ...feature,
          sourceId: lib,
          sourceName: labelOf(lib),
          ...(shadowed
            ? {
                disabled: true,
                disabledReason:
                  `与 ${labelOf(owner)} 的「${feature.key}」同名：后端按裸特征名去重，`
                  + '同一特征只能来自一个库，请在归属库里选择。',
              }
            : {}),
        };
      }),
    }));

  return [
    ...decorate(anchorSource, anchorCategories, false),
    ...Object.entries(extraCategories).flatMap(([lib, categories]) => decorate(lib, categories, true)),
  ];
};

/** 附加因子库下拉的候选：排除锚库；未发布或无目录版本的库保留但置灰并说明原因。 */
export const buildExtraFactorSourceOptions = (
  sources: QuantDBTrainingSource[],
  anchorSource: string,
): ExtraFactorSourceOption[] =>
  sources
    .filter((source) => source.id !== anchorSource)
    .map((source) => {
      const reason = !source.published || !source.catalog_version
        ? (source.reason || '尚未发布因子目录')
        : null;
      return {
        value: source.id,
        label: source.name || source.id,
        disabled: reason !== null,
        reason,
      };
    });

export const buildTrainingRequest = (
  selectedFeatures: string[],
  categories: FeatureCategory[],
  timePeriods: TimePeriodMap,
  target: TrainingTarget,
  params: TrainingParams,
  context: TrainingContext,
  displayName: string,
  market?: TrainingMarket,
  wfa?: WfaConfig,
  poolId?: string | null,
): TrainingRequestPayload => {
  const finalFeatures = Array.from(new Set(selectedFeatures));
  const labelFormula = buildLabelFormula(target);
  const effectiveTradeDate = buildEffectiveTradeDate(target, timePeriods.test[0]);
  const trainingWindow = `${formatRange(timePeriods.train)} | ${formatRange(timePeriods.val)} | ${formatRange(timePeriods.test)}`;
  const resolvedContext = market ? { ...context, market } : context;
  return {
    displayName: displayName.trim() || buildAutoDisplayName(
      dayjs(), target, finalFeatures.length, undefined, market,
      params.model_types?.length ? params.model_types : params.model_type,
    ),
    selectedFeatures: finalFeatures,
    featureCategories: summarizeFeatureCategories(finalFeatures, categories),
    target,
    timePeriods: {
      train: toISOStringRange(timePeriods.train),
      val: toISOStringRange(timePeriods.val),
      test: toISOStringRange(timePeriods.test),
    },
    params,
    context: resolvedContext,
    generatedAt: new Date().toISOString(),
    labelFormula,
    effectiveTradeDate,
    trainingWindow,
    wfa: wfa?.enabled ? wfa : undefined,
    pool_id: poolId?.trim() || null,
  };
};

/** 训练任务「已提交载荷」的展示摘要（后端 /training-runs/{id}/request 返回）。 */
export interface RunRequestSummary {
  displayName: string;
  featureCount: number;
  featureKeys: string[];
  modelTypes: string[];
  ensembleMethod: string;
  market: string;
  benchmark: string;
  poolLabel: string;
  trainStart: string;
  testEnd: string;
  /** null = 载荷未带 factor_selection，无法判断是否启用筛选 */
  filterEnabled: boolean | null;
  filterNTop: number | null;
  filterIcThreshold: number | null;
}

/**
 * 把「已提交载荷」整理成监控台可直接展示的摘要。
 * 恢复监控一个已有任务时，「请求预览」必须以该任务**提交时**的载荷为准——
 * 本页表单草稿可能已被清空或改成了别的选择，显示草稿会与真实训练内容不符
 * （典型症状：任务实际 300 特征，预览却显示 0）。
 */
export const summarizeRunRequest = (
  request: Record<string, unknown> | null | undefined,
): RunRequestSummary | null => {
  if (!request || typeof request !== 'object') return null;
  const rawFeatures = Array.isArray(request.features) ? request.features : [];
  const featureKeys = Array.from(new Set(
    rawFeatures
      .map((item) => String(item).trim())
      .filter(Boolean)
      // 跨库条目形如 "库:列"，展示口径取输出列名
      .map((key) => { const i = key.indexOf(':'); return i >= 0 ? key.slice(i + 1) : key; }),
  ));
  const modelType = String(request.model_type || '').trim();
  const modelTypesArr = Array.isArray(request.model_types)
    ? request.model_types.map((m) => String(m)).filter(Boolean)
    : [];
  const context = request.context && typeof request.context === 'object'
    ? (request.context as Record<string, unknown>) : {};
  const factorSelection = request.factor_selection && typeof request.factor_selection === 'object'
    ? (request.factor_selection as Record<string, unknown>) : null;
  const readNum = (v: unknown): number | null => (
    typeof v === 'number' && Number.isFinite(v) ? v : null
  );
  return {
    displayName: String(request.display_name || request.job_name || '').trim(),
    featureCount: featureKeys.length,
    featureKeys,
    modelTypes: modelTypesArr.length > 1 ? modelTypesArr : (modelType ? [modelType] : []),
    ensembleMethod: String(request.ensemble || 'none'),
    market: String(context.market || '').trim(),
    benchmark: String(context.benchmark || '').trim(),
    poolLabel: String(request.pool_id || '').trim() || '全市场',
    trainStart: String(request.train_start || '').trim(),
    testEnd: String(request.test_end || '').trim(),
    filterEnabled: factorSelection ? String(factorSelection.method || '') !== '' : null,
    filterNTop: factorSelection ? readNum(factorSelection.n_top) : null,
    filterIcThreshold: factorSelection ? readNum(factorSelection.ic_threshold) : null,
  };
};

export interface TrainingFactorFilterConfig {
  enabled: boolean;
  nTop: number;
  icThreshold: number;
  icirThreshold: number;
  correlationThreshold: number;
}

// 与后端编排器默认注入的 factor_selection 配置保持一致
// （backend/services/engine/training/local_docker_orchestrator.py）
export const DEFAULT_FACTOR_FILTER: TrainingFactorFilterConfig = {
  enabled: true,
  nTop: 80,
  icThreshold: 0.01,
  icirThreshold: 0.15,
  correlationThreshold: 0.9,
};

export interface CrossSourcePayloadOptions {
  /** 锚库 id（调用方会写进 payload.factor_source） */
  anchorSource: string;
  /** 选中特征的归属表（buildFeatureOwnershipMap 产出） */
  ownership: FeatureOwnershipMap;
  /** 附加库 → 已发布目录版本 id */
  extraCatalogVersions: Record<string, string>;
}

export const buildBackendTrainingPayload = (
  request: TrainingRequestPayload,
  timePeriods: TimePeriodMap,
  options?: {
    nodeId?: string;
    maxTimeMinutes?: number;
    pauseOthers?: boolean;
    factorFilter?: TrainingFactorFilterConfig;
    /** 跨源训练：锚库发裸名、附加库发 `库:feature_key` 并 pin 版本 */
    crossSource?: CrossSourcePayloadOptions;
  },
): any => {
  const baseFeatures = Array.from(new Set(request.selectedFeatures));
  const crossSourcePlan = options?.crossSource
    ? buildCrossSourceFeaturePlan(
        baseFeatures,
        options.crossSource.anchorSource,
        options.crossSource.ownership,
        options.crossSource.extraCatalogVersions,
      )
    : null;
  const features = crossSourcePlan ? crossSourcePlan.features : baseFeatures;
  const trainStart = dayjs(request.timePeriods.train[0]).format('YYYY-MM-DD');
  const trainEnd = dayjs(request.timePeriods.train[1]).format('YYYY-MM-DD');
  const validStart = dayjs(request.timePeriods.val[0]).format('YYYY-MM-DD');
  const validEnd = dayjs(request.timePeriods.val[1]).format('YYYY-MM-DD');
  const testStart = dayjs(request.timePeriods.test[0]).format('YYYY-MM-DD');
  const testEnd = dayjs(request.timePeriods.test[1]).format('YYYY-MM-DD');
  
  const splitTotal = Math.max(1, daysBetween(timePeriods.train) + daysBetween(timePeriods.val));
  const valRatio = Math.min(0.5, Math.max(0.01, daysBetween(timePeriods.val) / splitTotal));

  const modelType = request.params.model_type || 'lightgbm';
  const modelTypes = request.params.model_types?.length > 1 ? request.params.model_types : null;
  const ensembleMethod = request.params.ensemble_method ?? 'none';

  const payload: Record<string, unknown> = {
    job_name: `model_train_t${request.target.horizonDays}_${dayjs().format('YYYYMMDDHHmmss')}`,
    display_name: request.displayName,
    model_type: modelType,
    train_start: trainStart,
    train_end: trainEnd,
    valid_start: validStart,
    valid_end: validEnd,
    test_start: testStart,
    test_end: testEnd,
    val_ratio: Number(valRatio.toFixed(4)),
    num_boost_round: request.params.num_boost_round,
    early_stopping_rounds: request.params.early_stopping_rounds,
    features,
    feature_categories: request.featureCategories,
    target_horizon_days: request.target.horizonDays,
    target_mode: request.target.mode,
    execution_price: request.target.executionPrice,
    label_transform: request.target.labelTransform,
    label_top_pct: request.target.labelTopPct,
    label_drop_extreme_pct: request.target.labelDropExtremePct,
    execution_cost_bps: request.target.executionCostBps ?? 0,
    prediction_mode: request.params.prediction_mode ?? 'point',
    label_formula: request.labelFormula,
    effective_trade_date: request.effectiveTradeDate,
    training_window: request.trainingWindow,
    generated_at: request.generatedAt,
    context: {      initial_capital: request.context.initialCapital,
      benchmark: request.context.benchmark,
      commission_rate: request.context.commissionRate,
      slippage: request.context.slippage,
      deal_price: request.context.dealPrice,
      market: request.context.market || 'CN',
      industry_as_feature: request.context.industry_as_feature ?? false,
    },
    lgb_params: {
      learning_rate: request.params.lgb_learning_rate ?? request.params.learning_rate,
      num_leaves: request.params.num_leaves,
      max_depth: request.params.lgb_max_depth ?? request.params.max_depth,
      min_data_in_leaf: request.params.min_data_in_leaf,
      path_smooth: request.params.path_smooth,
      bagging_freq: request.params.bagging_freq,
      lambda_l1: request.params.lambda_l1,
      lambda_l2: request.params.lambda_l2,
      feature_fraction: request.params.feature_fraction,
      bagging_fraction: request.params.bagging_fraction,
      objective: request.params.objective,
      metric: request.params.metric,
      ...(request.params.seed != null
        ? {
            seed: request.params.seed,
            bagging_seed: request.params.seed,
            feature_fraction_seed: request.params.seed,
          }
        : {}),
    },
    xgb_params: {
      max_depth: request.params.xgb_max_depth ?? (request.params.max_depth && request.params.max_depth > 0 ? request.params.max_depth : 5),
      learning_rate: request.params.xgb_learning_rate ?? request.params.learning_rate,
      subsample: request.params.xgb_subsample ?? 0.8,
      colsample_bytree: request.params.xgb_colsample_bytree ?? 0.8,
      reg_alpha: request.params.xgb_reg_alpha ?? 0.5,
      reg_lambda: request.params.xgb_reg_lambda ?? 10.0,
      min_child_weight: request.params.xgb_min_child_weight ?? 500,
      objective:
        request.params.objective === 'binary'
          ? 'binary:logistic'
          : request.params.objective === 'lambdarank'
            ? 'rank:ndcg'
            : request.params.objective === 'rank_xendcg'
              ? 'rank:pairwise'
              : 'reg:squarederror',
      ...(request.params.seed != null ? { seed: request.params.seed } : {}),
      ...(request.params.gbdtGpu ? { device: 'cuda' } : {}),
    },
    catboost_params: {
      depth: request.params.cb_depth ?? request.params.max_depth ?? 6,
      learning_rate: request.params.cb_learning_rate ?? request.params.learning_rate,
      l2_leaf_reg: request.params.cb_l2_leaf_reg ?? 10.0,
      random_strength: request.params.cb_random_strength ?? 2.0,
      bagging_temperature: request.params.cb_bagging_temperature ?? 1.0,
      od_wait: request.params.cb_od_wait ?? 100,
      // CatBoost 用 iterations（不是 num_boost_round）；显式下发避免被
      // 共享的 num_boost_round=1000 覆盖后端 2000 起点。
      iterations: request.params.cb_iterations ?? 2000,
      loss_function:
        request.params.objective === 'rank_xendcg' || request.params.objective === 'lambdarank'
          ? 'YetiRank'
          : request.params.metric === 'auc'
            ? 'Logloss'
            : 'RMSE',
      ...(request.params.seed != null ? { random_seed: request.params.seed } : {}),
      ...(request.params.gbdtGpu ? { task_type: 'GPU' } : {}),
    },
    dl_params: {
      hidden_size: request.params.dl_hidden_size ?? 64,
      num_layers: request.params.dl_num_layers ?? 2,
      dropout: request.params.dl_dropout ?? 0.2,
      n_epochs: request.params.dl_n_epochs ?? 200,
      batch_size: request.params.dl_batch_size ?? 4000,
      lr: request.params.dl_lr ?? 0.0001,
      dl_step_len: request.params.dl_step_len ?? 20,
      kernel_size: request.params.tcn_kernel_size ?? 5,
      num_heads: request.params.tft_num_heads ?? 4,
      loss: request.params.dl_loss ?? 'mse',
      amp: !!request.params.dl_amp,
      // alpha 是 Ridge 线性模型的正则槽位；MLP/RF/DL 各有自己的默认值，
      // 常驻透传会把 linear 的 3.0 串味过去（如 MLP 本应 1e-3），故仅 linear 发送。
      ...(modelType === 'linear' ? { alpha: request.params.linear_alpha ?? 3.0 } : {}),
      // DL 早停：主训练路径读 dl_params.early_stopping_rounds，顶层键树模型用，
      // 此处透传后 DL 也能响应通用区「早停轮数」（GBDT/线性/RF/MLP 不读此键，无影响）。
      early_stopping_rounds: request.params.early_stopping_rounds,
      // 随机森林：后端从 dl_params 直读，无专属容器键（见 per_model.py 注释）。
      ...(modelType === 'random_forest'
        ? {
            n_estimators: request.params.rf_n_estimators ?? 300,
            max_depth: request.params.rf_max_depth ?? 12,
            max_features: request.params.rf_max_features ?? 'sqrt',
          }
        : {}),
    },
  };

  // 附加因子库版本 pin（只含被选中特征真正用到的库；锚库由 factor_catalog_version 承载，
  // 后端也会显式把锚库从 factor_catalog_versions 里排除掉）
  if (crossSourcePlan && Object.keys(crossSourcePlan.factorCatalogVersions).length > 0) {
    payload.factor_catalog_versions = crossSourcePlan.factorCatalogVersions;
  }

  if (modelTypes) {
    payload.model_types = modelTypes;
    payload.ensemble = ensembleMethod;
    // Stacking 集成参数
    payload.n_folds = request.params.n_folds ?? 3;
    payload.meta_alpha = request.params.meta_alpha ?? 1.0;
  }

  // 全局股票池引用：后端 resolve_training_pool 解析成 DataCfg 池字段；
  // 为空表示全市场训练（保持旧行为）
  if (request.pool_id?.trim()) {
    payload.pool_id = request.pool_id.trim();
  }

  // WFA 稳定性诊断配置
  if (request.wfa?.enabled) {
    payload.wfa = {
      enabled: true,
      strategy: request.wfa.strategy,
      n_windows: request.wfa.nWindows,
      train_years: request.wfa.trainYears,
      val_months: request.wfa.valMonths,
      step_months: request.wfa.stepMonths,
    };
  }

  // Target Contract：注册表目标 + 只发送与冻结 spec 不同的覆盖项。
  // 无 targetRef 时保持 legacy 平铺字段（后端合成 legacy spec，行为不变）。
  if (request.target.targetRef) {
    payload.target_ref = request.target.targetRef;
    // 重训保留原训练的实际覆盖；本次表单改动优先（computed 覆盖 base）。
    const targetOverrides = {
      ...(request.target.targetOverrides || {}),
      ...(buildTargetOverrides(request.target, request.target.targetSpec) || {}),
    };
    if (Object.keys(targetOverrides).length) payload.label_overrides = targetOverrides;
    if (request.target.expectedTargetHash) {
      payload.expected_target_hash = request.target.expectedTargetHash;
    }
  }

  // 特征截面预处理：按交易日截面 中位数填充缺失 + 分位缩尾 + Z-score（口径可选）
  if (request.params.preprocessingEnabled) {
    const preprocessing: Record<string, unknown> = { enabled: true, winsor: true };
    const q = request.params.preprocessingWinsorQ;
    if (Array.isArray(q) && q.length === 2 && q[0] !== 0.01) {
      preprocessing.winsor_quantiles = [q[0], q[1]];
    }
    if (request.params.preprocessingStandardize === 'rank') {
      preprocessing.standardize = 'rank';
    }
    if (request.params.preprocessingFill === 'zero') {
      preprocessing.fill = 'zero';
    }
    const sentinels = request.params.preprocessingMissingSentinels;
    if (Array.isArray(sentinels) && sentinels.length > 0) {
      preprocessing.missing_sentinels = sentinels;
    }
    payload.preprocessing = preprocessing;
  }

  // 样本卫生（WP3）：可交易 mask / ST PIT / 时间衰减；三项全关不发载荷。
  const sampleWeight = {
    tradeable_mask: !!request.params.sampleTradeableMask,
    st: !!request.params.sampleExcludeST,
    time_decay_half_life_days: Number(request.params.sampleDecayHalfLifeDays || 0),
    date_equal: !!request.params.sampleDateEqual,
    new_listing_days: Number(request.params.sampleNewListingDays || 0),
    capacity: !!request.params.sampleCapacity,
    capital_per_name: Number(request.params.sampleCapitalPerName || 50000),
    max_participation: Number(request.params.sampleMaxParticipationPct || 10) / 100,
    min_lot: Number(request.params.sampleMinLot || 100),
  };
  if (
    sampleWeight.tradeable_mask ||
    sampleWeight.st ||
    sampleWeight.time_decay_half_life_days > 0 ||
    sampleWeight.date_equal ||
    sampleWeight.new_listing_days > 0 ||
    sampleWeight.capacity
  ) {
    payload.sample_weight = sampleWeight;
  }
  if (request.params.seedAuditEnabled) {
    payload.seed_audit = {
      enabled: true,
      n_seeds: Math.max(2, Math.min(5, Number(request.params.seedAuditSeeds || 3))),
    };
  }
  if (request.params.optunaEnabled) {
    payload.optuna = {
      enabled: true,
      n_trials: Math.max(5, Math.min(100, Number(request.params.optunaTrials || 20))),
      cv_folds: Math.max(2, Math.min(6, Number(request.params.optunaFolds || 3))),
      timeout_seconds: Math.max(60, Math.min(7200, Number(request.params.optunaTimeoutSeconds || 1800))),
      metric: request.params.optunaMetric || 'rank_ic',
    };
  }

  // 训练节点（local=本机 Docker，autodl-xxx=AutoDL 远程 GPU）
  if (options?.nodeId) {
    payload.node_id = options.nodeId;
  }

  // 训练时长预算（分钟）：编排器默认 120 分钟，GRU/LSTM 等 DL 模型在 CPU 上
  // 每 epoch ~10 分钟 × 200 epochs 远超默认值，必须由前端显式透传。
  if (options?.maxTimeMinutes) {
    payload.max_time_minutes = options.maxTimeMinutes;
  }

  // 训练时是否停掉其他 Docker 容器释放内存（前端开关透传）
  // true=停其他容器（腾内存给训练，默认）；false=保留其他容器运行
  if (typeof options?.pauseOthers === 'boolean') {
    payload.pause_others = options.pauseOthers;
  }

  // 因子筛选（IC/ICIR 阈值 + 相关性剪枝）：默认开启。
  // 开启 = 显式透传 factor_selection，筛选漏斗日志与每特征 IC/ICIR/淘汰原因
  //        写入训练日志与结果元数据（结果页展示"为什么选/为什么不选"）；
  // 关闭 = auto_feature_filter=false，编排器不再注入 factor_selection，全部特征直接训练。
  if (options?.factorFilter) {
    payload.auto_feature_filter = options.factorFilter.enabled;
    if (options.factorFilter.enabled) {
      payload.factor_selection = {
        method: 'ic_icir',
        n_top: options.factorFilter.nTop,
        ic_threshold: options.factorFilter.icThreshold,
        icir_threshold: options.factorFilter.icirThreshold,
        correlation_threshold: options.factorFilter.correlationThreshold,
      };
    }
  }

  return payload;
};

const normalizeFeatureKeys = (features?: Array<string | null | undefined> | null): string[] => {
  if (!Array.isArray(features)) return [];
  return Array.from(
    new Set(
      features
        .map((feature) => String(feature ?? '').trim())
        .filter(Boolean),
    ),
  );
};

const TRAINING_BASE_FEATURES_NAMES = [
  'mom_ret_1d', 'mom_ret_5d', 'mom_ret_20d', 'liq_volume', 'liq_amount', 'liq_turnover_os',
];

export const resolveAutoAppendedFeatures = (request: TrainingRequestPayload, metadata: TrainingResult['metadata']): string[] => {
  const requestedFeatures = normalizeFeatureKeys(metadata.requested_features?.length ? metadata.requested_features : request.selectedFeatures);
  const autoAppendedFromMeta = normalizeFeatureKeys(metadata.auto_appended_features);
  if (autoAppendedFromMeta.length > 0) return autoAppendedFromMeta;
  return TRAINING_BASE_FEATURES_NAMES.filter((feature) => !requestedFeatures.includes(feature));
};

export const parseTrainingResult = (
  request: TrainingRequestPayload,
  runId: string,
  rawResult: any
): TrainingResult | null => {
  if (!rawResult) return null;

  const metrics = rawResult.metrics;
  const train = metrics?.train;
  const val = metrics?.val;
  const test = metrics?.test;
  if (!train || !val || !test) return null;

  const artifacts: string[] = Array.isArray(rawResult.artifacts)
    ? rawResult.artifacts
      .map((item: any) => {
        if (typeof item === 'string') return item;
        if (item && typeof item === 'object') {
          return String(item.name || item.filename || item.file || '').trim();
        }
        return '';
      })
      .filter(Boolean)
    : [];

  const metadata = rawResult.metadata || {};
  const summary = rawResult.summary || {};
  const rawRegistration = rawResult.model_registration || {};
  const defaultMetadata = {
    display_name: request.displayName,
    target_horizon_days: request.target.horizonDays,
    target_mode: request.target.mode,
    execution_price: request.target.executionPrice,
    label_transform: request.target.labelTransform,
    label_top_pct: request.target.labelTopPct,
    label_drop_extreme_pct: request.target.labelDropExtremePct,
    execution_cost_bps: request.target.executionCostBps ?? 0,
    label_formula: request.labelFormula,
    training_window: request.trainingWindow,
    feature_count: request.selectedFeatures.length,
    requested_feature_count: request.selectedFeatures.length,
    requested_features: request.selectedFeatures,
    auto_appended_feature_count: 0,
    auto_appended_features: [] as string[],
    feature_categories: request.featureCategories,
    benchmark: request.context.benchmark,
    objective: request.params.objective,
    metric: request.params.metric,
    generated_at: request.generatedAt,
  };

  const mergedMetadata: Record<string, any> = {
    ...defaultMetadata,
    ...metadata,
  };
  // 旧结果载荷会把 label_formula/training_window 写成空串，展开时会覆盖掉
  // 从请求预览重建的值；这里对空串统一回落到默认值，避免结果页显示空白。
  (['display_name', 'label_formula', 'training_window', 'target_mode', 'execution_price', 'label_transform'] as const).forEach((key) => {
    if (!mergedMetadata[key]) mergedMetadata[key] = (defaultMetadata as Record<string, any>)[key];
  });

  return {
    modelId: String(metadata.model_id || runId),
    modelName: String(metadata.display_name || metadata.model_name || request.displayName || `T+${request.target.horizonDays} Horizon Model`),
    request,
    metadata: mergedMetadata as typeof defaultMetadata,
    metrics: {
      train: {
        rmse: Number(train.rmse), auc: Number(train.auc),
        ic: Number(train.ic ?? (metadata as any)?.metrics?.train_ic ?? 0),
        rank_ic: Number(train.rank_ic ?? (metadata as any)?.metrics?.train_rank_ic ?? 0),
        rank_icir: Number(train.rank_icir ?? (metadata as any)?.metrics?.train_rank_icir ?? 0),
      },
      val: {
        rmse: Number(val.rmse), auc: Number(val.auc),
        ic: Number(val.ic ?? (metadata as any)?.metrics?.val_ic ?? 0),
        rank_ic: Number(val.rank_ic ?? (metadata as any)?.metrics?.val_rank_ic ?? 0),
        rank_icir: Number(val.rank_icir ?? (metadata as any)?.metrics?.val_rank_icir ?? 0),
      },
      test: {
        rmse: Number(test.rmse), auc: Number(test.auc),
        ic: Number(test.ic ?? (metadata as any)?.metrics?.test_ic ?? 0),
        rank_ic: Number(test.rank_ic ?? (metadata as any)?.metrics?.test_rank_ic ?? 0),
        rank_icir: Number(test.rank_icir ?? (metadata as any)?.metrics?.test_rank_icir ?? 0),
      },
      score_direction: ((metadata as any)?.metrics?.score_direction ?? metrics?.score_direction) === 'reversed' ? 'reversed' : 'normal',
    },
    artifacts,
    summary: {
      status: String(summary.status || '训练完成'),
      notes: String(summary.message || summary.notes || '训练结果已回传。'),
    },
    modelRegistration: {
      modelId: String(rawRegistration.model_id || metadata.model_id || runId),
      status: String(rawRegistration.status || ''),
      error: String(rawRegistration.error || ''),
      storagePath: String(rawRegistration.storage_path || ''),
      modelFile: String(rawRegistration.model_file || ''),
    },
    wfa: (rawResult.wfa as WfaDiagnosticResult) || undefined,
    drift: (rawResult.drift as PsiDriftResult) || undefined,
    completedAt: new Date().toISOString(),
  };
};

export const getTargetModeDescription = (mode: TargetMode): string => {
  if (mode === 'classification') return '分类（预测涨跌方向）';
  return '回归（预测未来收益率）';
};

export const getObjectiveMetricDescription = (objective: string, metric: string): string => {
  const objectiveMap: Record<string, string> = {
    regression: '回归',
    binary: '二分类',
  };
  const metricMap: Record<string, string> = {
    l2: '均方误差 L2',
    rmse: '均方根误差 RMSE',
    mae: '平均绝对误差 MAE',
    auc: 'AUC',
    binary_logloss: '二分类对数损失',
  };
  const objectiveText = objectiveMap[objective] || objective;
  const metricText = metricMap[metric] || metric;
  return `${objectiveText} / ${metricText}`;
};

export function getStatusConfig(status: string) {
  switch (status) {
    case 'active':
    case 'ready':
      return { color: 'text-emerald-600', bg: 'bg-emerald-50', border: 'border-emerald-200', label: '已就绪', icon: <CheckCircle2 size={9} /> };
    case 'candidate':
      return { color: 'text-blue-600', bg: 'bg-blue-50', border: 'border-blue-200', label: '候选', icon: <Clock size={9} /> };
    case 'syncing':
      return { color: 'text-indigo-600', bg: 'bg-indigo-50', border: 'border-indigo-200', label: '已同步', icon: <CheckCircle2 size={9} /> };
    case 'failed':
      return { color: 'text-red-500', bg: 'bg-red-50', border: 'border-red-200', label: '失败', icon: <XCircle size={9} /> };
    case 'archived':
      return { color: 'text-slate-400', bg: 'bg-slate-100', border: 'border-slate-200', label: '已归档', icon: <Archive size={9} /> };
    default:
      return { color: 'text-slate-400', bg: 'bg-slate-100', border: 'border-slate-200', label: status || '未知', icon: <Clock size={9} /> };
  }
}
