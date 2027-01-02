import React, { useState, useEffect, useCallback } from 'react';
import {
  Award, BarChart3, Clock3, Compass, Download, Filter, HelpCircle, RefreshCw,
  Search, Sparkles, Target, ArrowLeft
} from 'lucide-react';
import { Input, Button, Select, Tag, Spin, Empty, Pagination, Modal, Popover, message } from 'antd';
import { useNavigate } from 'react-router-dom';
import { clsx } from 'clsx';
import { modelHubService, HubModelItem } from '../services/modelHubService';
import { ModelHubCard } from './hub/ModelHubCard';
import { ModelHubDetailModal } from './hub/ModelHubDetailModal';
import { PublishModelModal } from './hub/PublishModelModal';
import { modelTrainingService, UserModelRecord } from '../services/modelTrainingService';

export const ModelHubPage: React.FC = () => {
  const navigate = useNavigate();
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [models, setModels] = useState<HubModelItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(12);

  // 筛选与排序
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedMarket, setSelectedMarket] = useState<string>('ALL');
  const [selectedAlgo, setSelectedAlgo] = useState<string>('ALL');
  const [sortBy, setSortBy] = useState<string>('sharpe');

  // 弹窗状态
  const [selectedModelForDetail, setSelectedModelForDetail] = useState<HubModelItem | null>(null);
  const [showDetailModal, setShowDetailModal] = useState(false);
  const [showPublishModal, setShowPublishModal] = useState(false);
  const [userModels, setUserModels] = useState<UserModelRecord[]>([]);
  const [importingId, setImportingId] = useState<string | null>(null);
  // 导入命名确认框：默认填广场公开名（COS 原始命名），允许用户改名
  const [importTarget, setImportTarget] = useState<HubModelItem | null>(null);
  const [importName, setImportName] = useState('');
  // 按模型 ID 直接导入（用于 unlisted 私有分享模型）
  const [showImportByIdModal, setShowImportByIdModal] = useState(false);
  const [importByIdValue, setImportByIdValue] = useState('');
  const [importByIdLocalName, setImportByIdLocalName] = useState('');
  const [importingById, setImportingById] = useState(false);

  // 加载广场模型列表
  const fetchHubModels = useCallback(async () => {
    try {
      setLoading(true);
      setLoadError(null);
      const res = await modelHubService.listModels({
        market: selectedMarket,
        algorithm: selectedAlgo,
        sort_by: sortBy,
        query: searchQuery.trim(),
        page,
        page_size: pageSize,
      });
      setModels(res?.items || []);
      setTotal(res?.total || 0);
    } catch (err: any) {
      console.error('加载广场模型失败:', err);
      setLoadError(err?.message || '无法连接模型广场服务');
      setModels([]);
      setTotal(0);
    } finally {
      setLoading(false);
    }
  }, [selectedMarket, selectedAlgo, sortBy, searchQuery, page, pageSize]);

  useEffect(() => {
    fetchHubModels();
  }, [fetchHubModels]);

  // 加载本地用户模型供发布弹窗使用
  const loadLocalUserModels = useCallback(async () => {
    try {
      const res = await modelTrainingService.listUserModels(true);
      setUserModels(res?.items || []);
    } catch (e) {
      console.warn('加载本地模型失败:', e);
    }
  }, []);

  useEffect(() => {
    loadLocalUserModels();
  }, [loadLocalUserModels]);

  // 后端一键导入：下载 COS 包 → 解压 → 注册为本地模型，可直接在“我的模型”中推理
  // 命名优先级：弹窗输入名 > 广场公开名 > 包内自带名（后端最终裁决）
  const openImportModal = (model: HubModelItem) => {
    setImportTarget(model);
    setImportName(model.name || '');
  };

  const doImportModel = async (model: HubModelItem, localName?: string) => {
    try {
      setImportingId(model.id);
      const showName = (localName || '').trim() || model.name;
      message.loading({ content: `正在导入 "${showName}" 到本地模型库...`, key: 'hub_import' });

      const result = await modelHubService.importRemoteModel(model.id, (localName || '').trim() || undefined);
      if (!result?.model_id) {
        throw new Error('导入返回缺少 model_id');
      }
      const displayName = (result as any)?.display_name || showName;

      message.success({
        content: result.already_exists
          ? `模型 "${displayName}" 已存在于本地（${result.model_id}）`
          : `已导入为本地模型 ${displayName}（${result.model_id}），可在“模型管理”中查看与推理`,
        key: 'hub_import',
        duration: 5,
      });

      // 刷新下载计数
      fetchHubModels();
    } catch (err: any) {
      const detail = err?.response?.data?.detail || err?.message || '未知异常';
      // 共享模型尚未发布或包异常时，兜底提供直接下载
      if (String(detail).includes('下载地址为空') || String(detail).includes('模型包')) {
        try {
          const ticket = await modelHubService.getDownloadTicket(model.id);
          if (ticket?.download_url) {
            window.open(ticket.download_url, '_blank', 'noopener,noreferrer');
            message.info({ content: '已为你打开浏览器直接下载模型包', key: 'hub_import' });
            return;
          }
        } catch {
          // ignore fallback error
        }
      }
      message.error({ content: `导入失败: ${detail}`, key: 'hub_import' });
    } finally {
      setImportingId(null);
    }
  };

  const handleImportById = async () => {
    const hubModelId = importByIdValue.trim();
    if (!hubModelId) {
      message.warning('请输入要导入的模型 ID');
      return;
    }
    try {
      setImportingById(true);
      const localName = importByIdLocalName.trim() || undefined;
      message.loading({ content: `正在按模型 ID 导入 ${hubModelId}...`, key: 'hub_import_id' });
      const result = await modelHubService.importRemoteModel(hubModelId, localName);
      if (!result?.model_id) {
        throw new Error('导入返回缺少 model_id');
      }
      const displayName = (result as any)?.display_name || localName || hubModelId;
      message.success({
        content: result.already_exists
          ? `模型 "${displayName}" 已存在于本地（${result.model_id}）`
          : `已导入为本地模型 ${displayName}（${result.model_id}），可在“模型管理”中查看与推理`,
        key: 'hub_import_id',
        duration: 5,
      });
      setShowImportByIdModal(false);
      setImportByIdValue('');
      setImportByIdLocalName('');
      loadLocalUserModels();
    } catch (err: any) {
      const detail = err?.response?.data?.detail || err?.message || '未知异常';
      message.error({ content: `导入失败: ${detail}`, key: 'hub_import_id' });
    } finally {
      setImportingById(false);
    }
  };

  // 处理点赞
  const handleLike = async (modelId: string) => {
    try {
      await modelHubService.likeModel(modelId);
      message.success('点赞成功！');
      fetchHubModels();
    } catch (e) {
      message.info('已记录点赞');
    }
  };

  return (
    <div className="h-full flex flex-col bg-[#f4f6f8] overflow-y-auto custom-scrollbar">
      {/* 顶部 Header */}
      <div className="bg-gradient-to-br from-[#fffdfa] via-white to-[#f9fcff] border-b border-slate-200/70 px-6 pt-7 pb-5 sticky top-0 z-10 shadow-sm">
        <div className="max-w-7xl mx-auto flex flex-col md:flex-row md:items-center justify-between gap-4">
          <div className="flex items-center gap-3">
            <Button
              shape="round"
              icon={<ArrowLeft size={16} />}
              className="!rounded-full border-slate-200 text-slate-700 hover:text-[#007aff] font-bold text-xs"
              onClick={() => navigate('/model-registry')}
            >
              返回模型管理
            </Button>
            <div className="w-9 h-9 rounded-xl bg-gradient-to-br from-[#ffedd5] via-[#eef6ff] to-[#dbeafe] text-[#007aff] border border-white/80 flex items-center justify-center">
              <Compass size={20} />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-lg font-black text-slate-800 tracking-tight !mb-0">
                  社区模型广场 (Model Hub)
                </h1>
                <Tag className="!m-0 !rounded-md !bg-[#f2f2f7] !text-[#007aff] !border-transparent font-bold text-[10px]">
                  QuantDB 开放生态
                </Tag>
              </div>
              <p className="text-xs text-slate-500 !mb-0 mt-0.5">
                浏览、检索并一键导入社区量化策略模型，支持点击任意模型弹窗查看完整净值曲线、评估参数与因子清单
              </p>
            </div>
          </div>

          {/* 右侧搜索与发布操作 */}
          <div className="flex items-center gap-2.5">
            <Input
              prefix={<Search size={14} className="text-slate-400" />}
              placeholder="搜索模型名称、策略关键词或作者..."
              allowClear
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              onPressEnter={() => { setPage(1); fetchHubModels(); }}
              className="rounded-lg w-64 text-xs h-9"
            />
            <Button
              type="primary"
              shape="round"
              icon={<Sparkles size={14} />}
              className="!rounded-full !border-transparent !bg-[#f2f2f7] hover:!bg-[#e5e5ea] !text-[#007aff] hover:!text-[#0066d6] !font-bold text-xs h-9 !shadow-none flex items-center gap-1"
              onClick={() => setShowPublishModal(true)}
            >
              发布我的模型
            </Button>
            <Button
              shape="circle"
              icon={<RefreshCw size={14} className={loading ? 'animate-spin' : ''} />}
              className="!rounded-full h-9 w-9 border-slate-200 text-slate-600"
              onClick={() => fetchHubModels()}
              title="刷新广场"
            />
          </div>
        </div>
      </div>

      {/* 筛选与排序 */}
      <div className="max-w-7xl mx-auto w-full px-6 pt-8 pb-3">
        <div className="bg-white rounded-2xl p-3.5 border border-slate-200/80 shadow-sm flex flex-wrap items-center justify-between gap-3">
          {/* 左侧维度选择 */}
          <div className="flex flex-wrap items-center gap-3 text-xs">
            <div className="flex items-center gap-1.5 text-slate-500 font-bold">
              <Filter size={13} className="text-[#007aff]" />
              <span>筛选:</span>
            </div>

            {/* 市场过滤（与 OSS 6 市场一致） */}
            <Select
              size="small"
              value={selectedMarket}
              onChange={(v) => { setSelectedMarket(v); setPage(1); }}
              className="min-w-32 font-medium"
              options={[
                { value: 'ALL', label: '全部市场' },
                { value: 'CN', label: 'A股市场' },
                { value: 'US', label: '美股市场' },
                { value: 'HK', label: '港股市场' },
                { value: 'CRYPTO', label: '加密市场' },
                { value: 'FUTURES', label: '期货市场' },
                { value: 'CUSTOM', label: '自定义市场' },
              ]}
            />

            {/* 算法过滤（覆盖广场全部已上线模型架构） */}
            <Select
              size="small"
              value={selectedAlgo}
              onChange={(v) => { setSelectedAlgo(v); setPage(1); }}
              className="min-w-36 font-medium"
              options={[
                { value: 'ALL', label: '全部算法架构' },
                { value: 'lightgbm', label: 'LightGBM 梯度提升' },
                { value: 'xgboost', label: 'XGBoost 梯度提升' },
                { value: 'catboost', label: 'CatBoost 决策树' },
                { value: 'random_forest', label: 'Random Forest' },
                { value: 'transformer', label: 'Transformer 时序' },
                { value: 'tabnet', label: 'TabNet 表格网络' },
                { value: 'alstm', label: 'ALSTM 注意力循环' },
                { value: 'nativetft', label: 'NativeTFT 时序融合' },
                { value: 'gru', label: 'GRU 深度时序' },
                { value: 'lstm', label: 'LSTM 长短记忆' },
                { value: 'tcn', label: 'TCN 时间卷积' },
              ]}
            />

            <span className="h-4 w-px bg-slate-200 hidden sm:inline-block" />

            <Button
              size="small"
              icon={<Download size={12} />}
              className="!rounded-lg border-slate-200 text-slate-700 hover:!text-[#007aff] hover:!border-[#007aff]/30 font-medium text-xs inline-flex items-center gap-1 px-2.5"
              onClick={() => setShowImportByIdModal(true)}
            >
              按模型 ID 导入
            </Button>
          </div>

          {/* 右侧排序方式 */}
          <div className="flex items-center gap-1 bg-[#f2f2f7] p-1 rounded-full text-xs">
            <span className="text-[11px] font-bold text-slate-400 px-2">排序:</span>
            {[
              { key: 'sharpe', label: '夏普比率', icon: Award },
              { key: 'ic', label: '测试集 IC', icon: Target },
              { key: 'return', label: '年化收益', icon: BarChart3 },
              { key: 'downloads', label: '下载最多', icon: Download },
              { key: 'newest', label: '最新发布', icon: Clock3 },
            ].map((sortItem) => {
              const SortIcon = sortItem.icon;
              return (
                <button
                  key={sortItem.key}
                  onClick={() => { setSortBy(sortItem.key); setPage(1); }}
                  className={clsx(
                    'inline-flex items-center gap-1 px-2.5 py-1 rounded-full font-bold text-xs transition-all',
                    sortBy === sortItem.key
                      ? 'bg-white text-[#007aff] shadow-[0_1px_4px_rgba(0,0,0,0.08)]'
                      : 'text-slate-600 hover:text-[#007aff]'
                  )}
                >
                  <SortIcon size={12} strokeWidth={1.8} />
                  {sortItem.label}
                </button>
              );
            })}
          </div>
        </div>
      </div>

      {/* 模型卡片网格 */}
      {/* 底部留白：内容区全屏铺满，Dock 悬浮其上，不留白最后一排卡片会被遮挡 */}
      <div className="max-w-7xl mx-auto w-full px-6 pt-5 flex-1 pb-[calc(var(--dock-height)_+_24px)]">
        {loading ? (
          <div className="flex flex-col items-center justify-center py-28 gap-3">
            <Spin size="large" />
            <span className="text-xs text-slate-400 font-medium">正在连接 QuantDB 广场模型仓库...</span>
          </div>
        ) : loadError ? (
          <div className="bg-white rounded-3xl p-16 text-center border border-slate-200/80 shadow-sm flex flex-col items-center justify-center gap-4">
            <div className="w-16 h-16 rounded-3xl bg-amber-50 text-amber-600 flex items-center justify-center">
              <RefreshCw size={28} />
            </div>
            <div>
              <h3 className="text-base font-black text-slate-700 !mb-1">模型广场暂时不可用</h3>
              <p className="text-xs text-slate-400 !mb-0">未展示示例数据。请检查 QuantDB 服务配置后重试。</p>
            </div>
            <Button shape="round" icon={<RefreshCw size={14} />} className="!rounded-full font-bold mt-2" onClick={fetchHubModels}>
              重新连接
            </Button>
          </div>
        ) : models.length === 0 ? (
          <div className="bg-white rounded-3xl p-16 text-center border border-slate-200/80 shadow-sm flex flex-col items-center justify-center gap-4">
            <div className="w-16 h-16 rounded-3xl bg-gradient-to-br from-[#ffedd5] via-[#eef6ff] to-[#dbeafe] text-[#007aff] flex items-center justify-center">
              <Compass size={32} />
            </div>
            <div>
              <h3 className="text-base font-black text-slate-700 !mb-1">未找到符合条件的模型</h3>
              <p className="text-xs text-slate-400 !mb-0">尝试调整筛选关键词，或者成为第一个发布该领域模型的创作者！</p>
            </div>
            <Button
              type="primary"
              shape="round"
              icon={<Sparkles size={14} />}
              className="!rounded-full !border-transparent !bg-[#f2f2f7] hover:!bg-[#e5e5ea] !text-[#007aff] hover:!text-[#0066d6] !font-bold mt-2 !shadow-none"
              onClick={() => setShowPublishModal(true)}
            >
              发布我的第一个模型
            </Button>
          </div>
        ) : (
          <>
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-5">
              {models.map((model) => (
                <ModelHubCard
                  key={model.id}
                  model={model}
                  onViewDetail={(m) => {
                    setSelectedModelForDetail(m);
                    setShowDetailModal(true);
                  }}
                  onImport={openImportModal}
                  onLike={handleLike}
                  importing={importingId === model.id}
                />
              ))}
            </div>

            {/* 分页控制器：右下角（底部留白已由外层容器统一提供） */}
            {total > pageSize && (
              <div className="flex justify-end mt-8 pr-1">
                <Pagination
                  current={page}
                  pageSize={pageSize}
                  total={total}
                  onChange={(p, ps) => {
                    setPage(p);
                    setPageSize(ps);
                  }}
                  showTotal={(tot) => `共 ${tot} 个共享模型`}
                  className="bg-white px-4 py-2 rounded-2xl border border-slate-200 shadow-sm"
                />
              </div>
            )}
          </>
        )}
      </div>

      {/* ═══ 居中详情弹窗（全量数据 + 净值曲线） ═══ */}
      <ModelHubDetailModal
        model={selectedModelForDetail}
        open={showDetailModal}
        onClose={() => {
          setShowDetailModal(false);
          setSelectedModelForDetail(null);
        }}
        onImport={openImportModal}
        onLike={handleLike}
        importing={importingId === selectedModelForDetail?.id}
      />

      {/* ═══ 导入命名确认框 ═══ */}
      <Modal
        title={<span className="font-black text-slate-800">导入模型到本地</span>}
        open={!!importTarget}
        onCancel={() => setImportTarget(null)}
        okText="确认导入"
        cancelText="取消"
        confirmLoading={!!importTarget && importingId === importTarget.id}
        onOk={() => {
          if (importTarget) {
            const t = importTarget;
            setImportTarget(null);
            void doImportModel(t, importName);
          }
        }}
      >
        <p className="text-xs text-slate-500 mb-2">
          广场公开名：<span className="font-bold text-slate-700">{importTarget?.name}</span>
        </p>
        <Input
          value={importName}
          onChange={(e) => setImportName(e.target.value)}
          placeholder="本地展示名（默认使用广场公开名）"
          maxLength={64}
          className="rounded-xl"
        />
        <p className="text-[11px] text-slate-400 mt-2 !mb-0">
          留空则直接使用广场公开名；本地 model_id 将自动生成可读 slug。
        </p>
      </Modal>

      {/* ═══ 按模型 ID 导入弹窗 ═══ */}
      <Modal
        open={showImportByIdModal}
        title="按模型 ID 导入到本地模型库"
        okText="确认导入"
        cancelText="取消"
        confirmLoading={importingById}
        onCancel={() => {
          if (!importingById) {
            setShowImportByIdModal(false);
          }
        }}
        onOk={handleImportById}
      >
        <div className="space-y-3 pt-1">
          <div>
            <div className="text-xs font-semibold text-slate-700 mb-1">
              广场模型 ID <span className="text-red-500">*</span>
            </div>
            <Input
              value={importByIdValue}
              onChange={(e) => setImportByIdValue(e.target.value)}
              onPressEnter={() => void handleImportById()}
              placeholder="例如：mdl_lightgbm_20261218_1f5ba344"
              className="rounded-lg font-mono text-xs"
            />
          </div>
          <div>
            <div className="text-xs font-semibold text-slate-700 mb-1">本地展示名（可选）</div>
            <Input
              value={importByIdLocalName}
              onChange={(e) => setImportByIdLocalName(e.target.value)}
              onPressEnter={() => void handleImportById()}
              placeholder="留空则默认使用模型在广场的原始名称"
              maxLength={64}
              className="rounded-lg text-xs"
            />
          </div>
          <p className="text-[11px] text-slate-400 !mb-0">
            适用于未在公有广场展示、仅通过模型 ID 分享的模型；导入后可在“模型管理”中直接推理或回测。
          </p>
        </div>
      </Modal>

      {/* ═══ 发布模型弹窗 ═══ */}
      <PublishModelModal
        open={showPublishModal}
        onClose={() => setShowPublishModal(false)}
        userModels={userModels}
        onSuccess={() => {
          fetchHubModels();
          loadLocalUserModels();
        }}
      />

      {/* ═══ 左下角悬浮评估方法说明 ═══ */}
      <div className="fixed left-6 bottom-6 z-30">
        <Popover
          placement="topLeft"
          trigger={['hover', 'click']}
          overlayInnerStyle={{ borderRadius: 16, padding: 16, maxWidth: 360 }}
          title={
            <div className="flex items-center gap-1.5 text-sm font-black text-slate-800 pb-1 border-b border-slate-100">
              <HelpCircle size={15} className="text-[#007aff]" />
              <span>模型广场统一评估方法</span>
            </div>
          }
          content={
            <div className="space-y-2.5 text-xs text-slate-600 leading-relaxed pt-1">
              <div>
                <span className="font-bold text-slate-800">1. 统一评估区间：</span>
                当前评估起始日期为 2026 年 1 月，每周末评估最新收益。
              </div>
              <div>
                <span className="font-bold text-slate-800">2. 统一策略与成交：</span>
                采用默认 <code className="px-1 py-0.5 bg-slate-100 rounded text-[11px]">standard_topk</code>（持仓 10 只），T+1 开盘价成交，杜绝前视偏差。
              </div>
              <div>
                <span className="font-bold text-slate-800">3. 每日平滑换仓：</span>
                每日调仓，按预测周期控制单日换手上限（T+1 全换 / T+3 换 30% / T+5 换 20% / T+10 换 10%），消除单起点调仓相位运气。
              </div>
              <div>
                <span className="font-bold text-slate-800">4. 真实交易成本：</span>
                含 A 股标准佣金（万 2.5，最低 5 元）、卖出印花税（万 5）、过户费及万 5 冲击滑点，按统一标准回测口径评估。
              </div>
              <div className="pt-1 border-t border-slate-100 text-[11px] text-slate-400">
                为保证横向可比，创作者上传时不采信自跑回测数据，所有广场回测指标与净值曲线均由平台统一回测生成。
              </div>
            </div>
          }
        >
          <button
            type="button"
            aria-label="查看模型广场评估方法"
            className="w-10 h-10 rounded-full bg-white border border-slate-200 text-slate-500 hover:text-[#007aff] hover:border-[#007aff]/30 shadow-sm flex items-center justify-center transition-colors cursor-pointer"
          >
            <HelpCircle size={18} />
          </button>
        </Popover>
      </div>
    </div>
  );
};

export default ModelHubPage;
