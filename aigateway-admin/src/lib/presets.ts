/** 接入方模板（M2.1）：网关把它编译进二进制，GET /admin/presets 只读暴露。
 *  管理面只做展示与预填；模板变更跟网关版本走，不在这里改。 */

export type PresetModel = {
  /** 客户端写的模型名（组名）。 */
  client: string;
  /** 接入方那边的模型 ID。 */
  upstream: string;
  context_window?: number | null;
  max_output_tokens?: number | null;
  input_modalities?: string[] | null;
  /** 思考档位（M2.1 补）：与 endpoint 的 effort_levels 同一套命名；模板没给就是空。 */
  effort_levels?: string[] | null;
  effort_default?: string | null;
};

/** 模板的余额查询能力声明（M2.6）：老网关没有这个字段，按不支持处理。 */
export type PresetBalance = {
  status?: "supported" | "unsupported" | string | null;
  /** status=unsupported 时的原因码：requires_admin_key / requires_cloud_credentials 等。 */
  reason?: string | null;
  /** status=supported 时的适配器名；前端只做展示，不据此发请求。 */
  adapter?: string | null;
  parser_version?: number | null;
  experimental?: boolean | null;
  currency_hint?: string | null;
};

export type Preset = {
  preset_id: string;
  name: string;
  /** 模板自己那一层的名字（DeepSeek、阿里云…）。可以没有。 */
  family: string | null;
  /** 小标签归类（设计 4.3）：official / cloud / aggregator；空壳模板不填。 */
  category?: string | null;
  /** 支持的协议面，顺序就是默认勾选顺序。 */
  protocols: string[];
  /** 按协议面各给一个默认地址。 */
  base_urls: Record<string, string>;
  /** 图标键：进内置图标集里找图形，不放厂家标志。 */
  icon_key: string;
  brand_color: string;
  website: string | null;
  api_key_url: string | null;
  /** 拉模型列表的地址（GET，OpenAI 兼容的 data[].id）；空壳模板没有。 */
  models_url?: string | null;
  /** 拉模型列表怎么带密钥：bearer / anthropic / none。 */
  models_auth?: string | null;
  /** 余额查询能力声明（M2.6）；旧模板 / 旧网关没有这个字段，保持可选。 */
  balance?: PresetBalance | null;
  default_models: PresetModel[];
};

/** 从接入方模型列表接口拿到的一项。 */
export type ProviderModel = { id: string; name: string };
export type ProviderModelsResult = { kind: "ok"; models: ProviderModel[] } | { kind: "error"; detail: string };

const PROVIDER_MODELS_ERROR: Record<string, string> = {
  api_key_required: "这个模型列表接口要密钥：先在上面填好密钥",
  models_url_missing: "这个模板没有模型列表接口",
  models_unreachable: "模型列表接口连不上",
  models_invalid_json: "模型列表接口返回的不是 JSON",
  preset_not_found: "模板不存在",
  gateway_unreachable: "网关不可达，读不到模板目录",
  admin_token_not_configured: "管理面没配置网关令牌",
};

/** 让管理面服务端按模板里的 models_url 去拉模型列表（浏览器直连会被跨域拦住，也避免任意 URL 注入）。 */
export async function fetchProviderModels(presetId: string, apiKey: string): Promise<ProviderModelsResult> {
  let res: Response;
  try {
    res = await fetch(BASE + "/api/provider-models", {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ preset_id: presetId, api_key: apiKey }),
    });
  } catch {
    return { kind: "error", detail: "管理面不可达" };
  }
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    return { kind: "error", detail: "会话已失效，请重新登录" };
  }
  const body = (await res.json().catch(() => ({}))) as {
    models?: ProviderModel[];
    error?: string;
    detail?: string;
    status?: number;
  };
  if (!res.ok) {
    if (body.error === "models_http_error") {
      return { kind: "error", detail: "模型列表接口返回 HTTP " + (body.status ?? "?") };
    }
    return { kind: "error", detail: PROVIDER_MODELS_ERROR[body.error ?? ""] ?? body.detail ?? body.error ?? "HTTP " + res.status };
  }
  return { kind: "ok", models: body.models ?? [] };
}

