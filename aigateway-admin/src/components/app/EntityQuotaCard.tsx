import { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { fetchQuotas, type QuotaPolicyRow } from "@/lib/v12";
import { quotasForScopes, quotaLimitText, type QuotaScopeRef } from "@/lib/identity";
import { quotaExhaustText } from "@/lib/quotaDisplay";
import { formatMicrosAmount } from "@/lib/money";
import { QuotaFormSheet } from "@/components/app/QuotaFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";

const SCOPE_LABEL: Record<string, string> = {
  org: "组织配额",
  team: "团队配额",
  team_member: "团队成员配额",
  project: "项目配额",
  user: "用户配额",
  key: "密钥配额",
  agent: "Agent 配额",
};

function scopeTitle(scope: QuotaScopeRef): string {
  const base = (SCOPE_LABEL[scope.kind] ?? scope.kind) + " · " + scope.id;
  return scope.label ? scope.label + "（" + base + "）" : base;
}

type Pending = { title: string; ops: Record<string, unknown>[] };

/** 实体配额 / 预算余量卡片：展示 /api/quotas 的周期用量与已用百分比，可配置、编辑或移除当前作用域的配额。 */
export function EntityQuotaCard({
  scopes,
  canWrite = false,
  onChanged,
}: {
  scopes: QuotaScopeRef[];
  canWrite?: boolean;
  onChanged?: () => void;
}) {
  const [allPolicies, setAllPolicies] = useState<QuotaPolicyRow[] | null>(null);
  const [readStatus, setReadStatus] = useState<string>("ok");
  const [readReasonText, setReadReasonText] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [formInitialScope, setFormInitialScope] = useState<string | undefined>(undefined);
  const [pending, setPending] = useState<Pending | null>(null);
  const scopeKey = scopes.map((scope) => scope.kind + ":" + scope.id).join("|");

  const load = useCallback(() => {
    setAllPolicies(null);
    setError(null);
    fetchQuotas()
      .then((payload) => {
        setAllPolicies(payload.policies);
        setReadStatus(payload.read_status ?? "ok");
        setReadReasonText(payload.read_reason_text ?? null);
      })
      .catch((e: Error) => {
        setAllPolicies([]);
        setError(e.message);
      });
  }, []);

  useEffect(() => {
    load();
  }, [load, scopeKey]);

  const policies = allPolicies === null ? [] : quotasForScopes(allPolicies, scopes);
  const scopeOf = (policy: QuotaPolicyRow) => scopes.find((scope) => scope.kind === policy.scope_kind && scope.id === policy.scope_id);

  const openForm = (policy?: QuotaPolicyRow) => {
    setFormInitialScope(policy ? policy.scope_kind + ":" + policy.scope_id : scopes[0] ? scopes[0].kind + ":" + scopes[0].id : undefined);
    setFormOpen(true);
  };

  const removePolicy = (policy: QuotaPolicyRow) => {
    const scope = scopeOf(policy);
    setPending({
      title: "移除配额 · " + (scope ? scopeTitle(scope) : policy.scope_kind + ":" + policy.scope_id),
      ops: [{ op: "quota.remove", scope_kind: policy.scope_kind, scope_id: policy.scope_id }],
    });
  };

  return (
    <div className="glass mt-4 overflow-hidden rounded-card">
      <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
        <span className="text-[length:var(--text-section-title)] font-medium">配额与预算余量</span>
        {canWrite ? (
          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-primary" onClick={() => openForm()}>
            配置配额
          </Button>
        ) : null}
      </div>
      {error ? (
        <div className="px-4.5 py-4 text-[length:var(--text-table)] text-faint">配额读不了：{error}</div>
      ) : allPolicies === null ? (
        <div className="px-4.5 py-4 text-[length:var(--text-table)] text-faint">正在读取配额策略…</div>
      ) : readStatus === "unavailable" ? (
        <div className="px-4.5 py-4 text-[length:var(--text-table)] text-warn">
          配额暂时无法计算：{readReasonText || "原因未知"}
        </div>
      ) : policies.length === 0 ? (
        <div className="px-4.5 py-4 text-[length:var(--text-table)] text-faint">
          未配置预算{canWrite ? "；点右上角「配置配额」新增" : ""}
        </div>
      ) : (
        <div className="divide-y divide-border/60">
          {policies.map((policy) => {
            const usageUnavailable = policy.usage_status === "unavailable" || policy.usage === null;
            const amountLimit = policy.max_amount_micros === null ? "继承" : policy.max_amount_micros === -1 ? "不限" : policy.max_amount_micros === 0 ? "禁止" : formatMicrosAmount(policy.max_amount_micros, "USD");
            return (
            <div key={policy.scope_kind + ":" + policy.scope_id} className="px-4.5 py-3">
              <div className="mb-1 flex flex-wrap items-center justify-between gap-2 text-[length:var(--text-table)]">
                <span className="font-medium text-ink-2">
                  {scopeOf(policy) ? scopeTitle(scopeOf(policy) as QuotaScopeRef) : (SCOPE_LABEL[policy.scope_kind] ?? policy.scope_kind) + " · " + policy.scope_id}
                </span>
                <span className="flex items-center gap-1.5 text-faint">
                  {policy.period} · {policy.limit_mode === "hard" ? "硬限" : "软限"} · {policy.overage_action}
                  {canWrite ? (
                    <>
                      <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)] text-muted-foreground hover:text-primary" onClick={() => openForm(policy)}>编辑</Button>
                      <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)] text-warn" onClick={() => removePolicy(policy)}>移除</Button>
                    </>
                  ) : null}
                </span>
              </div>
              {usageUnavailable ? (
                <>
                  <div className="grid grid-cols-3 gap-2 text-[length:var(--text-table)] text-muted-foreground">
                    <span>请求上限 {quotaLimitText(policy.max_requests)}</span>
                    <span>令牌上限 {quotaLimitText(policy.max_tokens)}</span>
                    <span>金额上限 {amountLimit}</span>
                  </div>
                  <div className="mt-1 text-[length:var(--text-caption)] text-warn" data-testid="entity-quota-usage-unavailable">
                    用量暂时无法计算：{policy.usage_reason_text || "原因未知"}
                  </div>
                </>
              ) : policy.usage ? (
                <div className="grid grid-cols-3 gap-2 text-[length:var(--text-table)] text-muted-foreground">
                  <span>请求 {policy.usage.requests} / {quotaLimitText(policy.max_requests)}</span>
                  <span>令牌 {policy.usage.tokens} / {quotaLimitText(policy.max_tokens)}</span>
                  <span>花费 {formatMicrosAmount(policy.usage.spent_micros, "USD")} / {amountLimit}</span>
                </div>
              ) : null}
              <div className="mt-1 text-[length:var(--text-caption)] text-faint" data-testid="entity-quota-expected-exhaust">
                预计耗尽 {quotaExhaustText(policy.expected_exhaust_at, policy.expected_exhaust_dimension)}
              </div>
              {policy.reason ? <div className="mt-1 text-[length:var(--text-caption)] text-faint">理由：{policy.reason}</div> : null}
              {policy.used_percent !== null && policy.used_percent !== undefined ? (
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
            );
          })}
        </div>
      )}

      <QuotaFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        scopes={scopes}
        policies={allPolicies ?? []}
        initialScopeKey={formInitialScope}
        onSubmit={(ops) => {
          const op = ops[0] ?? {};
          const kind = String(op.scope_kind ?? "");
          const id = String(op.scope_id ?? "");
          const scope = scopes.find((item) => item.kind === kind && item.id === id);
          setFormOpen(false);
          setPending({ title: "配置配额 · " + (scope ? scopeTitle(scope) : kind + ":" + id), ops });
        }}
      />
      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={() => { load(); onChanged?.(); }}
      />
    </div>
  );
}
