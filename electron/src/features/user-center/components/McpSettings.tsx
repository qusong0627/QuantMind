import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Alert, Button, Input, Modal, Spin, Tag, message } from 'antd';
import {
  AlertCircle,
  CheckCircle2,
  Copy,
  KeyRound,
  Plug,
  Plus,
  RefreshCw,
  Trash2,
} from 'lucide-react';
import {
  MCP_DEFAULT_PORT,
  SERVICE_ENDPOINTS,
  resolveMcpEndpointUrl,
  resolveMcpHealthUrl,
} from '../../../config/services';

interface McpEndpointInfo {
  url: string;
  scheme?: string;
  host?: string;
  port?: number | null;
  source?: string;
  mode?: string;
  headers?: string[];
  hint?: string;
}

interface ApiKeyInfo {
  id: number;
  access_key: string;
  name: string;
  permissions: string[];
  is_active: boolean;
  created_at: string;
  expires_at?: string | null;
  last_used_at?: string | null;
}

interface CreatedApiKey extends ApiKeyInfo {
  secret_key?: string;
}

const MCP_SCOPES = ['quant.read', 'task.run'];

function authHeaders(json = false): HeadersInit {
  const token = localStorage.getItem('access_token');
  return {
    ...(json ? { 'Content-Type': 'application/json' } : {}),
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
  };
}

async function readJson<T>(response: Response): Promise<T> {
  const text = await response.text();
  let payload: any = null;
  try {
    payload = text ? JSON.parse(text) : null;
  } catch {
    payload = null;
  }
  if (!response.ok) {
    const detail = payload?.detail || payload?.message || text || `HTTP ${response.status}`;
    throw new Error(String(detail));
  }
  return payload as T;
}

function isMcpKey(key: ApiKeyInfo): boolean {
  const permissions = Array.isArray(key.permissions) ? key.permissions : [];
  return permissions.includes('quant.read') || permissions.includes('task.run');
}

