/** 变更影响面展示规则（纯函数）：确认卡与测试共用，不依赖 React 与浏览器。 */

type ImpactLike = {
  available: boolean;
  model_groups: string[];
  organizations: unknown[];
  key_ops?: unknown[];
  subjects?: number;
};

const IDENTITY_PREFIXES = ["key.", "org.", "user.", "team.", "project.", "agent."] as const;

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
