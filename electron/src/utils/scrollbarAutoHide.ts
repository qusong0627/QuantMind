/**
 * 全局滚动条自动隐藏：
 * 滚动时给当前滚动容器添加 .qm-scroll-active 显示滑块，
 * 停止滚动 3 秒后移除该类，由全局 CSS 隐藏滑块。
 */
const HIDE_DELAY = 3000;
const timers = new WeakMap<Element, number>();
let installed = false;

function resolveScroller(target: EventTarget | null): Element | null {
    if (target instanceof Element) return target;
    return document.scrollingElement || document.documentElement;
}

function activate(target: EventTarget | null) {
    const el = resolveScroller(target);
    if (!el) return;
    el.classList.add('qm-scroll-active');
    const prev = timers.get(el);
    if (prev !== undefined) window.clearTimeout(prev);
    const timer = window.setTimeout(() => {
        el.classList.remove('qm-scroll-active');
        timers.delete(el);
    }, HIDE_DELAY);
    timers.set(el, timer);
}

export function installScrollbarAutoHide() {
    if (installed || typeof document === 'undefined') return;
    installed = true;
    // scroll 事件不冒泡，需在捕获阶段监听页面内所有滚动容器
    document.addEventListener('scroll', (event) => activate(event.target), {
        capture: true,
        passive: true,
    });
}
