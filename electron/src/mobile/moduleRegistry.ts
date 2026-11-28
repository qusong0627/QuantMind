/** 移动端模块注册表 —— Tab / 首页区块 / 后台入口的唯一事实源。
 *  加一个模块 = 这里加一条 + pages 下加一个文件，Tab、设置页、路由三处自动生效。 */

export type TabId = 'home' | 'news' | 'chat' | 'inference' | 'mine';
/** 可开关的首页区块（快捷入口是核心导航，常驻，不在此列） */
export type HomeBlockId = 'index' | 'stage' | 'holding' | 'signal' | 'timing' | 'alert';

export interface TabDef {
  id: TabId;
  label: string;
  /** 固定不可关闭（chat 在正中，mine 是设置入口） */
  fixed: boolean;
  defaultOn: boolean;
  /** 位于底部导航正中 */
  center?: boolean;
}

export const TABS: TabDef[] = [
  { id: 'home', label: '首页', fixed: false, defaultOn: true },
  { id: 'news', label: '资讯', fixed: false, defaultOn: true },
  { id: 'chat', label: 'QB', fixed: true, defaultOn: true, center: true },
  { id: 'inference', label: '推理', fixed: false, defaultOn: true },
  { id: 'mine', label: '我的', fixed: true, defaultOn: true },
];

export interface HomeBlockDef {
  id: HomeBlockId;
  label: string;
  defaultOn: boolean;
  /** 依赖未接通时置 false，设置页会显示为「待接入」 */
  ready: boolean;
}

export const HOME_BLOCKS: HomeBlockDef[] = [
  { id: 'index', label: '大盘与广度', defaultOn: true, ready: true },
  { id: 'stage', label: '市场阶段·情绪', defaultOn: true, ready: true },
  { id: 'timing', label: '机构择时', defaultOn: true, ready: true },
  { id: 'signal', label: '今日信号', defaultOn: true, ready: true },
  { id: 'holding', label: '模拟持仓', defaultOn: true, ready: true },
  { id: 'alert', label: '提醒', defaultOn: true, ready: true },
];

export function tabLabel(id: TabId): string {
  return TABS.find((t) => t.id === id)?.label ?? id;
}
