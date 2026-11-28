import React from 'react';
import { RefreshCw, Wifi, WifiOff } from 'lucide-react';
import { QuantBotSurface, useQuantBotFrame } from '../../features/quantbot/components/QuantBotFrame';

/** 手机端 QuantBot：只要对话面，去掉桌面端顶部那排（提示词库/调研报告/AI-IDE/外链/重载）。 */
const ChatPage: React.FC = () => {
  const frame = useQuantBotFrame();

  return (
    <div className="flex h-full flex-col">
      <header className="flex h-12 shrink-0 items-center justify-between border-b border-[var(--m-line)] bg-white px-4">
        <span className="text-[14px] font-bold text-slate-800">QuantBot · DSH</span>
        <div className="flex items-center gap-2">
          <span
            className={`inline-flex items-center gap-1 text-[11px] font-semibold ${
              frame.connected ? 'text-emerald-600' : frame.timedOut ? 'text-rose-600' : 'text-slate-500'
            }`}
          >
            {frame.connected ? <Wifi size={12} /> : <WifiOff size={12} />}
            {frame.connected ? '已连接' : frame.timedOut ? '连接超时' : frame.loading ? '连接中' : '断开'}
          </span>
          <button
            type="button"
            aria-label="重新连接"
            onClick={frame.reload}
            className="m-hit w-9 justify-center rounded-lg border border-slate-200 text-slate-600"
          >
            <RefreshCw size={14} className={frame.loading ? 'animate-spin' : ''} />
          </button>
        </div>
      </header>
      <div className="min-h-0 flex-1">
        <QuantBotSurface frame={frame} className="h-full w-full" />
      </div>
    </div>
  );
};

export default ChatPage;
