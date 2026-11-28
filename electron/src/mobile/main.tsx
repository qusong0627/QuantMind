import React, { StrictMode } from 'react';
import ReactDOM from 'react-dom/client';
import { QueryProvider } from '../providers/QueryProvider';
import { MobileErrorBoundary } from './errorBoundary';
import { MobileRouter } from './router';
import { applyDensity, applyTheme, usePrefs } from './prefs';

import '../styles/global.css';
import './tokens.css';

/** 把「数据密度 / 主题」偏好同步到 <html>，tokens.css 据此切换 */
const PrefsSync: React.FC = () => {
  const prefs = usePrefs();
  applyDensity(prefs);
  applyTheme(prefs);

  React.useEffect(() => {
    if (prefs.theme !== 'system') return;
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = () => applyTheme(prefs);
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, [prefs.theme, prefs]);

  return null;
};

const root = document.getElementById('root');
if (root) {
  ReactDOM.createRoot(root).render(
    <StrictMode>
      <MobileErrorBoundary title="应用启动失败">
        <QueryProvider>
          <PrefsSync />
          <MobileRouter />
        </QueryProvider>
      </MobileErrorBoundary>
    </StrictMode>,
  );
}

// PWA：只接管 /mobile.html 这一个页面（scope 写死），不影响同源的桌面端
// updateViaCache:'none' + 主动 update()：发版后下一次打开即拉新 SW，不再被 HTTP 缓存挡住
if ('serviceWorker' in navigator && import.meta.env.PROD) {
  window.addEventListener('load', () => {
    navigator.serviceWorker
      .register('/sw-mobile.js', { scope: '/mobile.html', updateViaCache: 'none' })
      .then((reg) => {
        void reg.update().catch(() => undefined);
      })
      .catch(() => undefined);
  });
}
