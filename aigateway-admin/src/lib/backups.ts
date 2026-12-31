/** M0.7：数据库备份清单与触发备份（只读列表 + ops.run 守卫的备份触发）。 */
import { confirmHeaders } from "@/lib/confirm";

export type BackupStoreEntry = {
  name: string;
  file: string;
  bytes: number;
  sha256: string;
  method?: string;
};

export type BackupBundleRow = {
  name: string;
  created_at: string;
  total_bytes: number;
  stores: BackupStoreEntry[];
  locations: string[];
  valid: boolean;
  error: string | null;
};

export type BackupDirRow = {
  path: string;
  exists: boolean;
  readable: boolean;
  error: string | null;
};

export type SystemBackups = {
  sampled_at: string;
  dirs: BackupDirRow[];
  bundles: BackupBundleRow[];
};

export type BackupCreateReport = {
  mode: string;
  ok: boolean;
  exit_code: number;
  created_at?: string;
  bundle?: string;
  dirs?: string[];
  stores?: BackupStoreEntry[];
  error?: string;
};

export type BackupCreateResult = {
  ok: boolean;
  exit_code: number;
  report: BackupCreateReport;
};

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

async function call(path: string, init?: RequestInit): Promise<unknown> {
  const res = await fetch(BASE + path, {
    ...init,
    headers: { Accept: "application/json", ...(init?.headers ?? {}) },
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  if (!res.ok) {
    const detail = typeof body.detail === "string" ? body.detail : "";
    const error = typeof body.error === "string" ? body.error : "HTTP " + res.status;
    throw new Error(detail || error);
  }
  return body;
}

export async function fetchSystemBackups(): Promise<SystemBackups> {
  return (await call("/api/system/backups")) as SystemBackups;
}

export async function createSystemBackup(confirmToken?: string): Promise<BackupCreateResult> {
  return (await call("/api/system/backups", {
    method: "POST",
    headers: confirmHeaders(confirmToken),
  })) as BackupCreateResult;
}
