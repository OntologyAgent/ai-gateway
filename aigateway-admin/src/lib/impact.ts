/** 变更影响面展示规则（纯函数）：确认卡与测试共用，不依赖 React 与浏览器。 */

type ImpactLike = {
  available: boolean;
  model_groups: string[];
  organizations: unknown[];
  key_ops?: unknown[];
  subjects?: number;
};

const IDENTITY_PREFIXES = ["key.", "org.", "user.", "team.", "project.", "agent."] as const;

/** 模型组属性 / 发布可见性变更（model_group.*）：改的是模型组自身配置，不直接改客户端模型路由。 */
const MODEL_GROUP_PREFIX = "model_group.";
const MODEL_GROUP_NOTE = "模型组属性 / 发布可见性变更，不直接改变客户端模型路由";

/** 模型组发布/可见字段的中文名与取值，与 changeFormat 的展示口径一致。 */
const MODEL_GROUP_FIELDS = ["published", "visibility_mode", "visible_orgs"] as const;
const MODEL_GROUP_FIELD_LABELS: Record<(typeof MODEL_GROUP_FIELDS)[number], string> = {
  published: "对外发布",
  visibility_mode: "可见性",
  visible_orgs: "可见组织",
};
const MODEL_GROUP_VISIBILITY_LABELS: Record<string, string> = {
  all: "所有组织可见",
  selected: "仅选定组织可见",
};

type ModelGroupChangeLike = {
  op: string;
  before?: Record<string, unknown> | null;
  after?: Record<string, unknown> | null;
};

function modelGroupValueText(field: (typeof MODEL_GROUP_FIELDS)[number], value: unknown): string {
  if (field === "published") {
    if (value === true) return "已发布";
    if (value === false) return "未发布";
  }
  if (field === "visibility_mode" && typeof value === "string" && MODEL_GROUP_VISIBILITY_LABELS[value]) {
    return MODEL_GROUP_VISIBILITY_LABELS[value];
  }
  if (field === "visible_orgs") {
    if (!Array.isArray(value) || value.length === 0) return "无";
    return value.map((item) => String(item)).join("、");
  }
  if (value === null || value === undefined || value === "") return "无";
  return String(value);
}

/** 确认卡影响面区：模型组发布状态、可见性与可见组织的变化前后。
 *  仅属性变更（展示名、简介、上限、排序等）不产生行；新建模型组按「无 → 当前值」列出，不伪造改前值。 */
export function modelGroupChangeLines(changes: readonly ModelGroupChangeLike[]): string[] {
  const lines: string[] = [];
  for (const change of changes) {
    if (!change.op.startsWith(MODEL_GROUP_PREFIX)) continue;
    const before = change.before ?? null;
    const after = change.after ?? null;
    const created = before === null;
    for (const field of MODEL_GROUP_FIELDS) {
      const beforeRaw = created ? null : before?.[field];
      const afterRaw = after?.[field];
      if (created) {
        if (field === "visible_orgs" && (!Array.isArray(afterRaw) || afterRaw.length === 0)) continue;
      } else if (modelGroupValueText(field, beforeRaw) === modelGroupValueText(field, afterRaw)) {
        continue;
      }
      lines.push(
        `${MODEL_GROUP_FIELD_LABELS[field]}：${modelGroupValueText(field, beforeRaw)} → ${modelGroupValueText(field, afterRaw)}`,
      );
    }
  }
  return lines;
}

/** 身份库变更（组织 / 用户 / 团队 / 项目 / Agent / 密钥）：不涉及客户端模型组。 */
export function isIdentityChange(ops: readonly string[]): boolean {
  return ops.length > 0 && ops.every((op) => IDENTITY_PREFIXES.some((prefix) => op.startsWith(prefix)));
}

/** 确认卡「影响哪些模型组」那一行的文案；算不出来时为空字符串（确认按钮保持禁用）。 */
export function describeModelImpact(
  impact: ImpactLike | undefined,
  changes: readonly { op: string }[],
): string {
  if (!impact || impact.available !== true) return "";
  const ops = changes.map((change) => change.op);
  const identityChange = isIdentityChange(ops) || impact.key_ops !== undefined || impact.subjects !== undefined;
  if (identityChange) return "不涉及（这份变更动的是身份库：组织 / 用户 / 团队 / 项目 / Agent / 密钥）";
  const all = (prefix: string) => ops.length > 0 && ops.every((op) => op.startsWith(prefix));
  if (all(MODEL_GROUP_PREFIX)) return MODEL_GROUP_NOTE;
  if (all("setting.")) return "不涉及（这份变更改的是统计设置）";
  if (all("dictionary.")) return "不涉及（这份变更维护的是归属字典）";
  if (all("price_rule.")) return "不涉及（这份变更维护的是规则集）";
  if (all("price.")) return "不涉及（这份变更维护的是价格表）";
  if (all("provider_fee.")) return "不涉及（这份变更维护的是平台费与 BYOK 费）";
  if (all("credit_pack.")) return "不涉及（这份变更维护的是积分包目录）";
  if (all("credit_ledger.")) return "不涉及（这份变更改的是积分账本）";
  if (all("billing_plan.")) return "不涉及（这份变更维护的是订阅套餐目录）";
  if (all("billing_plan_holding.")) return "不涉及（这份变更登记的是套餐持有实例）";
  const lookup = ops.length > 0 && ops.every((op) => op.startsWith("model_alias.") || op.startsWith("endpoint_price_binding."));
  if (lookup) return "不涉及（这份变更维护的是模型别名或接入点绑价）";
  const pricing = ops.length > 0 && ops.every(
    (op) =>
      op.startsWith("price.") ||
      op.startsWith("price_rule.") ||
      op.startsWith("provider_fee.") ||
      op.startsWith("credit_pack.") ||
      op.startsWith("credit_ledger.") ||
      op.startsWith("billing_plan.") ||
      op.startsWith("billing_plan_holding."),
  );
  if (pricing) return "不涉及（这份变更维护的是价格表或规则集）";
  return impact.model_groups.length > 0
    ? impact.model_groups.join("、")
    : "没有匹配的模型组（这份变更还不涉及客户端模型）";
}

/** M12.4 确认卡三项必填（改了什么 / 影响哪些模型组 / 是否需要重载）：缺一项就不给确认。 */
export function confirmCardReady(whatLine: string, modelLine: string, reloadLine: string): boolean {
  return Boolean(whatLine) && Boolean(modelLine) && Boolean(reloadLine);
}
