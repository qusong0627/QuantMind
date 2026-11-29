import React, { Suspense, lazy } from 'react';
import { HashRouter, Navigate, Outlet, Route, Routes, useLocation } from 'react-router-dom';
import AppShell from './AppShell';
import { hasToken } from './auth';

const HomePage = lazy(() => import('./pages/HomePage'));
const NewsPage = lazy(() => import('./pages/NewsPage'));
const NewsSubscriptionsPage = lazy(() => import('./pages/NewsSubscriptionsPage'));
const NewsDetailPage = lazy(() => import('./pages/NewsDetailPage'));
const ChatPage = lazy(() => import('./pages/ChatPage'));
const InferencePage = lazy(() => import('./pages/InferencePage'));
const ModelListPage = lazy(() => import('./pages/ModelListPage'));
const ModelDetailPage = lazy(() => import('./pages/ModelDetailPage'));
const ModelHubPage = lazy(() => import('./pages/ModelHubPage'));
const MinePage = lazy(() => import('./pages/MinePage'));
const DisplaySettingsPage = lazy(() => import('./pages/DisplaySettingsPage'));
const SyncPage = lazy(() => import('./pages/SyncPage'));
const SimAccountPage = lazy(() => import('./pages/SimAccountPage'));
const AlertsPage = lazy(() => import('./pages/AlertsPage'));
const AdminHomePage = lazy(() => import('./pages/AdminHomePage'));
const MarketPage = lazy(() => import('./pages/MarketPage'));
const AlphaMiningPage = lazy(() => import('./pages/AlphaMiningPage'));
const LiveAccountPage = lazy(() => import('./pages/LiveAccountPage'));
const AgentArenaPage = lazy(() => import('./pages/AgentArenaPage'));
const LoginPage = lazy(() => import('./pages/LoginPage'));

const PageFallback: React.FC = () => (
  <div className="m-page" aria-busy="true">
    <div className="m-card h-24 animate-pulse" />
    <div className="m-card h-40 animate-pulse" />
  </div>
);

/** 没登录就整屏跳登录页，记住来路；登录页本身不带 AppShell（无底部 Tab） */
const RequireAuth: React.FC = () => {
  const location = useLocation();
  if (!hasToken()) {
    return <Navigate to="/login" replace state={{ from: location.pathname }} />;
  }
  return <Outlet />;
};

/** 手机端路由：Hash 路由，部署不需要额外 nginx rewrite（和主站一致）。 */
export const MobileRouter: React.FC = () => (
  <HashRouter>
    <Suspense fallback={<PageFallback />}>
      <Routes>
        <Route path="/login" element={<LoginPage />} />
        <Route element={<RequireAuth />}>
          <Route element={<AppShell />}>
            <Route index element={<Navigate to="/home" replace />} />
            <Route path="/home" element={<HomePage />} />
            <Route path="/news" element={<NewsPage />} />
            <Route path="/news/subscriptions" element={<NewsSubscriptionsPage />} />
            <Route path="/news/:id" element={<NewsDetailPage />} />
            <Route path="/chat" element={<ChatPage />} />
            <Route path="/inference" element={<InferencePage />} />
            <Route path="/inference/models" element={<ModelListPage />} />
            <Route path="/inference/models/:id" element={<ModelDetailPage />} />
            {/* 模型广场：手机「我的」入口；/model-hub 同时兼容用户分享的 hash 链接 */}
            <Route path="/model-hub" element={<ModelHubPage />} />
            <Route path="/mine/model-hub" element={<ModelHubPage />} />
            <Route path="/mine" element={<MinePage />} />
            <Route path="/mine/settings" element={<DisplaySettingsPage />} />
            <Route path="/mine/sync" element={<SyncPage />} />
            <Route path="/mine/sim" element={<SimAccountPage />} />
            <Route path="/mine/live" element={<LiveAccountPage />} />
            <Route path="/alerts" element={<AlertsPage />} />
            <Route path="/market" element={<MarketPage />} />
            <Route path="/mine/alpha" element={<AlphaMiningPage />} />
            <Route path="/mine/agents" element={<AgentArenaPage />} />
            <Route path="/mine/admin" element={<AdminHomePage />} />
            <Route path="*" element={<Navigate to="/home" replace />} />
          </Route>
        </Route>
      </Routes>
    </Suspense>
  </HashRouter>
);

export default MobileRouter;
