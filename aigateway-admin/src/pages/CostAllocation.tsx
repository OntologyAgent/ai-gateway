import { useCallback, useEffect, useMemo, useState } from "react";
import { Loader2, RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { ActionConfirmDialog } from "@/components/app/ActionConfirmDialog";
import { useWriteConfirm } from "@/hooks/use-write-confirm";
import type { ConfirmActionResult } from "@/lib/confirm";
import { isFormDirty } from "@/lib/unsavedChanges";
import { fetchFormSpec, formErrorMap, validateForm, type FormSpec } from "@/lib/formValidation";

import { FormField } from "@/components/app/FormField";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { useCan } from "@/lib/permissions";
import {
  PERIOD_STATUS_TEXT,
  UNRATED_REASON_TEXT,
  buildBillOp,
  fetchCostAllocation,
  fetchCostBills,
  fetchCostPeriods,
  formatMicros,
  formatReferencePrice,
  parseMoneyToMicros,
  runCostAllocation,
  type AllocationLine,
  type CostPeriod,
  type SubscriptionBill,
} from "@/lib/subscriptions";

type Pending = { title: string; ops: Record<string, unknown>[]; form?: { kind: string; values: Record<string, unknown> } };

function currentPeriod(): string {
  const now = new Date();
  return now.getFullYear() + "-" + String(now.getMonth() + 1).padStart(2, "0");
}

function lineLabel(line: AllocationLine, groupBy: string): string {
  if (line.unallocated) return "未分摊";
  if (groupBy === "org") return line.org || "（未分配组织）";
  if (groupBy === "project") return line.project || "（未分配项目）";
  if (groupBy === "model") return line.model || "（无模型）";
  return line.key || "（未分配密钥）";
}

export function CostAllocation() {
  const can = useCan();
  const canWrite = can("price.write");
  const [period, setPeriod] = useState(currentPeriod());
  const [periodInput, setPeriodInput] = useState(currentPeriod());
  const [groupBy, setGroupBy] = useState("org");
  const [periods, setPeriods] = useState<CostPeriod[]>([]);
  const [bills, setBills] = useState<SubscriptionBill[]>([]);
  const [lines, setLines] = useState<AllocationLine[]>([]);
  const [summary, setSummary] = useState<{
    currency_totals?: { currency: string; bill_micros: number; allocated_micros: number; unallocated_micros: number; tokens_total: number; event_count: number; reference_unit_price_micros: number | null }[];
    unrated?: { reason: string; event_count: number; tokens_in: number; tokens_out: number }[];
  }>({});
  const [status, setStatus] = useState("open");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const writer = useWriteConfirm();
  const [billOpen, setBillOpen] = useState(false);
  const [billHolding, setBillHolding] = useState("");
  const [billAmount, setBillAmount] = useState("");
  const [billInvoice, setBillInvoice] = useState("");
  const [billNote, setBillNote] = useState("");
  const [billFieldErrors, setBillFieldErrors] = useState<Record<string, string | undefined>>({});
  const [billInitial, setBillInitial] = useState({ holding: "", amount: "", invoice: "", note: "" });
  const [allocationSpec, setAllocationSpec] = useState<FormSpec | null>(null);
  const [billSpec, setBillSpec] = useState<FormSpec | null>(null);

  useEffect(() => {
    let alive = true;
    fetchFormSpec("cost_allocation_run").then((spec) => { if (alive) setAllocationSpec(spec); }).catch(() => { if (alive) setAllocationSpec(null); });
    return () => { alive = false; };
  }, []);
  useEffect(() => {
    if (!billOpen) return;
    let alive = true;
    fetchFormSpec("subscription_cost_record").then((spec) => { if (alive) setBillSpec(spec); }).catch(() => { if (alive) setBillSpec(null); });
    return () => { alive = false; };
  }, [billOpen]);
  const specField = (spec: FormSpec | null, name: string) => spec?.fields.find((field) => field.name === name);
  const labelOf = (spec: FormSpec | null, name: string, fallback: string) => specField(spec, name)?.label ?? fallback;
  const requiredOf = (spec: FormSpec | null, name: string, fallback: boolean) => specField(spec, name)?.required ?? fallback;

  const load = useCallback(() => {
    setLoading(true);
    Promise.all([
      fetchCostPeriods().catch(() => ({ sampled_at: "", periods: [] as CostPeriod[] })),
      fetchCostBills(period),
      fetchCostAllocation(period, groupBy),
    ])
      .then(([periodPayload, billPayload, allocPayload]) => {
        setPeriods(periodPayload.periods);
        setBills(billPayload.bills);
        setLines(allocPayload.lines);
        setSummary(allocPayload.summary ?? {});
        setStatus(allocPayload.status);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [period, groupBy]);

  useEffect(() => {
    load();
  }, [load]);

  const applyPeriod = () => {
    if (!/^\d{4}-\d{2}$/.test(periodInput.trim())) {
      setError("账期格式应为 YYYY-MM");
      return;
    }
    setPeriod(periodInput.trim());
  };

  const recalc = async () => {
    setBusy(true);
    setError(null);
    try {
      const checked = await validateForm("cost_allocation_run", { period });
      if (!checked.ok) {
        setError(checked.errors.map((item) => item.label + "：" + item.message).join("；") || checked.detail || "表单校验未通过");
        return;
      }
      writer.open({
        kind: "cost_allocation_run",
        target: period,
        params: { period },
        title: "确认重算分摊草稿",
        confirmLabel: "确认重算",
        execute: async ({ token }): Promise<ConfirmActionResult> => {
          const result = await runCostAllocation(period, token);
          return {
            ok: true,
            message: "分摊草稿已重算：" + period + " · 状态 " + result.status + " · 行 " + (result.lines?.length ?? 0),
          };
        },
        onDone: () => {
          setStatus("draft");
          load();
        },
      });
    } catch (e) {
      setError(e instanceof Error ? e.message : "重算失败");
    } finally {
      setBusy(false);
    }
  };

  const openBill = () => {
    const first = bills[0];
    const holding = first?.holding_id ?? "";
    const amount = first ? (first.amount_micros / 1_000_000).toFixed(2).replace(/\.00$/, "") : "";
    setBillHolding(holding);
    setBillAmount(amount);
    setBillInvoice("");
    setBillNote("");
    setBillFieldErrors({});
    setBillInitial({ holding, amount, invoice: "", note: "" });
    setBillOpen(true);
  };

  const submitBill = async () => {
    const values: Record<string, unknown> = {
      period,
      holding_id: billHolding,
      amount: billAmount.trim(),
      invoice_ref: billInvoice.trim(),
      note: billNote.trim(),
    };
    const checked = await validateForm("subscription_cost_record", values);
    if (!checked.ok) {
      const mapped = formErrorMap(checked.errors);
      setBillFieldErrors({
        holding: mapped.holding_id ?? (billHolding ? undefined : "没有可选的订阅持有"),
        amount: mapped.amount,
        period: mapped.period,
        invoice_ref: mapped.invoice_ref,
        note: mapped.note,
      });
      return;
    }
    setBillFieldErrors({});
    const micros = parseMoneyToMicros(billAmount);
    if (micros === null) return;
    setBillOpen(false);
    setPending({
      title: "确认订阅账单 " + period + " / " + billHolding + "（" + micros / 1_000_000 + " 元）",
      ops: [buildBillOp(period, billHolding, micros, billInvoice, billNote)],
      form: { kind: "subscription_cost_record", values },
    });
  };

  const billDirty = isFormDirty(billOpen, billInitial, {
    holding: billHolding,
    amount: billAmount,
    invoice: billInvoice,
    note: billNote,
  });
  const currencyTotals = summary.currency_totals ?? [];
  const unrated = summary.unrated ?? [];
  const periodStatusTone = status === "draft" ? "bg-warn/10 text-warn" : "bg-foreground/6 text-faint";

  const holdingOptions = useMemo(() => {
    const ids = new Set<string>();
    for (const bill of bills) ids.add(bill.holding_id);
    return [...ids];
  }, [bills]);

  return (
    <>
      <div className="mb-5.5 flex flex-wrap items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">订阅分摊</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            订阅固定费按订阅模板金额 + 订阅服务期自动生成本期账单（可按实际对账单更正）；按套餐积分消耗权重（无积分口径回退 token 当量）把固定费分摊到组织 / 项目 / 模型 / 密钥。每笔账单分摊行合计精确守恒；未录费 / 未评级 / 未分摊单独可见。附带的参考单位 token 单价仅作参考，不参与结算与对外报价。
          </p>
        </div>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          <Input
            aria-label={labelOf(allocationSpec, "period", "账期")}
            value={periodInput}
            onChange={(e) => setPeriodInput(e.target.value)}
            placeholder="YYYY-MM"
            className="h-8.5 w-[100px] rounded-ctl font-mono text-[length:var(--text-control)]"
          />
          <Button variant="outline" className="h-8.5" onClick={applyPeriod}>切换账期</Button>
          {canWrite ? (
            <>
              <Button variant="outline" className="h-8.5" onClick={() => void recalc()} disabled={busy}>
                {busy ? <Loader2 animated={false} className="mr-1.5 size-3.5 animate-spin" /> : <RefreshCw className="mr-1.5 size-3.5" />}
                重算草稿
              </Button>
              <Button variant="outline" className="h-8.5" onClick={openBill} disabled={bills.length === 0}>
                录入 / 更正账单
              </Button>
            </>
          ) : null}
        </div>
      </div>

      {error ? <div className="mb-4 rounded-ctl border border-warn/30 bg-warn/8 px-4 py-2.5 text-[length:var(--text-section-title)] text-warn">{error}</div> : null}

      <div className="mb-4 flex flex-wrap items-center gap-2">
        <span className={"rounded-tag px-2 py-0.5 text-[length:var(--text-table)] font-medium " + periodStatusTone}>
          {period} · {PERIOD_STATUS_TEXT[status] ?? status}
        </span>
        <span className="text-[length:var(--text-table)] text-faint">
          当前为草稿/实时试算：可重算分摊草稿，也可录入实际账单覆盖自动摊销。
        </span>
        {periods.length > 0 ? (
          <Tabs
            value={period}
            onValueChange={(value) => { setPeriodInput(value); setPeriod(value); }}
            className="contents"
          >
            <TabsList aria-label={labelOf(allocationSpec, "period", "账期")} className="ml-auto">
              {periods.slice(0, 4).map((row) => (
                <TabsTrigger key={row.period} value={row.period} className="font-mono">
                  {row.period}（{PERIOD_STATUS_TEXT[row.status] ?? row.status}）
                </TabsTrigger>
              ))}
            </TabsList>
          </Tabs>
        ) : null}
      </div>

      {loading && lines.length === 0 && bills.length === 0 ? (
        <TableState kind="loading" title="正在计算订阅分摊…" className="glass rounded-card" />
      ) : (
        <>
          <div className="mb-4 grid gap-3 md:grid-cols-2 xl:grid-cols-4">
            {currencyTotals.length === 0 ? (
              <div className="glass rounded-card px-4 py-3 text-[length:var(--text-section-title)] text-muted-foreground md:col-span-2 xl:col-span-4">
                该账期没有可分摊的订阅账单（没有覆盖本月的订阅持有或用量库无数据）。
              </div>
            ) : (
              currencyTotals.map((total) => (
                <div key={total.currency} className="glass rounded-card px-4 py-3">
                  <div className="text-[length:var(--text-table)] text-faint">本期固定费合计（{total.currency}）</div>
                  <div className="mt-1 text-[18px] font-semibold">{formatMicros(total.bill_micros, total.currency)}</div>
                  <div className="mt-1 text-[length:var(--text-table)] text-muted-foreground">
                    已分摊 {formatMicros(total.allocated_micros, total.currency)} · 未分摊 {formatMicros(total.unallocated_micros, total.currency)}
                  </div>
                  <div className="mt-1 text-[length:var(--text-table)] text-muted-foreground">
                    参考单价：{formatReferencePrice(total.reference_unit_price_micros, total.currency)}
                  </div>
                  <div className="text-[length:var(--text-caption)] text-faint">用量 {total.tokens_total.toLocaleString()} tokens · {total.event_count} 次请求</div>
                </div>
              ))
            )}
          </div>

          {unrated.length > 0 ? (
            <div className="mb-4 rounded-ctl border border-warn/30 bg-warn/8 px-4 py-2.5 text-[length:var(--text-table)] text-warn">
              未评级消耗（不进分摊分母）：
              {unrated.map((item) => (
                <span key={item.reason} className="ml-2">
                  {UNRATED_REASON_TEXT[item.reason] ?? item.reason}：{item.event_count} 次 / {item.tokens_in + item.tokens_out} tokens
                </span>
              ))}
            </div>
          ) : null}

          <div className="glass mb-4 overflow-hidden rounded-card">
            <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
              <span className="text-[length:var(--text-section-title)] font-medium">本期订阅账单</span>
              <span className="text-[length:var(--text-table)] text-faint">没有手工账单时按订阅模板金额与订阅服务期自动摊销；手工账单可覆盖</span>
            </div>
            {bills.length === 0 ? (
              <TableState kind="empty" compact title="本月没有覆盖的订阅持有；请先在「订阅管理」新建订阅并绑定接入。" />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>订阅</TableHead>
                    <TableHead>来源</TableHead>
                    <TableHead className="text-right">金额</TableHead>
                    <TableHead>说明</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {bills.map((bill) => (
                    <TableRow key={bill.id}>
                      <TableCell className="align-top">
                        <div className="font-mono text-[length:var(--text-mono)]">{bill.holding_id}</div>
                        <div className="text-[length:var(--text-caption)] text-faint">{bill.period} · {bill.provider_id}</div>
                      </TableCell>
                      <TableCell className="align-top text-[length:var(--text-table)]">
                        {bill.source === "manual" ? "手工录入（实际账单）" : "自动摊销（模板金额 × 服务期）"}
                        <div className="text-[length:var(--text-caption)] text-faint">{bill.confirmed ? "已确认" : "自动推导，可按实际对账单更正"}</div>
                      </TableCell>
                      <TableCell className="align-top text-right text-[length:var(--text-table)] font-medium tabular-nums">{formatMicros(bill.amount_micros, bill.currency)}</TableCell>
                      <TableCell className="align-top text-[length:var(--text-table)] text-faint">{bill.invoice_ref || bill.note || "—"}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </div>

          <div className="glass mb-4 overflow-hidden rounded-card">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4.5 py-3">
              <span className="text-[length:var(--text-section-title)] font-medium">分摊结果</span>
              <Tabs value={groupBy} onValueChange={setGroupBy} className="contents">
                <TabsList aria-label="分摊维度">
                  <TabsTrigger value="org">按组织</TabsTrigger>
                  <TabsTrigger value="project">按项目</TabsTrigger>
                  <TabsTrigger value="model">按模型</TabsTrigger>
                  <TabsTrigger value="key">按密钥</TabsTrigger>
                </TabsList>
              </Tabs>
            </div>
            {lines.length === 0 ? (
              <TableState kind="empty" compact title="该账期暂无可展示的分摊行。" />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>{groupBy === "org" ? "组织" : groupBy === "project" ? "项目" : groupBy === "model" ? "模型" : "密钥"}</TableHead>
                    <TableHead>币种</TableHead>
                    <TableHead className="text-right">分摊金额</TableHead>
                    <TableHead className="text-right">用量 / 权重</TableHead>
                    <TableHead className="text-right">请求数</TableHead>
                    <TableHead className="text-right">参考单位 token 单价</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {lines.map((line, index) => (
                    <TableRow key={index} className={line.unallocated ? "bg-warn/6" : undefined}>
                      <TableCell className="align-top text-[length:var(--text-table)]">
                        {lineLabel(line, groupBy)}
                        {line.unallocated ? (
                          <div className="text-[length:var(--text-caption)] text-warn">
                            {line.unallocated_reason === "all_unrated" ? "账单存在但全部未评级" : "账单存在但没有可用消耗权重"}
                          </div>
                        ) : null}
                      </TableCell>
                      <TableCell className="align-top text-[length:var(--text-table)]">{line.currency}</TableCell>
                      <TableCell className="align-top text-right text-[length:var(--text-table)] font-medium tabular-nums">{formatMicros(line.amount_micros, line.currency)}</TableCell>
                      <TableCell className="align-top text-right text-[length:var(--text-table)] tabular-nums">
                        <div>{line.tokens_total.toLocaleString()} tokens</div>
                        <div className="text-[length:var(--text-caption)] text-faint">权重 {line.weight_value.toLocaleString()}</div>
                      </TableCell>
                      <TableCell className="align-top text-right text-[length:var(--text-table)] tabular-nums">{line.event_count}</TableCell>
                      <TableCell className="align-top text-right text-[length:var(--text-table)] tabular-nums">
                        {line.unallocated ? "—" : formatReferencePrice(line.reference_unit_price_micros, line.currency)}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </div>

        </>
      )}

      <FormSheet open={billOpen} onOpenChange={setBillOpen} dirty={billDirty}>
        <FormSheetContent side="right" size="single">
          <SheetHeader className="border-b border-border px-5 py-4">
            <SheetTitle className="text-[length:var(--text-sheet-title)]">录入 / 更正订阅账单</SheetTitle>
            <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
              按实际对账单录入本期订阅固定费（覆盖自动摊销）。金额为原币，支持最多 6 位小数；敏感操作需二次验证。
            </SheetDescription>
          </SheetHeader>
          <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
            <FormField id="bill-holding" label={labelOf(billSpec, "holding_id", "订阅持有")} required={requiredOf(billSpec, "holding_id", true)} error={billFieldErrors.holding}>
              <select
                id="bill-holding"
                value={billHolding}
                onChange={(e) => {
                  setBillHolding(e.target.value);
                  const target = bills.find((item) => item.holding_id === e.target.value);
                  if (target) setBillAmount((target.amount_micros / 1_000_000).toFixed(2).replace(/\.00$/, ""));
                }}
                className="h-9 w-full rounded-ctl border border-border bg-white px-2 font-mono text-[length:var(--text-control)]"
              >
                {holdingOptions.map((id) => (
                  <option key={id} value={id}>{id}</option>
                ))}
              </select>
            </FormField>
            <FormField id="bill-amount" label={labelOf(billSpec, "amount", "本期实际金额（原币，元/美元）")} required={requiredOf(billSpec, "amount", true)} error={billFieldErrors.amount}>
              <Input
                id="bill-amount"
                value={billAmount}
                onChange={(e) => setBillAmount(e.target.value)}
                placeholder="如 944"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="bill-invoice" label={labelOf(billSpec, "invoice_ref", "对账凭证号（可选）")} error={billFieldErrors.invoice_ref}>
              <Input
                id="bill-invoice"
                value={billInvoice}
                onChange={(e) => setBillInvoice(e.target.value)}
                placeholder="发票 / 订单号（不含密码或密钥）"
                className="h-9 rounded-ctl text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="bill-note" label={labelOf(billSpec, "note", "备注（可选）")} error={billFieldErrors.note}>
              <Input
                id="bill-note"
                value={billNote}
                onChange={(e) => setBillNote(e.target.value)}
                className="h-9 rounded-ctl text-[length:var(--text-control)]"
              />
            </FormField>
          </div>
          <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
            <FormSheetCancel />
            <Button className="h-8.5 bg-primary" onClick={() => void submitBill()}>预览变更</Button>
          </SheetFooter>
        </FormSheetContent>
      </FormSheet>

      <ActionConfirmDialog {...writer.dialogProps} />
      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        form={pending?.form ?? null}
        onApplied={() => {
          load();
        }}
      />
    </>
  );
}
