/**
 * 路由策略表单 → 三条 setting.upsert（routing.policy / upstream.timing / circuit.policy）。
 * 页面与对话共用同一份字段解析与 ops 生成，避免两线各拼 JSON 或静默回退默认值。
 */

export type RoutingPolicyBuildResult =
  | { ok: true; ops: Record<string, unknown>[] }
  | { ok: false; error: string };

const ROUTING_NUMBER_FIELDS: ReadonlyArray<readonly [string, string, number, number]> = [
  ["connect_timeout_ms", "连接超时（毫秒）", 1, 600000],
  ["headers_timeout_ms", "响应头超时（毫秒）", 1, 600000],
  ["max_retries", "最大重试次数", 0, 10],
  ["failure_threshold", "熔断连续失败阈值", 1, 1000],
  ["open_cooldown_ms", "熔断冷却（毫秒）", 0, 3600000],
  ["half_open_successes", "半开恢复成功次数", 1, 1000],
  ["half_open_permits", "半开探测名额", 1, 1000],
];

const CANDIDATE_ID_RE = /^[a-z0-9_-]{1,64}$/;
const CANDIDATE_LIMIT = 16;

function textOf(values: Record<string, string | undefined>, name: string): string {
  return String(values[name] ?? "").trim();
}

function parseEnum(values: Record<string, string | undefined>, name: string, label: string): boolean | string {
  const raw = textOf(values, name);
  if (raw === "true") return true;
  if (raw === "false") return false;
  return label + " 只能是 true / false（打开或关闭）";
}

function parseNumber(values: Record<string, string | undefined>, name: string, label: string, min: number, max: number): number | string {
  const raw = textOf(values, name);
  if (!raw) return label + " 必填";
  if (!/^-?\d+$/.test(raw)) return label + " 要是整数";
  const value = Number(raw);
  if (!Number.isSafeInteger(value)) return label + " 要是整数";
  if (value < min || value > max) return label + " 要在 " + min + " 到 " + max + " 之间";
  return value;
}

function parseCandidateOrder(values: Record<string, string | undefined>): string[] | string {
  const raw = textOf(values, "candidate_order");
  if (!raw) return [];
  const order = raw
    .replace(/，/g, ",")
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
  if (order.length > CANDIDATE_LIMIT) return "候选顺序 最多 " + CANDIDATE_LIMIT + " 个接入点";
  const bad = order.find((item) => !CANDIDATE_ID_RE.test(item));
  if (bad !== undefined) return "候选顺序里的接入点编号非法：" + bad;
  const duplicate = order.find((item, index) => order.indexOf(item) !== index);
  if (duplicate !== undefined) return "候选顺序里有重复的接入点：" + duplicate;
  return order;
}

/** 校验并生成三条 setting.upsert；任何字段非法都返回中文错误，不猜默认值。 */
export function buildRoutingPolicyOps(values: Record<string, string | undefined>): RoutingPolicyBuildResult {
  const failover = parseEnum(values, "failover_enabled", "故障转移");
  if (typeof failover === "string") return { ok: false, error: failover };
  const crossProvider = parseEnum(values, "allow_cross_provider", "允许跨服务商");
  if (typeof crossProvider === "string") return { ok: false, error: crossProvider };
  const order = parseCandidateOrder(values);
  if (typeof order === "string") return { ok: false, error: order };
  const numbers: Record<string, number> = {};
  for (const [field, label, min, max] of ROUTING_NUMBER_FIELDS) {
    const parsed = parseNumber(values, field, label, min, max);
    if (typeof parsed === "string") return { ok: false, error: parsed };
    numbers[field] = parsed;
  }
  return {
    ok: true,
    ops: [
      {
        op: "setting.upsert",
        key: "routing.policy",
        value: JSON.stringify({
          failover_enabled: failover,
          allow_cross_provider: crossProvider,
          candidate_order: order,
        }),
      },
      {
        op: "setting.upsert",
        key: "upstream.timing",
        value: JSON.stringify({
          connect_timeout_ms: numbers.connect_timeout_ms,
          headers_timeout_ms: numbers.headers_timeout_ms,
          max_retries: numbers.max_retries,
        }),
      },
      {
        op: "setting.upsert",
        key: "circuit.policy",
        value: JSON.stringify({
          failure_threshold: numbers.failure_threshold,
          open_cooldown_ms: numbers.open_cooldown_ms,
          half_open_successes: numbers.half_open_successes,
          half_open_permits: numbers.half_open_permits,
        }),
      },
    ],
  };
}
