/**
 * Playground 协议层（纯函数，无 React / 无 DOM）：
 * 每条协议一条描述记录（请求构造、流式解析、非流式解析），新增协议只加一条记录，不改调用方。
 * 错误文案、模型列表解析、curl/env 片段也在本文件，便于 node --test 直接覆盖。
 */

export type PlaygroundProtocolId = "anthropic_messages" | "openai_chat" | "openai_responses";

/** 多轮上下文里的一轮消息（只带正文；当前无工具调用，不回放思考内容）。 */
export type PlaygroundHistoryMessage = {
  role: "user" | "assistant";
  content: string;
};

export type PlaygroundRequestInput = {
  gatewayUrl: string;
  apiKey: string;
  model: string;
  prompt: string;
  /** 之前完成的轮次，按时间顺序排在本次 prompt 前面。 */
  history?: PlaygroundHistoryMessage[];
  stream: boolean;
  maxTokens: number;
  temperature?: number | null;
  /** "default" 跟随模型默认；"off" 关闭思考；其余值（如 low / high / max）作为思考深度。 */
  thinking: string;
};

export type BuiltRequest = {
  url: string;
  headers: Record<string, string>;
  body: Record<string, unknown>;
};

export type StreamEvent =
  | { type: "text"; delta: string }
  | { type: "reasoning"; delta: string }
  | { type: "usage"; inputTokens?: number; outputTokens?: number }
  | { type: "stop"; reason: string }
  | { type: "done" }
  | { type: "error"; message: string };

export type StreamParser = {
  push(chunk: string): StreamEvent[];
  finish(): StreamEvent[];
};

export type PlaygroundReply = {
  text: string;
  reasoning: string;
  inputTokens: number | null;
  outputTokens: number | null;
  stopReason: string | null;
};

export type PlaygroundModel = { id: string; label: string };

export type PlaygroundProtocolDescriptor = {
  id: PlaygroundProtocolId;
  label: string;
  path: string;
  buildRequest(input: PlaygroundRequestInput): BuiltRequest;
  createStreamParser(): StreamParser;
  parseReply(payload: unknown): PlaygroundReply;
};

// ─── 小工具 ────────────────────────────────────────────────────────────────────

type JsonObject = Record<string, unknown>;

function asObject(value: unknown): JsonObject | null {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as JsonObject) : null;
}

