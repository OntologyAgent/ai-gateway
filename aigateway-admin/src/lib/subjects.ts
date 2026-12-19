/** 主体管理：管理面只读身份库（GET /api/subjects），写入走变更文档的 subject.upsert / subject.disable。 */

import { subjectKindLabel } from "@/lib/keys";

export type Subject = {
  id: string;
  kind: string;
  org_id: string;
  /** 所属组织的展示名。organizations 没有 name 列时接口不带这个键；有列但没起名是 null。 */
  org_name?: string | null;
  /** 所属组织的类型（internal / external）。主体挂的组织在库里找不到时是 null。 */
  org_kind: string | null;
  enabled: boolean;
  /** 展示名。身份库没有这一列时接口不带这个键；有列但没起名是 null。 */
  name?: string | null;
  /** 名下密钥数。 */
  key_count: number;
  /** 其中现在能认证的：密钥启用、主体也启用，与组织页同一口径。主体停用时恒为 0；
   *  恢复后会有几把回来，看停用 / 恢复确认框（那里只看密钥自己）。 */
  enabled_key_count: number;
};

export type SubjectsPayload = { sampled_at: string; subjects: Subject[] };

/** 类型标签复用密钥页那一份：网关 identity::SubjectKind 只认 person / agent。 */
export { subjectKindLabel };

/** 主体类型写成中文；库里出现不认识的值就原样显示。 */
export function subjectKindText(kind: string | null | undefined): string {
  return subjectKindLabel[kind ?? ""] ?? kind ?? "未知";
}

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

export async function fetchSubjects(): Promise<SubjectsPayload> {
  const res = await fetch(`${BASE}/api/subjects`, { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => ({}))) as { error?: string };
    throw new Error(body.error ?? `HTTP ${res.status}`);
  }
  return (await res.json()) as SubjectsPayload;
}
