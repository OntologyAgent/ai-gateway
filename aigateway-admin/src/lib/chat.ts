/** 对话通道的取数与 SSE 解析（M12.1）。 */
export type ChatInfo = {
  configured: boolean;
  model: string;
  base_url_host: string;
  tools: string[];
  max_tool_rounds: number;
  history_limit: number;
};

export type ChatEvent = { event: string; data: Record<string, unknown> };

export type ChatMessage = { role: "user" | "assistant"; content: string };

export type ConversationState = {
  messages: ChatMessage[];
  truncated: boolean;
  reset: boolean;
};

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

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
  const res = await fetch(BASE + "/api/chat", {
    method: "POST",
    headers: { Accept: "text/event-stream", "Content-Type": "application/json" },
    body: JSON.stringify(conversationId ? { message, conversation_id: conversationId } : { message }),
    signal,
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok || !res.body) {
    const body = await res.json().catch(() => ({}));
    throw new Error((body as { error?: string }).error ?? "HTTP " + res.status);
  }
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
}
