import React, { useCallback, useEffect, useRef, useState } from 'react';
import { clsx } from 'clsx';
import { ChevronLeft, ChevronRight, Database } from 'lucide-react';
import type { QuantDBTrainingSource } from '../../features/admin/types';

interface Props {
  sources: QuantDBTrainingSource[];
  value: string;
  loading?: boolean;
  onChange: (id: string) => void;
  onManage?: () => void;
}

/**
 * 模型训练数据源卡片（L1 / L1+L2 / 动态因子库 / ETF 因子 …）。
 * 点击即切换 factorSource，上层已有的 factorSource effect 会自动刷新
 * 特征清单、覆盖日期与目录版本，无需额外逻辑。
 *
 * 数据源数量会持续增加（ETF 因子等），一行放不下时用左右箭头翻页，
 * 不再把所有卡片压成三等分。
 */
export const TrainingDataSourceCards: React.FC<Props> = ({
  sources,
  value,
  loading = false,
  onChange,
  onManage,
}) => {
  const trackRef = useRef<HTMLDivElement | null>(null);
  const [overflow, setOverflow] = useState({ left: false, right: false });
  // 一页固定 N 张（窄屏降级为 2 / 1 张，避免卡片被压扁）
  const [pageSize, setPageSize] = useState(3);

  const syncOverflow = useCallback(() => {
    const el = trackRef.current;
    if (!el) {
      setOverflow({ left: false, right: false });
      return;
    }
    const width = el.clientWidth;
    setPageSize(width < 640 ? 1 : width < 1000 ? 2 : 3);
    const maxScroll = el.scrollWidth - el.clientWidth;
    setOverflow({
      left: el.scrollLeft > 4,
      right: maxScroll > 4 && el.scrollLeft < maxScroll - 4,
    });
  }, []);

  useEffect(() => {
    syncOverflow();
    const el = trackRef.current;
    if (!el) return undefined;
    el.addEventListener('scroll', syncOverflow, { passive: true });
    const observer = new ResizeObserver(syncOverflow);
    observer.observe(el);
    return () => {
      el.removeEventListener('scroll', syncOverflow);
      observer.disconnect();
    };
  }, [syncOverflow, sources.length, loading]);

  const scrollByPage = (direction: -1 | 1) => {
    const el = trackRef.current;
    if (!el) return;
    // 固定一页 N 张：按「卡片宽 + 间距」精确翻页，避免停在半张卡上
    const card = el.querySelector<HTMLElement>('[data-source-card]');
    const gap = 12; // 与 gap-3 一致
    const cardWidth = card ? card.getBoundingClientRect().width : el.clientWidth / pageSize;
    el.scrollBy({ left: direction * pageSize * (cardWidth + gap), behavior: 'smooth' });
  };

  const cardStyle: React.CSSProperties = {
    flexBasis: `calc((100% - ${(pageSize - 1) * 12}px) / ${pageSize})`,
    maxWidth: `calc((100% - ${(pageSize - 1) * 12}px) / ${pageSize})`,
  };

  if (loading && sources.length === 0) {
    return (
      <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
        {[0, 1, 2].map((i) => (
          <div key={i} className="rounded-2xl border border-slate-200 bg-slate-50 p-4 animate-pulse min-h-[118px]" />
        ))}
      </div>
    );
  }

  return (
    <div>
      <div className="flex items-center gap-2 mb-2.5">
        <Database size={15} className="text-[#007aff]" />
        <span className="text-sm font-bold text-slate-800">因子数据源</span>
        <span className="text-[11px] text-slate-400">决定可用因子清单、覆盖起点与默认勾选</span>
        {(overflow.left || overflow.right) && (
          <span className="ml-auto flex items-center gap-1">
            <button
              type="button"
              aria-label="上一页数据源"
              disabled={!overflow.left}
              onClick={() => scrollByPage(-1)}
              className={clsx(
                'flex h-6 w-6 items-center justify-center rounded-full border transition',
                overflow.left
                  ? 'border-slate-200 bg-white text-slate-600 hover:border-[#007aff]/40 hover:text-[#007aff] shadow-sm'
                  : 'border-slate-100 bg-slate-50 text-slate-300 cursor-not-allowed',
              )}
            >
              <ChevronLeft size={14} />
            </button>
            <button
              type="button"
              aria-label="下一页数据源"
              disabled={!overflow.right}
              onClick={() => scrollByPage(1)}
              className={clsx(
                'flex h-6 w-6 items-center justify-center rounded-full border transition',
                overflow.right
                  ? 'border-slate-200 bg-white text-slate-600 hover:border-[#007aff]/40 hover:text-[#007aff] shadow-sm'
                  : 'border-slate-100 bg-slate-50 text-slate-300 cursor-not-allowed',
              )}
            >
              <ChevronRight size={14} />
            </button>
          </span>
        )}
      </div>
      <div
        ref={trackRef}
        className="flex gap-3 overflow-x-auto scroll-smooth pb-1 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
      >
        {sources.map((item) => {
          const active = item.id === value;
          const selectable = item.trainable;
          const versionShort = item.catalog_version ? item.catalog_version.slice(0, 8) : null;
          return (
            <button
              key={item.id}
              data-source-card
              type="button"
              disabled={!selectable}
              onClick={() => onChange(item.id)}
              style={cardStyle}
              className={clsx(
                'text-left rounded-2xl border p-4 transition-all min-h-[118px] flex flex-col gap-1 shrink-0 grow-0',
                active
                  ? 'border-[#007aff]/40 ring-2 ring-[#007aff]/10 bg-gradient-to-br from-[#fffdfa] via-white to-[#f2f7ff] shadow-sm'
                  : 'border-slate-200 bg-white hover:border-[#007aff]/30 hover:shadow-sm',
                !selectable && 'opacity-70 cursor-not-allowed hover:border-slate-200 hover:shadow-none',
              )}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-bold text-slate-800">{item.name}</span>
                <span className="flex items-center gap-1.5 shrink-0">
                  {item.default && (
                    <span className="px-1.5 py-0.5 rounded-md bg-slate-100 text-slate-500 text-[10px] font-bold">默认</span>
                  )}
                  {active ? (
                    <span className="px-1.5 py-0.5 rounded-md bg-[#f2f2f7] text-[#007aff] text-[10px] font-bold">当前</span>
                  ) : selectable ? null : (
                    <span className="px-1.5 py-0.5 rounded-md bg-amber-100 text-amber-700 text-[10px] font-bold">不可用</span>
                  )}
                  {active && item.published && (
                    <span className="px-1.5 py-0.5 rounded-md bg-[#f2f2f7] border border-slate-200/70 text-[#007aff] text-[10px] font-bold">
                      平台默认
                    </span>
                  )}
                </span>
              </div>
              {item.min_date && item.max_date ? (
                <div className="text-[11px] text-slate-500">
                  覆盖：<span className="font-mono text-slate-700">{item.min_date} ~ {item.max_date}</span>
                </div>
              ) : (
                <div className="text-[11px] text-slate-400">覆盖：--</div>
              )}
              <div className="text-[11px] text-slate-500">
                目录因子 <span className="font-mono font-bold text-slate-700">{item.feature_count ?? 0}</span> 个
                · 默认勾选 <span className="font-mono font-bold text-slate-700">{item.default_selected_count ?? 0}</span> 个
              </div>
              <div className="text-[11px] text-slate-400 truncate">
                {versionShort ? (
                  <>版本 <span className="font-mono">{versionShort}…</span></>
                ) : (
                  <span className="text-amber-600">{item.reason || '尚未发布因子目录'}</span>
                )}
              </div>
              {!selectable && item.reason && versionShort && (
                <div className="text-[11px] text-amber-600 truncate">{item.reason}</div>
              )}
            </button>
          );
        })}
      </div>
      <div className="mt-2 text-[11px] text-slate-400">
        切换数据源后特征清单与覆盖日期将刷新
        {onManage && (
          <>
            {' · '}
            <button type="button" onClick={onManage} className="text-[#007aff] hover:underline font-medium">
              前往数据发布管理 →
            </button>
          </>
        )}
      </div>
    </div>
  );
};
