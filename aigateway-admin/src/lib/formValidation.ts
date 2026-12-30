/**
 * 发布类表单的共享校验口径：编号形状、生效期、变更说明长度与 JSON 对象文本。
 * 价格 / 规则 / 平台费 / 订阅套餐 / 积分包 / 官方计价草案共用同一份规则与文案，
 * 各表单只负责把返回的错误挂到对应字段上，不改自己的字段错误结构。
 */

/** 编号形状：小写字母、数字、- 和 _，1–64 个字符（与网关 / 管理面一致）。 */
export const ITEM_ID_RE = /^[a-z0-9_-]{1,64}$/;

/** 带时区的秒级 RFC 3339 时间戳。 */
export const RFC3339_SECONDS_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}:\d{2})$/;

/** 变更说明最长字符数（按字符数算，不是字节）。 */
export const MAX_NOTE_CHARS = 256;

/** JSON 对象文本默认上限：64KB。 */
export const MAX_JSON_BYTES = 64 * 1024;

export type EffectiveRangeErrors = { effectiveFrom?: string; effectiveTo?: string };

export type EffectiveRangeResult = {
  from: string;
  to: string;
  errors: EffectiveRangeErrors;
};

/**
 * 校验生效期：生效起必填且为带时区秒级 RFC 3339，生效止可空、填了要合法且晚于生效起。
 * 返回去空白后的值与字段错误（没有错误时 errors 为空对象）。
 */
export function checkEffectiveRange(rawFrom: string, rawTo: string): EffectiveRangeResult {
  const from = rawFrom.trim();
  const to = rawTo.trim();
  const errors: EffectiveRangeErrors = {};
  let fromMs = Number.NaN;
  if (!from) {
    errors.effectiveFrom = "请选择生效起";
  } else if (!RFC3339_SECONDS_RE.test(from)) {
    errors.effectiveFrom = "生效起格式不正确，请重新选择";
  } else {
    fromMs = Date.parse(from);
    if (!Number.isFinite(fromMs)) errors.effectiveFrom = "生效起不是合法时间";
  }
  if (to) {
    if (!RFC3339_SECONDS_RE.test(to)) {
      errors.effectiveTo = "生效止格式不正确，请重新选择；留空表示长期有效";
    } else {
      const toMs = Date.parse(to);
      if (!Number.isFinite(toMs)) {
        errors.effectiveTo = "生效止不是合法时间";
      } else if (Number.isFinite(fromMs) && toMs <= fromMs) {
        errors.effectiveTo = "生效止必须晚于生效起";
      }
    }
  }
  return { from, to, errors };
}

/** 变更说明长度校验：超长返回错误文案，否则返回 undefined。 */
export function noteLengthError(raw: string): string | undefined {
  return Array.from(raw.trim()).length > MAX_NOTE_CHARS ? `变更说明最长 ${MAX_NOTE_CHARS} 个字` : undefined;
}

export type JsonObjectParse = { ok: true; value: Record<string, unknown> } | { ok: false; error: string };

/** 解析 JSON 对象文本并校验字节上限；失败返回可直接展示的错误文案。 */
export function parseJsonObjectField(raw: string, label: string, maxBytes: number = MAX_JSON_BYTES): JsonObjectParse {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw.trim() || "{}");
  } catch {
    return { ok: false, error: label + " 不是合法 JSON，请检查括号、引号与逗号" };
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { ok: false, error: label + " 必须是 JSON 对象（以 { 开头）" };
  }
  const bytes = new TextEncoder().encode(JSON.stringify(parsed)).length;
  if (bytes > maxBytes) {
    return { ok: false, error: label + " 超过上限 " + maxBytes + " 字节" };
  }
  return { ok: true, value: parsed as Record<string, unknown> };
}

/** 模型名 / 别名最长字符数。 */
export const MODEL_NAME_MAX_CHARS = 128;

/** 模型名、实际模型、计价模型、别名的统一校验：1–128 字符、不能有控制字符。 */
export function modelNameError(raw: string, label: string): string | undefined {
  const text = raw.trim();
  if (!text) return label + "必填";
  if (Array.from(text).length > MODEL_NAME_MAX_CHARS) return label + "最长 " + MODEL_NAME_MAX_CHARS + " 个字符";
  if (Array.from(text).some((ch) => { const code = ch.charCodeAt(0); return code < 32 || code === 127; })) {
    return label + "不能有控制字符";
  }
  return undefined;
}

/* ── #237：表单字段规格与提交校验的共享客户端（页面与对话共用同一份） ───────── */

export type FormFieldSpec = {
  name: string;
  label: string;
  required?: boolean;
  type?: string;
  placeholder?: string;
  help?: string;
  options?: { value: string; label: string }[];
  enum?: string[];
  value?: string;
};

export type FormSpec = {
  kind: string;
  title: string;
  description: string;
  action: string;
  submitLabel: string;
  fields: FormFieldSpec[];
};

export type FormFieldError = { field: string; label: string; message: string };

export type FormValidateResult =
  | { ok: true }
  | { ok: false; detail: string; errors: FormFieldError[] };

const FORMS_BASE =
  typeof import.meta !== "undefined" ? (import.meta as { env?: Record<string, string | undefined> }).env?.VITE_ADMIN_API_BASE ?? "" : "";

function formErrorMessage(item: FormFieldError): string {
  const label = String(item.label ?? "");
  const message = String(item.message ?? "");
  if (!label || !message || message.includes(label)) return message || label || "校验未通过";
  return label + "：" + message;
}

export function formErrorMap(errors: FormFieldError[]): Record<string, string> {
  const map: Record<string, string> = {};
  for (const item of errors) {
    if (item && item.field) map[item.field] = formErrorMessage(item);
  }
  return map;
}

/** 取某类写表单的字段规格（标签、必填、枚举选项）——唯一来源是服务端 WRITE_KINDS。 */
export async function fetchFormSpec(kind: string): Promise<FormSpec> {
  const response = await fetch(FORMS_BASE + "/api/forms/" + encodeURIComponent(kind), {
    headers: { Accept: "application/json" },
  });
  if (response.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  if (!response.ok) {
    const detail = body.detail ?? body.message ?? body.error;
    throw new Error(typeof detail === "string" ? detail : "读取表单规格失败（HTTP " + response.status + "）");
  }
  return body as unknown as FormSpec;
}

/** 提交前按服务端同一套规则校验表单值；422 返回逐字段错误，不抛异常。 */
export async function validateForm(kind: string, values: Record<string, unknown>): Promise<FormValidateResult> {
  let response: Response;
  try {
    response = await fetch(FORMS_BASE + "/api/forms/validate", {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ kind, values }),
    });
  } catch (error) {
    throw new Error("管理面不可达：" + (error instanceof Error ? error.message : "network"));
  }
  if (response.status === 401) {
    window.dispatchEvent(new Event("agw:unauthorized"));
    throw new Error("会话已失效");
  }
  const body = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  const errors = Array.isArray(body.errors) ? (body.errors as FormFieldError[]) : [];
  if (response.ok && body.ok === true) return { ok: true };
  if (response.status === 422 && errors.length > 0) {
    return { ok: false, detail: String(body.detail ?? ""), errors };
  }
  const detail = body.detail ?? body.message ?? body.error;
  throw new Error(typeof detail === "string" && detail ? detail : "表单校验失败（HTTP " + response.status + "）");
}
