/** 对话日志只读接口（#118）：会话汇总、按会话拉全量轮次与 JSON 附件导出。 */

export type ChatLogStatus = "ok" | "error" | "cancelled";

export type ChatLogTurn = {
  id: number;
  ts: string;
  conversation_id: string;
  account_id: string | null;
  role: string | null;
  user_message: string;
  answer: string;
  tool_calls: Record<string, unknown>[];
  diagnostics: string[];
  model: string | null;
  status: string;
  error: string | null;
};

export type ChatLogConversation = {
  conversation_id: string;
  account_id: string | null;
  turn_count: number;
  first_ts: string;
  last_ts: string;
  models: string[];
  statuses: string[];
};

export type ChatLogFilters = {
  conversationId?: string;
  accountId?: string;
  from?: string;
  to?: string;
  status?: ChatLogStatus | "";
};

export type ChatLogsPage = {
  turns: ChatLogTurn[];
  redacted: boolean;
  total: number;
};

export type ChatLogsConversationsPage = {
  conversations: ChatLogConversation[];
  total: number;
};

export class ChatLogsRequestError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ChatLogsRequestError";
    this.status = status;
  }
}

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";
const TURN_PAGE_SIZE = 200;

type QueryValue = string | number | undefined | null;

function buildQuery(params: Record<string, QueryValue>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === "") continue;
    search.set(key, String(value));
  }
  const text = search.toString();
  return text ? "?" + text : "";
}

function filterParams(filters: ChatLogFilters): Record<string, QueryValue> {
  return {
    conversation_id: filters.conversationId?.trim() || undefined,
    account_id: filters.accountId || undefined,
    from: filters.from || undefined,
    to: filters.to || undefined,
    status: filters.status || undefined,
  };
}

async function errorMessage(res: Response): Promise<string> {
  const body = (await res.json().catch(() => ({}))) as { error?: string; message?: string };
  if (res.status === 403) return body.message || "当前账号没有查看或导出对话日志的权限。";
  if (res.status === 422) return body.message || "筛选条件不合法，请调整后重试。";
  return body.message || `请求失败（HTTP ${res.status}）`;
}

async function requestJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(`${BASE}${path}`, { headers: { Accept: "application/json" }, signal });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new ChatLogsRequestError("会话已失效，请重新登录", 401);
  }
  if (!res.ok) {
    throw new ChatLogsRequestError(await errorMessage(res), res.status);
  }
  return (await res.json()) as T;
}

export async function fetchChatLogConversations(
  filters: ChatLogFilters,
  paging: { limit: number; offset: number },
  signal?: AbortSignal,
): Promise<ChatLogsConversationsPage> {
  const query = buildQuery({ ...filterParams(filters), limit: paging.limit, offset: paging.offset });
  return requestJson<ChatLogsConversationsPage>("/api/chat/logs/conversations" + query, signal);
}

export async function fetchChatLogs(
  filters: ChatLogFilters,
  paging: { limit: number; offset: number },
  signal?: AbortSignal,
): Promise<ChatLogsPage> {
  const query = buildQuery({ ...filterParams(filters), limit: paging.limit, offset: paging.offset });
  return requestJson<ChatLogsPage>("/api/chat/logs" + query, signal);
}

/** 按当前筛选条件循环拉完某会话的全部命中轮次（ts, id 升序），直到取完 total。 */
export async function fetchAllConversationTurns(
  filters: ChatLogFilters,
  conversationId: string,
  signal?: AbortSignal,
): Promise<ChatLogTurn[]> {
  const turns: ChatLogTurn[] = [];
  let offset = 0;
  let total = Number.POSITIVE_INFINITY;
  while (offset < total) {
    const page = await fetchChatLogs(
      { ...filters, conversationId },
      { limit: TURN_PAGE_SIZE, offset },
      signal,
    );
    turns.push(...page.turns);
    total = page.total;
    if (page.turns.length === 0) break;
    offset += page.turns.length;
  }
  return turns;
}

function filenameFromDisposition(header: string | null): string {
  if (!header) return "chat-logs.json";
  const match = /filename="?([^";]+)"?/i.exec(header);
  return match?.[1] ?? "chat-logs.json";
}

/** 按当前筛选条件导出全部命中轮次（不受页面分页限制），取回 Blob 后触发浏览器下载。 */
export async function downloadChatLogsExport(
  filters: ChatLogFilters,
  signal?: AbortSignal,
): Promise<void> {
  const query = buildQuery(filterParams(filters));
  const res = await fetch(`${BASE}/api/chat/logs/export${query}`, {
    headers: { Accept: "application/json" },
    signal,
  });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new ChatLogsRequestError("会话已失效，请重新登录", 401);
  }
  if (!res.ok) {
    // 403 无权限、422 超上限等保留后端提示，页面保留当前筛选
    throw new ChatLogsRequestError(await errorMessage(res), res.status);
  }
  const blob = await res.blob();
  const filename = filenameFromDisposition(res.headers.get("content-disposition"));
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 0);
}

export function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}
