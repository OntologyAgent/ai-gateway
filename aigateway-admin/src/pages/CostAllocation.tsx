import { useCallback, useEffect, useMemo, useState } from "react";
import { Loader2, Lock, Plus, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";

const ADJ_INITIAL = { org: "", project: "", model: "", key: "", amount: "", currency: "CNY", reason: "" };
import { FormField } from "@/components/app/FormField";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { useCan } from "@/lib/permissions";
import {
  PERIOD_STATUS_TEXT,
  UNRATED_REASON_TEXT,
  buildAdjustmentOp,
  buildBillOp,
  buildLockOp,
  fetchCostAdjustments,
  fetchCostAllocation,
  fetchCostBills,
  fetchCostPeriods,
  formatMicros,
  formatReferencePrice,
  parseMoneyToMicros,
  runCostAllocation,
  type AllocationLine,
  type CostAdjustment,
  type CostPeriod,
  type SubscriptionBill,
} from "@/lib/subscriptions";

type Pending = { title: string; ops: Record<string, unknown>[] };

function currentPeriod(): string {
  const now = new Date();
  return now.getFullYear() + "-" + String(now.getMonth() + 1).padStart(2, "0");
}

function parseSignedMoney(text: string): number | null {
  const trimmed = text.trim();
  if (!trimmed) return null;
  const negative = trimmed.startsWith("-");
  const body = negative ? trimmed.slice(1) : trimmed;
  const value = parseMoneyToMicros(body);
  if (value === null || value === 0) return null;
  return negative ? -value : value;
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
  const [adjustments, setAdjustments] = useState<CostAdjustment[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const [billOpen, setBillOpen] = useState(false);
  const [billHolding, setBillHolding] = useState("");
  const [billAmount, setBillAmount] = useState("");
  const [billInvoice, setBillInvoice] = useState("");
  const [billNote, setBillNote] = useState("");
  const [billFieldErrors, setBillFieldErrors] = useState<{ holding?: string; amount?: string }>({});
  const [billInitial, setBillInitial] = useState({ holding: "", amount: "", invoice: "", note: "" });
  const [adjOpen, setAdjOpen] = useState(false);
  const [adjOrg, setAdjOrg] = useState("");
  const [adjProject, setAdjProject] = useState("");
  const [adjModel, setAdjModel] = useState("");
  const [adjKey, setAdjKey] = useState("");
  const [adjAmount, setAdjAmount] = useState("");
  const [adjCurrency, setAdjCurrency] = useState("CNY");
  const [adjReason, setAdjReason] = useState("");
  const [adjFieldErrors, setAdjFieldErrors] = useState<{ amount?: string; reason?: string; target?: string }>({});

  const load = useCallback(() => {
    setLoading(true);
    Promise.all([
      fetchCostPeriods().catch(() => ({ sampled_at: "", periods: [] as CostPeriod[] })),
      fetchCostBills(period),
      fetchCostAllocation(period, groupBy),
      fetchCostAdjustments(period).catch(() => ({ sampled_at: "", period, adjustments: [] as CostAdjustment[] })),
    ])
      .then(([periodPayload, billPayload, allocPayload, adjPayload]) => {
        setPeriods(periodPayload.periods);
        setBills(billPayload.bills);
        setLines(allocPayload.lines);
        setSummary(allocPayload.summary ?? {});
        setStatus(allocPayload.status);
        setAdjustments(adjPayload.adjustments);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [period, groupBy]);

  useEffect(() => {
    load();
  }, [load]);

  const locked = status === "locked";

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
      await runCostAllocation(period);
      setStatus("draft");
      load();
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

  const openAdjustment = () => {
    setAdjOrg("");
    setAdjProject("");
    setAdjModel("");
    setAdjKey("");
    setAdjAmount("");
    setAdjCurrency("CNY");
    setAdjReason("");
    setAdjFieldErrors({});
    setAdjOpen(true);
  };

  const submitBill = () => {
    const next: { holding?: string; amount?: string } = {};
    if (!billHolding) next.holding = "没有可选的订阅持有";
    const micros = parseMoneyToMicros(billAmount);
    if (micros === null) next.amount = "金额需为非负数字，最多 6 位小数";
    setBillFieldErrors(next);
    if (Object.keys(next).length > 0 || micros === null) return;
    setBillOpen(false);
    setPending({
      title: "确认订阅账单 " + period + " / " + billHolding + "（" + micros / 1_000_000 + " 元）",
      ops: [buildBillOp(period, billHolding, micros, billInvoice, billNote)],
    });
  };

  const submitLock = () => {
    setPending({ title: "锁定账期 " + period + "（冻结分摊快照，锁定后只能开调整单）", ops: [buildLockOp(period)] });
  };

  const submitAdjustment = () => {
    const next: { amount?: string; reason?: string; target?: string } = {};
    const micros = parseSignedMoney(adjAmount);
    if (micros === null) next.amount = "调整金额需为非零数字（可负数，最多 6 位小数）";
    if (!adjReason.trim()) next.reason = "理由必填";
    const target: Record<string, unknown> = {};
    if (adjOrg.trim()) target.org_id = adjOrg.trim();
    if (adjProject.trim()) target.project_id = adjProject.trim();
    if (adjModel.trim()) target.model = adjModel.trim();
    if (adjKey.trim()) target.virtual_key_id = adjKey.trim();
    if (Object.keys(target).length === 0) next.target = "至少填一个目标范围（组织 / 项目 / 模型 / 密钥）";
    setAdjFieldErrors(next);
    if (Object.keys(next).length > 0 || micros === null) return;
    setAdjOpen(false);
    setPending({
      title: "新增调整单 " + period + "（" + (micros > 0 ? "+" : "") + micros / 1_000_000 + "）",
      ops: [buildAdjustmentOp(period, target, micros, adjCurrency, adjReason)],
    });
  };

  const billDirty = isFormDirty(billOpen, billInitial, {
    holding: billHolding,
    amount: billAmount,
    invoice: billInvoice,
    note: billNote,
  });
  const adjDirty = isFormDirty(adjOpen, ADJ_INITIAL, {
    org: adjOrg,
    project: adjProject,
    model: adjModel,
    key: adjKey,
    amount: adjAmount,
    currency: adjCurrency,
    reason: adjReason,
  });

  const currencyTotals = summary.currency_totals ?? [];
  const unrated = summary.unrated ?? [];
  const periodStatusTone = status === "locked" ? "bg-primary/10 text-primary" : status === "draft" ? "bg-warn/10 text-warn" : "bg-foreground/6 text-faint";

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
            aria-label="账期"
            value={periodInput}
            onChange={(e) => setPeriodInput(e.target.value)}
            placeholder="YYYY-MM"
            className="h-8.5 w-[100px] rounded-ctl font-mono text-[length:var(--text-control)]"
          />
          <Button variant="outline" className="h-8.5" onClick={applyPeriod}>切换账期</Button>
          {canWrite ? (
            <>
              <Button variant="outline" className="h-8.5" onClick={recalc} disabled={busy || locked}>
                {busy ? <Loader2 className="mr-1.5 size-3.5 animate-spin" /> : <RefreshCw className="mr-1.5 size-3.5" />}
                重算草稿
              </Button>
              <Button variant="outline" className="h-8.5" onClick={openBill} disabled={locked || bills.length === 0}>
                录入 / 更正账单
              </Button>
              <Button variant="outline" className="h-8.5" onClick={openAdjustment} disabled={!locked}>
                <Plus className="mr-1.5 size-3.5" /> 调整单
              </Button>
              <Button className="h-8.5 bg-primary" onClick={submitLock} disabled={locked}>
                <Lock className="mr-1.5 size-3.5" /> 锁定账期
              </Button>
            </>
          ) : null}
        </div>
      </div>

      {error ? <div className="mb-4 rounded-ctl border border-warn/30 bg-warn/8 px-4 py-2.5 text-[length:var(--text-section-title)] text-warn">{error}</div> : null}

      <div className="mb-4 flex flex-wrap items-center gap-2">
        <span className={"rounded-[7px] px-2 py-0.5 text-[length:var(--text-table)] font-medium " + periodStatusTone}>
          {period} · {PERIOD_STATUS_TEXT[status] ?? status}
        </span>
        <span className="text-[length:var(--text-table)] text-faint">
          {locked ? "账期已锁定：分摊快照已冻结，修正只能通过调整单。" : "当前为草稿/实时试算：可重算，锁定时冻结为结算快照。"}
        </span>
        {periods.length > 0 ? (
          <div className="ml-auto flex gap-1">
            {periods.slice(0, 4).map((row) => (
              <button
                key={row.period}
                type="button"
                onClick={() => { setPeriodInput(row.period); setPeriod(row.period); }}
                className="rounded-[6px] border border-border bg-white/70 px-2 py-0.5 font-mono text-[length:var(--text-caption)] text-ink-2 hover:bg-white"
              >
                {row.period}（{PERIOD_STATUS_TEXT[row.status] ?? row.status}）
              </button>
            ))}
          </div>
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
                      <TableCell className="align-top text-right text-[length:var(--text-section-title)] font-medium tabular-nums">{formatMicros(bill.amount_micros, bill.currency)}</TableCell>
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
              <div className="flex items-center gap-1.5">
                {[
                  ["org", "按组织"],
                  ["project", "按项目"],
                  ["model", "按模型"],
                  ["key", "按密钥"],
                ].map(([value, label]) => (
                  <button
                    key={value}
                    type="button"
                    onClick={() => setGroupBy(value)}
                    className={
                      "rounded-[6px] border px-2 py-0.5 text-[length:var(--text-table)] transition " +
                      (groupBy === value ? "border-primary/50 bg-primary/10 text-primary" : "border-border bg-white/70 text-ink-2 hover:bg-white")
                    }
                  >
                    {label}
                  </button>
                ))}
              </div>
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
                      <TableCell className="align-top text-right text-[length:var(--text-section-title)] font-medium tabular-nums">{formatMicros(line.amount_micros, line.currency)}</TableCell>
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

          <div className="glass overflow-hidden rounded-card">
            <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
              <span className="text-[length:var(--text-section-title)] font-medium">调整单</span>
              <span className="text-[length:var(--text-table)] text-faint">仅已锁定账期可追加；不修改历史分摊行</span>
            </div>
            {adjustments.length === 0 ? (
              <TableState kind="empty" compact title="暂无调整单。" />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>调整单</TableHead>
                    <TableHead>目标范围</TableHead>
                    <TableHead className="text-right">金额</TableHead>
                    <TableHead>理由</TableHead>
                    <TableHead>时间</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {adjustments.map((adj) => (
                    <TableRow key={adj.id}>
                      <TableCell className="align-top font-mono text-[length:var(--text-mono)]">{adj.id}</TableCell>
                      <TableCell className="align-top font-mono text-[length:var(--text-caption)]">{JSON.stringify(adj.target)}</TableCell>
                      <TableCell className="align-top text-right text-[length:var(--text-section-title)] font-medium tabular-nums">
                        {(adj.amount_micros > 0 ? "+" : "") + formatMicros(adj.amount_micros, adj.currency)}
                      </TableCell>
                      <TableCell className="align-top text-[length:var(--text-table)]">{adj.reason}</TableCell>
                      <TableCell className="align-top text-[length:var(--text-caption)] text-faint">{adj.created_at}</TableCell>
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
            <FormField id="bill-holding" label="订阅持有" required error={billFieldErrors.holding}>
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
            <FormField id="bill-amount" label="本期实际金额（原币，元/美元）" required error={billFieldErrors.amount}>
              <Input
                id="bill-amount"
                value={billAmount}
                onChange={(e) => setBillAmount(e.target.value)}
                placeholder="如 944"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="bill-invoice" label="对账凭证号（可选）">
              <Input
                id="bill-invoice"
                value={billInvoice}
                onChange={(e) => setBillInvoice(e.target.value)}
                placeholder="发票 / 订单号（不含密码或密钥）"
                className="h-9 rounded-ctl text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="bill-note" label="备注（可选）">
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
            <Button className="h-8.5 bg-primary" onClick={submitBill}>预览变更</Button>
          </SheetFooter>
        </FormSheetContent>
      </FormSheet>

      <FormSheet open={adjOpen} onOpenChange={setAdjOpen} dirty={adjDirty}>
        <FormSheetContent side="right" size="single">
          <SheetHeader className="border-b border-border px-5 py-4">
            <SheetTitle className="text-[length:var(--text-sheet-title)]">新增调整单</SheetTitle>
            <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
              只对已锁定账期追加修正：填目标范围、正负金额与理由；汇总时与分摊行相加，不改历史明细。
            </SheetDescription>
          </SheetHeader>
          <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
            <div className="space-y-1.5">
              <div className="grid grid-cols-2 gap-2">
                <FormField id="adj-org" label="组织编号（可选）">
                  <Input
                    id="adj-org"
                    value={adjOrg}
                    onChange={(e) => setAdjOrg(e.target.value)}
                    className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                  />
                </FormField>
                <FormField id="adj-project" label="项目编号（可选）">
                  <Input
                    id="adj-project"
                    value={adjProject}
                    onChange={(e) => setAdjProject(e.target.value)}
                    className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                  />
                </FormField>
                <FormField id="adj-model" label="模型（可选）">
                  <Input
                    id="adj-model"
                    value={adjModel}
                    onChange={(e) => setAdjModel(e.target.value)}
                    className="h-9 rounded-ctl text-[length:var(--text-control)]"
                  />
                </FormField>
                <FormField id="adj-key" label="密钥编号（可选）">
                  <Input
                    id="adj-key"
                    value={adjKey}
                    onChange={(e) => setAdjKey(e.target.value)}
                    className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                  />
                </FormField>
              </div>
              {adjFieldErrors.target ? (
                <p role="alert" className="text-[length:var(--text-caption)] text-destructive">
                  {adjFieldErrors.target}
                </p>
              ) : null}
            </div>
            <div className="grid grid-cols-2 gap-2">
              <FormField id="adj-amount" label="调整金额（可负数）" required error={adjFieldErrors.amount}>
                <Input
                  id="adj-amount"
                  value={adjAmount}
                  onChange={(e) => setAdjAmount(e.target.value)}
                  placeholder="如 -12.5 或 100"
                  className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                />
              </FormField>
              <FormField id="adj-currency" label="币种">
                <select
                  id="adj-currency"
                  value={adjCurrency}
                  onChange={(e) => setAdjCurrency(e.target.value)}
                  className="h-9 w-full rounded-ctl border border-border bg-white px-2 text-[length:var(--text-control)]"
                >
                  <option value="CNY">CNY</option>
                  <option value="USD">USD</option>
                </select>
              </FormField>
            </div>
            <FormField id="adj-reason" label="理由" required error={adjFieldErrors.reason}>
              <Input
                id="adj-reason"
                value={adjReason}
                onChange={(e) => setAdjReason(e.target.value)}
                className="h-9 rounded-ctl text-[length:var(--text-control)]"
              />
            </FormField>
          </div>
          <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
            <FormSheetCancel />
            <Button className="h-8.5 bg-primary" onClick={submitAdjustment}>预览变更</Button>
          </SheetFooter>
        </FormSheetContent>
      </FormSheet>

      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={() => {
          load();
        }}
      />
    </>
  );
}
