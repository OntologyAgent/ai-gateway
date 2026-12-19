/** 归属字典（M1.4）：管理面只读身份库（GET /api/dictionary），写入走变更文档的 dictionary.upsert / dictionary.disable。 */

export type DictionaryKind = "project" | "application" | "tool";

export type DictionaryEntry = {
  kind: DictionaryKind;
  id: string;
  name?: string | null;
  enabled: boolean;
  default_key_count: number;
};

export type DictionaryPayload = { sampled_at: string; entries: DictionaryEntry[] };

export const dictionaryKindLabel: Record<string, string> = {
  project: "项目",
  application: "应用",
  tool: "工具",
};

export const DICTIONARY_KINDS: DictionaryKind[] = ["project", "application", "tool"];

export function dictionaryKindText(kind: string | null | undefined): string {
  return dictionaryKindLabel[kind ?? ""] ?? kind ?? "未知";
}

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

export async function fetchDictionary(kind?: DictionaryKind): Promise<DictionaryPayload> {
  const query = kind ? "?kind=" + encodeURIComponent(kind) : "";
  const res = await fetch(BASE + "/api/dictionary" + query, { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string; detail?: string };
    throw new Error(body.detail || body.error || `HTTP ${res.status}`);
  }
  return (await res.json()) as DictionaryPayload;
}
