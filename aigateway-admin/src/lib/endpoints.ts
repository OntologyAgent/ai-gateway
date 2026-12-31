export type Endpoint = {
  id: string;
  provider_id: string;
  provider_name: string;
  credential_ref: string;
  model_name: string;
  native_format: "anthropic_messages" | "openai_chat" | "openai_responses" | string;
  upstream_model: string;
  base_url: string;
  model_kind: string;
  priority: number;
  enabled: boolean;
  model_version: string | null;
  context_window: number | null;
  max_output_tokens: number | null;
  /** #349：对 OpenAI Chat 上游启用 MCP 桥接；默认关闭，只有 openai_chat 可开。 */
  mcp_bridge_enabled: boolean;
  /** 展示用字段，只登记、不参与选路。老库可能没有这几列，缺列时接口不带这个键；
   *  带了但为 null 表示「没登记」，effort_levels 为 [] 表示「登记过、这个模型不提供档位」。 */
  input_modalities?: string[] | null;
  effort_levels?: string[] | null;
  effort_default?: string | null;
};

export type EndpointsPayload = { sampled_at: string; endpoints: Endpoint[] };

/** 侧栏徽标用：任何一次 fetchEndpoints 成功都会刷新它，页面和侧栏看的是同一份数据。 */
export type EndpointCounts = { total: number; enabled: number; loaded: boolean };

const BASE = (import.meta as { env?: Record<string, string> }).env?.VITE_ADMIN_API_BASE ?? "";

let counts: EndpointCounts = { total: 0, enabled: 0, loaded: false };
const listeners = new Set<() => void>();
const emit = () => listeners.forEach((listener) => listener());

