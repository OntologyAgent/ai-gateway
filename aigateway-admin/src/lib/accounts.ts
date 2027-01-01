import type { InviteInfo } from "@/lib/auth";
import { confirmHeaders } from "@/lib/confirm";
import { classifyResetLinkResult, type ResetLinkResult } from "@/lib/userAuthActions";

export type AccountRow = {
  id: string;
  kind: "internal" | "external" | string;
  login_name: string;
  display_name: string;
  role?: string | null;
  status: "invited" | "active" | "disabled" | string;
  must_change_password: boolean;
  created_by: string | null;
  created_at: string | null;
  last_login_at: string | null;
  disabled_at: string | null;
};

export type AccountInvite = { token: string; link: string; expires_at: number };

export type AuthEvent = {
  id: number;
  ts: string;
  event: string;
  actor_id: string | null;
  target_account_id: string | null;
  login_name: string | null;
  source_ip: string | null;
  user_agent: string | null;
  method: string | null;
  result: string;
  detail?: unknown;
};

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", Accept: "application/json", ...(init?.headers ?? {}) },
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("未登录");
  }
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  if (!res.ok) {
    throw new Error(typeof body.message === "string" ? body.message : `请求失败（HTTP ${res.status}）`);
  }
  return body as T;
}

export async function listAccounts(): Promise<AccountRow[]> {
  const data = await request<{ accounts: AccountRow[] }>("/api/auth/accounts");
  return data.accounts ?? [];
}

export async function createAccount(
  input: { user_id?: string; login_name: string; kind: string; display_name: string; role?: string },
  confirmToken?: string,
): Promise<{ account: AccountRow; invite?: AccountInvite }> {
  return request("/api/auth/accounts", {
    method: "POST",
    body: JSON.stringify({ ...input, invite: true }),
    headers: confirmHeaders(confirmToken),
  });
}

export async function setAccountRole(
  id: string,
  role: string,
  confirmToken?: string,
): Promise<{ account: AccountRow; revoked_sessions?: number }> {
  return request(`/api/auth/accounts/${encodeURIComponent(id)}/role`, {
    method: "POST",
    body: JSON.stringify({ role }),
    headers: confirmHeaders(confirmToken),
  });
}

export async function disableAccount(id: string, confirmToken?: string): Promise<AccountRow> {
  const data = await request<{ account: AccountRow }>(`/api/auth/accounts/${encodeURIComponent(id)}/disable`, {
    method: "POST",
    headers: confirmHeaders(confirmToken),
  });
  return data.account;
}

export async function enableAccount(id: string, confirmToken?: string): Promise<AccountRow> {
  const data = await request<{ account: AccountRow }>(`/api/auth/accounts/${encodeURIComponent(id)}/enable`, {
    method: "POST",
    headers: confirmHeaders(confirmToken),
  });
  return data.account;
}

export async function inviteAccount(id: string, confirmToken?: string): Promise<{ account: AccountRow; invite: AccountInvite }> {
  return request(`/api/auth/accounts/${encodeURIComponent(id)}/invite`, {
    method: "POST",
    headers: confirmHeaders(confirmToken),
  });
}

export async function resetAccountPassword(
  id: string,
  newPassword: string,
  adminPassword: string,
  confirmToken?: string,
): Promise<AccountRow> {
  const data = await request<{ account: AccountRow }>(`/api/auth/accounts/${encodeURIComponent(id)}/reset-password`, {
    method: "POST",
    body: JSON.stringify({ new_password: newPassword, admin_password: adminPassword }),
    headers: confirmHeaders(confirmToken),
  });
  return data.account;
}

export type SessionRow = {
  id: string;
  created_at: number;
  expires_at: number;
  last_seen_at: number;
  source_ip: string | null;
  user_agent: string | null;
  is_current: boolean;
};

export async function listSessions(): Promise<SessionRow[]> {
  const data = await request<{ sessions: SessionRow[] }>("/api/auth/sessions");
  return data.sessions ?? [];
}

export async function revokeSession(id: string): Promise<void> {
  await request(`/api/auth/sessions/${encodeURIComponent(id)}`, { method: "DELETE" });
}

export async function revokeOtherSessions(): Promise<number> {
  const data = await request<{ revoked: number }>("/api/auth/sessions/revoke-others", { method: "POST" });
  return data.revoked ?? 0;
}

export async function listAuthEvents(limit = 50): Promise<AuthEvent[]> {
  const data = await request<{ events: AuthEvent[] }>(`/api/auth/events?limit=${limit}`);
  return data.events ?? [];
}

export type { InviteInfo };

export type AccountDetail = {
  account: AccountRow & { role?: string | null };
  sessions: SessionRow[];
};

export async function getAccountDetail(id: string): Promise<AccountDetail | null> {
  const res = await fetch(`${BASE}/api/auth/accounts/${encodeURIComponent(id)}`, { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("未登录");
  }
  if (res.status === 404) return null;
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  if (!res.ok) {
    throw new Error(typeof body.message === "string" ? body.message : `请求失败（HTTP ${res.status}）`);
  }
  return body as unknown as AccountDetail;
}

export async function issueResetLink(id: string): Promise<ResetLinkResult> {
  const res = await fetch(`${BASE}/api/auth/accounts/${encodeURIComponent(id)}/reset-link`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: "{}",
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
  }
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  return classifyResetLinkResult(res.status, body);
}

export async function revokeAccountSession(accountId: string, sessionId: string): Promise<void> {
  await request(`/api/auth/accounts/${encodeURIComponent(accountId)}/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
}

export async function revokeAllAccountSessions(accountId: string): Promise<number> {
  const data = await request<{ revoked: number }>(`/api/auth/accounts/${encodeURIComponent(accountId)}/sessions/revoke-all`, {
    method: "POST",
    body: "{}",
  });
  return data.revoked ?? 0;
}
