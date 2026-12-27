/**
 * 全局滚动条显隐控制：
 * - 纵向：滚动时给当前滚动容器添加 .qm-scroll-active 显示滑块，
 *   停止滚动 3 秒后移除该类，由全局 CSS 自动隐藏滑块。
 * - 横向：自动检测存在横向溢出的滚动容器并常驻 .qm-scroll-x，
 *   使其横向滚动条始终保持显示（不随自动隐藏消失）。
 */
const HIDE_DELAY = 3000;
const ACTIVE_CLASS = 'qm-scroll-active';
const HSCROLL_CLASS = 'qm-scroll-x';
const timers = new WeakMap<Element, number>();
let installed = false;
let scanTimer: number | undefined;

function resolveScroller(target: EventTarget | null): Element | null {
    if (target instanceof Element) return target;
    return document.scrollingElement || document.documentElement;
}

function activate(target: EventTarget | null) {
    const el = resolveScroller(target);
    if (!el) return;
    el.classList.add(ACTIVE_CLASS);
    const prev = timers.get(el);
    if (prev !== undefined) window.clearTimeout(prev);
    const timer = window.setTimeout(() => {
        el.classList.remove(ACTIVE_CLASS);
        timers.delete(el);
        // 隐藏纵向滑块的同时，确保该容器的横向常显标记就位（若存在横向溢出）
        if (el instanceof HTMLElement) syncHorizontalClass(el);
    }, HIDE_DELAY);
    timers.set(el, timer);
}

function isHorizontalScrollable(el: HTMLElement): boolean {
    const overflowX = window.getComputedStyle(el).overflowX;
    if (overflowX !== 'auto' && overflowX !== 'scroll' && overflowX !== 'overlay') return false;
    return el.scrollWidth > el.clientWidth + 1;
}

function syncHorizontalClass(el: HTMLElement) {
    const hasX = isHorizontalScrollable(el);
    const marked = el.classList.contains(HSCROLL_CLASS);
    if (hasX && !marked) el.classList.add(HSCROLL_CLASS);
    else if (!hasX && marked) el.classList.remove(HSCROLL_CLASS);
}

function syncAllHorizontalClasses() {
    // 先清理已不再横向溢出的容器
    document.querySelectorAll<HTMLElement>(`.${HSCROLL_CLASS}`).forEach((el) => {
        if (!isHorizontalScrollable(el)) el.classList.remove(HSCROLL_CLASS);
    });
    // 再为存在横向溢出的滚动容器补标记（仅对疑似可滚动元素读取计算样式）
    const all = document.querySelectorAll<HTMLElement>('body *');
    for (const el of all) {
        if (el.classList.contains(HSCROLL_CLASS)) continue;
        if (el.scrollWidth > el.clientWidth + 1) syncHorizontalClass(el);
    }
    const root = document.scrollingElement;
    if (root instanceof HTMLElement) syncHorizontalClass(root);
}

function scheduleHorizontalSync(delay = 200) {
    if (scanTimer !== undefined) return;
    scanTimer = window.setTimeout(() => {
        scanTimer = undefined;
        syncAllHorizontalClasses();
    }, delay);
}

function installHorizontalScrollWatcher() {
    syncAllHorizontalClasses();
    window.setTimeout(() => scheduleHorizontalSync(0), 600);
    window.setTimeout(() => scheduleHorizontalSync(0), 2000);
    // 页面内容异步渲染/切换时增量同步
    if (document.body) {
        const observer = new MutationObserver(() => scheduleHorizontalSync());
        observer.observe(document.body, { childList: true, subtree: true });
    }
    window.addEventListener('resize', () => scheduleHorizontalSync(), { passive: true });
}

export function installScrollbarAutoHide() {
    if (installed || typeof document === 'undefined') return;
    installed = true;
    // scroll 事件不冒泡，需在捕获阶段监听页面内所有滚动容器
    document.addEventListener('scroll', (event) => activate(event.target), {
        capture: true,
        passive: true,
    });
    installHorizontalScrollWatcher();
}