const McpSettings: React.FC = () => {
  const [endpoint, setEndpoint] = useState<McpEndpointInfo | null>(null);
  const [endpointLoading, setEndpointLoading] = useState(true);
  const [endpointError, setEndpointError] = useState<string | null>(null);
  const [keys, setKeys] = useState<ApiKeyInfo[]>([]);
  const [keysLoading, setKeysLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [createdKey, setCreatedKey] = useState<CreatedApiKey | null>(null);
  const [health, setHealth] = useState<{
    state: 'idle' | 'loading' | 'ok' | 'error';
    detail?: string;
    tools?: number;
  }>({ state: 'idle' });

  const loadEndpoint = useCallback(async () => {
    setEndpointLoading(true);
    setEndpointError(null);
    try {
      const response = await fetch(`${SERVICE_ENDPOINTS.API_GATEWAY}/system/mcp-endpoint`, {
        headers: authHeaders(),
        cache: 'no-store',
      });
      const data = await readJson<McpEndpointInfo>(response);
      setEndpoint(data);
    } catch (error: any) {
      setEndpointError(error?.message || '无法获取 MCP 地址');
      setEndpoint({
        url: resolveMcpEndpointUrl(MCP_DEFAULT_PORT),
        source: 'frontend_fallback',
        hint: '后端暂不可用，已按当前前端配置的服务器地址本地推导。',
      });
    } finally {
      setEndpointLoading(false);
    }
  }, []);

  const loadKeys = useCallback(async () => {
    setKeysLoading(true);
    try {
      const response = await fetch(`${SERVICE_ENDPOINTS.API_GATEWAY}/api-keys`, {
        headers: authHeaders(),
        cache: 'no-store',
      });
      const data = await readJson<{ items: ApiKeyInfo[]; count: number }>(response);
      setKeys((data.items || []).filter(isMcpKey));
    } catch (error: any) {
      message.error(error?.message || '加载 MCP Key 失败');
      setKeys([]);
    } finally {
      setKeysLoading(false);
    }
  }, []);

  const [refreshing, setRefreshing] = useState(false);

  const refreshAll = useCallback(async () => {
    setRefreshing(true);
    try {
      await Promise.all([loadEndpoint(), loadKeys()]);
    } finally {
      setRefreshing(false);
    }
  }, [loadEndpoint, loadKeys]);

  useEffect(() => {
    void loadEndpoint();
    void loadKeys();
  }, [loadEndpoint, loadKeys]);

  const effectiveEndpoint = useMemo(() => {
    if (endpoint?.url) return endpoint.url;
    return resolveMcpEndpointUrl(MCP_DEFAULT_PORT);
  }, [endpoint?.url]);

  const activeKey = createdKey || keys.find((item) => item.is_active) || keys[0] || null;
  const snippet = useMemo(
    () =>
      JSON.stringify(
        {
          mcpServers: {
            quantmind: {
              url: effectiveEndpoint,
              headers: {
                'X-Access-Key': activeKey?.access_key || '<你的 Access Key>',
                'X-Secret-Key': createdKey?.secret_key || '<你的 Secret Key>',
              },
            },
          },
        },
        null,
        2,
      ),
    [activeKey?.access_key, createdKey?.secret_key, effectiveEndpoint],
  );

  const copySnippet = async () => {
    try {
      await navigator.clipboard.writeText(snippet);
      message.success('配置已复制');
    } catch {
      message.error('复制失败，请手动选中复制');
    }
  };

  const createKey = async () => {
    setCreating(true);
    try {
      const response = await fetch(`${SERVICE_ENDPOINTS.API_GATEWAY}/api-keys`, {
        method: 'POST',
        headers: authHeaders(true),
        body: JSON.stringify({
          name: `MCP 客户端 ${new Date().toLocaleDateString()}`,
          permissions: MCP_SCOPES,
        }),
      });
      const data = await readJson<CreatedApiKey>(response);
      setCreatedKey(data);
      message.success('MCP Key 已创建，Secret 只显示一次');
      await loadKeys();
    } catch (error: any) {
      message.error(error?.message || '创建 MCP Key 失败');
    } finally {
      setCreating(false);
    }
  };

  const revokeKey = (accessKey: string) => {
    Modal.confirm({
      title: '确认撤销 MCP Key？',
      content: '撤销后使用该 Key 的客户端会立即失效，此操作不可恢复。',
      okText: '确认撤销',
      okType: 'danger',
      cancelText: '取消',
      centered: true,
      onOk: async () => {
        try {
          const response = await fetch(`${SERVICE_ENDPOINTS.API_GATEWAY}/api-keys/${encodeURIComponent(accessKey)}`, {
            method: 'DELETE',
            headers: authHeaders(),
          });
          if (!response.ok) {
            const text = await response.text();
            throw new Error(text || `HTTP ${response.status}`);
          }
          if (createdKey?.access_key === accessKey) setCreatedKey(null);
          message.success('已撤销');
          await loadKeys();
        } catch (error: any) {
          message.error(error?.message || '撤销失败');
        }
      },
    });
  };

  const testHealth = async () => {
    setHealth({ state: 'loading' });
    const healthUrl = resolveMcpHealthUrl(effectiveEndpoint);
    try {
      const response = await fetch(healthUrl, { cache: 'no-store' });
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }
      setHealth({
        state: 'ok',
        tools: typeof data?.tools === 'number' ? data.tools : undefined,
        detail: healthUrl,
      });
    } catch (error: any) {
      setHealth({ state: 'error', detail: error?.message || healthUrl });
    }
  };

  return (
    <div className="space-y-6">
      <div className="bg-white rounded-2xl border border-slate-200 shadow-sm overflow-hidden">
        <div className="p-6 border-b border-slate-100 bg-slate-50/50 flex items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <Plug className="w-5 h-5 text-indigo-500" />
            <div>
              <h2 className="text-base font-black text-slate-800 uppercase tracking-widest">MCP 客户端接入</h2>
              <p className="text-xs text-slate-400 font-medium mt-0.5">
                让 Claude Desktop / Cursor 等 AI 客户端调用模型训练、推理、因子挖掘与回测。
              </p>
            </div>
          </div>
          <Button
            size="small"
            icon={<RefreshCw className="w-3.5 h-3.5" />}
            onClick={refreshAll}
            loading={refreshing}
          >
            刷新
          </Button>
        </div>

        <div className="p-6 space-y-5">
          <div className="rounded-xl border border-slate-100 bg-slate-50/50 p-4">
            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-2 text-sm font-bold text-slate-700">
                <Plug className="w-4 h-4 text-indigo-500" />
                连接地址
                {endpoint?.source === 'env_override' ? (
                  <Tag className="!bg-indigo-50 !text-indigo-600 !border-indigo-100">固定地址</Tag>
                ) : (
                  <Tag className="!bg-emerald-50 !text-emerald-700 !border-emerald-200">动态推导</Tag>
                )}
              </div>
            </div>

            {endpointLoading ? (
              <div className="py-6 flex justify-center"><Spin /></div>
            ) : (
              <>
                <div className="mt-3 flex items-center gap-2">
                  <Input
                    readOnly
                    value={effectiveEndpoint}
                    className="flex-1 rounded-xl"
                    style={{ height: 36, borderRadius: 12 }}
                  />
                  <Button
                    className="flex items-center justify-center"
                    style={{ height: 36 }}
                    icon={<Copy className="w-3.5 h-3.5" />}
                    onClick={() => navigator.clipboard.writeText(effectiveEndpoint).then(() => message.success('地址已复制'))}
                  >
                    复制
                  </Button>
                </div>
                <p className="text-xs text-slate-400 mt-2">
                  {endpoint?.hint || '按当前前端配置的服务器地址动态推导；服务器换 IP 后刷新页面即可更新。'}
                </p>
                {endpointError && (
                  <Alert className="mt-3" type="warning" showIcon message="后端地址接口不可用，已使用本地推导" description={endpointError} />
                )}
              </>
            )}

          </div>

          <div className="rounded-xl border border-slate-100 p-4">
            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-2 text-sm font-bold text-slate-700">
                <KeyRound className="w-4 h-4 text-emerald-500" />
                MCP 访问 Key
              </div>
              <div className="flex items-center gap-2">
                <Button size="small" type="primary" icon={<Plus className="w-3.5 h-3.5" />} onClick={createKey} loading={creating}>
                  新建 MCP Key
                </Button>
              </div>
            </div>

            <p className="text-xs text-slate-400 mt-2">
              仅需 <code>quant.read</code> 与 <code>task.run</code> 两个权限。Secret 只在创建时显示一次。
            </p>

            {createdKey?.secret_key && (
              <Alert
                className="mt-3"
                type="success"
                showIcon
                message="MCP Key 已创建，请立即复制 Secret"
                description={
                  <div className="space-y-1 text-xs">
                    <div><span className="text-slate-400">Access Key：</span><code>{createdKey.access_key}</code></div>
                    <div className="break-all"><span className="text-slate-400">Secret Key：</span><code>{createdKey.secret_key}</code></div>
                  </div>
                }
              />
            )}

            <div className="mt-3 space-y-2">
              {keysLoading ? (
                <div className="py-4 flex justify-center"><Spin size="small" /></div>
              ) : keys.length === 0 ? (
                <div className="text-sm text-slate-400 py-3">还没有 MCP Key，点击“新建 MCP Key”。</div>
              ) : (
                keys.map((key) => (
                  <div key={key.access_key} className="flex items-center justify-between gap-3 rounded-lg border border-slate-100 px-3 py-2">
                    <div className="min-w-0">
                      <div className="flex items-center gap-2 text-sm font-medium text-slate-700">
                        <span className="truncate">{key.name || '未命名 Key'}</span>
                        {key.is_active ? <Tag className="!bg-emerald-50 !text-emerald-700 !border-emerald-200">启用</Tag> : <Tag className="!bg-slate-50 !text-slate-500 !border-slate-200">停用</Tag>}
                      </div>
                      <div className="text-xs text-slate-400 font-mono truncate">{key.access_key}</div>
                      <div className="text-[11px] text-slate-400">
                        权限：{(key.permissions || []).join(', ') || '无'} · 创建：{key.created_at ? new Date(key.created_at).toLocaleString() : '—'}
                      </div>
                    </div>
                    <Button danger size="small" icon={<Trash2 className="w-3.5 h-3.5" />} onClick={() => revokeKey(key.access_key)}>
                      撤销
                    </Button>
                  </div>
                ))
              )}
            </div>
          </div>

          <div className="rounded-xl border border-slate-100 p-4">
            <div className="flex items-center justify-between gap-3">
              <div className="text-sm font-bold text-slate-700">客户端配置</div>
              <div className="flex items-center gap-2">
                <Button size="small" icon={<Copy className="w-3.5 h-3.5" />} onClick={copySnippet}>复制配置</Button>
                <Button size="small" icon={<CheckCircle2 className="w-3.5 h-3.5" />} onClick={testHealth} loading={health.state === 'loading'}>
                  测试连接
                </Button>
              </div>
            </div>
            <pre className="mt-3 max-h-64 overflow-auto rounded-lg bg-slate-900 text-slate-100 text-xs p-4">
              {snippet}
            </pre>
            {health.state === 'ok' && (
              <p className="text-xs text-emerald-600 mt-2 flex items-center gap-1">
                <CheckCircle2 className="w-3.5 h-3.5" />
                连接正常{typeof health.tools === 'number' ? `，当前注册 ${health.tools} 个工具` : ''}
              </p>
            )}
            {health.state === 'error' && (
              <p className="text-xs text-red-500 mt-2 flex items-center gap-1">
                <AlertCircle className="w-3.5 h-3.5" />
                连接失败：{health.detail}
              </p>
            )}
            {!createdKey?.secret_key && (
              <p className="text-xs text-slate-400 mt-2">
                已存在的 Key 无法再次查看 Secret；需要完整配置时请新建 Key 或先轮换 Secret。
              </p>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};

export default McpSettings;
