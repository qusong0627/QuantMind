import React from 'react';
import { ChevronLeft } from 'lucide-react';
import { useNavigate } from 'react-router-dom';
import { Card, PrimaryButton, SectionHeader, SegmentedTabs } from '../ui';
import { HOME_BLOCKS, TABS } from '../moduleRegistry';
import { resetPrefs, setPrefs, usePrefs, type MobilePrefs } from '../prefs';
import { useTradingFlags } from '../api';

const Switch: React.FC<{ checked: boolean; onChange: (v: boolean) => void; disabled?: boolean }> = ({
  checked,
  onChange,
  disabled,
}) => (
  <button
    type="button"
    role="switch"
    aria-checked={checked}
    disabled={disabled}
    onClick={() => onChange(!checked)}
    className={`relative h-[28px] w-[48px] shrink-0 rounded-full transition-colors duration-200 ${
      disabled ? 'opacity-40' : ''
    } ${checked ? 'bg-indigo-600' : 'bg-slate-200'}`}
  >
    <span
      className={`absolute top-[3px] h-[22px] w-[22px] rounded-full bg-white shadow transition-[left] duration-200 ${
        checked ? 'left-[23px]' : 'left-[3px]'
      }`}
    />
  </button>
);

const Row: React.FC<{ title: string; sub?: string; right: React.ReactNode }> = ({ title, sub, right }) => (
  <div className="flex items-center justify-between gap-3 border-b border-slate-100 px-4 py-3 last:border-0">
    <div className="min-w-0">
      <div className="text-[14px] font-semibold text-slate-800">{title}</div>
      {sub ? <div className="mt-0.5 text-[11px] text-slate-500">{sub}</div> : null}
    </div>
    {right}
  </div>
);

const DisplaySettingsPage: React.FC = () => {
  const navigate = useNavigate();
  const prefs = usePrefs();
  const flags = useTradingFlags();
  const liveOn = flags.data?.realTradingEnabled === true;

  const setTab = (id: 'home' | 'news' | 'inference', on: boolean) =>
    setPrefs({ tabs: { ...prefs.tabs, [id]: on } });
  const setBlock = (id: keyof MobilePrefs['homeBlocks'], on: boolean) =>
    setPrefs({ homeBlocks: { ...prefs.homeBlocks, [id]: on } });

  return (
    <div className="m-page">
      <button
        type="button"
        onClick={() => navigate('/mine')}
        className="m-hit w-fit gap-0.5 rounded-full border border-slate-200 bg-white px-3 text-[12px] font-semibold text-slate-600"
      >
        <ChevronLeft size={14} /> 返回我的
      </button>

      <header className="px-1">
        <div className="text-[20px] font-black tracking-tight text-slate-900">显示设置</div>
        <div className="mt-0.5 text-[11px] text-slate-500">只影响这台设备，不同步到桌面端</div>
      </header>

      <SectionHeader title="底部 Tab" extra="QuantBot 与「我的」固定" />
      <Card padded={false}>
        {TABS.filter((t) => t.id !== 'chat' && t.id !== 'mine').map((t) => (
          <Row
            key={t.id}
            title={t.label}
            right={
              <Switch
                checked={prefs.tabs[t.id as 'home' | 'news' | 'inference'] !== false}
                onChange={(v) => setTab(t.id as 'home' | 'news' | 'inference', v)}
              />
            }
          />
        ))}
      </Card>

      <SectionHeader title="首页区块" />
      <Card padded={false}>
        {HOME_BLOCKS.map((b) => (
          <Row
            key={b.id}
            title={b.label}
            sub={b.ready ? undefined : '接口待接入，P1 开放'}
            right={
              <Switch
                checked={prefs.homeBlocks[b.id] !== false}
                disabled={!b.ready}
                onChange={(v) => setBlock(b.id, v)}
              />
            }
          />
        ))}
      </Card>

      <SectionHeader title="偏好" />
      <Card padded={false}>
        <Row
          title="主题"
          sub="深色 / 浅色 / 跟随系统"
          right={
            <div className="w-[220px]">
              <SegmentedTabs
                items={
                  [
                    { id: 'light', label: '浅色' },
                    { id: 'dark', label: '深色' },
                    { id: 'system', label: '系统' },
                  ] as Array<{ id: string; label: string }>
                }
                value={prefs.theme}
                onChange={(v) => setPrefs({ theme: v as MobilePrefs['theme'] })}
              />
            </div>
          }
        />
        <Row
          title="数据密度"
          sub="紧凑模式一屏能多看两行"
          right={
            <div className="w-[160px]">
              <SegmentedTabs
                items={[
                  { id: 'comfortable', label: '舒适' },
                  { id: 'compact', label: '紧凑' },
                ]}
                value={prefs.density}
                onChange={(v) => setPrefs({ density: v })}
              />
            </div>
          }
        />
        <Row
          title="刷新频率"
          sub="行情与任务列表的自动刷新间隔"
          right={
            <div className="w-[200px]">
              <SegmentedTabs
                items={
                  [
                    { id: '15', label: '15s' },
                    { id: '30', label: '30s' },
                    { id: '60', label: '60s' },
                    { id: '0', label: '手动' },
                  ] as Array<{ id: string; label: string }>
                }
                value={String(prefs.refreshSec)}
                onChange={(v) => setPrefs({ refreshSec: Number(v) as MobilePrefs['refreshSec'] })}
              />
            </div>
          }
        />
        <Row title="图表动画" sub="关掉更省电" right={<Switch checked={prefs.chartAnim} onChange={(v) => setPrefs({ chartAnim: v })} />} />
        <Row
          title="仅 Wi-Fi 加载图片"
          sub="资讯列表图片懒加载策略"
          right={<Switch checked={prefs.wifiImagesOnly} onChange={(v) => setPrefs({ wifiImagesOnly: v })} />}
        />
        <Row
          title="显示模拟交易"
          sub={liveOn ? '实盘已开启：可以收掉模拟盘，只看实盘' : '实盘未开启：模拟盘必须显示（唯一交易面）'}
          right={
            <Switch
              checked={liveOn ? prefs.showSimulation : true}
              disabled={!liveOn}
              onChange={(v) => setPrefs({ showSimulation: v })}
            />
          }
        />
        <Row
          title="后台管理入口"
          sub="管理员才有的入口，也可以收起来"
          right={<Switch checked={prefs.showAdmin} onChange={(v) => setPrefs({ showAdmin: v })} />}
        />
        <Row
          title="后台任务坞"
          sub="浮动小胶囊，看 CPU/内存/磁盘/GPU 与后台任务；默认关闭"
          right={<Switch checked={prefs.showTaskDock} onChange={(v) => setPrefs({ showTaskDock: v })} />}
        />
      </Card>

      <div className="px-1">
        <PrimaryButton tone="neutral" onClick={resetPrefs}>
          恢复默认
        </PrimaryButton>
      </div>

      <div className="px-1 text-[11px] leading-relaxed text-slate-500">
        红涨绿跌与状态三色是全站口径，不提供开关。
      </div>
    </div>
  );
};

export default DisplaySettingsPage;
