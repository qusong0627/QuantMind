/** 移动端登录态：和桌面端共用同一套 localStorage（同源）。 */

import { authService } from '../features/auth/services/authService';

export function hasToken(): boolean {
  try {
    return Boolean(localStorage.getItem('access_token'));
  } catch {
    return false;
  }
}

export function clearSession(): void {
  try {
    localStorage.removeItem('access_token');
    localStorage.removeItem('refresh_token');
    localStorage.removeItem('user');
  } catch {
    /* 隐私模式忽略 */
  }
}

export async function login(username: string, password: string, tenantId?: string): Promise<void> {
  await authService.login({
    email_or_username: username.trim(),
    password,
    remember_me: true,
    ...(tenantId?.trim() ? { tenant_id: tenantId.trim() } : {}),
  });
}
