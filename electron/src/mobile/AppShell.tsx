/** 移动端外壳：手机用底部 Tab（彩色图标），平板（≥768px）自动换成左侧竖栏。 */

import React from 'react';
import { NavLink, Outlet, useLocation, useNavigate } from 'react-router-dom';
import { clsx } from 'clsx';
import { Cpu, Home, MessageSquare, Newspaper, User } from 'lucide-react';
import { TABS, type TabId } from './moduleRegistry';
import { usePrefs, visibleTabIds } from './prefs';
import { MobileErrorBoundary } from './errorBoundary';
import { BackgroundTaskDock } from '../features/background-tasks/BackgroundTaskDock';

type IconComponent = React.ComponentType<{ size?: number | string; className?: string }>;

const ICONS: Record<TabId, IconComponent> = {
  home: Home,
  news: Newspaper,
  chat: MessageSquare,
  inference: Cpu,
  mine: User,
};

/** 每个 Tab 一个专属色，图标常亮，标签选中时才上色 */
const TAB_COLORS: Record<TabId, string> = {
  home: '#6366f1',
  news: '#0ea5e9',
  chat: '#8b5cf6',
  inference: '#f59e0b',
  mine: '#10b981',
};

const ROUTES: Record<TabId, string> = {
  home: '/home',
  news: '/news',
  chat: '/chat',
  inference: '/inference',
  mine: '/mine',
};

export const AppShell: React.FC = () => {
  const prefs = usePrefs();
  const navigate = useNavigate();
  const location = useLocation();
  const ids = visibleTabIds(prefs);
  const tabs = TABS.filter((t) => ids.includes(t.id));

  // 往下钻（/news → /news/:id）时回到顶部；返回上一层与切 Tab 保留原滚动位置
  const prevPath = React.useRef(location.pathname);
  React.useEffect(() => {
    const prev = prevPath.current;
    prevPath.current = location.pathname;
    const deeper = location.pathname.split('/').filter(Boolean).length > prev.split('/').filter(Boolean).length;
    if (deeper) {
      document.querySelector('.m-main')?.scrollTo({ top: 0, behavior: 'auto' });
    }
  }, [location.pathname]);

  const activeId = (Object.entries(ROUTES) as Array<[TabId, string]>).find(([, path]) =>
    location.pathname.startsWith(path),
  )?.[0];

  const chatIndex = tabs.findIndex((t) => t.id === 'chat');

  return (
    <div className="h-[100dvh] overflow-hidden bg-[var(--m-bg)] text-[var(--m-text)]">
      {/* 平板：左侧竖栏 */}
      <nav
        aria-label="主导航"
        className="fixed left-0 top-0 z-40 hidden h-full w-[var(--m-rail-w)] flex-col items-center gap-1 border-r border-[var(--m-line)] bg-[var(--m-card)] pt-6 md:flex"
      >
        <div className="mb-3 text-[10px] font-black uppercase tracking-widest text-slate-400">QM</div>
        {tabs.map((t) => {
          const Icon = ICONS[t.id];
          const active = activeId === t.id;
          return (
            <button
              key={t.id}
              type="button"
              onClick={() => navigate(ROUTES[t.id])}
              aria-current={active ? 'page' : undefined}
              className={clsx('flex w-full flex-col items-center gap-1 py-3 transition-colors', active ? '' : 'opacity-80')}
              style={{ color: active ? TAB_COLORS[t.id] : undefined }}
            >
              <span style={{ color: TAB_COLORS[t.id] }}>
                <Icon size={20} />
              </span>
              <span
                className={clsx('text-[10px] font-semibold', !active && 'text-slate-500')}
                style={active ? { color: TAB_COLORS[t.id] } : undefined}
              >
                {t.label}
              </span>
            </button>
          );
        })}
      </nav>

      <main className="m-main md:pl-[var(--m-rail-w)]">
        <MobileErrorBoundary>
          <Outlet />
        </MobileErrorBoundary>
      </main>

      {/* 手机：底部 Tab —— 用 grid 均分，中间圆钮按「第几个 / 总数」算百分比定位，
          不依赖 flex 的视觉补偿，所以不会被挤偏。 */}
      <nav
        aria-label="主导航"
        className="m-tabbar fixed inset-x-0 bottom-0 z-40 border-t border-[var(--m-line)] backdrop-blur md:hidden"
        style={{ paddingBlockEnd: 'var(--m-safe-b)' }}
      >
        <div className="relative">
          <ul
            className="grid h-[var(--m-tab-h)]"
            style={{ gridTemplateColumns: `repeat(${Math.max(tabs.length, 1)}, minmax(0, 1fr))` }}
          >
            {tabs.map((t) => {
              const Icon = ICONS[t.id];
              const active = activeId === t.id;
              return (
                <li key={t.id}>
                  <NavLink
                    to={ROUTES[t.id]}
                    className="flex h-full w-full flex-col items-center justify-end pb-1"
                    aria-current={active ? 'page' : undefined}
                  >
                    {!t.center ? (
                      <span
                        className="flex h-7 items-center justify-center"
                        style={{ color: TAB_COLORS[t.id], opacity: active ? 1 : 0.72 }}
                      >
                        <Icon size={21} />
                      </span>
                    ) : (
                      // 中间那颗圆钮由下面的浮层渲染，这里只占位保持标签对齐
                      <span className="h-7" aria-hidden />
                    )}
                    <span
                      className={clsx('text-[10px] font-semibold', !active && 'text-slate-500')}
                      style={active ? { color: TAB_COLORS[t.id] } : undefined}
                    >
                      {t.label}
                    </span>
                  </NavLink>
                </li>
              );
            })}
          </ul>

          {chatIndex >= 0 ? (
            <button
              type="button"
              onClick={() => navigate(ROUTES.chat)}
              aria-label="QuantBot"
              aria-current={activeId === 'chat' ? 'page' : undefined}
              className="absolute -top-3 flex h-12 w-12 -translate-x-1/2 items-center justify-center rounded-full text-white shadow-lg transition-transform active:scale-95"
              style={{
                left: `${((chatIndex + 0.5) / Math.max(tabs.length, 1)) * 100}%`,
                background:
                  activeId === 'chat'
                    ? 'linear-gradient(135deg,#6366f1,#8b5cf6)'
                    : 'linear-gradient(135deg,#818cf8,#a78bfa)',
              }}
            >
              <MessageSquare size={22} />
            </button>
          ) : null}
        </div>
      </nav>

      {/* 后台任务坞：手机上默认关闭，可在「我的 → 显示设置」里打开 */}
      {prefs.showTaskDock ? <BackgroundTaskDock enabled /> : null}
    </div>
  );
};

export default AppShell;
