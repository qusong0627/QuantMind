/** 提醒（哨兵持仓预警）：待处理 / 已忽略 / 全部，支持逐条忽略。 */

import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { ChevronLeft, RefreshCw } from 'lucide-react';
import { Card, Chip, EmptyState, ErrorState, SectionHeader, SkeletonBlock } from '../ui';
import { useDismissAlert, useHoldingAlerts } from '../api';
import { AlertRow } from '../AlertRow';
import { errText } from '../errors';

type StatusFilter = 'active' | 'dismissed' | 'all';

const AlertsPage: React.FC = () => {
  const navigate = useNavigate();
  const [status, setStatus] = useState<StatusFilter>('active');
  const q = useHoldingAlerts(status, 50);
  const dismiss = useDismissAlert();

  const counts = q.data?.counts ?? {};
  const items = q.data?.items ?? [];

  return (
    <div className="m-page">
      <div className="flex items-center justify-between gap-2 px-1">
        <button
          type="button"
          onClick={() => navigate('/home')}
          className="m-hit w-fit shrink-0 gap-0.5 rounded-full border border-slate-200 bg-white px-3 text-[12px] font-semibold text-slate-600"
        >
          <ChevronLeft size={14} /> 返回首页
        </button>
        <button
          type="button"
          aria-label="刷新"
          onClick={() => void q.refetch()}
          className="m-hit w-9 shrink-0 justify-center rounded-full border border-slate-200 bg-white text-slate-600"
        >
          <RefreshCw size={14} className={q.isFetching ? 'animate-spin' : ''} />
        </button>
      </div>

      <header className="px-1">
        <div className="text-[20px] font-black tracking-tight text-slate-900">提醒</div>
        <div className="mt-0.5 text-[11px] text-slate-500">
          哨兵持仓预警 · 60 秒刷新 · 只有提醒，不代表买卖建议
        </div>
      </header>

      <div className="m-scroll-x flex gap-2 px-1">
        <Chip active={status === 'active'} onClick={() => setStatus('active')}>
          待处理 {counts.active ?? 0}
        </Chip>
        <Chip active={status === 'dismissed'} onClick={() => setStatus('dismissed')}>
          已忽略 {counts.dismissed ?? 0}
        </Chip>
        <Chip active={status === 'all'} onClick={() => setStatus('all')}>
          全部 {counts.total ?? 0}
        </Chip>
      </div>

      <SectionHeader
        title={status === 'active' ? '待处理' : status === 'dismissed' ? '已忽略' : '全部'}
        extra={items.length ? `${items.length} 条` : ''}
      />
      <Card padded={false}>
        {q.isLoading ? (
          <div className="space-y-2 px-4 py-3">
            <SkeletonBlock h={40} />
            <SkeletonBlock h={40} />
            <SkeletonBlock h={40} />
          </div>
        ) : q.isError ? (
          <ErrorState message={errText(q.error)} onRetry={() => void q.refetch()} />
        ) : !items.length ? (
          <EmptyState
            title={status === 'active' ? '没有待处理的提醒' : '这里是空的'}
            hint={
              status === 'active'
                ? '持仓异动、打分翻转、风险事件出现时会在这里和 QQ 推送。'
                : '换个状态看看。'
            }
          />
        ) : (
          <div className="divide-y divide-slate-100 px-3.5">
            {items.map((a) => (
              <AlertRow
                key={a.id}
                alert={a}
                onDismiss={
                  a.status === 'active' && status !== 'dismissed'
                    ? () => dismiss.mutate(a.id)
                    : undefined
                }
                dismissing={dismiss.isPending && dismiss.variables === a.id}
              />
            ))}
          </div>
        )}
      </Card>

      {dismiss.isError ? (
        <div className="px-1 text-[11px] text-rose-600">{errText(dismiss.error)}</div>
      ) : null}

      <div className="px-1 text-[11px] leading-relaxed text-slate-500">
        提醒由哨兵服务按持仓与池票生成；「忽略」只把它从待处理里移走，记录保留。
      </div>
    </div>
  );
};

export default AlertsPage;
