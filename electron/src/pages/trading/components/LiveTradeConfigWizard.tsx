import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Alert, Button, message, Modal, Steps } from 'antd';
import { CheckCircle2, CircleAlert, LoaderCircle } from 'lucide-react';
import type {
  DeployMode,
  ExecutionConfig,
  LiveTradeConfig,
  StrategyLiveDefaults,
} from '../../../types/liveTrading';
import { validateLiveTradeConfig, syncSessionsToTimes } from '../utils/liveTradeConfigValidation';
import LiveTradeConfigForm from './LiveTradeConfigForm';
import { DEFAULT_REBALANCE_DAYS } from '../../../shared/qlib/rebalance';

export type StartupCheckCounts = {
  warn: number;
  error: number;
};

export type StartupCheckState =
  | { status: 'idle' }
  | { status: 'checking'; stage: 'readiness' | 'preflight' }
  | { status: 'ready'; counts: StartupCheckCounts; observeOnly: boolean }
  | { status: 'blocked'; counts: StartupCheckCounts; message: string }
  | { status: 'error'; message: string };

type Props = {
  open: boolean;
  mode: DeployMode;
  strategyId: string;
  strategyName: string;
  strategyDefaults?: StrategyLiveDefaults | null;
  initialExecutionConfig?: ExecutionConfig | null;
  initialLiveTradeConfig?: Partial<LiveTradeConfig> | null;
  startupCheck: StartupCheckState;
  starting: boolean;
  onCancel: () => void;
  onClearCheck: () => void;
  onCheck: (payload: { execution_config: ExecutionConfig; live_trade_config: LiveTradeConfig }) => Promise<void>;
  onStart: () => Promise<void>;
};

const DEFAULT_EXECUTION_CONFIG: ExecutionConfig = {
  max_buy_drop: -0.03,
  stop_loss: -0.08,
};

const DEFAULT_LIVE_TRADE_CONFIG: LiveTradeConfig = {
  rebalance_days: DEFAULT_REBALANCE_DAYS,
  schedule_type: 'interval',
  trade_weekdays: [],
  // 默认上午开盘附近：先卖后买
  enabled_sessions: ['AM'],
  sell_time: '09:30',
  buy_time: '09:35',
  sell_first: true,
  order_type: 'MARKET',
  max_price_deviation: 0.02,
  max_orders_per_cycle: 20,
};

function buildInitialState(
  defaults?: StrategyLiveDefaults | null,
  initialExecutionConfig?: ExecutionConfig | null,
  initialLiveTradeConfig?: Partial<LiveTradeConfig> | null,
) {
  const live_trade_config = {
    ...DEFAULT_LIVE_TRADE_CONFIG,
    ...(defaults?.live_defaults || {}),
    ...(initialLiveTradeConfig || {}),
  } as LiveTradeConfig;
  // 历史快照可能留下「下午时点 + 上午时段」，打开向导时自动对齐
  live_trade_config.enabled_sessions = syncSessionsToTimes(
    live_trade_config.enabled_sessions || [],
    live_trade_config.sell_time,
    live_trade_config.buy_time,
  );
  return {
    execution_config: {
      ...DEFAULT_EXECUTION_CONFIG,
      ...(defaults?.execution_defaults || {}),
      ...(initialExecutionConfig || {}),
    },
    live_trade_config,
  };
}

