import { describe, expect, it } from 'vitest';
import { runRequestToPreview } from '../trainingUtils';

/**
 * MCP / 其它端发起的训练：执行页的「请求预览」必须还原服务端记录的真实参数，
 * 不能拿本地草稿冒充（企业版 P1-4 口径）。
 */
const request = {
  model_type: 'lightgbm',
  display_name: 'MCP 动态因子库 T+1',
  features: Array.from({ length: 6 }, (_, i) => `factor_${i}`),
  train_start: '2024-01-02',
  train_end: '2024-06-28',
  valid_start: '2024-07-01',
  valid_end: '2024-09-30',
  test_start: '2024-10-01',
  test_end: '2024-12-31',
  target_horizon_days: 1,
  target_mode: 'return',
  num_boost_round: 200,
  early_stopping_rounds: 30,
  context: { benchmark: 'SH000300', market: 'CN', commission_rate: 0 },
  lgb_params: { learning_rate: 0.01, num_leaves: 15, max_depth: -1, lambda_l1: 0 },
  factor_source: 'factor_dictionary',
};
const result = {
  metadata: {
    requested_feature_count: 6,
    feature_count: 4,
    train_start: '2024-01-02',
    train_end: '2024-06-26',
    val_start: '2024-07-02',
    val_end: '2024-09-27',
    test_start: '2024-10-08',
    test_end: '2024-12-27',
  },
};

describe('remote training request restoration', () => {
  it('restores submitted features and manual split from the server record', () => {
    const preview = runRequestToPreview(request)!;
    expect(preview.selectedFeatures).toHaveLength(6);
    expect(preview.displayName).toBe('MCP 动态因子库 T+1');
    expect(preview.target.horizonDays).toBe(1);
    expect(preview.target.mode).toBe('return');
    expect(preview.automaticSplit).toBe(false);
    expect(preview.timePeriods.train).toEqual(['2024-01-02', '2024-06-28']);
    expect(preview.timePeriods.val).toEqual(['2024-07-01', '2024-09-30']);
    expect(preview.timePeriods.test).toEqual(['2024-10-01', '2024-12-31']);
    expect(preview.raw).toBe(request);
  });

  it('restores actual hyperparameters including zero and negative values', () => {
    const preview = runRequestToPreview(request)!;
    expect(preview.params).toMatchObject({
      learning_rate: 0.01,
      num_leaves: 15,
      max_depth: -1,
      lambda_l1: 0,
      num_boost_round: 200,
      early_stopping_rounds: 30,
    });
    expect(preview.context.commissionRate).toBe(0);
    expect(preview.context.benchmark).toBe('SH000300');
  });

  it('separates submitted features from actually-in-model features and observed dates', () => {
    const preview = runRequestToPreview(request, result)!;
    expect(preview.selectedFeatures).toHaveLength(6);
    expect(preview.actualFeatureCount).toBe(4);
    expect(preview.timePeriods.train[1]).toBe('2024-06-26');
    expect(preview.timePeriods.val).toEqual(['2024-07-02', '2024-09-27']);
    expect(preview.timePeriods.test).toEqual(['2024-10-08', '2024-12-27']);
  });

  it('rejects incomplete records instead of guessing', () => {
    expect(runRequestToPreview(null)).toBeNull();
    expect(runRequestToPreview({ ...request, features: [] })).toBeNull();
    expect(runRequestToPreview({ ...request, train_start: '' })).toBeNull();
    // 自动切分（缺验证/测试日期）允许，但缺失时留空由服务端元数据补齐
    const automatic = runRequestToPreview({
      ...request,
      valid_start: '',
      valid_end: '',
      test_start: '',
      test_end: '',
    })!;
    expect(automatic.automaticSplit).toBe(true);
  });
});
