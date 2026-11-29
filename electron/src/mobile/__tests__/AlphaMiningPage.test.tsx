/**
 * 手机端因子挖掘页（2026-11-29）：
 * 从「桌面页 iframe」改成手机原生布局后，至少守住三条用户可见行为——
 * 1) 数据就绪卡与新建表单能按接口数据渲染，空方向不能提交；
 * 2) 运行中任务置顶显示进度，停止按钮真的调用 cancel；
 * 3) 因子 Tab 走 getFactors，按质量筛选，点开能看到表达式。
 */
import React from 'react';
import { beforeAll, beforeEach, describe, expect, test, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import AlphaMiningPage from '../pages/AlphaMiningPage';
import {
  cancelMining,
  getDataSummary,
  getFactors,
  listTasks,
  startMining,
} from '../../features/alpha-research/services-v2/api';
import type { Factor, Task } from '../../features/alpha-research/types-v2';

vi.mock('../../features/alpha-research/services-v2/api', () => ({
  startMining: vi.fn(),
  listTasks: vi.fn(),
  cancelMining: vi.fn(),
  getFactors: vi.fn(),
  getDataSummary: vi.fn(),
}));

vi.mock('../../features/alpha-research/components-v2/useMiningOptions', () => ({
  useMiningOptions: () => ({
    markets: [
      { id: 'a_share', name: 'A股', ready: true },
      { id: 'hong_kong', name: '港股', ready: false },
    ],
    universes: [{ id: 'csi300', name: '沪深300', stockCount: 300 }],
    algorithmOptions: [{ key: 'rdagent', name: 'RD-Agent' }],
    defaultAlgorithm: { key: 'rdagent', name: 'RD-Agent' },
    algorithmLabel: 'RD-Agent',
    carriesDirection: true,
    algorithm: '',
    selectAlgorithm: vi.fn(),
    miningMarket: 'a_share',
    setMiningMarket: vi.fn(),
    selectedNotReady: false,
    universe: 'csi300',
    setUniverse: vi.fn(),
    dataSource: 'qlib_bin',
    setDataSource: vi.fn(),
    miningConfigPayload: {},
  }),
}));

const mockedSummary = vi.mocked(getDataSummary);
const mockedTasks = vi.mocked(listTasks);
const mockedCancel = vi.mocked(cancelMining);
const mockedFactors = vi.mocked(getFactors);
const mockedStart = vi.mocked(startMining);

const sampleTask = (overrides: Partial<Task> = {}): Task => ({
  taskId: 'task-1',
  status: 'running',
  config: { userInput: '5 日动量反转因子', universe: 'csi300' },
  progress: {
    phase: 'evolving',
    currentRound: 1,
    totalRounds: 3,
    progress: 42,
    message: '第 1 轮演化中',
    timestamp: '2026-11-29T10:00:00Z',
  },
  logs: [],
  createdAt: '2026-11-29T09:59:00Z',
  updatedAt: '2026-11-29T10:00:00Z',
  ...overrides,
});

const sampleFactor = (overrides: Partial<Factor> = {}): Factor => ({
  factorId: 'f-1',
  factorName: 'mom_rev_5d',
  factorExpression: 'rank(-ts_delta(close, 5) / ts_std(volume, 5))',
  factorDescription: '5 日动量反转与成交量波动组合',
  quality: 'high',
  round: 1,
  direction: '5 日动量反转因子',
  createdAt: '2026-11-29T10:05:00Z',
  ic: 0.042,
  icir: 1.31,
  ...overrides,
});

beforeAll(() => {
  // jsdom 没有原生 dialog：BottomSheet 打开时会调 showModal
  if (!HTMLDialogElement.prototype.showModal) {
    HTMLDialogElement.prototype.showModal = function showModal() {
      this.setAttribute('open', '');
    };
  }
  if (!HTMLDialogElement.prototype.close) {
    HTMLDialogElement.prototype.close = function close() {
      this.removeAttribute('open');
    };
  }
});

beforeEach(() => {
  vi.clearAllMocks();
  mockedSummary.mockResolvedValue({
    success: true,
    data: {
      available: true,
      stockCount: 5000,
      dateRange: { start: '2024-01-02', end: '2026-11-27', tradingDays: 700 },
    },
  });
  mockedTasks.mockResolvedValue({ success: true, data: { tasks: [] } });
  mockedFactors.mockResolvedValue({
    success: true,
    data: { factors: [], total: 0, limit: 30, offset: 0 },
  });
  mockedCancel.mockResolvedValue({ success: true, data: {} });
});

const renderPage = () =>
  render(
    <MemoryRouter>
      <AlphaMiningPage />
    </MemoryRouter>,
  );

describe('手机端因子挖掘', () => {
  test('数据就绪后渲染股票数与覆盖区间，空方向禁用开始按钮', async () => {
    renderPage();

    expect(screen.getByText('因子挖掘')).toBeInTheDocument();
    expect(await screen.findByText(/5[,.]?000/)).toBeInTheDocument();
    expect(screen.getByText('700')).toBeInTheDocument();
    expect(screen.getByText(/2024-01-02 ~ 2026-11-27/)).toBeInTheDocument();

    const startButton = screen.getByRole('button', { name: /开始挖掘/ });
    expect(startButton).toBeDisabled();
  });

  test('填写方向后可启动，提交参数与页面选择一致', async () => {
    mockedStart.mockResolvedValue({
      success: true,
      data: { taskId: 'task-1', tasks: [sampleTask()] },
    });

    renderPage();
    fireEvent.change(screen.getByPlaceholderText(/用一句话描述因子假设/), {
      target: { value: '5 日动量反转因子' },
    });

    const startButton = screen.getByRole('button', { name: /开始挖掘/ });
    expect(startButton).not.toBeDisabled();
    fireEvent.click(startButton);

    await waitFor(() => {
      expect(mockedStart).toHaveBeenCalledWith(
        expect.objectContaining({
          direction: '5 日动量反转因子',
          market: 'a_share',
          universe: 'csi300',
          maxRounds: 3,
        }),
      );
    });
    expect(await screen.findByText('任务台账')).toBeInTheDocument();
  });

  test('运行中任务置顶显示进度，停止按钮调用 cancelMining', async () => {
    mockedTasks.mockResolvedValue({
      success: true,
      data: { tasks: [sampleTask()] },
    });
    renderPage();

    expect(await screen.findByText('5 日动量反转因子')).toBeInTheDocument();
    expect(screen.getByText('42%')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /停止/ }));
    await waitFor(() => expect(mockedCancel).toHaveBeenCalledWith('task-1'));
  });

  test('因子 Tab 展示因子与质量，点击后弹出表达式详情', async () => {
    mockedFactors.mockResolvedValue({
      success: true,
      data: {
        factors: [sampleFactor()],
        total: 1,
        limit: 30,
        offset: 0,
      },
    });
    renderPage();

    fireEvent.click(screen.getByRole('tab', { name: '因子' }));
    expect(await screen.findByText('mom_rev_5d')).toBeInTheDocument();
    expect(screen.getByText('高质量')).toBeInTheDocument();
    expect(mockedFactors).toHaveBeenCalledWith(
      expect.objectContaining({ limit: 100, market: 'a_share' }),
    );

    fireEvent.click(screen.getByText('mom_rev_5d'));
    // 列表里的截断行 + 详情弹层各一份表达式
    await waitFor(() =>
      expect(
        screen.getAllByText('rank(-ts_delta(close, 5) / ts_std(volume, 5))'),
      ).toHaveLength(2),
    );
  });
});
