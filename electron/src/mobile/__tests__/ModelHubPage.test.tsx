/** 手机端模型广场：列表渲染、下载包直链、一键导入回到本地模型库。 */
import React from 'react';
import { beforeEach, describe, expect, test, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import ModelHubPage from '../pages/ModelHubPage';
import { modelHubService, type HubModelItem } from '../../services/modelHubService';

vi.mock('../../services/modelHubService', () => ({
  modelHubService: {
    listModels: vi.fn(),
    importRemoteModel: vi.fn(),
    getDownloadTicket: vi.fn(),
  },
}));

const mockedList = vi.mocked(modelHubService.listModels);
const mockedImport = vi.mocked(modelHubService.importRemoteModel);
const mockedTicket = vi.mocked(modelHubService.getDownloadTicket);

const sample: HubModelItem = {
  id: 'hub-1',
  author_username: 'quant',
  name: '测试模型',
  description: '一个用于测试的广场模型',
  market: 'CN',
  algorithm: 'lightgbm',
  target_horizon: 'T+5',
  target_mode: 'rank',
  test_ic: 0.0821,
  rank_ic: 0.09,
  sharpe_ratio: 1.5,
  annual_return: 0.18,
  max_drawdown: -0.08,
  calmar_ratio: 2.2,
  psi: 0.1,
  file_size_bytes: 1024,
  visibility: 'public',
  status: 'active',
  is_verified: true,
  downloads_count: 3,
  likes_count: 2,
  created_at: '2026-11-28',
  updated_at: '2026-11-28',
};

beforeEach(() => {
  mockedList.mockReset();
  mockedImport.mockReset();
  mockedTicket.mockReset();
  mockedList.mockResolvedValue({ total: 1, page: 1, page_size: 20, items: [sample] });
});

describe('手机端模型广场', () => {
  test('渲染广场模型，导入调用后端并提示成功', async () => {
    mockedImport.mockResolvedValue({
      success: true,
      model_id: 'mdl_hub_1',
      display_name: '测试模型',
      storage_path: '/tmp',
      model_file: 'model.pkl',
    });
    render(
      <MemoryRouter>
        <ModelHubPage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('测试模型')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /导入/ }));

    expect(mockedImport).toHaveBeenCalledWith('hub-1');
    expect(await screen.findByText(/已导入为本地模型/)).toBeTruthy();
  });

  test('下载包申请直链并打开', async () => {
    mockedTicket.mockResolvedValue({
      model_id: 'hub-1',
      download_url: 'https://example.com/model.tar.gz',
      expire_in: 600,
      file_size_bytes: 1024,
    });
    const open = vi.spyOn(window, 'open').mockReturnValue({} as Window);
    render(
      <MemoryRouter>
        <ModelHubPage />
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: /下载包/ }));

    await waitFor(() => {
      expect(mockedTicket).toHaveBeenCalledWith('hub-1');
      expect(open).toHaveBeenCalledWith(
        'https://example.com/model.tar.gz',
        '_blank',
        'noopener,noreferrer',
      );
    });
    open.mockRestore();
  });

  test('无数据时显示空态', async () => {
    mockedList.mockResolvedValue({ total: 0, page: 1, page_size: 20, items: [] });
    render(
      <MemoryRouter>
        <ModelHubPage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('广场暂时没有模型')).toBeTruthy();
  });
});
