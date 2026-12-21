/** 结算单与导出（V1.1 阶段 4，M5.6 / M5.7）前端类型与接口封装。 */

export type StatementApiLine = {
  org_id: string;
  project_id?: string;
  model: string;
  endpoint_id?: string;
  provider_id?: string;
  currency: string;
  priced: boolean;
  calls: number;
  tokens_in: number;
  tokens_out: number;
  cached_tokens?: number;
  cost_micros: number;
  implied_unit_price_micros?: number | null;
  unpriced_calls?: number;
  unpriced_tokens?: number;
  reasons?: string[];
};

export type StatementUnpriced = {
  events: number;
  tokens: number;
  total_events: number;
  total_tokens: number;
  ratio?: number | null;
  by_reason?: Record<string, number>;
  note?: string;
};

export type StatementSubscriptionLine = {
  holding_id: string;
  provider_id?: string;
  org_id?: string;
  project_id?: string;
  model?: string;
  virtual_key_id?: string;
  currency: string;
  event_count?: number;
  tokens_total?: number;
  weight_value?: number;
  weight_basis?: string;
  amount_micros: number;
  reference_unit_price_micros?: number | null;
  unallocated?: boolean;
  unallocated_reason?: string | null;
};

export type StatementBill = {
  id: string;
  holding_id: string;
  provider_id?: string;
  currency: string;
  amount_micros: number;
  source?: string;
  invoice_ref?: string;
  note?: string;
  confirmed?: boolean;
};

export type StatementAdjustment = {
  id: string;
  target?: Record<string, unknown>;
  amount_micros: number;
  currency: string;
  reason: string;
  created_at?: string;
  created_by?: string | null;
};

export type StatementCurrencyTotal = {
  api_amount_micros: number;
  subscription_amount_micros: number;
  adjustment_amount_micros: number;
  total_micros: number;
};

export type StatementSnapshot = {
  period: string;
  org_id: string;
  day_offset_minutes: number;
  period_start: string;
  period_end: string;
  source_recompute_run_id: string;
  source_recompute_version: number;
  source_allocation_run_id: string;
  api: {
    lines: StatementApiLine[];
    currency_totals: Record<string, { amount_micros: number; calls: number; tokens_in: number; tokens_out: number; cached_tokens?: number }>;
    unpriced: StatementUnpriced;
    unpriced_note: string;
  };
  subscription: {
    lines: StatementSubscriptionLine[];
    unallocated_lines: StatementSubscriptionLine[];
    bills: StatementBill[];
    no_bills: boolean;
    currency_totals: Record<string, number>;
    unrated: {
      events: number;
      tokens: number;
      total_events: number;
      total_tokens: number;
      ratio?: number | null;
      by_reason?: Record<string, number>;
    };
  };
  adjustments: StatementAdjustment[];
  unmatched_adjustments: number;
  totals: { by_currency: Record<string, StatementCurrencyTotal> };
  created_at?: string;
  version?: number;
  id?: string;
};

export type StatementSummary = {
  id: string;
  period: string;
  org_id: string;
  version: number;
  change_id?: string;
  actor?: string | null;
  source_ip?: string | null;
  reason?: string | null;
  note?: string | null;
  created_at?: string | null;
  day_offset_minutes: number;
  period_start?: string | null;
  period_end?: string | null;
  source_recompute_run_id?: string;
  source_recompute_version?: number;
  source_allocation_run_id?: string | null;
  totals: { by_currency: Record<string, StatementCurrencyTotal> };
  sha256?: string;
};

export type StatementDetail = StatementSummary & { snapshot: StatementSnapshot };

export type ExportRun = {
  id: string;
  kind: string;
  format: string;
  period?: string | null;
  org_id?: string | null;
  statement_id?: string | null;
  actor?: string | null;
  source_ip?: string | null;
  reason?: string | null;
  rows: number;
  max_rows: number;
  truncated: boolean;
  byte_size: number;
  sha256: string;
  signature: string;
  reauth_used: boolean;
  params?: Record<string, unknown>;
  created_at?: string | null;
};

export type ExportRequest = {
  kind: "usage_events" | "cost_lines" | "settlement_statement";
  format: "csv" | "parquet" | "pdf";
  period?: string;
  org_id?: string;
  statement_id?: string;
  reason?: string;
};

export type ExportDownload = {
  blob: Blob;
  filename: string;
  exportId: string;
  rows: number;
  truncated: boolean;
  sha256: string;
  signature: string;
};

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

async function call<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(BASE + url, {
    ...init,
    headers: { Accept: "application/json", ...(init?.body ? { "Content-Type": "application/json" } : {}), ...(init?.headers ?? {}) },
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await res.json().catch(() => ({}))) as { error?: string; detail?: string; message?: string };
  if (!res.ok) throw new Error(body.detail || body.message || body.error || "HTTP " + res.status);
  return body as T;
}

export function fetchStatements(params: { period?: string; org_id?: string; limit?: number } = {}): Promise<{ sampled_at: string; period?: string | null; org_id?: string | null; statements: StatementSummary[] }> {
  const search = new URLSearchParams();
  if (params.period) search.set("period", params.period);
  if (params.org_id) search.set("org_id", params.org_id);
  if (params.limit) search.set("limit", String(params.limit));
  const q = search.toString();
  return call("/api/costs/statements" + (q ? "?" + q : ""));
}

export function fetchStatement(id: string): Promise<StatementDetail> {
  return call("/api/costs/statements/" + encodeURIComponent(id));
}

export function fetchExportRuns(limit = 30): Promise<{ sampled_at: string; runs: ExportRun[] }> {
  return call("/api/exports/runs?limit=" + encodeURIComponent(String(limit)));
}

export function reauthExport(body: ExportRequest & { password: string }): Promise<{ ok: boolean; reauth_token: string; expires_in: number }> {
  return call("/api/auth/reauth-export", { method: "POST", body: JSON.stringify(body) });
}

function filenameFromDisposition(value: string | null, fallback: string): string {
  if (!value) return fallback;
  const match = /filename="?([^";]+)"?/i.exec(value);
  return match?.[1] || fallback;
}

export async function exportFile(body: ExportRequest, reauthToken: string): Promise<ExportDownload> {
  const res = await fetch(BASE + "/api/exports", {
    method: "POST",
    headers: { Accept: "*/*", "Content-Type": "application/json", "X-Reauth-Token": reauthToken },
    body: JSON.stringify(body),
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    const payload = (await res.json().catch(() => ({}))) as { error?: string; detail?: string; message?: string };
    throw new Error(payload.detail || payload.message || payload.error || "HTTP " + res.status);
  }
  const blob = await res.blob();
  const fallback = body.statement_id
    ? `settlement-${body.statement_id}.${body.format}`
    : `${body.kind}-${body.period ?? ""}.${body.format}`;
  return {
    blob,
    filename: filenameFromDisposition(res.headers.get("content-disposition"), fallback),
    exportId: res.headers.get("x-export-id") ?? "",
    rows: Number(res.headers.get("x-export-rows") ?? 0),
    truncated: res.headers.get("x-export-truncated") === "1",
    sha256: res.headers.get("x-export-sha256") ?? "",
    signature: res.headers.get("x-export-signature") ?? "",
  };
}

export function triggerDownload(download: ExportDownload): void {
  const url = URL.createObjectURL(download.blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = download.filename;
  anchor.style.display = "none";
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
