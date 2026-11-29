/** 因子挖掘 · 文档 Tab（手机端）：
 *  上传 PDF/图片/Office → MinerU 解析 → AI 整理成挖掘方向 → 带 docId 启动挖掘。
 *  流程比桌面少「多文件排序 / 整理参数 / 历史回看」，只保留看状态 + 一个动作。 */

import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  FileText,
  Image as ImageIcon,
  RefreshCw,
  Sparkles,
  Trash2,
  UploadCloud,
  Wand2,
} from 'lucide-react';
import {
  BottomSheet,
  Card,
  Chip,
  EmptyState,
  ErrorState,
  PrimaryButton,
  SectionHeader,
  SkeletonBlock,
} from './ui';
import { errText } from './errors';
import { MiniBar } from './charts';
import { fmtTime } from './alphaMiningTasks';
import {
  DOC_MAX_FILES,
  DOC_MAX_TOTAL_UPLOAD_BYTES,
  DOC_MAX_UPLOAD_BYTES,
  DOC_STATUS_LABELS,
  DOC_UNSUPPORTED_IMAGE_EXTS,
  DOC_UPLOAD_ACCEPT,
  deleteDoc,
  extractDetail,
  getDocQuota,
  listDocs,
  organizeDoc,
  uploadDocs,
  type DocQuotaStatus,
  type DocRow,
} from '../features/alpha-research/services-v2/docMiningApi';
import { startMining } from '../features/alpha-research/services-v2/api';
import type { MiningOptionsController } from '../features/alpha-research/components-v2/useMiningOptions';

const STATUS_CLASS: Record<string, string> = {
  uploaded: 'bg-slate-100 text-slate-500',
  parsing: 'bg-indigo-50 text-indigo-600',
  parsed: 'bg-emerald-50 text-emerald-700',
  organized: 'bg-emerald-50 text-emerald-700',
  parse_failed: 'bg-rose-50 text-rose-600',
  expired: 'bg-slate-100 text-slate-400',
  deleted: 'bg-slate-100 text-slate-400',
};

const BUSY_STATUS = new Set(['uploaded', 'parsing']);
const READY_STATUS = new Set(['parsed', 'organized']);

const ROUNDS = [1, 3, 5, 10];

const isImage = (doc: DocRow): boolean =>
  ['.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp', '.tif', '.tiff', '.avif'].includes(
    (doc.ext ?? '').toLowerCase(),
  );

