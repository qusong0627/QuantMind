import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';

import { QlibQuickBacktest } from './QlibQuickBacktest';
import { backtestService } from '../../services/backtestService';

vi.mock('../../store', () => ({ useAppSelector: () => 'CN' }));
vi.mock('../../features/auth/services/authService', () => ({
  authService: { getStoredUser: () => ({ id: '10000001' }) },
}));
vi.mock('../../services/modelTrainingService', () => ({
  modelTrainingService: {
    listUserModels: async () => ({ items: [] }),
    listSystemModels: async () => [{ model_id: 'sys-test', display_name: '系统测试模型' }],
  },
}));
vi.mock('../../services/backtestService', () => ({
  backtestService: {
    getQlibDataRange: async () => ({ exists: false }),
    runBacktest: vi.fn().mockResolvedValue({ status: 'completed' }),
  },
}));
vi.mock('./QlibResultComponents', () => ({
  QlibResultDisplay: () => null,
  ErrorLogModal: () => null,
}));
vi.mock('./StrategyPicker', () => ({ StrategyPicker: () => null }));
vi.mock('./QlibStrategyConfigurator', () => ({ QlibStrategyConfigurator: () => null }));
vi.mock('./StockPoolPickerModal', () => ({ StockPoolPickerModal: () => null }));

it('submits the default TopK through the QuantDB route without an engine selector', async () => {
  render(<QlibQuickBacktest />);
  await screen.findByText('系统测试模型');
  expect(screen.queryByRole('group', { name: '回测引擎' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: /^(自动|Pandas|Qlib)$/ })).not.toBeInTheDocument();

  fireEvent.click(screen.getByRole('button', { name: '立即执行回测' }));
  await waitFor(() => expect(backtestService.runBacktest).toHaveBeenCalledWith(
    expect.objectContaining({
      engine: 'auto',
      strategy_type: 'TopkDropout',
      deal_price: 'open',
      stamp_duty: 0.0005,
      quantdb_topk: {
        model_id: 'sys-test',
        prediction_source: 'offline',
        require_full_coverage: false,
        universe: 'all',
      },
    }),
  ));
});