export function subscribeEndpointCounts(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export const getEndpointCounts = (): EndpointCounts => counts;

function publish(endpoints: Endpoint[]): void {
  counts = {
    total: endpoints.length,
    enabled: endpoints.filter((endpoint) => endpoint.enabled).length,
    loaded: true,
  };
  emit();
}

export async function fetchEndpoints(): Promise<EndpointsPayload> {
  const res = await fetch(BASE + "/api/endpoints", { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string };
    throw new Error(body.error ?? "HTTP " + res.status);
  }
  const payload = (await res.json()) as EndpointsPayload;
  publish(payload.endpoints ?? []);
  return payload;
}

/** M2.4 连通性测试的结果：只回答能不能到达。error 是类别标签（connect / timeout / …），不含地址。 */
export type ProbeResult = {
  endpoint_id: string;
  reachable: boolean;
  status: number | null;
  elapsed_ms: number;
  error: string | null;
  /** 下面几项要网关新版流式探测才有：首字时间、整个流读完的总耗时、输出 token 数、每秒 token 数。 */
  ttft_ms?: number | null;
  total_ms?: number | null;
  output_tokens?: number | null;
  tps?: number | null;
  probed_at: string;
};

/** 发一次探测。stream=true 走流式（200 字自我介绍，带回首字/总耗时/token 数/速度），false 是非流式（只回响应时间）。 */
export async function probeEndpoint(id: string, stream = false): Promise<ProbeResult> {
  const res = await fetch(`/api/endpoints/${id}/probe`, {
    method: "POST",
    headers: { Accept: "application/json", "Content-Type": "application/json" },
    body: JSON.stringify({ stream: stream === true }),
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await res.json().catch(() => ({}))) as Partial<ProbeResult> & { error?: string };
  if (!res.ok) {
    if (res.status === 404 && body.error === "endpoint_not_found") {
      throw new Error("测不了：接入点不在网关已加载的快照里（停用，或改了还没重载）");
    }
    throw new Error(body.error && !("reachable" in body) ? body.error : `HTTP ${res.status}`);
  }
  return body as ProbeResult;
}

/** 一次连通性测试的结论。只回答「能不能到达」，不写熔断状态。 */
export type ProbeVerdict = { tone: "ok" | "warn" | "bad"; text: string };

/**
 * 探测结果里的速度项翻成一句话：有流式数据就给「首字 … · 总 … · 输出 N token · X tok/s」，
 * 拿不到（非 2xx、不是 SSE、或网关还是旧版）就退回只有耗时。
 */
export function probeTimingText(result: ProbeResult): string {
  /** 超过 1 秒用秒，省得一行里挤三个四位数。 */
  const duration = (ms: number) => (ms >= 1000 ? (ms / 1000).toFixed(1) + " s" : ms + " ms");
  const parts: string[] = [];
  if (typeof result.ttft_ms === "number") parts.push("首字 " + duration(result.ttft_ms));
  if (typeof result.total_ms === "number") parts.push("总 " + duration(result.total_ms));
  if (typeof result.output_tokens === "number") parts.push(result.output_tokens + " token");
  if (typeof result.tps === "number") parts.push(result.tps + " tok/s");
  return parts.length ? parts.join(" · ") : result.elapsed_ms + " ms";
}

/** 探测结论翻成人话。探测发的是最小合法请求：2xx 才算这条线路真能跑；401/403 是凭证、400/422 是请求被拒、404 是地址。 */
export function probeVerdict(result: ProbeResult): ProbeVerdict {
  const label: Record<string, string> = {
    connect: "连不上（地址不可达或被拒绝）",
    timeout: "超时",
    request: "请求发不出去",
    body: "响应读不回来",
    decode: "响应解析失败",
    redirect: "被重定向（网关不跟随）",
  };
  if (!result.reachable) {
    return { tone: "bad", text: "不可达 · " + (label[result.error ?? ""] ?? "未知错误") + " · " + result.elapsed_ms + " ms" };
  }
  const status = result.status ?? 0;
  if (status >= 200 && status <= 299) return { tone: "ok", text: "可达 · HTTP " + result.status + " · " + probeTimingText(result) };
  if (status >= 300 && status <= 399) {
    return { tone: "warn", text: "可达，但被重定向（网关不跟随），不一定可用 · HTTP " + result.status + " · " + result.elapsed_ms + " ms" };
  }
  if (status === 401 || status === 403) return { tone: "warn", text: "可达，但凭证被拒 · HTTP " + result.status + " · " + result.elapsed_ms + " ms" };
  if (status === 400 || status === 422) return { tone: "warn", text: "可达，但请求被拒（模型名或参数可能不对）· HTTP " + status + " · " + result.elapsed_ms + " ms" };
  if (status === 404) return { tone: "warn", text: "可达，但地址可能不对 · HTTP 404 · " + result.elapsed_ms + " ms" };
  return { tone: "bad", text: "可达，但上游报错 · HTTP " + result.status + " · " + result.elapsed_ms + " ms" };
}

export const protocolLabel: Record<string, string> = {
  anthropic_messages: "Anthropic",
  openai_chat: "OpenAI Chat",
  openai_responses: "OpenAI Responses",
};

/** 输入模态的取值与中文名。顺序固定：文本排第一，对话模型至少收文本。 */
export const MODALITIES = [
  { value: "text", label: "文本" },
  { value: "image", label: "图片" },
  { value: "audio", label: "音频" },
  { value: "video", label: "视频" },
  { value: "file", label: "文件" },
] as const;

export const modalityLabel: Record<string, string> = Object.fromEntries(MODALITIES.map((item) => [item.value, item.label]));

/** 模态写成人话：只有文本就是「仅文本」，否则「文本+图片」这样连起来。 */
export function modalityText(modalities: readonly string[]): string {
  if (modalities.every((item) => item === "text")) return "仅文本";
  return modalities.map((item) => modalityLabel[item] ?? item).join("+");
}

/** 接入点行上的能力摘要。三种状态分开写：没登记 / 登记过但没有（[]）/ 有值，一个都不能并。 */
export function capabilitySummary(endpoint: Pick<Endpoint, "input_modalities" | "effort_levels" | "effort_default">): string {
  // 空数组的模态过不了网关校验（必须含文本），不可能是正常登记，按没登记显示
  const modalities = endpoint.input_modalities?.length ? endpoint.input_modalities : null;
  const levels = endpoint.effort_levels ?? null;
  if (!modalities && !levels) return "多模态与思考强度未登记";
  const parts: string[] = [];
  parts.push(modalities ? modalityText(modalities) : "多模态未登记");
  if (!levels) parts.push("思考强度未登记");
  else if (levels.length === 0) parts.push("无思考档位");
  else parts.push("思考 " + levels.join("/") + (endpoint.effort_default ? "，默认 " + endpoint.effort_default : ""));
  return parts.join(" · ");
}
