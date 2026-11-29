/**
 * 手机端「模型广场」：浏览社区模型、下载模型包、一键导入到本地模型库。
 *
 * 入口在「我的 → 模型」；路由是站内 hash（`#/model-hub`），不写死任何 IP，
 * 同一份构建在任何部署地址下都指向当前站。
 *
 * 口径：
 * - 列表/下载直链走 `modelHubService`（先云端，CORS/网络失败回退本地网关）；
 * - 「导入」走后端 `/hub/import-remote`：下载 COS 包 → 解压 → 注册到 qm_user_models，
 *   手机端不需要把模型文件留在本机；
 * - 「下载包」只取 COS 直链，交给系统浏览器下载。
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  ChevronLeft,
  ChevronRight,
  Download,
  RefreshCw,
  Search,
  Store,
} from 'lucide-react';
import {
  Card,
  Chip,
  EmptyState,
  ErrorState,
  PrimaryButton,
  SkeletonBlock,
} from '../ui';
import { errText } from '../errors';
import { modelHubService, type HubModelItem } from '../../services/modelHubService';

const MARKET_LABEL: Record<string, string> = {
  CN: 'A股',
  HK: '港股',
  US: '美股',
  FUTURES: '期货',
  CRYPTO: '加密',
};
const MARKET_OPTIONS = ['ALL', 'CN', 'HK', 'US', 'FUTURES', 'CRYPTO'];
const PAGE_SIZE = 20;

const fmt = (value: number | null | undefined, digits = 2): string =>
  value == null || !Number.isFinite(value) ? '—' : value.toFixed(digits);

const pct = (value: number | null | undefined, digits = 2): string =>
  value == null || !Number.isFinite(value)
    ? '—'
    : `${value > 0 ? '+' : ''}${(value * 100).toFixed(digits)}%`;

const Metric: React.FC<{ label: string; value: string; tone?: string }> = ({
  label,
  value,
  tone,
}) => (
  <div className="min-w-0">
    <div className="truncate text-[9px] text-slate-400">{label}</div>
    <div className={`m-num truncate text-[12px] font-bold ${tone ?? 'text-slate-800'}`}>{value}</div>
  </div>
);

const returnTone = (value: number | null | undefined): string =>
  value == null || !Number.isFinite(value)
    ? 'text-slate-500'
    : value > 0
      ? 'm-up'
      : value < 0
        ? 'm-down'
        : 'text-slate-500';

type Notice = { kind: 'ok' | 'err'; text: string };

const MobileModelHubPage: React.FC = () => {
  const navigate = useNavigate();
  const [items, setItems] = useState<HubModelItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [market, setMarket] = useState('ALL');
  const [queryInput, setQueryInput] = useState('');
  const [query, setQuery] = useState('');
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [importingId, setImportingId] = useState<string | null>(null);
  const [downloadingId, setDownloadingId] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const seqRef = useRef(0);

  const fetchPage = useCallback(
    async (nextPage: number, append: boolean) => {
      const seq = ++seqRef.current;
      if (append) setLoadingMore(true);
      else setLoading(true);
      setError(null);
      try {
        const res = await modelHubService.listModels({
          market: market === 'ALL' ? undefined : market,
          sort_by: 'sharpe',
          query: query || undefined,
          page: nextPage,
          page_size: PAGE_SIZE,
        });
        if (seq !== seqRef.current) return;
        setItems((prev) => (append ? [...prev, ...(res.items || [])] : res.items || []));
        setTotal(res.total || 0);
        setPage(nextPage);
      } catch (err: unknown) {
        if (seq !== seqRef.current) return;
        setError(err);
        if (!append) {
          setItems([]);
          setTotal(0);
        }
      } finally {
        if (seq === seqRef.current) {
          setLoading(false);
          setLoadingMore(false);
        }
      }
    },
    [market, query],
  );

  useEffect(() => {
    void fetchPage(1, false);
  }, [fetchPage, reloadKey]);

  const submitSearch = () => {
    setQuery(queryInput.trim());
    setPage(1);
  };

  const doImport = async (model: HubModelItem) => {
    if (importingId) return;
    setImportingId(model.id);
    setNotice({
      kind: 'ok',
      text: `正在导入「${model.name}」：下载模型包并注册到本地模型库，可能需要几十秒…`,
    });
    try {
      const result = await modelHubService.importRemoteModel(model.id);
      if (!result?.model_id) throw new Error('导入返回缺少 model_id');
      setNotice({
        kind: 'ok',
        text: result.already_exists
          ? `「${result.display_name || model.name}」已在本地（${result.model_id}）`
          : `已导入为本地模型「${result.display_name || model.name}」（${result.model_id}），可在「模型」中查看`,
      });
    } catch (err: unknown) {
      setNotice({ kind: 'err', text: `导入失败：${errText(err)}` });
    } finally {
      setImportingId(null);
    }
  };

  const doDownload = async (model: HubModelItem) => {
    if (downloadingId) return;
    setDownloadingId(model.id);
    setNotice(null);
    try {
      const ticket = await modelHubService.getDownloadTicket(model.id);
      if (!ticket?.download_url) throw new Error('下载地址为空');
      const opened = window.open(ticket.download_url, '_blank', 'noopener,noreferrer');
      if (!opened) window.location.assign(ticket.download_url);
    } catch (err: unknown) {
      setNotice({ kind: 'err', text: `下载失败：${errText(err)}` });
    } finally {
      setDownloadingId(null);
    }
  };

  const hasMore = items.length < total;

  return (
    <div className="m-page">
      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={() => navigate('/mine')}
          className="m-hit w-fit shrink-0 gap-0.5 rounded-full border border-slate-200 bg-white px-3 text-[12px] font-semibold text-slate-600"
        >
          <ChevronLeft size={14} /> 返回我的
        </button>
        <div className="flex min-w-0 flex-1 items-center gap-1.5">
          <Store size={16} className="shrink-0 text-indigo-500" />
          <span className="truncate text-[18px] font-black tracking-tight text-slate-900">
            模型广场
          </span>
          <span className="shrink-0 text-[11px] text-slate-400">{total ? `${total} 个` : ''}</span>
        </div>
        <button
          type="button"
          aria-label="刷新广场"
          onClick={() => setReloadKey((v) => v + 1)}
          className="m-hit w-9 shrink-0 justify-center rounded-full border border-slate-200 bg-white text-slate-500"
        >
          <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
        </button>
      </div>

      <form
        onSubmit={(event) => {
          event.preventDefault();
          submitSearch();
        }}
        className="relative"
      >
        <Search
          size={15}
          className="pointer-events-none absolute left-4 top-1/2 -translate-y-1/2 text-slate-400"
        />
        <input
          value={queryInput}
          onChange={(event) => setQueryInput(event.target.value)}
          placeholder="搜索模型名称 / 作者 / 关键词"
          enterKeyHint="search"
          className="h-10 w-full rounded-xl border border-slate-200 bg-white pl-10 pr-16 text-[16px] text-slate-900 outline-none transition-colors focus:border-indigo-400"
        />
        <button
          type="submit"
          className="absolute right-2 top-1/2 h-7 -translate-y-1/2 rounded-lg bg-indigo-600 px-2.5 text-[11px] font-bold text-white active:opacity-90"
        >
          搜索
        </button>
      </form>

      <div className="m-scroll-x flex gap-2">
        {MARKET_OPTIONS.map((option) => (
          <Chip key={option} active={market === option} onClick={() => setMarket(option)}>
            {option === 'ALL' ? '全部' : (MARKET_LABEL[option] ?? option)}
          </Chip>
        ))}
      </div>

      {notice ? (
        <div
          className={`rounded-xl border px-3 py-2 text-[11px] leading-relaxed ${
            notice.kind === 'err'
              ? 'border-rose-100 bg-rose-50 text-rose-600'
              : 'border-emerald-100 bg-emerald-50 text-emerald-700'
          }`}
        >
          {notice.text}
        </div>
      ) : null}

      {loading ? (
        <Card>
          <div className="space-y-3">
            <SkeletonBlock h={72} />
            <SkeletonBlock h={72} />
            <SkeletonBlock h={72} />
          </div>
        </Card>
      ) : error ? (
        <Card>
          <ErrorState message={errText(error)} onRetry={() => setReloadKey((v) => v + 1)} />
        </Card>
      ) : !items.length ? (
        <Card>
          <EmptyState
            title={query ? '没有匹配的模型' : '广场暂时没有模型'}
            hint={query ? '换个关键词，或清空搜索。' : '稍后再刷新看看。'}
          />
        </Card>
      ) : (
        <Card padded={false}>
          {items.map((model) => (
            <article
              key={model.id}
              className="border-b border-slate-100 px-3.5 py-3 last:border-0"
            >
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="flex min-w-0 items-center gap-1.5">
                    <span className="truncate text-[14px] font-bold text-slate-900">
                      {model.name}
                    </span>
                    {model.is_verified ? (
                      <span className="shrink-0 rounded bg-indigo-50 px-1 py-0.5 text-[9px] font-bold text-indigo-700">
                        认证
                      </span>
                    ) : null}
                  </div>
                  <div className="mt-0.5 truncate text-[10.5px] text-slate-500">
                    {model.author_username || '匿名'} ·{' '}
                    {MARKET_LABEL[model.market] ?? (model.market || '—')} ·{' '}
                    {String(model.algorithm || '—').toUpperCase()}
                    {model.target_horizon ? ` · ${model.target_horizon}` : ''}
                  </div>
                </div>
                <span className="shrink-0 text-[10px] text-slate-400">
                  ↓{model.downloads_count ?? 0} · ♥{model.likes_count ?? 0}
                </span>
              </div>

              <div className="mt-2 grid grid-cols-4 gap-1.5 rounded-lg bg-slate-50/80 px-2 py-1.5">
                <Metric label="测试IC" value={fmt(model.test_ic, 4)} />
                <Metric label="Sharpe" value={fmt(model.sharpe_ratio, 2)} />
                <Metric
                  label="年化"
                  value={pct(model.annual_return)}
                  tone={returnTone(model.annual_return)}
                />
                <Metric
                  label="回撤"
                  value={pct(model.max_drawdown)}
                  tone={model.max_drawdown != null ? 'text-amber-600' : 'text-slate-500'}
                />
              </div>

              {model.description ? (
                <p className="mt-1.5 line-clamp-2 text-[11px] leading-relaxed text-slate-500">
                  {model.description}
                </p>
              ) : null}

              <div className="mt-2 flex items-center justify-end gap-1.5">
                <button
                  type="button"
                  onClick={() => void doDownload(model)}
                  disabled={downloadingId === model.id}
                  className="m-hit w-auto justify-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 text-[11px] font-bold text-slate-600 disabled:opacity-50"
                >
                  <Download size={12} />
                  {downloadingId === model.id ? '获取中…' : '下载包'}
                </button>
                <button
                  type="button"
                  onClick={() => void doImport(model)}
                  disabled={importingId === model.id}
                  className="m-hit w-auto justify-center gap-1 rounded-lg bg-indigo-600 px-2.5 text-[11px] font-bold text-white active:opacity-90 disabled:opacity-50"
                >
                  {importingId === model.id ? '导入中…' : '导入'}
                  <ChevronRight size={12} />
                </button>
              </div>
            </article>
          ))}
        </Card>
      )}

      {hasMore && !loading ? (
        <PrimaryButton
          tone="neutral"
          loading={loadingMore}
          onClick={() => void fetchPage(page + 1, true)}
        >
          加载更多（已显示 {items.length}/{total}）
        </PrimaryButton>
      ) : null}

      <div className="px-1 pt-1 text-[10px] leading-relaxed text-slate-400">
        导入 = 下载模型包并注册到当前账号的本地模型库；模型文件由服务器保存，手机不占空间。
      </div>
    </div>
  );
};

export default MobileModelHubPage;
