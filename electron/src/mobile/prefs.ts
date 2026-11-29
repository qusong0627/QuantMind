/** 移动端本地偏好（设备级）：模块开关、数据密度、刷新频率、省电选项。
 *  存 localStorage，带 schema 版本；不做后端存储——手机和桌面本来就该不一样。 */

import { useSyncExternalStore } from 'react';
import { HOME_BLOCKS, TABS, type HomeBlockId, type TabId } from './moduleRegistry';

export interface MobilePrefs {
  version: 1;
  tabs: Record<'home' | 'news' | 'inference', boolean>;
  homeBlocks: Record<HomeBlockId, boolean>;
  showAdmin: boolean;
  /** 实盘开启后是否仍显示模拟交易（实盘未开启时强制显示模拟盘） */
  showSimulation: boolean;
  /** 后台任务坞：手机上默认关闭（默认开着会挡内容） */
  showTaskDock: boolean;
  density: 'comfortable' | 'compact';
  theme: 'light' | 'dark' | 'system';
  refreshSec: 15 | 30 | 60 | 0;
  chartAnim: boolean;
  wifiImagesOnly: boolean;
}

const KEY = 'qm.mobile.prefs.v1';

const defaultTabs = (): MobilePrefs['tabs'] => ({
  home: true,
  news: true,
  inference: true,
});

const defaultBlocks = (): Record<HomeBlockId, boolean> =>
  HOME_BLOCKS.reduce(
    (acc, b) => ({ ...acc, [b.id]: b.defaultOn }),
    {} as Record<HomeBlockId, boolean>,
  );

export const DEFAULT_PREFS: MobilePrefs = {
  version: 1,
  tabs: defaultTabs(),
  homeBlocks: defaultBlocks(),
  showAdmin: true,
  showSimulation: true,
  showTaskDock: false,
  density: 'comfortable',
  theme: 'system',
  refreshSec: 30,
  chartAnim: true,
  wifiImagesOnly: false,
};

function normalize(raw: unknown): MobilePrefs {
  if (!raw || typeof raw !== 'object') return DEFAULT_PREFS;
  const r = raw as Partial<MobilePrefs> & { version?: number };
  if (r.version !== 1) return DEFAULT_PREFS;
  return {
    ...DEFAULT_PREFS,
    ...r,
    tabs: { ...defaultTabs(), ...(r.tabs ?? {}) },
    homeBlocks: { ...defaultBlocks(), ...(r.homeBlocks ?? {}) },
    density: r.density === 'compact' ? 'compact' : 'comfortable',
    theme: r.theme === 'dark' || r.theme === 'light' ? r.theme : 'system',
    refreshSec: [0, 15, 30, 60].includes(Number(r.refreshSec))
      ? (Number(r.refreshSec) as MobilePrefs['refreshSec'])
      : 30,
    chartAnim: r.chartAnim !== false,
    wifiImagesOnly: r.wifiImagesOnly === true,
    showAdmin: r.showAdmin !== false,
    showSimulation: r.showSimulation !== false,
  };
}

function read(): MobilePrefs {
  try {
    const raw = localStorage.getItem(KEY);
    if (!raw) return DEFAULT_PREFS;
    return normalize(JSON.parse(raw));
  } catch {
    return DEFAULT_PREFS;
  }
}

let current: MobilePrefs = read();
const listeners = new Set<() => void>();

function emit() {
  listeners.forEach((fn) => fn());
}

export function getPrefs(): MobilePrefs {
  return current;
}

export function setPrefs(patch: Partial<MobilePrefs>): void {
  current = normalize({ ...current, ...patch });
  try {
    localStorage.setItem(KEY, JSON.stringify(current));
  } catch {
    /* 隐私模式下写不进去：本次会话内仍然生效 */
  }
  emit();
}

export function resetPrefs(): void {
  setPrefs(DEFAULT_PREFS);
}

/** 订阅式读取：任何组件改了偏好，所有用到的地方一起更新 */
export function usePrefs(): MobilePrefs {
  return useSyncExternalStore(
    (fn) => {
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
    () => current,
    () => current,
  );
}

/** 当前应显示的 Tab（保持注册表顺序，固定项始终在） */
export function visibleTabIds(prefs: MobilePrefs): TabId[] {
  return TABS.filter((t) => t.fixed || prefs.tabs[t.id as 'home' | 'news' | 'inference'] !== false).map(
    (t) => t.id,
  );
}

/** 把 density 写到 <html data-density>，让 tokens.css 生效 */
export function applyDensity(prefs: MobilePrefs): void {
  if (typeof document === 'undefined') return;
  document.documentElement.dataset.density = prefs.density;
}

/** 解析最终主题：system 跟随系统 */
export function resolveTheme(prefs: MobilePrefs): 'light' | 'dark' {
  if (prefs.theme === 'dark' || prefs.theme === 'light') return prefs.theme;
  try {
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  } catch {
    return 'light';
  }
}

/** 把主题写到 <html data-theme> + color-scheme（让原生控件跟着变） */
export function applyTheme(prefs: MobilePrefs): void {
  if (typeof document === 'undefined') return;
  const theme = resolveTheme(prefs);
  document.documentElement.dataset.theme = theme;
  document.documentElement.style.colorScheme = theme;
}