export type PresetsState = { kind: "ok"; presets: Preset[] } | { kind: "unavailable"; detail: string };

const BASE = (import.meta as { env?: Record<string, string> }).env?.VITE_ADMIN_API_BASE ?? "";

export async function fetchPresets(): Promise<PresetsState> {
  let res: Response;
  try {
    res = await fetch(BASE + "/api/presets", { headers: { Accept: "application/json" } });
  } catch {
    return { kind: "unavailable", detail: "管理面不可达，模板目录读不到" };
  }
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    return { kind: "unavailable", detail: "会话已失效，请重新登录" };
  }
  // 网关这版还没挂 /admin/presets（模板随二进制发布）：不是错误，是「还没有」
  if (res.status === 404) {
    return { kind: "unavailable", detail: "这版网关还没有模板目录，升级网关后出现；现在只能走自定义" };
  }
  const body = (await res.json().catch(() => ({}))) as { presets?: Preset[]; error?: string; detail?: string };
  if (!res.ok) {
    return { kind: "unavailable", detail: body.error === "gateway_unreachable" ? "网关不可达，模板目录读不到" : body.detail || body.error || "HTTP " + res.status };
  }
  return { kind: "ok", presets: body.presets ?? [] };
}

/** 小标签文案：官方 / 云厂商 / 聚合网关。老网关没有 category 时退回 family。 */
export const PRESET_CATEGORY_LABEL: Record<string, string> = {
  official: "官方",
  cloud: "云厂商",
  aggregator: "聚合网关",
};

export function presetCategoryLabel(preset: Preset): string {
  if (preset.category) return PRESET_CATEGORY_LABEL[preset.category] ?? preset.category;
  return preset.family ?? "";
}

/** 类型标签：模板键换成模板名；认不出来（或没有这一列）都叫「未分类」。 */
export function presetName(presets: Preset[], type: string | null | undefined): string {
  if (!type) return "未分类";
  const hit = presets.find((preset) => preset.preset_id === type);
  if (hit) return hit.name;
  return type === "custom" ? "自定义" : "未分类";
}

/** 名称转编号建议：只留小写字母与数字，连成一段；中文名转不出东西就返回空串，由用户自己填。 */
export function slugFromName(name: string): string {
  const ascii = name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return ascii.slice(0, 48);
}

/** 新建接入方向导的模板分类：官方 / 云厂商 / 聚合网关；自定义与缺分类的模板放 extras。 */
export type PresetTabKey = "official" | "cloud" | "aggregator";

export type PresetTab = {
  key: PresetTabKey;
  label: string;
  presets: Preset[];
};

export type WizardPresetGroups = {
  tabs: PresetTab[];
  extras: Preset[];
};

const PRESET_TAB_KEYS: PresetTabKey[] = ["official", "cloud", "aggregator"];

export function groupPresetsForWizard(presets: ReadonlyArray<Preset | null | undefined> | null | undefined): WizardPresetGroups {
  const list = Array.isArray(presets) ? presets.filter((preset): preset is Preset => Boolean(preset && typeof preset === "object")) : [];
  const buckets: Record<PresetTabKey, Preset[]> = { official: [], cloud: [], aggregator: [] };
  const extras: Preset[] = [];
  for (const preset of list) {
    if (preset.preset_id === "custom") {
      extras.push(preset);
      continue;
    }
    const key = (preset.category ?? "").trim().toLowerCase();
    if (key === "official" || key === "cloud" || key === "aggregator") {
      buckets[key].push(preset);
    } else {
      extras.push(preset);
    }
  }
  return {
    tabs: PRESET_TAB_KEYS.map((key) => ({ key, label: PRESET_CATEGORY_LABEL[key], presets: buckets[key] })),
    extras,
  };
}