function asString(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function asNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function parseJsonObject(text: string): JsonObject | null {
  try {
    return asObject(JSON.parse(text));
  } catch {
    return null;
  }
}

function baseUrl(gatewayUrl: string): string {
  return gatewayUrl.trim().replace(/\/+$/, "");
}

function anthropicHeaders(apiKey: string): Record<string, string> {
  return {
    "content-type": "application/json",
    "x-api-key": apiKey,
    "anthropic-version": "2023-06-01",
  };
}

function bearerHeaders(apiKey: string): Record<string, string> {
  return {
    "content-type": "application/json",
    authorization: "Bearer " + apiKey,
  };
}

function usageEvent(
  input: unknown,
  output: unknown,
): StreamEvent | null {
  const inputTokens = asNumber(input);
  const outputTokens = asNumber(output);
  if (inputTokens === null && outputTokens === null) return null;
  const event: Extract<StreamEvent, { type: "usage" }> = { type: "usage" };
  if (inputTokens !== null) event.inputTokens = inputTokens;
  if (outputTokens !== null) event.outputTokens = outputTokens;
  return event;
}

/** 从任意错误体对象里取一条人能看懂的消息。 */
function errorMessageOf(obj: JsonObject): string | null {
  const nested = asObject(obj.error);
  if (nested) {
    const message = asString(nested.message) || asString(nested.detail);
    if (message) return message;
    const code = asString(nested.type) || asString(nested.code);
    if (code) return code;
  }
  const text = asString(obj.error) || asString(obj.message) || asString(obj.detail);
  return text || null;
}

/** 从 HTTP 响应体文本里抽服务端错误消息；HTML 或空体返回 null。 */
export function extractServerMessage(bodyText: string): string | null {
  const trimmed = bodyText.trim();
  if (!trimmed || trimmed.startsWith("<")) return null;
  const obj = parseJsonObject(trimmed);
  if (obj) return errorMessageOf(obj);
  return trimmed.length > 200 ? trimmed.slice(0, 200) + "…" : trimmed;
}

export function describeHttpError(status: number, bodyText: string): string {
  const server = extractServerMessage(bodyText);
  if (server) return "HTTP " + status + "：" + server;
  const fallback =
    status === 401
      ? "密钥无效、已禁用或已过期"
      : status === 403
        ? "没有访问权限，或被策略拒绝"
        : status === 404
          ? "地址或模型不存在"
          : status === 413
            ? "请求体过大"
            : status === 429
              ? "触发限流或配额"
              : status >= 500
                ? "网关或上游出错"
                : "请求被拒绝";
  return "HTTP " + status + "：" + fallback;
}

export function describeFetchError(err: unknown, gatewayUrl: string): string {
  if (err instanceof Error) {
    if (err.name === "AbortError") return "已取消";
    if (err instanceof TypeError) {
      return (
        "无法连接网关 " +
        baseUrl(gatewayUrl) +
        "：可能是网关未启动、地址不可达，或网关 CORS 白名单未包含当前管理面地址（GATEWAY_CORS_ORIGINS）"
      );
    }
    return err.message;
  }
  return String(err);
}

// ─── 思考模式与深度（按协议映射到上游字段）──────────────────────────────────
//
// DeepSeek 思考模式（默认开启，默认 effort=high）：
// - OpenAI Chat：{"thinking":{"type":"enabled|disabled"}} + {"reasoning_effort":"low|high|max"}
// - Anthropic Messages：{"thinking":{"type":"enabled|disabled"}} + {"output_config":{"effort":"low|high|max"}}
// - OpenAI Responses：{"reasoning":{"effort":"none|low|high|max"}}（none 关闭）
// "default" 不发任何控制字段，沿用模型默认。

function applyAnthropicThinking(body: Record<string, unknown>, thinking: string): void {
  if (!thinking || thinking === "default") return;
  if (thinking === "off") {
    body.thinking = { type: "disabled" };
    return;
  }
  body.thinking = { type: "enabled" };
  body.output_config = { effort: thinking };
}

function applyChatThinking(body: Record<string, unknown>, thinking: string): void {
  if (!thinking || thinking === "default") return;
  if (thinking === "off") {
    body.thinking = { type: "disabled" };
    return;
  }
  body.thinking = { type: "enabled" };
  body.reasoning_effort = thinking;
}

function applyResponsesThinking(body: Record<string, unknown>, thinking: string): void {
  if (!thinking || thinking === "default") return;
  body.reasoning = { effort: thinking === "off" ? "none" : thinking };
}

/** 停止原因是否表示撞到输出令牌上限（思考与正文共用额度）。 */
export function isTokenLimitStopReason(reason: string | null | undefined): boolean {
  if (!reason) return false;
  return reason === "max_tokens" || reason === "length" || reason === "max_output_tokens" || reason === "incomplete";
}

// ─── SSE 分帧（跨 chunk 边界安全）────────────────────────────────────────────

function createSseParser(
  handle: (eventName: string, data: string) => StreamEvent[],
): StreamParser {
  let buffer = "";
  let eventName = "";
  let dataLines: string[] = [];
  let terminated = false;

  const dispatch = (out: StreamEvent[]) => {
    if (dataLines.length === 0) {
      eventName = "";
      return;
    }
    const name = eventName;
    const data = dataLines.join("\n");
    eventName = "";
    dataLines = [];
    for (const event of handle(name, data)) {
      if (event.type === "done" || event.type === "error") terminated = true;
      out.push(event);
    }
  };

  const processLine = (rawLine: string, out: StreamEvent[]) => {
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
    if (line === "") {
      dispatch(out);
      return;
    }
    if (line.startsWith(":")) return;
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") eventName = value;
    else if (field === "data") dataLines.push(value);
  };

  return {
    push(chunk: string): StreamEvent[] {
      if (terminated) return [];
      const out: StreamEvent[] = [];
      buffer += chunk;
      let newline = buffer.indexOf("\n");
      while (newline !== -1) {
        const line = buffer.slice(0, newline);
        buffer = buffer.slice(newline + 1);
        processLine(line, out);
        if (terminated) {
          buffer = "";
          break;
        }
        newline = buffer.indexOf("\n");
      }
      return out;
    },
    finish(): StreamEvent[] {
      if (terminated) return [];
      const out: StreamEvent[] = [];
      if (buffer) {
        processLine(buffer, out);
        buffer = "";
      }
      dispatch(out);
      return out;
    },
  };
}

// ─── 协议 1：Anthropic Messages ──────────────────────────────────────────────

function anthropicStreamHandler(eventName: string, data: string): StreamEvent[] {
  if (data === "[DONE]") return [{ type: "done" }];
  const obj = parseJsonObject(data);
  if (!obj) return [];
  const kind = asString(obj.type) || eventName;
  if (kind === "content_block_delta") {
    const delta = asObject(obj.delta);
    if (!delta) return [];
    const deltaType = asString(delta.type);
    if (deltaType === "text_delta" && asString(delta.text)) {
      return [{ type: "text", delta: asString(delta.text) }];
    }
    if (deltaType === "thinking_delta" && asString(delta.thinking)) {
      return [{ type: "reasoning", delta: asString(delta.thinking) }];
    }
    return [];
  }
  if (kind === "message_start") {
    const message = asObject(obj.message);
    const usage = asObject(message?.usage);
    const event = usage ? usageEvent(usage.input_tokens, usage.output_tokens) : null;
    return event ? [event] : [];
  }
  if (kind === "message_delta") {
    const out: StreamEvent[] = [];
    const usage = asObject(obj.usage);
    const event = usage ? usageEvent(usage.input_tokens, usage.output_tokens) : null;
    if (event) out.push(event);
    const stop = asString(asObject(obj.delta)?.stop_reason);
    if (stop) out.push({ type: "stop", reason: stop });
    return out;
  }
  if (kind === "message_stop") return [{ type: "done" }];
  if (kind === "error") {
    return [{ type: "error", message: errorMessageOf(obj) ?? "上游返回错误" }];
  }
  return [];
}

function parseAnthropicReply(payload: unknown): PlaygroundReply {
  const obj = asObject(payload);
  if (!obj) throw new Error("响应不是 JSON 对象");
  if (obj.type === "error" || (obj.error && typeof obj.error === "object")) {
    throw new Error(errorMessageOf(obj) ?? "上游返回错误");
  }
  let text = "";
  let reasoning = "";
  const content = Array.isArray(obj.content) ? obj.content : [];
  for (const item of content) {
    const block = asObject(item);
    if (!block) continue;
    if (block.type === "text") text += asString(block.text);
    else if (block.type === "thinking") reasoning += asString(block.thinking);
  }
  const usage = asObject(obj.usage) ?? {};
  return {
    text,
    reasoning,
    inputTokens: asNumber(usage.input_tokens),
    outputTokens: asNumber(usage.output_tokens),
    stopReason: asString(obj.stop_reason) || null,
  };
}

// ─── 协议 2：OpenAI Chat Completions ─────────────────────────────────────────

function chatStreamHandler(_eventName: string, data: string): StreamEvent[] {
  if (data === "[DONE]") return [{ type: "done" }];
  const obj = parseJsonObject(data);
  if (!obj) return [];
  if (obj.error) return [{ type: "error", message: errorMessageOf(obj) ?? "上游返回错误" }];
  const out: StreamEvent[] = [];
  const choices = Array.isArray(obj.choices) ? obj.choices : [];
  const choice = asObject(choices[0]);
  const delta = asObject(choice?.delta);
  if (delta) {
    const content = asString(delta.content);
    if (content) out.push({ type: "text", delta: content });
    const reasoning = asString(delta.reasoning_content);
    if (reasoning) out.push({ type: "reasoning", delta: reasoning });
  }
  const finishReason = asString(choice?.finish_reason);
  if (finishReason) out.push({ type: "stop", reason: finishReason });
  const usage = asObject(obj.usage);
  if (usage) {
    const event = usageEvent(usage.prompt_tokens, usage.completion_tokens);
    if (event) out.push(event);
  }
  return out;
}

function parseChatReply(payload: unknown): PlaygroundReply {
  const obj = asObject(payload);
  if (!obj) throw new Error("响应不是 JSON 对象");
  if (obj.error) throw new Error(errorMessageOf(obj) ?? "上游返回错误");
  const choices = Array.isArray(obj.choices) ? obj.choices : [];
  const choice = asObject(choices[0]);
  const message = asObject(choice?.message);
  const usage = asObject(obj.usage) ?? {};
  return {
    text: asString(message?.content),
    reasoning: asString(message?.reasoning_content),
    inputTokens: asNumber(usage.prompt_tokens),
    outputTokens: asNumber(usage.completion_tokens),
    stopReason: asString(choice?.finish_reason) || null,
  };
}

// ─── 协议 3：OpenAI Responses ────────────────────────────────────────────────

function responsesFailedMessage(obj: JsonObject): string {
  const response = asObject(obj.response);
  const error = asObject(response?.error) ?? asObject(obj.error);
  const message = asString(error?.message) || asString(response?.error);
  return message || errorMessageOf(obj) || "上游返回错误";
}

function createResponsesStreamParser(): StreamParser {
  let sawText = false;
  let sawReasoning = false;
  const handle = (eventName: string, data: string): StreamEvent[] => {
    if (data === "[DONE]") return [{ type: "done" }];
    const obj = parseJsonObject(data);
    if (!obj) return [];
    const kind = eventName || asString(obj.type);
    // 网关转换链输出的事件名不带 `response.` 前缀（`output_text.delta`），官方 SDK 形态带前缀，两种都认。
    const short = kind.startsWith("response.") ? kind.slice("response.".length) : kind;
    if (short === "output_text.delta") {
      const delta = asString(obj.delta);
      if (!delta) return [];
      sawText = true;
      return [{ type: "text", delta }];
    }
    if (short === "reasoning_summary_text.delta") {
      const delta = asString(obj.delta);
      if (!delta) return [];
      sawReasoning = true;
      return [{ type: "reasoning", delta }];
    }
    if (short === "completed" || short === "incomplete") {
      const response = asObject(obj.response);
      const out: StreamEvent[] = [];
      // 个别上游只在 completed 里给完整 output、不发增量：补成一次文本/思考增量。
      if (response && (!sawText || !sawReasoning)) {
        try {
          const final = parseResponsesReply(response);
          if (!sawText && final.text) {
            sawText = true;
            out.push({ type: "text", delta: final.text });
          }
          if (!sawReasoning && final.reasoning) {
            sawReasoning = true;
            out.push({ type: "reasoning", delta: final.reasoning });
          }
        } catch {
          // 结果对象形状不对就跳过兜底，不覆盖已经收到的增量。
        }
      }
      const usage = asObject(response?.usage);
      const event = usage ? usageEvent(usage.input_tokens, usage.output_tokens) : null;
      if (event) out.push(event);
      if (short === "incomplete") {
        const details = asObject(response?.incomplete_details);
        out.push({ type: "stop", reason: asString(details?.reason) || "incomplete" });
      }
      out.push({ type: "done" });
      return out;
    }
    if (short === "failed") {
      return [{ type: "error", message: responsesFailedMessage(obj) }];
    }
    if (kind === "error") {
      return [{ type: "error", message: errorMessageOf(obj) ?? "上游返回错误" }];
    }
    return [];
  };
  return createSseParser(handle);
}

function parseResponsesReply(payload: unknown): PlaygroundReply {
  const obj = asObject(payload);
  if (!obj) throw new Error("响应不是 JSON 对象");
  if (obj.error) throw new Error(errorMessageOf(obj) ?? "上游返回错误");
  let text = "";
  if (typeof obj.output_text === "string") {
    text = obj.output_text;
  } else {
    const output = Array.isArray(obj.output) ? obj.output : [];
    for (const item of output) {
      const entry = asObject(item);
      if (!entry) continue;
      if (entry.type === "message" && Array.isArray(entry.content)) {
        for (const part of entry.content) {
          const block = asObject(part);
          if (block?.type === "output_text") text += asString(block.text);
        }
      }
    }
  }
  let reasoning = "";
  const output = Array.isArray(obj.output) ? obj.output : [];
  for (const item of output) {
    const entry = asObject(item);
    if (entry?.type !== "reasoning" || !Array.isArray(entry.summary)) continue;
    for (const part of entry.summary) {
      reasoning += asString(asObject(part)?.text);
    }
  }
  const usage = asObject(obj.usage) ?? {};
  const status = asString(obj.status);
  const incomplete = asObject(obj.incomplete_details);
  const stopReason = asString(incomplete?.reason) || (status === "incomplete" ? "incomplete" : null);
  return {
    text,
    reasoning,
    inputTokens: asNumber(usage.input_tokens),
    outputTokens: asNumber(usage.output_tokens),
    stopReason,
  };
}

// ─── 协议注册表 ───────────────────────────────────────────────────────────────

export const PLAYGROUND_PROTOCOLS: readonly PlaygroundProtocolDescriptor[] = [
  {
    id: "anthropic_messages",
    label: "Anthropic Messages",
    path: "/v1/messages",
    buildRequest(input) {
      const body: Record<string, unknown> = {
        model: input.model,
        max_tokens: input.maxTokens,
        messages: [
          ...(input.history ?? []).map((item) => ({ role: item.role, content: item.content })),
          { role: "user", content: input.prompt },
        ],
        stream: input.stream,
      };
      if (typeof input.temperature === "number" && Number.isFinite(input.temperature)) {
        body.temperature = input.temperature;
      }
      applyAnthropicThinking(body, input.thinking);
      return {
        url: baseUrl(input.gatewayUrl) + "/v1/messages",
        headers: anthropicHeaders(input.apiKey),
        body,
      };
    },
    createStreamParser: () => createSseParser(anthropicStreamHandler),
    parseReply: parseAnthropicReply,
  },
  {
    id: "openai_chat",
    label: "OpenAI Chat Completions",
    path: "/v1/chat/completions",
    buildRequest(input) {
      const body: Record<string, unknown> = {
        model: input.model,
        messages: [
          ...(input.history ?? []).map((item) => ({ role: item.role, content: item.content })),
          { role: "user", content: input.prompt },
        ],
        max_tokens: input.maxTokens,
        stream: input.stream,
      };
      if (input.stream) body.stream_options = { include_usage: true };
      if (typeof input.temperature === "number" && Number.isFinite(input.temperature)) {
        body.temperature = input.temperature;
      }
      applyChatThinking(body, input.thinking);
      return {
        url: baseUrl(input.gatewayUrl) + "/v1/chat/completions",
        headers: bearerHeaders(input.apiKey),
        body,
      };
    },
    createStreamParser: () => createSseParser(chatStreamHandler),
    parseReply: parseChatReply,
  },
  {
    id: "openai_responses",
    label: "OpenAI Responses",
    path: "/v1/responses",
    buildRequest(input) {
      const history = input.history ?? [];
      const body: Record<string, unknown> = {
        model: input.model,
        input:
          history.length > 0
            ? [
                ...history.map((item) => ({ role: item.role, content: item.content })),
                { role: "user", content: input.prompt },
              ]
            : input.prompt,
        max_output_tokens: input.maxTokens,
        stream: input.stream,
      };
      if (typeof input.temperature === "number" && Number.isFinite(input.temperature)) {
        body.temperature = input.temperature;
      }
      applyResponsesThinking(body, input.thinking);
      return {
        url: baseUrl(input.gatewayUrl) + "/v1/responses",
        headers: bearerHeaders(input.apiKey),
        body,
      };
    },
    createStreamParser: () => createResponsesStreamParser(),
    parseReply: parseResponsesReply,
  },
];

export function getPlaygroundProtocol(id: PlaygroundProtocolId): PlaygroundProtocolDescriptor {
  const found = PLAYGROUND_PROTOCOLS.find((item) => item.id === id);
  if (!found) throw new Error("未知协议：" + id);
  return found;
}

export function parseModelsResponse(payload: unknown): PlaygroundModel[] {
  const obj = asObject(payload);
  const data = Array.isArray(obj?.data) ? obj.data : [];
  const seen = new Set<string>();
  const models: PlaygroundModel[] = [];
  for (const item of data) {
    const entry = asObject(item);
    const id = asString(entry?.id).trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const displayName = asString(entry?.display_name).trim();
    models.push({ id, label: displayName && displayName !== id ? id + " · " + displayName : id });
  }
  return models;
}

// ─── 客户端片段：curl 与 env（密钥用占位符，不嵌入页面里输入的真实值）──────────

const KEY_PLACEHOLDER = "$GATEWAY_KEY";

function shellSingle(value: string): string {
  return "'" + value.replace(/'/g, "'\\''") + "'";
}

function curlHeader(value: string): string {
  if (value.includes(KEY_PLACEHOLDER)) {
    return '"' + value.replace(/"/g, '\\"') + '"';
  }
  return shellSingle(value);
}

export function buildClientSnippets(
  protocolId: PlaygroundProtocolId,
  input: Omit<PlaygroundRequestInput, "apiKey" | "stream">,
): { curl: string; env: string } {
  const protocol = getPlaygroundProtocol(protocolId);
  const built = protocol.buildRequest({ ...input, apiKey: KEY_PLACEHOLDER, stream: true });
  const curlLines = [
    "curl -sS -N -X POST " + shellSingle(built.url) + " \\",
    ...Object.entries(built.headers).map(([name, value]) => "  -H " + curlHeader(name + ": " + value) + " \\"),
    "  -d " + shellSingle(JSON.stringify(built.body)),
  ];
  const envLines = [
    "export GATEWAY_URL=" + shellSingle(baseUrl(input.gatewayUrl)),
    "export GATEWAY_KEY=" + shellSingle("sk-你的虚拟密钥"),
    "export MODEL=" + shellSingle(input.model || "模型名"),
  ];
  return { curl: curlLines.join("\n"), env: envLines.join("\n") };
}
