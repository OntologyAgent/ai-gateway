/**
 * 接入方线路生成的共享纯函数：新建接入方向导与已有接入方模型管理共用同一套
 * 「模型 × 模板协议 → endpoint.upsert」规则（编号、字段、优先级与模板元数据）。
 */
import { protocolLabel } from "./endpoints.ts";
import type { Preset, PresetModel } from "./presets.ts";

export type EndpointLineTemplate = Pick<Preset, "protocols" | "base_urls" | "default_models">;

/** 协议面写成接入点编号里的一段：anthropic / chat / responses。 */
const SHORT_PROTOCOL: Record<string, string> = {
  anthropic_messages: "anthropic",
  openai_chat: "chat",
  openai_responses: "responses",
};

/** 编号只许小写字母、数字、- 和 _，最长 64；模型名里的点换成横线。 */
function slug(text: string): string {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
}

/** 线路编号规则：<接入方编号>-<模型名 slug>-<协议短名>，截断 64 字符。 */
export function endpointLineId(providerId: string, client: string, protocol: string): string {
  return (providerId + "-" + slug(client) + "-" + (SHORT_PROTOCOL[protocol] ?? "line")).slice(0, 64);
}

export type BuiltEndpointLine = {
  endpointId: string;
  nativeFormat: string;
  client: string;
  upstream: string;
  baseUrl: string;
  baseUrlMissing: boolean;
  protocolLabel: string;
  op: Record<string, unknown>;
};

export type BuildEndpointLinesInput = {
  providerId: string;
  template: EndpointLineTemplate;
  /** 上游返回或模板推荐里的模型标识；模板元数据按 client/upstream 对上 default_models。 */
  modelId: string;
  /** 本模型第一条线路的优先级，后续线路依次递减；调用方按全局线路序号传入。 */
  firstPriority?: number;
};

/** 按模板支持的协议为单个模型生成线路；模板缺协议默认地址时标记 baseUrlMissing 由调用方处理。 */
export function buildEndpointLines({
  providerId,
  template,
  modelId,
  firstPriority = 100,
}: BuildEndpointLinesInput): BuiltEndpointLine[] {
  const meta: PresetModel | undefined = template.default_models.find(
    (model) => model.client === modelId || model.upstream === modelId,
  );
  const client = meta?.client ?? modelId;
  const upstream = meta?.upstream ?? modelId;
  return template.protocols.map((protocol, index) => {
    const base = (template.base_urls[protocol] ?? "").trim();
    const baseUrlMissing = !base || base === "https://";
    const endpointId = endpointLineId(providerId, client, protocol);
    const op: Record<string, unknown> = {
      op: "endpoint.upsert",
      id: endpointId,
      provider_id: providerId,
      model_name: client,
      native_format: protocol,
      upstream_model: upstream,
      base_url: base,
      model_kind: "chat",
      priority: firstPriority - index,
      enabled: true,
    };
    if (meta?.context_window) op.context_window = meta.context_window;
    if (meta?.max_output_tokens) op.max_output_tokens = meta.max_output_tokens;
    if (meta?.input_modalities?.length) op.input_modalities = meta.input_modalities;
    if (meta?.effort_levels?.length) op.effort_levels = meta.effort_levels;
    if (meta?.effort_default) op.effort_default = meta.effort_default;
    return {
      endpointId,
      nativeFormat: protocol,
      client,
      upstream,
      baseUrl: base,
      baseUrlMissing,
      protocolLabel: protocolLabel[protocol] ?? protocol,
      op,
    };
  });
}
