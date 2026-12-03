import { describe, expect, test } from 'vitest';
import type { UserModelRecord } from '../../services/modelTrainingService';
import {
  buildFallbackModelName,
  matchesModelListFilters,
  modelDisplayName,
  modelHorizonDays,
  modelTypeFilterLabel,
  resolveSplitMetrics,
} from '../modelRegistryUtils';

function model(metadata: Record<string, unknown>, modelId = 'mdl_us_train_20260912134006_566f6da2_8d0709f2_mlp_84b33501'): UserModelRecord {
  return {
    tenant_id: 'default',
    user_id: '10000001',
    model_id: modelId,
    source_run_id: 'train_20260912134006_566f6da2',
    status: 'ready',
    storage_path: '',
    model_file: '',
    is_default: false,
    created_at: null,
    updated_at: null,
    activated_at: null,
    metadata_json: metadata,
    metrics_json: {},
  } as UserModelRecord;
}

describe('模型名兜底', () => {
  test('无 display_name 时用市场/算法/周期/特征拼可读名', () => {
    const m = model({ market: 'US', model_type: 'mlp', target_horizon_days: 5, feature_count: 167 });
    const name = modelDisplayName(m);
    expect(name).toContain('美股');
    expect(name).toContain('MLP');
    expect(name).toContain('T+5');
    expect(name).toContain('167特征');
    expect(name).not.toContain('mdl_us_train');
  });

  test('job_name=unnamed 视为无名字', () => {
    const m = model({ market: 'US', model_type: 'lightgbm', target_horizon_days: 5, feature_count: 167, job_name: 'unnamed' });
    expect(buildFallbackModelName(m)).toContain('LightGBM');
  });

  test('显式 display_name 保持原样（仅补算法前缀）', () => {
    const m = model({ market: 'CN', model_type: 'lightgbm', display_name: 'LightGBM T+5 全量' });
    expect(modelDisplayName(m)).toBe('LightGBM T+5 全量');
  });

  test('reversed 模型的原始 IC 展示时翻正', () => {
    const m = model({
      market: 'US',
      model_type: 'mlp',
      metrics: { val_ic: -0.02, test_ic: 0.04, val_rank_ic: -0.01, test_rank_ic: 0.05, score_direction: 'reversed' },
    });
    const splits = resolveSplitMetrics(m.metadata_json as Record<string, any>);
    expect(splits.valid.ic).toBeCloseTo(0.02);
    expect(splits.test.ic).toBeCloseTo(-0.04);
    expect(splits.test.rankIc).toBeCloseTo(-0.05);
  });
});

describe('模型管理筛选', () => {
  test.each([
    ['lightgbm', 'LightGBM'],
    ['xgboost', 'XGBoost'],
    ['catboost', 'CatBoost'],
    ['random_forest', '随机森林'],
    ['linear', 'Ridge 线性'],
    ['mlp', 'MLP'],
    ['gru', 'GRU'],
    ['lstm', 'LSTM'],
    ['alstm', 'ALSTM'],
    ['transformer', 'Transformer'],
    ['tabnet', 'TabNet'],
    ['tcn', 'TCN'],
    ['nativetft', 'NativeTFT'],
  ])('模型类型 %s → %s', (raw, expected) => {
    expect(modelTypeFilterLabel(model({ model_type: raw }))).toBe(expected);
  });

  test('融合模型与未知类型有稳定标签', () => {
    expect(modelTypeFilterLabel(model({ model_type: 'stacking_ensemble', is_ensemble: true }))).toBe('融合模型');
    expect(modelTypeFilterLabel(model({}))).toBe('其他');
  });

  test('训练周期优先 target_horizon_days，回退 horizon_days，无效返回 null', () => {
    expect(modelHorizonDays(model({ target_horizon_days: 5 }))).toBe(5);
    expect(modelHorizonDays(model({ horizon_days: 10 }))).toBe(10);
    expect(modelHorizonDays(model({ target_horizon_days: 0 }))).toBeNull();
    expect(modelHorizonDays(model({}))).toBeNull();
  });

  test('搜索、模型类型、训练周期三者取交集', () => {
    const m = model(
      { model_type: 'lightgbm', display_name: 'Alpha 动量', target_horizon_days: 5 },
      'mdl_alpha_1',
    );
    expect(matchesModelListFilters(m, { search: 'alpha' })).toBe(true);
    expect(matchesModelListFilters(m, { search: 'mdl_alpha_1' })).toBe(true);
    expect(matchesModelListFilters(m, { search: 'beta' })).toBe(false);
    expect(matchesModelListFilters(m, { modelType: 'LightGBM' })).toBe(true);
    expect(matchesModelListFilters(m, { modelType: 'GRU' })).toBe(false);
    expect(matchesModelListFilters(m, { horizon: '5' })).toBe(true);
    expect(matchesModelListFilters(m, { horizon: '10' })).toBe(false);
    expect(matchesModelListFilters(m, { horizon: 'unknown' })).toBe(false);
    expect(matchesModelListFilters(m, { search: 'alpha', modelType: 'LightGBM', horizon: '5' })).toBe(true);
  });

  test('未标注周期的模型只在 unknown 筛选下命中', () => {
    const m = model({ model_type: 'gru' }, 'mdl_no_horizon');
    expect(matchesModelListFilters(m, { horizon: 'unknown' })).toBe(true);
    expect(matchesModelListFilters(m, { horizon: '5' })).toBe(false);
  });
});
