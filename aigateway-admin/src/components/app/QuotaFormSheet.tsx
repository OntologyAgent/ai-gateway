import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { FormField } from "@/components/app/FormField";
import { isFormDirty } from "@/lib/unsavedChanges";
import {
  buildQuotaUpsertOp,
  emptyQuotaDraft,
  quotaPolicyToDraft,
  type QuotaDraft,
  type QuotaField,
} from "@/lib/quotaForm";
import type { QuotaPolicyRow } from "@/lib/v12";
import type { QuotaScopeRef } from "@/lib/identity";

const SCOPE_LABEL: Record<string, string> = {
  org: "组织",
  team: "团队",
  team_member: "团队成员",
  project: "项目",
  user: "用户",
  key: "密钥",
  agent: "Agent",
};

function scopeKey(scope: QuotaScopeRef): string {
  return scope.kind + ":" + scope.id;
}

function scopeText(scope: QuotaScopeRef): string {
  const base = (SCOPE_LABEL[scope.kind] ?? scope.kind) + " · " + scope.id;
  return scope.label ? scope.label + "（" + base + "）" : base;
}

/** 配额 / 预算表单：只产出变更文档 ops（quota.upsert），校验与落库都在网关二进制里做。 */
export function QuotaFormSheet({
  open,
  onOpenChange,
  scopes,
  policies,
  initialScopeKey,
  onSubmit,
  onRemove,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  scopes: QuotaScopeRef[];
  policies: QuotaPolicyRow[];
  initialScopeKey?: string;
  onSubmit: (ops: Record<string, unknown>[]) => void;
  onRemove?: () => void;
}) {
  const [scopeKeyValue, setScopeKeyValue] = useState("");
  const [draft, setDraft] = useState<QuotaDraft>(emptyQuotaDraft);
  const [fieldErrors, setFieldErrors] = useState<Partial<Record<QuotaField, string>>>({});

  const scopesSignature = useMemo(() => scopes.map(scopeKey).join("|"), [scopes]);
  const policiesSignature = useMemo(
    () =>
      policies
        .filter((policy) => scopes.some((scope) => scope.kind === policy.scope_kind && scope.id === policy.scope_id))
        .map((policy) => policy.scope_kind + ":" + policy.scope_id + ":" + JSON.stringify([policy.period, policy.max_amount_micros, policy.max_tokens, policy.max_requests, policy.rpm, policy.tpm, policy.concurrency, policy.limit_mode, policy.overage_action, policy.reason]))
        .join("|"),
    [policies, scopes],
  );

  const policyFor = (key: string) => {
    const [kind, ...rest] = key.split(":");
    const id = rest.join(":");
    return policies.find((policy) => policy.scope_kind === kind && policy.scope_id === id) ?? null;
  };
  const scopeFor = (key: string) => scopes.find((scope) => scopeKey(scope) === key) ?? null;

  useEffect(() => {
    if (!open) return;
    const wanted = initialScopeKey && scopes.some((scope) => scopeKey(scope) === initialScopeKey)
      ? initialScopeKey
      : scopes[0]
        ? scopeKey(scopes[0])
        : "";
    setScopeKeyValue(wanted);
    const scope = scopeFor(wanted);
    setDraft(scope ? quotaPolicyToDraft(policyFor(wanted), scope.kind, scope.id) : emptyQuotaDraft());
    setFieldErrors({});
    // scopesSignature / policiesSignature 是 props 的稳定摘要，避免数组引用变化导致反复重置
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, initialScopeKey, scopesSignature, policiesSignature]);

  const currentScope = scopeFor(scopeKeyValue);
  const hasPolicy = currentScope ? policyFor(scopeKeyValue) !== null : false;
  const baseline = currentScope
    ? quotaPolicyToDraft(policyFor(scopeKeyValue), currentScope.kind, currentScope.id)
    : emptyQuotaDraft();
  const dirty = isFormDirty(open, baseline, draft);

  const update = (field: keyof QuotaDraft, value: string) => {
    setDraft((prev) => ({ ...prev, [field]: value }));
    if (field in fieldErrors) setFieldErrors((prev) => ({ ...prev, [field]: undefined }));
  };

  const submit = () => {
    if (!currentScope) return;
    const result = buildQuotaUpsertOp(currentScope.kind, currentScope.id, draft);
    if (!result.ok) {
      setFieldErrors(result.errors);
      return;
    }
    setFieldErrors({});
    onSubmit([result.op]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">配置配额与预算</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            按周期限制请求数、令牌数、金额与速率；留空表示继承上级（组织是顶层，表示不设组织层限制），0 表示禁止，-1 表示不限。保存后按预览确认落库：组织层、密钥层与团队成员预算保存后下一次请求立即生效、不需要重载；团队、项目、用户、Agent 等其他作用域仍需重载（确认后会自动重载）。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField id="quota-scope" label="作用域" help="配额按作用域 + 周期生效；下层上限不能超过上级。">
            {scopes.length > 1 ? (
              <select
                id="quota-scope"
                value={scopeKeyValue}
                onChange={(e) => {
                  const next = e.target.value;
                  setScopeKeyValue(next);
                  const scope = scopeFor(next);
                  setDraft(scope ? quotaPolicyToDraft(policyFor(next), scope.kind, scope.id) : emptyQuotaDraft());
                  setFieldErrors({});
                }}
                className="h-9 w-full rounded-ctl border border-border bg-transparent px-2 text-[length:var(--text-control)]"
              >
                {scopes.map((scope) => (
                  <option key={scopeKey(scope)} value={scopeKey(scope)}>{scopeText(scope)}</option>
                ))}
              </select>
            ) : (
              <Input
                id="quota-scope"
                value={currentScope ? scopeText(currentScope) : ""}
                disabled
                className="h-9 rounded-ctl text-[length:var(--text-control)]"
              />
            )}
          </FormField>

          <div className="grid gap-3.5 sm:grid-cols-2">
            <FormField id="quota-period" label="周期" required>
              <select
                id="quota-period"
                value={draft.period}
                onChange={(e) => update("period", e.target.value)}
                className="h-9 w-full rounded-ctl border border-border bg-transparent px-2 text-[length:var(--text-control)]"
              >
                <option value="day">按日</option>
                <option value="month">按月</option>
                <option value="total">按总量</option>
              </select>
            </FormField>
            <FormField id="quota-limit-mode" label="软限 / 硬限" required help="只有「硬限」且「超额行为：拒绝」才会拦截请求（网关返回 429）；其它组合只计数与告警。切到硬限会自动把超额行为设为拒绝。">
              <select
                id="quota-limit-mode"
                value={draft.limitMode}
                onChange={(e) => {
                  const value = e.target.value;
                  setDraft((prev) => ({ ...prev, limitMode: value, overageAction: value === "hard" ? "reject" : prev.overageAction }));
                  if ("limitMode" in fieldErrors) setFieldErrors((prev) => ({ ...prev, limitMode: undefined }));
                }}
                className="h-9 w-full rounded-ctl border border-border bg-transparent px-2 text-[length:var(--text-control)]"
              >
                <option value="soft">软限（只计数 / 告警）</option>
                <option value="hard">硬限（配合超额拒绝才拦截）</option>
              </select>
            </FormField>
          </div>

          <div className="grid gap-3.5 sm:grid-cols-2">
            <FormField id="quota-max-requests" label="请求上限" error={fieldErrors.maxRequests} help="留空继承 / 0 禁止 / -1 不限">
              <Input id="quota-max-requests" inputMode="numeric" value={draft.maxRequests} onChange={(e) => update("maxRequests", e.target.value)} placeholder="例如 100000" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
            </FormField>
            <FormField id="quota-max-tokens" label="令牌上限" error={fieldErrors.maxTokens} help="留空继承 / 0 禁止 / -1 不限">
              <Input id="quota-max-tokens" inputMode="numeric" value={draft.maxTokens} onChange={(e) => update("maxTokens", e.target.value)} placeholder="例如 5000000" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
            </FormField>
            <FormField id="quota-max-amount" label="金额上限（美元）" error={fieldErrors.maxAmount} help="留空继承 / 0 禁止 / -1 不限；最多 6 位小数">
              <Input id="quota-max-amount" inputMode="decimal" value={draft.maxAmount} onChange={(e) => update("maxAmount", e.target.value)} placeholder="例如 100.00" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
            </FormField>
            <FormField id="quota-concurrency" label="并发上限" error={fieldErrors.concurrency} help="留空继承 / 0 禁止 / -1 不限">
              <Input id="quota-concurrency" inputMode="numeric" value={draft.concurrency} onChange={(e) => update("concurrency", e.target.value)} className="h-9 rounded-ctl text-[length:var(--text-control)]" />
            </FormField>
            <FormField id="quota-rpm" label="每分钟请求数（RPM）" error={fieldErrors.rpm}>
              <Input id="quota-rpm" inputMode="numeric" value={draft.rpm} onChange={(e) => update("rpm", e.target.value)} className="h-9 rounded-ctl text-[length:var(--text-control)]" />
            </FormField>
            <FormField id="quota-tpm" label="每分钟令牌数（TPM）" error={fieldErrors.tpm}>
              <Input id="quota-tpm" inputMode="numeric" value={draft.tpm} onChange={(e) => update("tpm", e.target.value)} className="h-9 rounded-ctl text-[length:var(--text-control)]" />
            </FormField>
          </div>

          <FormField id="quota-overage" label="超额行为" required>
            <select
              id="quota-overage"
              value={draft.overageAction}
              onChange={(e) => update("overageAction", e.target.value)}
              className="h-9 w-full rounded-ctl border border-border bg-transparent px-2 text-[length:var(--text-control)]"
            >
              <option value="alert">只告警</option>
              <option value="reject">拒绝</option>
              <option value="downgrade">降级（预留）</option>
            </select>
          </FormField>

          <FormField id="quota-reason" label="理由（可选）" error={fieldErrors.reason} help="进审计，最长 256 个字。">
            <Input id="quota-reason" value={draft.reason} onChange={(e) => update("reason", e.target.value)} placeholder="为什么设这个额度" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>
        </div>

        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          {hasPolicy && onRemove ? (
            <Button className="mr-auto h-8.5 text-warn" variant="ghost" onClick={onRemove}>
              移除配额
            </Button>
          ) : null}
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={submit} disabled={!currentScope}>
            预览变更
          </Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
