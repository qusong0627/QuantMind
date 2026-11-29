import React, { useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import { Bot, ChevronRight, Database, FlaskConical, Landmark, LogOut, Moon, Settings2, ShieldCheck, SlidersHorizontal, Store, Sun, Wallet } from 'lucide-react';
import { Card, ListRow, SectionHeader, SkeletonBlock } from '../ui';
import { useLiveAccount, useSimSummary, useTradingFlags } from '../api';
import { money, pct, signed, toneOf } from '../money';
import { resolveTheme, setPrefs, usePrefs } from '../prefs';
import { clearSession } from '../auth';

function currentUser(): { name: string; tenant: string; isAdmin: boolean } {
  try {
    const raw = localStorage.getItem('user');
    const u = raw ? JSON.parse(raw) : {};
    return {
      name: String(u?.username ?? u?.name ?? u?.email ?? '未登录'),
      tenant: String(u?.tenant_id ?? 'default'),
      isAdmin: Boolean(u?.is_admin ?? u?.isAdmin ?? false),
    };
  } catch {
    return { name: '未登录', tenant: 'default', isAdmin: false };
  }
}

const MinePage: React.FC = () => {
  const navigate = useNavigate();
  const prefs = usePrefs();
  const user = useMemo(currentUser, []);
  const sim = useSimSummary(3);
  const flags = useTradingFlags();
  const liveOn = flags.data?.realTradingEnabled === true;
  const live = useLiveAccount(liveOn);
  // 实盘未开启时模拟盘必须显示；开启了才允许用户隐藏模拟交易
  const simVisible = !liveOn || prefs.showSimulation;

  const logout = () => {
    clearSession();
    navigate('/login', { replace: true });
    // 清掉可能存在的旧构建缓存状态
    window.setTimeout(() => window.location.reload(), 50);
  };

  return (
    <div className="m-page">
      <header className="flex items-start justify-between gap-2 px-1 pt-1">
        <div>
          <div className="text-[20px] font-black tracking-tight text-slate-900">我的</div>
          <div className="mt-1 text-[12px] text-slate-600">
            {user.name} <span className="text-slate-400">· {user.tenant}</span>
            {user.isAdmin ? (
              <span className="ml-1.5 rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-bold text-indigo-700">管理员</span>
            ) : null}
          </div>
        </div>
        <button
          type="button"
          aria-label={resolveTheme(prefs) === 'dark' ? '切换到浅色' : '切换到深色'}
          onClick={() => setPrefs({ theme: resolveTheme(prefs) === 'dark' ? 'light' : 'dark' })}
          className="m-hit w-10 justify-center rounded-full border border-slate-200 bg-white text-slate-600"
        >
          {resolveTheme(prefs) === 'dark' ? <Sun size={16} /> : <Moon size={16} />}
        </button>
      </header>

      {liveOn ? (
        <>
          <SectionHeader
            title="实盘"
            extra={live.data?.isOnline === false ? '离线 · 只读' : '只读 · 手机不下单'}
          />
          <Card onClick={() => navigate('/mine/live')}>
            {live.isLoading ? (
              <div className="space-y-2">
                <div className="text-[10.5px] text-slate-400">读取券商快照…（券商离线时约几秒）</div>
                <SkeletonBlock h={36} />
              </div>
            ) : !live.data?.available ? (
              <div className="flex items-center justify-between text-[12px] text-slate-500">
                <span className="inline-flex items-center gap-1.5">
                  <Landmark size={14} className="text-rose-500" /> 实盘账户暂不可用
                </span>
                <ChevronRight size={16} className="text-slate-400" />
              </div>
            ) : (
              <>
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <div className="text-[11px] text-slate-500">总资产（实盘）</div>
                    <div className="m-num text-[24px] font-black leading-tight text-slate-900">
                      {live.data.totalAsset != null
                        ? live.data.totalAsset.toLocaleString('zh-CN', {
                            minimumFractionDigits: 2,
                            maximumFractionDigits: 2,
                          })
                        : '—'}
                    </div>
                    <div className="mt-0.5 text-[11px] text-slate-500">
                      今日{' '}
                      <b className={`m-num ${toneOf(live.data.todayPnl)}`}>
                        {live.data.todayPnl != null ? signed(live.data.todayPnl) : '—'}
                      </b>
                      <span className={`m-num ml-1 ${toneOf(live.data.dailyReturnRatio)}`}>
                        {live.data.dailyReturnRatio != null ? `(${pct(live.data.dailyReturnRatio)})` : ''}
                      </span>
                      <span className="ml-2 text-slate-400">持仓 {live.data.positionCount ?? 0} 只</span>
                    </div>
                  </div>
                  <ChevronRight size={16} className="mt-1 shrink-0 text-slate-400" />
                </div>
                {live.data.positions.length ? (
                  <div className="mt-2 space-y-1 border-t border-slate-100 pt-2">
                    {live.data.positions.slice(0, 3).map((p) => (
                      <div key={p.symbol} className="flex items-center justify-between gap-2">
                        <span className="min-w-0 truncate text-[11.5px] text-slate-600">{p.name || p.symbol}</span>
                        <span className={`m-num shrink-0 text-[11px] font-semibold ${toneOf(p.pnlRatio)}`}>
                          {p.pnlRatio != null ? pct(p.pnlRatio) : '—'}
                        </span>
                      </div>
                    ))}
                  </div>
                ) : null}
              </>
            )}
          </Card>
        </>
      ) : null}

      {simVisible ? (
        <>
      <SectionHeader
        title="模拟盘"
        extra={sim.data?.initialized ? `${sim.data.positionTotal} 只持仓` : ''}
      />
      <Card onClick={() => navigate('/mine/sim')}>
        {sim.isLoading ? (
          <SkeletonBlock h={44} />
        ) : sim.isError || !sim.data ? (
          <div className="flex items-center justify-between text-[12px] text-slate-500">
            <span>模拟盘暂不可用</span>
            <ChevronRight size={16} className="text-slate-400" />
          </div>
        ) : !sim.data.initialized ? (
          <div className="flex items-center justify-between text-[12px] text-slate-500">
            <span className="inline-flex items-center gap-1.5">
              <Wallet size={14} className="text-indigo-500" /> 模拟账户还没初始化
            </span>
            <ChevronRight size={16} className="text-slate-400" />
          </div>
        ) : (
          <>
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <div className="text-[11px] text-slate-500">总资产（模拟）</div>
                <div className="m-num text-[24px] font-black leading-tight text-slate-900">
                  {sim.data.totalAsset.toLocaleString('zh-CN', {
                    minimumFractionDigits: 2,
                    maximumFractionDigits: 2,
                  })}
                </div>
                <div className="mt-0.5 text-[11px] text-slate-500">
                  今日 <b className={`m-num ${toneOf(sim.data.todayPnl)}`}>{signed(sim.data.todayPnl)}</b>
                  <span className={`m-num ml-1 ${toneOf(sim.data.dailyReturnRatio)}`}>
                    ({pct(sim.data.dailyReturnRatio)})
                  </span>
                  <span className="ml-2 text-slate-400">可用 {money(sim.data.cash)}</span>
                </div>
              </div>
              <ChevronRight size={16} className="mt-1 shrink-0 text-slate-400" />
            </div>
            {sim.data.positions.length ? (
              <div className="mt-2 space-y-1 border-t border-slate-100 pt-2">
                {sim.data.positions.slice(0, 3).map((p) => (
                  <div key={p.symbol} className="flex items-center justify-between gap-2">
                    <span className="min-w-0 truncate text-[11.5px] text-slate-600">
                      {p.name || p.symbol}
                    </span>
                    <span className={`m-num shrink-0 text-[11px] font-semibold ${toneOf(p.pnlRatio)}`}>
                      {pct(p.pnlRatio)}
                    </span>
                  </div>
                ))}
              </div>
            ) : null}
          </>
        )}
      </Card>

        </>
      ) : null}

      <SectionHeader title="数据" />
      <Card padded={false}>
        <ListRow
          title={
            <span className="inline-flex items-center gap-1.5">
              <Database size={14} className="text-indigo-500" /> 数据同步
            </span>
          }
          sub="各市场最新数据日 · 同步进度 · 立即同步"
          right={<ChevronRight size={16} className="text-slate-400" />}
          onClick={() => navigate('/mine/sync')}
        />
        <ListRow
          title={
            <span className="inline-flex items-center gap-1.5">
              <SlidersHorizontal size={14} className="text-indigo-500" /> 推理
            </span>
          }
          sub="默认模型 · 一键补推 · 最近任务"
          right={<ChevronRight size={16} className="text-slate-400" />}
          onClick={() => navigate('/inference')}
        />
      </Card>

      <SectionHeader title="模型" />
      <Card padded={false}>
        <ListRow
          title={
            <span className="inline-flex items-center gap-1.5">
              <Store size={14} className="text-indigo-500" /> 模型广场
            </span>
          }
          sub="浏览社区模型 · 下载模型包 · 一键导入到本地模型库"
          right={<ChevronRight size={16} className="text-slate-400" />}
          onClick={() => navigate('/model-hub')}
        />
      </Card>

      <SectionHeader title="研究" />
      <Card padded={false}>
        <ListRow
          title={
            <span className="inline-flex items-center gap-1.5">
              <Bot size={14} className="text-indigo-500" /> 智能体对话
            </span>
          }
          sub="模型对话 · 成交 · 持仓 · 实盘 · 比赛配置"
          right={<ChevronRight size={16} className="text-slate-400" />}
          onClick={() => navigate('/mine/agents')}
        />
        <ListRow
          title={
            <span className="inline-flex items-center gap-1.5">
              <FlaskConical size={14} className="text-indigo-500" /> 因子挖掘
            </span>
          }
          sub="AI 因子演化 · 任务台账 · 最近因子"
          right={<ChevronRight size={16} className="text-slate-400" />}
          onClick={() => navigate('/mine/alpha')}
        />
      </Card>

      <SectionHeader title="设置" />
      <Card padded={false}>
        <ListRow
          title={
            <span className="inline-flex items-center gap-1.5">
              <Settings2 size={14} className="text-indigo-500" /> 显示设置
            </span>
          }
          sub={`模块开关 · 当前密度：${prefs.density === 'compact' ? '紧凑' : '舒适'} · 刷新 ${prefs.refreshSec || '手动'}${prefs.refreshSec ? 's' : ''}`}
          right={<ChevronRight size={16} className="text-slate-400" />}
          onClick={() => navigate('/mine/settings')}
        />
        {user.isAdmin && prefs.showAdmin ? (
          <ListRow
            title={
              <span className="inline-flex items-center gap-1.5">
                <ShieldCheck size={14} className="text-indigo-500" /> 后台管理
              </span>
            }
            sub="服务状态 · 数据 · 推理监控 · 风控"
            right={<ChevronRight size={16} className="text-slate-400" />}
            onClick={() => navigate('/mine/admin')}
          />
        ) : null}
        <ListRow
          title={
            <span className="inline-flex items-center gap-1.5">
              <LogOut size={14} className="text-rose-500" /> 退出登录
            </span>
          }
          sub="退出后需要重新登录"
          onClick={logout}
        />
      </Card>

      <div className="px-1 pt-2 text-[11px] leading-relaxed text-slate-400">
        手机版只做「看 + 少量动作」。训练、回测请在桌面端操作，或直接问 QuantBot。
      </div>
      <div className="px-1 text-[10px] text-slate-300">构建 {__QM_MOBILE_BUILD__}</div>
    </div>
  );
};

export default MinePage;
