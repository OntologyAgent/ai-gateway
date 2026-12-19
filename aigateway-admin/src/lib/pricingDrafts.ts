/** 官方计价草案（V1.2 WP5D-1）：只读接口 GET /api/pricing/official-drafts 的类型与请求封装。 */

export type DraftSource = {
  kind: string;
  label: string;
  url: string;
  captured_at: string;
  template_version: string;
  proposal_id?: string;
};

export type DraftEvidence = {
  excerpt: string;
  url?: string;
  observed_at?: string;
  source_id?: string;
};

export type DraftMatch = {
  provider_id: string;
  preset_id: string;
  model: string;
  native_format: string;
  currency: string;
};

export type PriceDraftFields = {
  id: string;
  provider_id: string;
  model: string;
  native_format: string;
  currency: string;
  input_price_micros: number | null;
  output_price_micros: number | null;
  cache_read_price_micros: number | null;
  cache_write_price_micros: number | null;
  effective_from: string | null;
  effective_to: string | null;
  note: string | null;
};

export type PriceDraft = {
  mode: "new" | "next_version" | string;
  entry_id: string;
  latest_version: number | null;
  suggested_effective_from: string | null;
  fields: PriceDraftFields;
};

export type RuleDraftFields = {
  id: string;
  provider_id: string;
  model: string;
  native_format: string;
  currency: string;
  effective_from: string | null;
  effective_to: string | null;
  base_price_id: string | null;
  pricing_model_type: string;
  rule_json: Record<string, unknown>;
  note: string | null;
};

export type RuleDraft = {
  mode: "new" | "next_version" | string;
  entry_id: string;
  latest_version: number | null;
  suggested_effective_from: string | null;
  fields: RuleDraftFields;
};

export type PricingDraft = {
  draft_id: string;
  source: DraftSource;
  match: DraftMatch;
  base_price: PriceDraft | null;
  rule: RuleDraft | null;
  needs_review: boolean;
  review_reasons: string[];
  unmodeled_terms: string[];
  evidence?: DraftEvidence[];
};

export type OfficialDraftsPayload = {
  sampled_at: string;
  template_version: string;
  drafts: PricingDraft[];
};

export type DraftQuery = {
  provider_id: string;
  model: string;
  preset_id?: string;
  native_format?: string;
  currency?: string;
};

export const DRAFT_REASON_LABEL: Record<string, string> = {
  effective_from_missing: "未给出建议生效起，需手动填写",
  effective_from_must_be_after_latest: "建议生效起不晚于最近版本起点，需另行填写",
  effective_from_overlaps_latest: "建议生效起与最近版本有效期重叠，需另行填写",
  tracking_proposal_differs_from_template: "上游提案与官方模板数值不一致，以提案为准，请核对",
  tracking_proposal_requires_review: "上游提案标记需人工核对",
  tracking_proposal_effective_from_missing: "上游提案缺少生效起，请先在上游跟踪提案里补齐",
  tracking_proposal_unreadable_fields: "上游提案含无法识别的字段值，已忽略该字段",
};

export function draftReasonLabel(reason: string): string {
  return DRAFT_REASON_LABEL[reason] ?? reason;
}

export function draftModeLabel(part: { mode: string; latest_version: number | null }): string {
  if (part.mode === "next_version") {
    return "发布新版本（当前最新 v" + (part.latest_version ?? "?") + "）";
  }
  return "新建条目";
}

/** 草案唯一键：同一模板条目在不同模型/协议/币种下会生成不同草案。 */
export function draftKey(draft: PricingDraft): string {
  const match = draft.match;
  return [draft.draft_id, match.provider_id, match.model, match.native_format, match.currency].join("|");
}

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

export async function fetchOfficialDrafts(query: DraftQuery): Promise<PricingDraft[]> {
  const params = new URLSearchParams();
  params.set("provider_id", query.provider_id);
  params.set("model", query.model);
  if (query.preset_id) params.set("preset_id", query.preset_id);
  if (query.native_format) params.set("native_format", query.native_format);
  if (query.currency) params.set("currency", query.currency);
  const res = await fetch(BASE + "/api/pricing/official-drafts?" + params.toString(), {
    headers: { Accept: "application/json" },
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string; detail?: string };
    throw new Error(body.detail || body.error || "HTTP " + res.status);
  }
  const payload = (await res.json()) as OfficialDraftsPayload;
  return payload.drafts ?? [];
}

function dedupeDrafts(list: PricingDraft[]): PricingDraft[] {
  const seen = new Set<string>();
  const out: PricingDraft[] = [];
  for (const draft of list) {
    const key = draftKey(draft);
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(draft);
  }
  return out;
}

/** 新建向导用：按所选模型并行请求草案；单个模型失败只隐藏该模型草案，不阻断接入。 */
export async function fetchDraftsForWizard(providerId: string, presetId: string, models: string[]): Promise<PricingDraft[]> {
  const unique = [...new Set(models.map((item) => item.trim()).filter(Boolean))];
  if (!providerId || unique.length === 0) return [];
  const results = await Promise.all(
    unique.map((model) =>
      fetchOfficialDrafts({ provider_id: providerId, model, preset_id: presetId || undefined }).catch(() => [] as PricingDraft[])
    )
  );
  return dedupeDrafts(results.flat());
}

/** 已接入方详情页用：不传 preset_id，由服务端按 providers.type / provider_id 兜底匹配。 */
export async function fetchDraftsForProvider(providerId: string, models: string[]): Promise<PricingDraft[]> {
  const unique = [...new Set(models.map((item) => item.trim()).filter(Boolean))];
  if (!providerId || unique.length === 0) return [];
  const results = await Promise.all(
    unique.map((model) =>
      fetchOfficialDrafts({ provider_id: providerId, model }).catch(() => [] as PricingDraft[])
    )
  );
  return dedupeDrafts(results.flat());
}
