/** 对话通道的取数与 SSE 解析（M12.1）。 */
export type ChatInfo = {
  configured: boolean;
  model: string;
  base_url_host: string;
  tools: string[];
  max_tool_rounds: number;
  history_limit: number;
};

/** SSE 事件：每轮首帧 text.delta 文本为空且固定带 conversation_id，其余事件按需带字段。 */
export type ChatEvent = { event: string; data: Record<string, unknown> & { conversation_id?: string; text?: string } };

export type ChatMessage = { role: "user" | "assistant"; content: string };

export type ConversationState = {
  messages: ChatMessage[];
  truncated: boolean;
  reset: boolean;
};

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";
const NETWORK_ERROR_TEXT = "对话服务不可达，请检查网络后重试";
const FALLBACK_ERROR_TEXT = "对话失败，请稍后重试";

// 前端兜底表：只用于旧后端或未知码；服务端带来的 message 优先。
const ERROR_CODE_TEXT: Record<string, string> = {
  conversation_busy: "上一条消息还在处理中，请稍候再试",
  message_too_long: "消息太长了（最多 4000 字），请缩短后再发送",
  empty_message: "请输入内容后再发送",
  invalid_json: "请求格式不正确，请刷新页面后重试",
  forbidden: "当前账号没有该操作权限。",
  model_not_configured: "对话通道未配置模型密钥（请管理员配置后重启）",
  model_unauthorized: "模型拒绝了访问（检查模型密钥配置），请稍后再试",
  model_rate_limited: "模型那边限流了，稍后再试",
  model_failed: "模型服务出错了，稍后再试",
  model_timeout: "模型超时了（60 秒没回完），可以重发",
  model_unreachable: "模型不可达（检查模型地址配置与网络）",
  internal: "服务端内部出错了，请稍后再试",
};

function nonEmptyText(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function statusErrorText(status: number): string {
  if (status === 401) return "会话已失效";
  if (status === 403) return ERROR_CODE_TEXT.forbidden;
  if (status === 409) return ERROR_CODE_TEXT.conversation_busy;
  if (status === 422) return ERROR_CODE_TEXT.invalid_json;
  if (status >= 500) return ERROR_CODE_TEXT.internal;
  return FALLBACK_ERROR_TEXT;
}

export function chatErrorText(status: number, body: unknown): string {
  if (body && typeof body === "object") {
    const record = body as Record<string, unknown>;
    const message = nonEmptyText(record.message);
    if (message) return message;
    const code = nonEmptyText(record.error);
    if (code && ERROR_CODE_TEXT[code]) return ERROR_CODE_TEXT[code];
  }
  return statusErrorText(status);
}

export function chatEventErrorText(data: Record<string, unknown>): string {
  const message = nonEmptyText(data?.message);
  if (message) return message;
  const code = nonEmptyText(data?.code);
  if (code && ERROR_CODE_TEXT[code]) return ERROR_CODE_TEXT[code];
  return FALLBACK_ERROR_TEXT;
}

export function chatStreamEndNotice(state: { receivedDone: boolean; stopped: boolean; hasError: boolean }): string | null {
  if (!state.receivedDone && !state.stopped && !state.hasError) return "连接意外中断，请重新发送";
  return null;
}

function isAbortError(error: unknown): boolean {
  if (error instanceof DOMException) return error.name === "AbortError";
  return typeof (error as { name?: string } | null)?.name === "string" && (error as { name?: string }).name === "AbortError";
}

export async function fetchChatInfo(): Promise<ChatInfo> {
  const res = await fetch(BASE + "/api/chat/info", { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) throw new Error("HTTP " + res.status);
  return (await res.json()) as ChatInfo;
}

export async function fetchConversation(id: string): Promise<ConversationState> {
  const empty: ConversationState = { messages: [], truncated: false, reset: false };
  try {
    const res = await fetch(BASE + "/api/chat/conversation/" + encodeURIComponent(id), { headers: { Accept: "application/json" } });
    if (!res.ok) return empty;
    const body = (await res.json()) as { messages?: ChatMessage[]; truncated?: boolean; reset?: boolean };
    return {
      messages: body.messages ?? [],
      truncated: body.truncated === true,
      reset: body.reset === true,
    };
  } catch {
    return empty;
  }
}

/** 发一句话并读 SSE。EventSource 不能发 POST，所以用 fetch + ReadableStream 自己切帧。 */
export async function postChat(
  message: string,
  conversationId: string | null,
  onEvent: (event: ChatEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  let res: Response;
  try {
    res = await fetch(BASE + "/api/chat", {
      method: "POST",
      headers: { Accept: "text/event-stream", "Content-Type": "application/json" },
      body: JSON.stringify(conversationId ? { message, conversation_id: conversationId } : { message }),
      signal,
    });
  } catch (error) {
    if (isAbortError(error)) throw error;
    throw new Error(NETWORK_ERROR_TEXT);
  }
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok || !res.body) {
    const body = await res.json().catch(() => ({}));
    throw new Error(chatErrorText(res.status, body));
  }
  try {
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      // 帧之间用空行分隔
      let index = buffer.indexOf("\n\n");
      while (index >= 0) {
        const frame = buffer.slice(0, index);
        buffer = buffer.slice(index + 2);
        let name = "";
        const dataLines: string[] = [];
        for (const line of frame.split("\n")) {
          if (line.startsWith("event: ")) name = line.slice(7).trim();
          else if (line.startsWith("data: ")) dataLines.push(line.slice(6));
        }
        if (name && dataLines.length > 0) {
          try {
            onEvent({ event: name, data: JSON.parse(dataLines.join("\n")) });
          } catch {
            // 一帧坏了不影响后面的帧
          }
        }
        index = buffer.indexOf("\n\n");
      }
    }
  } catch (error) {
    if (isAbortError(error)) throw error;
    throw new Error(NETWORK_ERROR_TEXT);
  }
}
