/** 错误归一化：页面只需要「是不是没登录」和「给用户看的一句话」。 */

export function isUnauthorized(err: unknown): boolean {
  const status = (err as { response?: { status?: number } })?.response?.status;
  return status === 401 || status === 403;
}

export function errText(err: unknown): string {
  const e = err as { response?: { data?: { detail?: unknown; message?: unknown } }; message?: string };
  const detail = e?.response?.data?.detail ?? e?.response?.data?.message;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (detail && typeof detail === 'object' && 'message' in detail) {
    const m = (detail as { message?: unknown }).message;
    if (typeof m === 'string') return m;
  }
  return e?.message || '网络异常，请稍后重试';
}

/** 桌面端登录页（主站是 Hash 路由） */
export const LOGIN_URL = '/#/auth/login';