const LiveTradeConfigWizard: React.FC<Props> = ({
  open,
  mode,
  strategyId,
  strategyName,
  strategyDefaults,
  initialExecutionConfig,
  initialLiveTradeConfig,
  startupCheck,
  starting,
  onCancel,
  onClearCheck,
  onCheck,
  onStart,
}) => {
  const [step, setStep] = useState(0);
  const [executionConfig, setExecutionConfig] = useState<ExecutionConfig>(DEFAULT_EXECUTION_CONFIG);
  const [liveTradeConfig, setLiveTradeConfig] = useState<LiveTradeConfig>(DEFAULT_LIVE_TRADE_CONFIG);
  const initializedKeyRef = useRef<string | null>(null);

  useEffect(() => {
    if (!open) {
      initializedKeyRef.current = null;
      return;
    }
    const nextKey = `${strategyId}:${mode}`;
    if (initializedKeyRef.current === nextKey) {
      return;
    }
    const initial = buildInitialState(strategyDefaults, initialExecutionConfig, initialLiveTradeConfig);
    setExecutionConfig(initial.execution_config);
    setLiveTradeConfig(initial.live_trade_config);
    setStep(0);
    initializedKeyRef.current = nextKey;
  }, [open, mode, strategyId, strategyDefaults, initialExecutionConfig, initialLiveTradeConfig]);

  const issues = useMemo(() => validateLiveTradeConfig(liveTradeConfig), [liveTradeConfig]);
  const tips = strategyDefaults?.live_config_tips || [];
  const modeLabel = mode === 'SIMULATION' ? '模拟盘' : (mode === 'SHADOW' ? '影子模式' : '实盘');

  const summaryRows = useMemo(
    () => [
      { label: '策略', value: strategyName || strategyId },
      { label: '模式', value: modeLabel },
      {
        label: '调仓',
        value:
          liveTradeConfig.schedule_type === 'interval'
            ? `每 ${liveTradeConfig.rebalance_days} 个交易日`
            : `每周 ${liveTradeConfig.trade_weekdays?.join(' / ') || '-'}`,
      },
      {
        label: '买卖时点',
        value: liveTradeConfig.sell_first
          ? `先卖后买，${liveTradeConfig.sell_time} / ${liveTradeConfig.buy_time}`
          : `${liveTradeConfig.buy_time}`,
      },
      {
        label: '股票池',
        value: liveTradeConfig.pool_name?.trim()
          || (liveTradeConfig.pool_id?.trim()
            ? liveTradeConfig.pool_id.replace(/^pool:/, '')
            : '全市场（不限定）'),
      },
    ],
    [strategyId, strategyName, modeLabel, liveTradeConfig],
  );

  const runStartupCheck = () => {
    void onCheck({
      execution_config: executionConfig,
      live_trade_config: liveTradeConfig,
    });
  };

  const handleNext = () => {
    if (step === 0) {
      if (issues.length > 0) {
        message.error(issues[0].message);
        return;
      }
      setStep(1);
      return;
    }
    setStep(2);
    runStartupCheck();
  };

  const checkPending = startupCheck.status === 'idle' || startupCheck.status === 'checking';
  const checkReady = startupCheck.status === 'ready';
  const canRetry = startupCheck.status === 'blocked' || startupCheck.status === 'error';
  const counts = checkReady || startupCheck.status === 'blocked' ? startupCheck.counts : null;
  let checkTitle = '正在检测交易准备度…';
  if (starting) checkTitle = '正在提交启动…';
  else if (checkReady) checkTitle = '检查通过，可以启动';
  else if (canRetry) checkTitle = startupCheck.message;
  else if (startupCheck.status === 'checking' && startupCheck.stage === 'preflight') {
    checkTitle = '正在进行启动前自检…';
  }

  return (
    <Modal
      title="模拟执行参数"
      open={open}
      onCancel={onCancel}
      closable={!starting}
      keyboard={!starting}
      maskClosable={!starting}
      width={920}
      footer={null}
      destroyOnHidden
      centered
      styles={{
        body: {
          paddingTop: 12,
          paddingBottom: 12,
        },
      }}
    >
      <div className={`flex flex-col ${step === 0 ? 'min-h-0' : step === 1 ? 'min-h-[320px]' : 'min-h-[200px]'}`}>
        <Steps
          current={step}
          items={[
            { title: '配置参数' },
            { title: '确认摘要' },
            { title: '提交启动' },
          ]}
        />

        <div className="flex-1">
          {step === 0 && (
            <div className="pt-2 space-y-2 animate-in fade-in-0 slide-in-from-bottom-1 duration-300">
              <Alert
                type="info"
                showIcon
                className="!py-1.5 !px-3 [&_.ant-alert-message]:!text-xs"
                message={`策略 ${strategyName || strategyId}：确认调仓节奏与买卖时点`}
              />
              {tips.length > 0 && (
                <div className="rounded-xl border border-slate-200/70 bg-[#f2f2f7] px-3 py-1.5 text-[11px] text-[#0066d6]">
                  <span className="font-semibold">推荐：</span>
                  {tips.join(' · ')}
                </div>
              )}
              <LiveTradeConfigForm
                executionConfig={executionConfig}
                liveTradeConfig={liveTradeConfig}
                onExecutionConfigChange={setExecutionConfig}
                onLiveTradeConfigChange={setLiveTradeConfig}
                validationIssues={issues}
              />
            </div>
          )}

          {step === 1 && (
            <div className="flex h-full min-h-[240px] items-center justify-center py-2 animate-in fade-in-0 zoom-in-95 duration-300">
              <div className="w-full max-w-[720px] space-y-3">
                <Alert
                  type="warning"
                  showIcon
                  className="justify-center text-center [&_.ant-alert-content]:flex-none"
                  message="请确认本次启动将使用以下执行参数"
                />
                <div className="rounded-2xl border border-slate-200 bg-slate-50 p-3.5">
                  <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                    {summaryRows.map((item, idx) => (
                      <div
                        key={item.label}
                        className={`rounded-xl border border-slate-100 bg-white px-4 py-3 text-center ${
                          summaryRows.length % 2 === 1 && idx === summaryRows.length - 1 ? 'md:col-span-2' : ''
                        }`}
                      >
                        <div className="mb-1 text-xs text-slate-500">{item.label}</div>
                        <div className="text-sm font-semibold text-slate-900">{item.value}</div>
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            </div>
          )}

          {step === 2 && (
            <div
              className="mx-auto flex min-h-[240px] max-w-[560px] flex-col items-center justify-center gap-3 px-4 py-6 text-center"
              role="status"
              aria-live="polite"
            >
              <div
                className={`relative flex h-16 w-16 items-center justify-center rounded-full ${
                  checkPending || starting
                    ? 'bg-[#f2f2f7] text-[#007aff]'
                    : checkReady
                      ? 'bg-emerald-50 text-emerald-600'
                      : 'bg-red-50 text-red-600'
                }`}
                aria-hidden="true"
              >
                {checkPending || starting ? (
                  <>
                    <span className="absolute inset-0 rounded-full border border-[#007aff]/20 motion-safe:animate-ping" />
                    <LoaderCircle size={28} className="motion-safe:animate-spin" />
                  </>
                ) : checkReady ? (
                  <CheckCircle2
                    size={30}
                    className="motion-safe:animate-in motion-safe:zoom-in-75 duration-200"
                  />
                ) : (
                  <CircleAlert size={28} />
                )}
              </div>
              <h3 className="text-base font-bold text-slate-900">{checkTitle}</h3>
              {counts && (counts.warn > 0 || counts.error > 0) && (
                <div className="flex flex-wrap justify-center gap-x-4 gap-y-1 text-xs font-semibold">
                  {counts.warn > 0 && (
                    <span className="text-amber-700">{counts.warn} 项提示</span>
                  )}
                  {counts.error > 0 && (
                    <span className="text-red-700">{counts.error} 项阻断</span>
                  )}
                </div>
              )}
              {startupCheck.status === 'ready' && startupCheck.observeOnly && (
                <p className="text-sm text-slate-600">
                  启动后进入 <span className="font-semibold text-[#007aff]">观察态</span>，期间不会自动下单。
                </p>
              )}
            </div>
          )}
        </div>

        <div className={`flex flex-wrap gap-2 pt-3 ${step > 0 ? 'justify-center' : 'justify-end'}`}>
          <Button className="!rounded-full" disabled={starting} onClick={onCancel}>取消</Button>
          {step > 0 && (
            <Button
              className="!rounded-full"
              disabled={starting}
              onClick={() => {
                if (step === 2) onClearCheck();
                setStep(step - 1);
              }}
            >
              上一步
            </Button>
          )}
          {step === 2 ? (
            canRetry ? (
              <Button type="primary" className="!rounded-full" onClick={runStartupCheck}>
                重新检测
              </Button>
            ) : (
              <Button
                type="primary"
                className="!rounded-full"
                disabled={!checkReady}
                loading={starting}
                onClick={() => void onStart()}
              >
                启动模拟盘
              </Button>
            )
          ) : (
            <Button type="primary" className="!rounded-full" onClick={handleNext}>
              下一步
            </Button>
          )}
        </div>
      </div>
    </Modal>
  );
};

export default LiveTradeConfigWizard;
