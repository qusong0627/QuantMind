import React from 'react';
import {
  ExternalLink,
  Maximize2,
  Minimize2,
  RefreshCw,
  Sparkles,
  Wifi,
  WifiOff,
} from 'lucide-react';
import { QuantBotSurface, useQuantBotFrame } from '../../features/quantbot/components/QuantBotFrame';

/** dsh 欢迎页把输入框居中，下半屏天然空白；用可复制的快捷指令填住。
 *  点进 iframe（输入框获得焦点）后自动隐藏，不挡后续对话。 */
const QUICK_PROMPTS = ['今天大盘怎么样？', '我的持仓有哪些风险？', '帮我写一个动量选股策略', '跑一下昨天策略的回测'];

/** 手机端 QuantBot：只要对话面，去掉桌面端顶部那排（提示词库/调研报告/AI-IDE/外链/重载）。
 *  侧栏默认折叠由同源引导页 `/qm-collapse.html` 写进 dsh 自己的 localStorage——
 *  **不裁切/偏移 iframe**（偏移会让 iOS 输入框命中测试失效、弹不出键盘）。 */
const ChatPage: React.FC = () => {
  const frame = useQuantBotFrame({ mobileBootstrap: true });
  const boxRef = React.useRef<HTMLDivElement | null>(null);
  const [full, setFull] = React.useState(false);
  const [showHint, setShowHint] = React.useState(true);
  const [copied, setCopied] = React.useState('');

  React.useEffect(() => {
    const onChange = () => setFull(Boolean(document.fullscreenElement));
    document.addEventListener('fullscreenchange', onChange);
    return () => document.removeEventListener('fullscreenchange', onChange);
  }, []);

  // 用户点进 iframe（输入框聚焦）→ 窗口失焦：把欢迎提示收掉，避免挡住对话
  React.useEffect(() => {
    const onBlur = () => setShowHint(false);
    window.addEventListener('blur', onBlur);
    return () => window.removeEventListener('blur', onBlur);
  }, []);

  const toggleFullscreen = () => {
    if (document.fullscreenElement) {
      void document.exitFullscreen().catch(() => undefined);
      return;
    }
    const el = boxRef.current;
    if (!el) return;
    void el.requestFullscreen?.().catch(() => undefined);
  };

  const copyPrompt = (text: string) => {
    const done = () => {
      setCopied(text);
      window.setTimeout(() => setCopied(''), 4000);
    };
    if (navigator.clipboard?.writeText) {
      void navigator.clipboard.writeText(text).then(done).catch(done);
    } else {
      done();
    }
  };

  return (
    <div
      ref={boxRef}
      className="flex h-full min-h-0 flex-col bg-white [overscroll-behavior:contain]"
    >
      <header className="flex h-11 shrink-0 items-center justify-between gap-2 border-b border-[var(--m-line)] bg-white px-3 pt-[var(--m-safe-t,0px)]">
        <div className="flex min-w-0 items-center gap-2">
          <span className="grid h-6 w-6 shrink-0 place-items-center rounded-lg bg-gradient-to-br from-indigo-500 to-violet-500 text-white">
            <Sparkles size={13} />
          </span>
          <div className="min-w-0">
            <div className="truncate text-[13px] font-black leading-tight text-slate-800">
              Quant总管家bot
            </div>
            <div className="truncate text-[9px] leading-tight text-slate-400">
              QuantBot · AI 对话 · 因子 / 回测 / 数据
            </div>
          </div>
          <span
            className={`ml-1 inline-flex shrink-0 items-center gap-1 rounded-full px-1.5 py-0.5 text-[9px] font-bold ${
              frame.connected
                ? 'bg-emerald-50 text-emerald-600'
                : frame.timedOut
                  ? 'bg-rose-50 text-rose-600'
                  : 'bg-slate-100 text-slate-500'
            }`}
          >
            {frame.connected ? <Wifi size={9} /> : <WifiOff size={9} />}
            {frame.connected ? '已连接' : frame.timedOut ? '超时' : frame.loading ? '连接中' : '断开'}
          </span>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          <button
            type="button"
            aria-label={full ? '退出全屏' : '全屏对话'}
            onClick={toggleFullscreen}
            className="m-hit w-8 justify-center rounded-lg border border-slate-200 text-slate-600"
          >
            {full ? <Minimize2 size={13} /> : <Maximize2 size={13} />}
          </button>
          <button
            type="button"
            aria-label="重新连接"
            onClick={frame.reload}
            className="m-hit w-8 justify-center rounded-lg border border-slate-200 text-slate-600"
          >
            <RefreshCw size={13} className={frame.loading ? 'animate-spin' : ''} />
          </button>
          <a
            href={frame.embedUrl.replace('/qm-collapse.html', '/')}
            target="_blank"
            rel="noreferrer"
            aria-label="在浏览器打开"
            title="在浏览器打开"
            className="m-hit w-8 justify-center rounded-lg border border-slate-200 text-slate-600"
          >
            <ExternalLink size={13} />
          </a>
        </div>
      </header>
      <div className="relative min-h-0 flex-1 overflow-hidden">
        <QuantBotSurface
          frame={frame}
          sandbox={false}
          className="relative h-full w-full overflow-hidden bg-white"
        />
        {showHint ? (
          <div className="pointer-events-none absolute inset-x-0 bottom-0 z-10 flex flex-col items-center gap-1.5 bg-gradient-to-t from-white via-white/95 to-transparent px-4 pb-4 pt-10">
            <div className="text-[8.5px] font-black uppercase tracking-[0.22em] text-slate-300">
              Quick Start
            </div>
            <div className="flex flex-wrap justify-center gap-1.5">
              {QUICK_PROMPTS.map((p) => (
                <button
                  key={p}
                  type="button"
                  onClick={() => copyPrompt(p)}
                  className="pointer-events-auto rounded-full border border-slate-200 bg-white px-2.5 py-1 text-[10.5px] font-semibold text-slate-600 shadow-sm active:bg-slate-50"
                >
                  {p}
                </button>
              ))}
            </div>
            <div className="max-w-full truncate text-[9px] text-slate-400">
              {copied ? `已复制「${copied}」，粘贴到上方输入框发送` : '点一句复制，粘贴到上方输入框发送'}
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
};

export default ChatPage;
