import React, { useState, useEffect } from 'react';
import {
  Modal, Form, Input, Select, Tag, Alert, Button, message, Divider, Space
} from 'antd';
import { Sparkles, Upload, ShieldCheck, Layers, Brain } from 'lucide-react';
import { modelHubService } from '../../services/modelHubService';
import { UserModelRecord } from '../../services/modelTrainingService';
import { getMeta, getMetrics, resolveMetricNumber, modelDisplayName } from '../modelRegistryUtils';

const { TextArea } = Input;

interface PublishModelModalProps {
  open: boolean;
  onClose: () => void;
  userModels: UserModelRecord[];
  initialModelId?: string | null;
  onSuccess?: () => void;
}

export const PublishModelModal: React.FC<PublishModelModalProps> = ({
  open,
  onClose,
  userModels,
  initialModelId,
  onSuccess,
}) => {
  const [form] = Form.useForm();
  const [selectedModelId, setSelectedModelId] = useState<string | null>(initialModelId || null);
  const [publishing, setPublishing] = useState(false);

  useEffect(() => {
    if (!open || !initialModelId) return;
    setSelectedModelId(initialModelId);
    form.setFieldsValue({ model_id: initialModelId });
  }, [initialModelId, open, form]);

  const currentModel = userModels.find((m) => m.model_id === selectedModelId);
  const meta = currentModel ? getMeta(currentModel) : null;
  const metrics = currentModel ? getMetrics(currentModel) : null;

  const normalizeTargetMode = (raw?: string) => {
    const s = String(raw || '').trim().toLowerCase();
    if (['classification', 'regression', 'ranking'].includes(s)) return s;
    if (['return', 'continuous', 'value', 'regress'].includes(s)) return 'regression';
    if (s.includes('rank')) return 'ranking';
    if (s.includes('class')) return 'classification';
    if (s.includes('regress')) return 'regression';
    return 'classification';
  };

  // 训练周期读取：metadata 存的是 target_horizon_days（数字），并非 target_horizon（字符串）。
  // 此前读错字段导致恒回退 T+5，现按 target_horizon_days → horizon_days → label_formula 依次兜底。
  const resolveTargetHorizon = (): string => {
    const rawDays = meta?.target_horizon_days ?? meta?.horizon_days;
    const n = Number(rawDays);
    if (Number.isFinite(n) && n >= 1) return `T+${Math.trunc(n)}`;
    const m = String(meta?.label_formula ?? '').match(/-(\d+)/);
    return m ? `T+${parseInt(m[1], 10)}` : 'T+5';
  };

  const handlePublish = async () => {
    try {
      const values = await form.validateFields();
      if (!currentModel) {
        message.warning('请选择要发布的本地模型');
        return;
      }

      setPublishing(true);
      const testIC = resolveMetricNumber(metrics, ['test_ic', 'ic', 'ic_mean']) || 0;
      const rankIC = resolveMetricNumber(metrics, ['rank_ic', 'test_rank_ic']) || 0;

      // 由后端打包本地模型目录（tar.gz）并上传广场；回测指标统一由平台定期评估回写，不传用户本地回测数据
      const res = await modelHubService.publishLocalModel({
        model_id: currentModel.model_id,
        name: values.name,
        description: values.description,
        market: meta?.market || 'CN',
        algorithm: meta?.algorithm || meta?.model_type || 'CatBoost',
        target_horizon: resolveTargetHorizon(),
        target_mode: normalizeTargetMode(meta?.target_mode as string),
        test_ic: testIC,
        rank_ic: rankIC,
        sharpe_ratio: 0,
        annual_return: 0,
        max_drawdown: 0,
        calmar_ratio: 0,
        visibility: values.visibility || 'public',
      });

      const publishedId = res?.model_id;
      if ((values.visibility || 'public') === 'unlisted' && publishedId) {
        Modal.success({
          title: '模型已发布（凭模型 ID 导入）',
          centered: true,
          okText: '复制模型 ID 并关闭',
          content: (
            <div className="space-y-2 pt-2 text-xs text-slate-600">
              <p className="!mb-0">该模型不会展示在公有广场列表，可将下方模型 ID 分享给他人，通过广场「按模型 ID 导入」获取：</p>
              <div className="px-3 py-2 bg-slate-50 border border-slate-200 rounded-lg font-mono text-slate-800 select-all break-all">
                {publishedId}
              </div>
            </div>
          ),
          onOk: () => {
            if (navigator.clipboard?.writeText) {
              navigator.clipboard.writeText(publishedId).then(
                () => message.success('已复制模型 ID'),
                () => undefined,
              );
            }
          },
        });
      } else {
        message.success(
          publishedId
            ? `模型已成功发布至社区模型广场（ID: ${publishedId}）`
            : '模型已成功发布至社区模型广场！',
        );
      }
      onSuccess?.();
      onClose();
    } catch (err: any) {
      const detail = err?.response?.data?.detail || err?.message;
      message.error(`发布失败: ${detail || '未知错误'}`);
    } finally {
      setPublishing(false);
    }
  };

  return (
    <Modal
      title={
        <div className="flex items-center gap-2">
          <Sparkles size={18} className="text-[#007aff]" />
          <span className="font-black text-slate-800">一键发布模型到广场</span>
        </div>
      }
      open={open}
      onCancel={onClose}
      width={520}
      forceRender
      footer={[
        <Button key="cancel" shape="round" className="!rounded-full font-bold" onClick={onClose}>
          取消
        </Button>,
        <Button
          key="submit"
          type="primary"
          shape="round"
          icon={<Upload size={14} />}
          loading={publishing}
          className="!rounded-full !border-transparent !bg-[#f2f2f7] hover:!bg-[#e5e5ea] !text-[#007aff] hover:!text-[#0066d6] !font-bold !shadow-none"
          onClick={handlePublish}
        >
          确认发布上线
        </Button>,
      ]}
    >
      <div className="space-y-4 pt-2">
        <Alert
          type="info"
          showIcon
          className="rounded-xl text-xs"
          message="共享模型提示"
          description="发布后仅上传模型包与训练指标（IC 与特征元数据）；广场回测绩效与净值曲线将由平台按统一标准口径定期评估并展示。"
        />

        <Form form={form} layout="vertical">
          <Form.Item label="选择本地模型" required>
            <Select
              placeholder="选择已训练完成的模型"
              value={selectedModelId}
              onChange={(val) => {
                setSelectedModelId(val);
                const m = userModels.find((it) => it.model_id === val);
                if (m) {
                  form.setFieldsValue({ name: modelDisplayName(m) });
                }
              }}
              options={userModels.map((m) => ({
                value: m.model_id,
                label: `${modelDisplayName(m)} (${m.model_id})`,
              }))}
            />
          </Form.Item>

          {currentModel && (
            <div className="p-3 bg-slate-50 rounded-xl border border-slate-100 mb-4 space-y-2">
              <div className="flex items-center justify-between text-xs">
                <span className="text-slate-400 font-semibold">算法类型:</span>
                <span className="font-bold text-slate-700">{meta?.algorithm || meta?.model_type || 'CatBoost'}</span>
              </div>
              <div className="flex items-center justify-between text-xs">
                <span className="text-slate-400 font-semibold">测试集 IC / Rank IC:</span>
                <span className="font-bold text-slate-700 font-mono">
                  {resolveMetricNumber(metrics, ['test_ic', 'ic'])?.toFixed(3) || '—'} /{' '}
                  {resolveMetricNumber(metrics, ['rank_ic', 'test_rank_ic'])?.toFixed(3) || '—'}
                </span>
              </div>
              <div className="flex items-center justify-between text-xs">
                <span className="text-slate-400 font-semibold">特征数量:</span>
                <span className="font-bold text-slate-700">{(meta?.features || []).length} 个因子</span>
              </div>
            </div>
          )}

          <Form.Item
            name="name"
            label="广场公开名称"
            rules={[{ required: true, message: '请输入模型在广场展示的名称' }]}
          >
            <Input placeholder="如：L2-CatBoost-T5 增强突破策略" className="rounded-xl" />
          </Form.Item>

          <Form.Item name="description" label="策略简介与说明">
            <TextArea
              rows={3}
              placeholder="简述模型的选股范围、调仓周期、因子侧重与适用行情..."
              className="rounded-xl"
            />
          </Form.Item>

          <Form.Item name="visibility" label="可见性范围" initialValue="public">
            <Select
              options={[
                { value: 'public', label: '公开 (全社区可见)' },
                { value: 'unlisted', label: '凭模型 ID 导入 (不展示在公有广场)' },
              ]}
              className="rounded-xl"
            />
          </Form.Item>
        </Form>
      </div>
    </Modal>
  );
};
