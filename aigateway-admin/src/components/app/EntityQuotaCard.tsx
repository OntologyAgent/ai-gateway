import { useEffect, useState } from "react";
import { fetchQuotas, type QuotaPolicyRow } from "@/lib/v12";
import { quotasForScopes, quotaLimitText, type QuotaScopeRef } from "@/lib/identity";
import { formatMicrosAmount } from "@/lib/money";

const SCOPE_LABEL: Record<string, string> = {
  org: "组织配额",
  team: "团队配额",
  team_member: "团队成员配额",
  project: "项目配额",
  user: "用户配额",
  key: "密钥配额",
};

/** 实体配额 / 预算余量卡片：直接读 /api/quotas 的周期用量与已用百分比。 */
export function EntityQuotaCard({ scopes }: { scopes: QuotaScopeRef[] }) {
  const [policies, setPolicies] = useState<QuotaPolicyRow[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const scopeKey = scopes.map((scope) => scope.kind + ":" + scope.id).join("|");

  useEffect(() => {
    let alive = true;
    setPolicies(null);
    setError(null);
    fetchQuotas()
      .then((payload) => {
        if (!alive) return;
        setPolicies(quotasForScopes(payload.policies, scopes));
      })
      .catch((e: Error) => alive && setError(e.message));
    return () => {
      alive = false;
    };
    // scopeKey 是 scopes 的稳定摘要，避免数组引用变化导致重复请求
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scopeKey]);

  return (
    <div className="glass mt-4 overflow-hidden rounded-card">
      <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">配额与预算余量</div>
      {error ? (
        <div className="px-4.5 py-4 text-[length:var(--text-table)] text-faint">配额读不了：{error}</div>
      ) : policies === null ? (
        <div className="px-4.5 py-4 text-[length:var(--text-table)] text-faint">正在读取配额策略…</div>
      ) : policies.length === 0 ? (
        <div className="px-4.5 py-4 text-[length:var(--text-table)] text-faint">未配置该实体的配额或预算</div>
      ) : (
        <div className="divide-y divide-border/60">
          {policies.map((policy) => (
            <div key={policy.scope_kind + ":" + policy.scope_id} className="px-4.5 py-3">
              <div className="mb-1 flex items-center justify-between gap-2 text-[length:var(--text-table)]">
                <span className="font-medium text-ink-2">
                  {(SCOPE_LABEL[policy.scope_kind] ?? policy.scope_kind) + " · " + policy.scope_id}
                </span>
                <span className="text-faint">
                  {policy.period} · {policy.limit_mode === "hard" ? "硬限" : "软限"} · {policy.overage_action}
                </span>
              </div>
              <div className="grid grid-cols-3 gap-2 text-[length:var(--text-table)] text-muted-foreground">
                <span>请求 {policy.usage.requests} / {quotaLimitText(policy.max_requests)}</span>
                <span>令牌 {policy.usage.tokens} / {quotaLimitText(policy.max_tokens)}</span>
                <span>
                  花费 {formatMicrosAmount(policy.usage.spent_micros, "USD")} /{" "}
                  {policy.max_amount_micros === null ? "继承" : quotaLimitText(policy.max_amount_micros)}
                </span>
              </div>
              {policy.used_percent !== null ? (
                <div className="mt-1.5 flex items-center gap-2">
                  <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-border/60">
                    <div
                      className={policy.used_percent >= 80 ? "h-full bg-warn" : "h-full bg-primary/70"}
                      style={{ width: Math.min(100, Math.max(0, policy.used_percent)) + "%" }}
                    />
                  </div>
                  <span className={policy.used_percent >= 80 ? "text-[length:var(--text-caption)] text-warn" : "text-[length:var(--text-caption)] text-faint"}>
                    已用 {policy.used_percent}%
                  </span>
                </div>
              ) : null}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
