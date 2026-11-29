/** 交易系统健康（模拟盘 / 实盘页共用）：桌面「系统健康」页签的体检结果。
 *  数据：GET /api/v1/desk/today?health=true&plan=false —— 10 项断言（数据/推理/桥/风控/账户…），
 *  不是服务器 CPU/内存。 */

import React from 'react';
import { useQuery } from '@tanstack/react-query';
import { HeartPulse, RefreshCw } from 'lucide-react';
import { Card, SkeletonBlock } from './ui';
import { apiClient } from '../services/api-client';

const LEVEL_TEXT: Record<string, string> = { ok: '正常', warn: '注意', fail: '异常' };
const LEVEL_DOT: Record<string, string> = {
  ok: '#10b981',
  warn: '#f59e0b',
  fail: '#e11d48',
};

export const TradingHealthCard: React.FC<{ market?: string }> = ({ market = 'CN' }) => {
  const q = useQuery({
    queryKey: ['m', 'desk-health', market],
    queryFn: async () => {
      const body = await apiClient.get<any>(
        '/api/v1/desk/today',
        { health: true, plan: false, market },
        { timeout: 25000 } as any,
      );
      const d = body?.data ?? body ?? {};
      return d.health ?? null;
    },
    refetchInterval: 60_000,
    staleTime: 30_000,
    retry: 1,
  });
  const health = q.data;
  const items: any[] = Array.isArray(health?.items) ? health.items : [];

  return (
    <Card
      title={
        <span className="inline-flex items-center gap-1.5">
          <HeartPulse size={13} className="text-rose-500" /> 系统健康
        </span>
      }
      extra={
        health ? (
          <span className="inline-flex items-center gap-2 text-[9.5px] font-bold">
            {(['ok', 'warn', 'fail'] as const).map((lv) => (
              <span key={lv} className="inline-flex items-center gap-1 text-slate-500">
                <span className="h-1.5 w-1.5 rounded-full" style={{ background: LEVEL_DOT[lv] }} />
                {health[lv] ?? 0} {LEVEL_TEXT[lv]}
              </span>
            ))}
          </span>
        ) : (
          ''
        )
      }
      padded={false}
    >
      {q.isLoading ? (
        <div className="space-y-2 px-4 py-3">
          <SkeletonBlock h={16} />
          <SkeletonBlock h={16} />
          <SkeletonBlock h={16} />
        </div>
      ) : q.isError ? (
        <div className="px-4 py-3 text-[11px] text-slate-500">
          健康体检暂不可用
          <button
            type="button"
            onClick={() => void q.refetch()}
            className="ml-2 inline-flex items-center gap-1 font-bold text-indigo-600"
          >
            <RefreshCw size={11} /> 重试
          </button>
        </div>
      ) : !items.length ? (
        <div className="px-4 py-3 text-[11px] text-slate-500">暂无体检结果（管线未运行或数据未就绪）。</div>
      ) : (
        <div className="divide-y divide-slate-50">
          {items.map((it) => {
            const level = String(it.level ?? '');
            return (
              <div key={String(it.id ?? it.name)} className="flex gap-2 px-3.5 py-2">
                <span
                  className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full"
                  style={{ background: LEVEL_DOT[level] ?? '#94a3b8' }}
                />
                <div className="min-w-0 flex-1">
                  <div className="flex items-baseline justify-between gap-2">
                    <span className="truncate text-[11px] font-semibold text-slate-700">
                      {it.name || it.id}
                    </span>
                    <span
                      className={`shrink-0 text-[9px] font-bold ${
                        level === 'fail'
                          ? 'text-rose-600'
                          : level === 'warn'
                            ? 'text-amber-600'
                            : 'text-emerald-600'
                      }`}
                    >
                      {LEVEL_TEXT[level] ?? level}
                    </span>
                  </div>
                  {it.detail ? (
                    <div className="mt-0.5 line-clamp-2 text-[9.5px] leading-relaxed text-slate-400">
                      {it.detail}
                    </div>
                  ) : null}
                  {level !== 'ok' && it.suggestion ? (
                    <div className="mt-0.5 line-clamp-2 text-[9px] leading-relaxed text-amber-600/90">
                      建议：{it.suggestion}
                    </div>
                  ) : null}
                </div>
              </div>
            );
          })}
        </div>
      )}
      <div className="flex items-center justify-between px-4 py-1.5 text-[8.5px] text-slate-400">
        <span className="truncate">{health?.source || '体检：数据 / 推理 / 桥 / 风控 / 账户'}</span>
        <button
          type="button"
          onClick={() => void q.refetch()}
          className="inline-flex shrink-0 items-center gap-1 active:text-indigo-600"
        >
          <RefreshCw size={9} className={q.isFetching ? 'animate-spin' : ''} /> 刷新
        </button>
      </div>
    </Card>
  );
};
