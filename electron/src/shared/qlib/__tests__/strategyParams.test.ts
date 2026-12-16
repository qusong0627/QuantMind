import { describe, expect, it } from 'vitest';
import { QLIB_STRATEGY_TEMPLATES } from '../../../data/qlibStrategyTemplates';
import { QLIB_REBALANCE_DAY_OPTIONS, resolveRebalanceDays } from '../rebalance';
import { getDefaultStrategyParams, sanitizeStrategyParams } from '../strategyParams';

describe('快速回测模板默认参数', () => {
  it.each(['standard_topk', 'StopLoss', 'momentum', 'adaptive_drift', 'deep_time_series', 'TopkDropout'])(
    '%s 默认持仓 10 只，每日调仓，n_drop 为 2（20%）',
    (id) => {
      expect(getDefaultStrategyParams(id)).toMatchObject({ topk: 10, n_drop: 2, rebalance_days: 1 });
    },
  );

  it.each(['alpha_cross_section', 'score_weighted', 'long_short_topk'])(
    '%s 不添加不适用的调仓数量',
    (id) => {
      const params = getDefaultStrategyParams(id);
      expect(params.topk).toBe(10);
      expect(params.rebalance_days).toBe(1);
      expect(params).not.toHaveProperty('n_drop');
    },
  );

  it('支持五种调仓周期，未选择时默认 1 个交易日（每日调仓）', () => {
    expect(QLIB_REBALANCE_DAY_OPTIONS.map(item => item.value)).toEqual([1, 3, 5, 10, 20]);
    expect(resolveRebalanceDays()).toBe(1);
  });

  it.each([1, 3, 5, 10, 20])('保留手动设置的 %i 个交易日调仓周期', (days) => {
    const template = QLIB_STRATEGY_TEMPLATES.find(t => t.id === 'standard_topk')!;
    const params = [...template.params, { name: 'rebalance_days', default: 1, description: '' }];
    const templates = [{ ...template, params }];
    const selected = sanitizeStrategyParams(template.id, { rebalance_days: days }, templates);
    expect(selected.rebalance_days).toBe(days);
    expect(resolveRebalanceDays(selected)).toBe(days);
  });

  it('轮动模板缺少 n_drop 时补 2（20%），保留显式设置的参数', () => {
    const template = QLIB_STRATEGY_TEMPLATES.find(t => t.id === 'standard_topk')!;
    const params = template.params.filter(p => p.name !== 'n_drop');
    expect(getDefaultStrategyParams(template.id, [{ ...template, params }]).n_drop).toBe(2);

    const custom = { topk: 25, n_drop: 3 };
    expect(sanitizeStrategyParams(template.id, custom)).toMatchObject(custom);
    const templates = [{ ...template, params: [...params, { name: 'n_drop', default: 3, description: '' }] }];
    expect(getDefaultStrategyParams(template.id, templates).n_drop).toBe(3);
    expect(sanitizeStrategyParams(template.id, { n_drop: 0 }, templates).n_drop).toBe(0);
  });
});