export const AlphaDocsTab: React.FC<{
  options: MiningOptionsController;
  onStarted: () => void;
}> = ({ options, onStarted }) => {
  const [docs, setDocs] = useState<DocRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [quota, setQuota] = useState<DocQuotaStatus | null>(null);
  const [quotaError, setQuotaError] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadPct, setUploadPct] = useState<number | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement | null>(null);

  const [target, setTarget] = useState<DocRow | null>(null);
  const [kind, setKind] = useState<'free' | 'paper'>('free');
  const [draft, setDraft] = useState('');
  const [rounds, setRounds] = useState(3);
  const [organizing, setOrganizing] = useState(false);
  const [starting, setStarting] = useState(false);
  const [sheetError, setSheetError] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<DocRow | null>(null);
  const [deleting, setDeleting] = useState(false);

  const refresh = useCallback(async () => {
    setError(null);
    try {
      const page = await listDocs({ limit: 30 });
      setDocs(page.items);
    } catch (err) {
      setError(errText(err));
    } finally {
      setLoading(false);
    }
  }, []);

  const refreshQuota = useCallback(async () => {
    try {
      setQuota(await getDocQuota());
      setQuotaError(null);
    } catch (err) {
      setQuota(null);
      setQuotaError(extractDetail(err));
    }
  }, []);

  useEffect(() => {
    void refresh();
    void refreshQuota();
  }, [refresh, refreshQuota]);

  // 解析中的文档轮询（页面可见才拉）
  useEffect(() => {
    const busy = docs.some((d) => BUSY_STATUS.has(d.status));
    if (!busy) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void refresh();
    }, 4000);
    return () => window.clearInterval(timer);
  }, [docs, refresh]);

  const pickFiles = () => fileRef.current?.click();

  const onFiles = async (list: FileList | null) => {
    if (!list?.length) return;
    setUploadError(null);
    setNotice(null);
    const files = Array.from(list);
    const badExt = files.find((f) =>
      DOC_UNSUPPORTED_IMAGE_EXTS.some((e) => f.name.toLowerCase().endsWith(e)),
    );
    if (badExt) {
      setUploadError(`iPhone 的 HEIC/HEIF 暂不支持：${badExt.name}。请先转成 JPG/PNG 再上传。`);
      return;
    }
    if (files.length > DOC_MAX_FILES) {
      setUploadError(`单次最多 ${DOC_MAX_FILES} 个文件`);
      return;
    }
    const tooBig = files.find((f) => f.size > DOC_MAX_UPLOAD_BYTES);
    if (tooBig) {
      setUploadError(`${tooBig.name} 超过单文件 200MB 上限`);
      return;
    }
    const total = files.reduce((s, f) => s + f.size, 0);
    if (total > DOC_MAX_TOTAL_UPLOAD_BYTES) {
      setUploadError('合计超过 200MB，请分批上传');
      return;
    }
    setUploading(true);
    setUploadPct(0);
    try {
      const { reused } = await uploadDocs(files, setUploadPct);
      setNotice(reused ? '同名文档已存在，直接复用了解析结果。' : '已上传，MinerU 解析中…');
      await refresh();
      await refreshQuota();
    } catch (err) {
      setUploadError(extractDetail(err));
    } finally {
      setUploading(false);
      setUploadPct(null);
      if (fileRef.current) fileRef.current.value = '';
    }
  };

  const openDoc = (doc: DocRow) => {
    setTarget(doc);
    setDraft('');
    setKind('free');
    setRounds(3);
    setSheetError(null);
  };

  const handleOrganize = async () => {
    if (!target) return;
    setOrganizing(true);
    setSheetError(null);
    try {
      const res = await organizeDoc(target.doc_id, { kind });
      setDraft(res.markdown);
      setTarget(res.doc);
      if (res.truncated) setNotice('文档超长：已按块采样整理，草稿可能不含全文细节。');
      await refresh();
    } catch (err) {
      setSheetError(extractDetail(err));
    } finally {
      setOrganizing(false);
    }
  };

  const handleStart = async () => {
    if (!target) return;
    if (!draft.trim()) {
      setSheetError('先点「AI 整理文档」生成挖掘方向，或手写一段方向');
      return;
    }
    setStarting(true);
    setSheetError(null);
    try {
      const res = await startMining({
        docId: target.doc_id,
        direction: draft.trim(),
        market: options.miningMarket,
        universe: String(options.universe),
        dataSource: options.dataSource || undefined,
        maxRounds: rounds,
        algorithm: options.algorithm || undefined,
        algorithmName: options.algorithmLabel || undefined,
        miningConfig: options.miningConfigPayload.miningConfig,
      });
      const started = (res.data?.tasks?.length ?? 0) + (res.data?.taskId ? 1 : 0);
      if (!started) throw new Error(res.message || res.error || '任务没有启动');
      setTarget(null);
      onStarted();
    } catch (err) {
      setSheetError(extractDetail(err));
    } finally {
      setStarting(false);
    }
  };

  const handleDelete = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      await deleteDoc(deleteTarget.doc_id);
      setDeleteTarget(null);
      await refresh();
    } catch (err) {
      setError(extractDetail(err));
    } finally {
      setDeleting(false);
    }
  };

  const marketLabel =
    options.markets.find((m) => m.id === options.miningMarket)?.name ?? options.miningMarket;

  return (
    <div className="flex flex-col gap-[var(--m-gap)]">
      {/* 配额 */}
      <Card
        title={
          <span className="inline-flex items-center gap-1.5">
            <Sparkles size={13} className="text-indigo-500" /> 解析配额
          </span>
        }
        extra={quota ? `今日剩 ${quota.user_remaining} 页` : ''}
      >
        {quotaError ? (
          <div className="rounded-lg bg-amber-50 px-2.5 py-1.5 text-[10.5px] leading-relaxed text-amber-700">
            {quotaError.includes('doc_mining_disabled')
              ? '文档挖掘未开启（ENABLE_DOC_MINING=false）：请联系运维在部署环境开启。'
              : quotaError}
          </div>
        ) : !quota ? (
          <SkeletonBlock h={34} />
        ) : (
          <>
            <div className="flex items-baseline justify-between gap-2">
              <span className="m-num text-[20px] font-black text-slate-900">
                {quota.user_used}
                <span className="ml-1 text-[10px] font-semibold text-slate-400">
                  / {quota.user_limit} 页
                </span>
              </span>
              <span className="text-[9.5px] text-slate-400">
                平台剩余 {quota.platform_remaining} / {quota.platform_budget}
              </span>
            </div>
            <div className="mt-1">
              <MiniBar
                value={quota.user_used}
                max={quota.user_limit || 1}
                tone={quota.exhausted ? 'bad' : quota.warning ? 'warn' : 'ok'}
              />
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-1 text-[9px] text-slate-400">
              <span className="rounded bg-slate-100 px-1.5 py-0.5">
                {quota.mineru_mode === 'local' ? '本地 MinerU（不出网）' : 'MinerU 云端解析'}
              </span>
              {!quota.token_configured && quota.mineru_mode !== 'local' ? (
                <span className="rounded bg-amber-50 px-1.5 py-0.5 font-bold text-amber-700">
                  Token 未配置，上传会 503
                </span>
              ) : null}
              {quota.exhausted ? (
                <span className="rounded bg-rose-50 px-1.5 py-0.5 font-bold text-rose-600">
                  今日配额已用完
                </span>
              ) : null}
            </div>
          </>
        )}
      </Card>

      {/* 上传 */}
      <Card title="上传文档" extra="PDF / 图片 / Word / PPT">
        <input
          ref={fileRef}
          type="file"
          multiple
          accept={DOC_UPLOAD_ACCEPT}
          className="hidden"
          onChange={(e) => void onFiles(e.target.files)}
        />
        <button
          type="button"
          onClick={pickFiles}
          disabled={uploading}
          className="flex w-full flex-col items-center justify-center gap-1.5 rounded-2xl border-2 border-dashed border-indigo-200 bg-indigo-50/40 px-4 py-6 text-indigo-700 transition-colors active:bg-indigo-50 disabled:opacity-60"
        >
          <UploadCloud size={26} strokeWidth={1.6} />
          <span className="text-[13px] font-black">{uploading ? '上传中…' : '选择文件上传'}</span>
          <span className="text-[9.5px] font-medium text-indigo-500/70">
            单次最多 {DOC_MAX_FILES} 个 / 200MB · 多文件按选择顺序合并解析
          </span>
        </button>
        {uploading && uploadPct != null ? (
          <div className="mt-2">
            <MiniBar value={uploadPct} max={100} tone="accent" />
            <div className="mt-0.5 text-right text-[9px] text-slate-400">{uploadPct}%</div>
          </div>
        ) : null}
        {uploadError ? (
          <div className="mt-2 rounded-lg bg-rose-50 px-2.5 py-1.5 text-[10.5px] leading-relaxed text-rose-600">
            {uploadError}
          </div>
        ) : null}
        {notice ? (
          <div className="mt-2 rounded-lg bg-emerald-50 px-2.5 py-1.5 text-[10.5px] text-emerald-700">
            {notice}
          </div>
        ) : null}
        <div className="mt-2 text-[9px] leading-relaxed text-slate-400">
          原件送 MinerU 解析（云端模式 = 数据出网；本地 MinerU 不出网）。解析完成后可 AI 整理成挖掘方向。
        </div>
      </Card>

      {/* 文档列表 */}
      <SectionHeader title="我的文档" extra={docs.length ? `${docs.length} 份` : ''} />
      <Card padded={false}>
        {loading ? (
          <div className="space-y-2 px-4 py-3">
            <SkeletonBlock h={52} />
            <SkeletonBlock h={52} />
          </div>
        ) : error ? (
          <ErrorState message={error} onRetry={() => void refresh()} />
        ) : !docs.length ? (
          <EmptyState title="还没有文档" hint="上传一份研报 / 论文 / 图片，解析后即可让 AI 整理成挖掘方向。" />
        ) : (
          <div className="divide-y divide-slate-100">
            {docs.map((doc) => {
              const ready = READY_STATUS.has(doc.status);
              const busy = BUSY_STATUS.has(doc.status);
              return (
                <div key={doc.doc_id} className="flex gap-2.5 px-3.5 py-3">
                  <span
                    className={`mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-xl ${
                      isImage(doc) ? 'bg-sky-50 text-sky-600' : 'bg-indigo-50 text-indigo-600'
                    }`}
                  >
                    {isImage(doc) ? <ImageIcon size={16} /> : <FileText size={16} />}
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-start justify-between gap-2">
                      <span className="min-w-0 flex-1 text-[12px] font-semibold leading-snug text-slate-800 [overflow-wrap:anywhere]">
                        {doc.filename}
                      </span>
                      <span
                        className={`shrink-0 rounded-md px-1.5 py-0.5 text-[9px] font-bold ${
                          STATUS_CLASS[doc.status] ?? 'bg-slate-100 text-slate-500'
                        }`}
                      >
                        {DOC_STATUS_LABELS[doc.status] ?? doc.status}
                      </span>
                    </div>
                    <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[9px] text-slate-400">
                      {doc.page_count ? <span>{doc.page_count} 页</span> : null}
                      {(doc.files_count ?? 1) > 1 ? <span>{doc.files_count} 个文件</span> : null}
                      {doc.task_count ? (
                        <span className="text-indigo-500">{doc.task_count} 个挖掘任务</span>
                      ) : null}
                      <span>{fmtTime(doc.created_at)}</span>
                    </div>
                    {doc.status === 'parse_failed' && doc.error ? (
                      <div className="mt-1 line-clamp-2 text-[9.5px] text-rose-500">{doc.error}</div>
                    ) : null}
                    <div className="mt-1.5 flex items-center gap-2">
                      <button
                        type="button"
                        disabled={!ready || organizing}
                        onClick={() => openDoc(doc)}
                        className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1 text-[10.5px] font-bold ${
                          ready
                            ? 'bg-indigo-600 text-white active:bg-indigo-700'
                            : 'bg-slate-100 text-slate-400'
                        }`}
                      >
                        <Wand2 size={11} />
                        {ready ? 'AI 整理并挖掘' : busy ? '解析中…' : '不可用'}
                      </button>
                      <button
                        type="button"
                        onClick={() => setDeleteTarget(doc)}
                        className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[10px] font-semibold text-slate-400 active:text-rose-500"
                      >
                        <Trash2 size={11} /> 删除
                      </button>
                      {busy ? (
                        <button
                          type="button"
                          onClick={() => void refresh()}
                          className="ml-auto inline-flex items-center gap-1 text-[9.5px] text-slate-400"
                        >
                          <RefreshCw size={10} /> 刷新
                        </button>
                      ) : null}
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </Card>

      {/* 整理 + 启动 */}
      <BottomSheet
        open={!!target}
        title={target?.filename || '用文档挖掘'}
        onClose={() => setTarget(null)}
        footer={
          <div className="flex gap-2">
            <PrimaryButton tone="neutral" onClick={() => setTarget(null)}>
              取消
            </PrimaryButton>
            <PrimaryButton
              onClick={() => void handleStart()}
              loading={starting}
              disabled={!draft.trim() || organizing}
            >
              开始挖掘
            </PrimaryButton>
          </div>
        }
      >
        {target ? (
          <div className="flex h-full min-h-0 flex-col gap-1">
            <div className="flex flex-wrap items-center gap-1.5 text-[10px]">
              <span className="rounded-md bg-slate-100 px-1.5 py-0.5 font-semibold text-slate-600">
                {marketLabel} · {options.algorithmLabel || '默认算法'}
              </span>
              <span className="rounded-md bg-slate-100 px-1.5 py-0.5 text-slate-500">
                {target.page_count ?? '—'} 页
              </span>
            </div>

            <div className="mt-1 flex items-center gap-1.5">
              {[
                { id: 'free', label: '主题简报' },
                { id: 'paper', label: '论文复现' },
              ].map((k) => (
                <Chip key={k.id} active={kind === k.id} onClick={() => setKind(k.id as 'free' | 'paper')}>
                  {k.label}
                </Chip>
              ))}
              <button
                type="button"
                onClick={() => void handleOrganize()}
                disabled={organizing}
                className="ml-auto inline-flex items-center gap-1 rounded-full bg-indigo-600 px-3 py-1.5 text-[11px] font-bold text-white disabled:opacity-60"
              >
                <Sparkles size={12} /> {organizing ? '整理中…' : 'AI 整理文档'}
              </button>
            </div>

            <textarea
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              rows={9}
              placeholder="点右上「AI 整理文档」生成挖掘方向（长文可达分钟级），也可以直接手写一段方向。"
              className="mt-1 min-h-0 flex-1 resize-none rounded-xl border border-slate-200 bg-slate-50/60 px-3 py-2.5 text-[12.5px] leading-relaxed text-slate-800 outline-none focus:border-indigo-300 focus:bg-white"
            />
            <div className="flex items-center justify-between text-[9.5px] text-slate-400">
              <span>{draft.trim().length} / 8000 字</span>
              <div className="flex items-center gap-1">
                <span>演化轮次</span>
                {ROUNDS.map((n) => (
                  <Chip key={n} active={rounds === n} onClick={() => setRounds(n)}>
                    {n}
                  </Chip>
                ))}
              </div>
            </div>
            {sheetError ? (
              <div className="rounded-lg bg-rose-50 px-2.5 py-1.5 text-[10.5px] text-rose-600">
                {sheetError}
              </div>
            ) : null}
            <div className="text-[9px] leading-relaxed text-slate-400">
              启动后任务带文档血统（source=doc），可在「任务」里看进度。
            </div>
          </div>
        ) : null}
      </BottomSheet>

      {/* 删除确认 */}
      <BottomSheet
        open={!!deleteTarget}
        title="删除文档？"
        onClose={() => setDeleteTarget(null)}
        footer={
          <div className="flex gap-2">
            <PrimaryButton tone="neutral" onClick={() => setDeleteTarget(null)}>
              取消
            </PrimaryButton>
            <PrimaryButton onClick={() => void handleDelete()} loading={deleting}>
              确认删除
            </PrimaryButton>
          </div>
        }
      >
        <div className="text-[12px] leading-relaxed text-slate-600">
          会删除「{deleteTarget?.filename}」的解析产物；已产生的挖掘任务与因子不受影响。
        </div>
      </BottomSheet>
    </div>
  );
};
