/** M2.5 已有接入方同步上游模型清单：检测差异的返回结构与待确认的 endpoint.upsert 候选。
 *  只做纯数据拼装与错误文案；应用仍走 /api/change/plan + apply。 */

export type ModelSyncLine = {
  endpoint_id: string;
  native_format: string;
  base_url: string;
  conflict: boolean;
  conflict_reason: string | null;
  op?: Record<string, unknown>;
};

export type ModelSyncNewModel = {
  id: string;
  name: string;
  client: string;
  upstream: string;
  selectable: boolean;
  lines: ModelSyncLine[];
};

export type ModelSyncLocalOnly = {
  model_name: string;
  upstream_model: string;
  endpoint_ids: string[];
};

export type ProviderModelSyncResult = {
  ok: true;
  provider_id: string;
  preset_id: string;
  preset_name: string;
  protocols: string[];
  remote_count: number;
  existing_count: number;
  new_count: number;
  local_only_count: number;
  remote_models: { id: string; name: string }[];
  existing_models: { id: string; name: string; endpoint_ids: string[] }[];
  new_models: ModelSyncNewModel[];
  local_only_models: ModelSyncLocalOnly[];
  sampled_at: string;
};

export type ProviderModelSyncFetchResult =
  | { kind: "ok"; data: ProviderModelSyncResult }
  | { kind: "error"; detail: string };

export type ProviderModelSyncErrorBody = {
  error?: string;
  status?: number;
  detail?: string;
  gateway_status?: number;
};

const BASE = import.meta.env?.VITE_ADMIN_API_BASE ?? "";

const SYNC_ERROR_TEXT: Record<string, string> = {
  invalid_provider_id: "接入方编号不合法",
  registry_not_configured: "管理面没有接登记库",
  registry_unreadable: "登记库读不了",
  provider_not_found: "找不到这个接入方",
  models_url_missing: "这个接入方的模板没有模型列表接口，无法同步",
  credential_unavailable: "密钥不可用：确认密钥已入库，且网关总钥匙配置正确",
  models_unreachable: "模型列表接口连不上",
  models_invalid_json: "模型列表接口返回的不是 JSON",
  gateway_unreachable: "网关不可达",
  gateway_invalid_json: "网关返回格式不对",
  admin_token_not_configured: "管理面没配置网关令牌",
};

export function modelSyncErrorText(body: ProviderModelSyncErrorBody | null | undefined, status?: number): string {
  const payload = body ?? {};
  const code = payload.error ?? "";
  if (code === "models_http_error") return "模型列表接口返回 HTTP " + (payload.status ?? "?");
  if (code && SYNC_ERROR_TEXT[code]) return SYNC_ERROR_TEXT[code];
  if (payload.detail) return payload.detail;
  if (code) return code;
  return status ? "检测失败（HTTP " + status + "）" : "检测失败";
}

export function modelSyncConflictText(reason: string | null | undefined): string {
  if (reason === "endpoint_id_exists") return "生成的线路编号已存在";
  if (reason === "base_url_missing") return "模板缺这个协议的默认地址";
  return "有冲突";
}

/** 默认勾上所有可新增的模型；有冲突的模型不勾也不能勾。 */
export function defaultModelSyncSelection(result: ProviderModelSyncResult): Set<string> {
  return new Set(result.new_models.filter((item) => item.selectable).map((item) => item.id));
}

/** 勾选的模型 × 模板协议 → endpoint.upsert 列表；不可新增的模型不参与。 */
export function buildModelSyncOps(result: ProviderModelSyncResult, selected: Set<string>): Record<string, unknown>[] {
  const ops: Record<string, unknown>[] = [];
  for (const model of result.new_models) {
    if (!model.selectable || !selected.has(model.id)) continue;
    for (const line of model.lines) {
      if (!line.conflict && line.op) ops.push(line.op);
    }
  }
  return ops;
}

export function buildModelSyncTitle(providerName: string, ops: Record<string, unknown>[]): string {
  const lineCount = ops.filter((op) => op.op === "endpoint.upsert").length;
  return "同步 " + providerName + " 的模型清单" + (lineCount ? "（" + lineCount + " 条线路）" : "");
}

export async function fetchProviderModelSync(providerId: string): Promise<ProviderModelSyncFetchResult> {
  let res: Response;
  try {
    res = await fetch(BASE + "/api/providers/" + encodeURIComponent(providerId) + "/model-sync", {
      method: "POST",
      headers: { Accept: "application/json" },
    });
  } catch {
    return { kind: "error", detail: "管理面不可达" };
  }
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    return { kind: "error", detail: "会话已失效，请重新登录" };
  }
  const body = (await res.json().catch(() => ({}))) as Partial<ProviderModelSyncResult> & ProviderModelSyncErrorBody;
  if (!res.ok) return { kind: "error", detail: modelSyncErrorText(body, res.status) };
  if (!body.ok || !Array.isArray(body.new_models)) return { kind: "error", detail: "检测结果格式不对" };
  return { kind: "ok", data: body as ProviderModelSyncResult };
}
