export type Permissions = {
  role: string | null;
  role_label?: string | null;
  actions: string[];
  scope?: string | null;
  audit_filter?: boolean | string | null;
};

export type Account = {
  id: string;
  kind: "internal" | "external" | string;
  login_name: string;
  display_name: string;
  role?: string | null;
  must_change_password: boolean;
};

export type Session = {
  authenticated: boolean;
  via?: string;
  account?: Account | null;
  permissions?: Permissions;
  expires_at: number;
  ttl?: number;
  idle_ttl?: number;
  idle_expires_at?: number;
};

export type InviteInfo = {
  valid: boolean;
  reason?: string;
  account_id?: string;
  login_name?: string;
  display_name?: string;
  expires_at?: number;
};

export type ResetInfo = {
  valid: boolean;
  reason?: string;
  login_name?: string;
  display_name?: string;
  expires_at?: string;
};

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

async function errorMessage(res: Response, fallback: string): Promise<string> {
  const body = (await res.json().catch(() => ({}))) as { error?: string; message?: string; retry_after?: number };
  if (body.message) return body.message;
  const map: Record<string, string> = {
    invalid_credentials: "登录名或密码不正确",
    too_many_attempts: body.retry_after ? `尝试次数过多，请 ${body.retry_after} 秒后再试` : "尝试次数过多，请稍后再试",
    admin_db_unavailable: "管理库不可用，请联系管理员",
    invite_invalid: "邀请链接无效",
    invite_expired: "邀请链接已过期",
    invite_used: "邀请链接已使用",
    current_password_invalid: "当前密码不正确",
    password_same: "新密码不能与当前密码相同",
    password_state_changed: "密码状态已变化，请重新登录后再试",
    admin_password_invalid: "管理员密码不正确",
    password_policy: "密码至少 12 个字符",
    password_mismatch: "两次输入的密码不一致",
    reset_invalid: "重置链接无效",
    reset_expired: "重置链接已过期",
    reset_used: "重置链接已使用",
  };
  return map[body.error ?? ""] ?? `${fallback}（HTTP ${res.status}）`;
}

export async function getSession(): Promise<Session | null> {
  const res = await fetch(`${BASE}/api/auth/session`, { headers: { Accept: "application/json" } });
  if (res.status === 401) return null;
  if (!res.ok) throw new Error(`session ${res.status}`);
  return (await res.json()) as Session;
}

export async function loginWithPassword(username: string, password: string): Promise<{ ok: true } | { ok: false; error: string }> {
  const res = await fetch(`${BASE}/api/auth/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  if (res.ok) return { ok: true };
  return { ok: false, error: await errorMessage(res, "登录失败") };
}

export async function logout(): Promise<void> {
  await fetch(`${BASE}/api/auth/logout`, { method: "POST" });
}

export async function getInviteInfo(token: string): Promise<InviteInfo> {
  const res = await fetch(`${BASE}/api/auth/invite/info`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ token }),
  });
  if (!res.ok) return { valid: false, reason: "invalid" };
  return (await res.json()) as InviteInfo;
}

export async function acceptInvite(token: string, password: string): Promise<{ ok: true } | { ok: false; error: string }> {
  const res = await fetch(`${BASE}/api/auth/invite/accept`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token, password }),
  });
  if (res.ok) return { ok: true };
  return { ok: false, error: await errorMessage(res, "激活失败") };
}

export async function forgotPassword(login: string): Promise<{ ok: true; message: string } | { ok: false; error: string }> {
  const res = await fetch(`${BASE}/api/auth/forgot-password`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ login_name: login }),
  });
  if (res.ok) {
    const body = (await res.json().catch(() => ({}))) as { message?: string };
    return { ok: true, message: body.message ?? "如果该账号存在，重置链接已发送到账号邮箱" };
  }
  return { ok: false, error: await errorMessage(res, "提交找回请求失败") };
}

export async function getResetPasswordInfo(token: string): Promise<ResetInfo> {
  const res = await fetch(`${BASE}/api/auth/reset-password/info`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ token }),
  });
  if (!res.ok) return { valid: false, reason: "invalid" };
  return (await res.json()) as ResetInfo;
}

export async function acceptResetPassword(token: string, password: string, confirm_password: string): Promise<{ ok: true } | { ok: false; error: string }> {
  const res = await fetch(`${BASE}/api/auth/reset-password/accept`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token, password, confirm_password }),
  });
  if (res.ok) return { ok: true };
  return { ok: false, error: await errorMessage(res, "重置密码失败") };
}

export async function changePassword(currentPassword: string, newPassword: string): Promise<{ ok: true } | { ok: false; error: string }> {
  const res = await fetch(`${BASE}/api/auth/password/change`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
  });
  if (res.status === 401) window.dispatchEvent(new Event("agw:unauthorized"));
  if (res.ok) return { ok: true };
  return { ok: false, error: await errorMessage(res, "修改密码失败") };
}
