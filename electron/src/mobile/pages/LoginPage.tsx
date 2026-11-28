import React, { useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { login } from '../auth';
import { errText } from '../errors';

/** 手机端登录：整屏白底，不带主站那层渐变背景，也不带底部 Tab。 */
const LoginPage: React.FC = () => {
  const navigate = useNavigate();
  const location = useLocation();
  const from = (location.state as { from?: string } | null)?.from || '/home';

  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [tenant, setTenant] = useState('');
  const [showTenant, setShowTenant] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (loading) return;
    if (!username.trim() || !password) {
      setError('请输入用户名和密码');
      return;
    }
    setLoading(true);
    setError('');
    try {
      await login(username, password, tenant);
      navigate(from, { replace: true });
    } catch (err) {
      setError(errText(err) || '登录失败');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div
      className="flex min-h-[100dvh] flex-col bg-white"
      style={{ paddingBlockStart: 'calc(24px + var(--m-safe-t))', paddingBlockEnd: 'calc(24px + var(--m-safe-b))' }}
    >
      <form onSubmit={submit} className="mx-auto flex w-full max-w-[420px] flex-1 flex-col px-6">
        <div className="pt-10">
          <div className="flex h-12 w-12 items-center justify-center rounded-2xl bg-indigo-600 text-[18px] font-black text-white">
            QM
          </div>
          <h1 className="mt-5 text-[26px] font-black tracking-tight text-slate-900">QuantMind</h1>
          <p className="mt-1 text-[13px] text-slate-500">手机版 · 登录后查看行情、推理与资讯</p>
        </div>

        <div className="mt-10 space-y-4">
          <label className="block">
            <span className="text-[12px] font-semibold text-slate-600">用户名 / 邮箱</span>
            <input
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              autoComplete="username"
              autoCapitalize="none"
              enterKeyHint="next"
              className="mt-1.5 h-12 w-full rounded-xl border border-slate-200 bg-white px-3 text-[16px] text-slate-900 outline-none transition-colors focus:border-indigo-400"
              placeholder="请输入用户名"
            />
          </label>

          <label className="block">
            <span className="text-[12px] font-semibold text-slate-600">密码</span>
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete="current-password"
              enterKeyHint="go"
              className="mt-1.5 h-12 w-full rounded-xl border border-slate-200 bg-white px-3 text-[16px] text-slate-900 outline-none transition-colors focus:border-indigo-400"
              placeholder="请输入密码"
            />
          </label>

          <button
            type="button"
            onClick={() => setShowTenant((v) => !v)}
            className="text-[12px] font-semibold text-slate-500"
          >
            {showTenant ? '− 收起租户设置' : '+ 租户（默认 default）'}
          </button>
          {showTenant ? (
            <label className="block">
              <span className="text-[12px] font-semibold text-slate-600">租户 ID</span>
              <input
                value={tenant}
                onChange={(e) => setTenant(e.target.value)}
                autoCapitalize="none"
                className="mt-1.5 h-12 w-full rounded-xl border border-slate-200 bg-white px-3 text-[16px] text-slate-900 outline-none transition-colors focus:border-indigo-400"
                placeholder="default"
              />
            </label>
          ) : null}

          {error ? (
            <div className="rounded-xl bg-rose-50 px-3 py-2 text-[12px] leading-relaxed text-rose-600">{error}</div>
          ) : null}

          <button
            type="submit"
            disabled={loading}
            className="m-hit h-12 w-full justify-center rounded-xl bg-indigo-600 text-[15px] font-bold text-white transition-opacity active:opacity-90 disabled:opacity-50"
          >
            {loading ? '登录中…' : '登录'}
          </button>
        </div>

        <div className="mt-auto pt-8 text-center text-[11px] leading-relaxed text-slate-400">
          与桌面端同一账号。登录态保存在本机浏览器。
        </div>
      </form>
    </div>
  );
};

export default LoginPage;
