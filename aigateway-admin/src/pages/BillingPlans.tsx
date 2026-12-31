import { useCallback, useEffect, useMemo, useState } from "react";
import { ChevronDown, ChevronRight, Loader2, Plus } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { useCan } from "@/lib/permissions";
import { utcStamp } from "@/lib/time";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { Sheet, SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { BillingPlanFormSheet } from "@/components/app/BillingPlanFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { PRICE_STATE_LABEL, formatPeriod, providerLabel } from "@/lib/prices";
import {
  HOLDING_STATE_LABEL,
  fetchBillingPlan,
  fetchBillingPlans,
  fetchBillingPlanHoldings,
  formatPlanMoney,
  planChargeSummary,
  planEligibilitySummary,
  planOverageSummary,
  planPoolsSummary,
  planPriceSummary,
  planRateSummary,
  planTierSummary,
  prettyPlanJson,
  type HoldingRow,
  type PlanRow,
} from "@/lib/billingPlans";

type Pending = { title: string; ops: Record<string, unknown>[]; form?: { kind: string; values: Record<string, unknown> } };

const NOT_READY: [string, string] = [
  "管理库还没有订阅套餐表",
  "请确认管理库已升级到 v5（billing_plans / billing_plan_holdings 表）后再刷新；未升级前不能维护订阅套餐目录。",
];

function StatePill({ state }: { state: string }) {
  const tone =
    state === "active"
      ? "bg-primary/10 text-primary"
      : state === "scheduled"
        ? "bg-warn/10 text-warn"
        : "bg-foreground/6 text-faint";
  return <span className={"rounded-tag px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium " + tone}>{PRICE_STATE_LABEL[state] ?? state}</span>;
}

function HoldingPill({ state }: { state: string }) {
  const tone =
    state === "active"
      ? "bg-primary/10 text-primary"
      : state === "scheduled"
        ? "bg-warn/10 text-warn"
        : "bg-foreground/6 text-faint";
  return <span className={"rounded-tag px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium " + tone}>{HOLDING_STATE_LABEL[state] ?? state}</span>;
}

/** 订阅套餐与持有（V1.2 WP4）：目录分组与版本历史走 billing_plan.publish；持有实例引用目录版本，按时点推导生效状态。 */
export function BillingPlans() {
  const can = useCan();
  const canWrite = can("price.write");
  const [rows, setRows] = useState<PlanRow[]>([]);
  const [holdings, setHoldings] = useState<HoldingRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [holdingError, setHoldingError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<PlanRow | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [detailOpen, setDetailOpen] = useState(false);
  const [detailTarget, setDetailTarget] = useState<PlanRow | null>(null);
  const [detail, setDetail] = useState<PlanRow | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchBillingPlans()
      .then((payload) => {
        setRows(payload.plans);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
    fetchBillingPlanHoldings()
      .then((payload) => {
        setHoldings(payload.holdings);
        setHoldingError(null);
      })
      .catch((e: Error) => setHoldingError(e.message));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const groups = useMemo(() => {
    const map = new Map<string, PlanRow[]>();
    for (const row of rows) {
      const list = map.get(row.id) ?? [];
      list.push(row);
      map.set(row.id, list);
    }
    return [...map.entries()]
      .map(([id, versions]) => {
        const sorted = [...versions].sort((a, b) => b.version - a.version);
        const current = sorted.find((item) => item.state === "active") ?? sorted[0];
        return { id, versions: sorted, current };
      })
      .sort((a, b) => a.id.localeCompare(b.id));
  }, [rows]);

  const toggle = (id: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const viewDetail = async (row: PlanRow) => {
    setDetailTarget(row);
    setDetailOpen(true);
    setDetail(null);
    setDetailError(null);
    setDetailLoading(true);
    try {
      const payload = await fetchBillingPlan(row.id, row.version);
      setDetail(payload.plan);
    } catch (e) {
      setDetailError(e instanceof Error ? e.message : "订阅套餐详情读取失败");
    } finally {
      setDetailLoading(false);
    }
  };

  const notReady = error === "billing_plans_not_ready" || Boolean(error && (error.includes("订阅套餐") || error.includes("billing_plans")));

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">订阅套餐与持有</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            按服务商、产品线、币种与生效期维护订阅套餐：价格与周期 / 期限价 / 买赠、额度池与模型分组、抵扣规则、限速与席位、超限路径与密钥隔离；改配置即发布新版本，旧版本保留且不可删除。套餐持有实例引用目录版本，生效状态按时点推导；修改不需要重载网关。
          </p>
        </div>
        {canWrite && error === null ? (
          <div className="ml-auto flex gap-2">
            <Button
              className="h-8.5 bg-primary"
              onClick={() => {
                setEditing(null);
                setFormOpen(true);
              }}
              disabled={loading}
            >
              <Plus animated={false} className="mr-1.5 size-3.5" /> 发布订阅套餐版本
            </Button>
          </div>
        ) : null}
      </div>

      <div className="glass mb-4 overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">订阅套餐目录</span>
          <span className="text-[length:var(--text-table)] text-faint">共 {loading ? "—" : groups.length} 个条目 · 按编号分组展示版本历史与生效状态</span>
        </div>
        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取管理库…" />
        ) : error ? (
          <TableState
            kind="error"
            title={notReady ? NOT_READY[0] : "读取失败"}
            description={notReady ? NOT_READY[1] : error}
            detail={error}
          />
        ) : groups.length === 0 ? (
          <TableState kind="empty" title="管理库里还没有订阅套餐条目。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">编号 / 名称</TableHead>
                  <TableHead>服务商 / 产品线 / 档位</TableHead>
                  <TableHead>当前 / 最新版本</TableHead>
                  <TableHead>价格 / 周期</TableHead>
                  <TableHead>额度池 / 抵扣</TableHead>
                  <TableHead>超限 / 限速</TableHead>
                  <TableHead>生效期</TableHead>
                  <TableHead className="w-[230px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {groups.map(({ id, versions, current }) => (
                  <FragmentRow
                    key={id}
                    id={id}
                    versions={versions}
                    current={current}
                    isOpen={expanded.has(id)}
                    canWrite={canWrite}
                    onToggle={() => toggle(id)}
                    onDetail={viewDetail}
                    onPublish={() => {
                      setEditing(versions[0]);
                      setFormOpen(true);
                    }}
                  />
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      <div className="glass mb-4 overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">套餐持有实例</span>
          <span className="text-[length:var(--text-table)] text-faint">引用目录版本 · 生效状态按时点推导</span>
        </div>
        {holdingError ? (
          <TableState kind="error" title={`套餐持有读取失败：${holdingError}`} compact />
        ) : holdings.length === 0 ? (
          <TableState kind="empty" title="还没有套餐持有实例。" compact />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-9 px-4.5">持有编号</TableHead>
                  <TableHead>套餐 / 版本</TableHead>
                  <TableHead>产品线 / 档位</TableHead>
                  <TableHead>服务商 / 账号</TableHead>
                  <TableHead>生效状态</TableHead>
                  <TableHead>起止</TableHead>
                  <TableHead>支付金额 / 续费</TableHead>
                  <TableHead>备注</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {holdings.map((item) => (
                  <TableRow key={item.id} className="border-border/60">
                    <TableCell className="px-4.5 py-2.5 font-mono text-[length:var(--text-mono)]">{item.id}</TableCell>
                    <TableCell>
                      <div className="font-mono text-[length:var(--text-mono)]">{item.plan_id} v{item.plan_version}</div>
                      <div className="text-[length:var(--text-caption)] text-faint">{item.plan_name || "—"}</div>
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-ink-2">
                      {item.product_line || "—"}
                      {item.plan_tier ? " / " + item.plan_tier : ""}
                    </TableCell>
                    <TableCell>
                      <div className="font-mono text-[length:var(--text-mono)]">{item.provider_id || "通用"}</div>
                      <div className="text-[length:var(--text-caption)] text-faint">{item.provider_account_ref || "账号未登记"}</div>
                    </TableCell>
                    <TableCell>
                      <HoldingPill state={item.effective_state} />
                      <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">记录状态 {item.status}</div>
                    </TableCell>
                    <TableCell className="text-[length:var(--text-caption)] leading-relaxed text-ink-2">
                      <div>{item.starts_at || "—"}</div>
                      <div>{item.ends_at ? "至 " + item.ends_at : "长期"}</div>
                    </TableCell>
                    <TableCell>
                      <div className="font-mono text-[length:var(--text-mono)]">{formatPlanMoney(item.paid_amount_micros, item.currency)}</div>
                      <div className="text-[length:var(--text-caption)] text-faint">{item.auto_renew ? "自动续费" : "不自动续费"}</div>
                    </TableCell>
                    <TableCell className="text-[length:var(--text-caption)] text-faint">{item.note || "—"}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      <BillingPlanFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        entry={editing}
        onSubmit={(ops, form) => {
          const title = editing ? "发布订阅套餐版本 " + editing.id + " 新版本" : "发布订阅套餐版本";
          setFormOpen(false);
          setPending({ title, ops, form });
        }}
      />

      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => {
          if (!open) setPending(null);
        }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        form={pending?.form ?? null}
        onApplied={load}
      />

      <Sheet open={detailOpen} onOpenChange={setDetailOpen}>
        <FormSheetContent side="right" size="wide">
          <SheetHeader className="border-b border-border px-5 py-4">
            <SheetTitle className="text-[length:var(--text-sheet-title)]">
              订阅套餐详情 · {detail?.id ?? detailTarget?.id ?? ""} v{detail?.version ?? detailTarget?.version ?? "—"}
            </SheetTitle>
            <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
              详情形来自管理库当前版本（可按版本查看）；配置以 JSON 展示，原样来自发布时的校验结果。
            </SheetDescription>
          </SheetHeader>
          <div className="flex-1 space-y-3 overflow-y-auto px-5 py-4">
            {detailLoading ? (
              <div className="flex items-center gap-2 text-[length:var(--text-section-title)] text-muted-foreground">
                <Loader2 animated={false} className="size-4 animate-spin" /> 读取订阅套餐详情…
              </div>
            ) : detailError ? (
              <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">{detailError}</p>
            ) : detail ? (
              <>
                <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-[length:var(--text-section-title)]">
                  <DetailField label="编号" value={detail.id} mono />
                  <DetailField label="版本 / 状态" value={"v" + detail.version + " · " + (PRICE_STATE_LABEL[detail.state] ?? detail.state)} />
                  <DetailField label="名称" value={detail.name} />
                  <DetailField label="产品线 / 档位" value={planTierSummary(detail)} />
                  <DetailField label="服务商" value={providerLabel(detail.provider_id, detail.provider_name)} />
                  <DetailField label="币种" value={detail.currency} />
                  <DetailField label="价格 / 周期" value={planPriceSummary(detail)} />
                  <DetailField label="额度池" value={planPoolsSummary(detail)} />
                  <DetailField label="抵扣规则" value={planChargeSummary(detail)} />
                  <DetailField label="超限路径" value={planOverageSummary(detail)} />
                  <DetailField label="限速与范围" value={planRateSummary(detail)} />
                  <DetailField label="资格与密钥隔离" value={planEligibilitySummary(detail)} />
                  <DetailField label="生效期" value={formatPeriod(detail.effective_from, detail.effective_to)} />
                  <DetailField label="变更说明" value={detail.note || "—"} />
                  <DetailField label="创建时间" value={detail.created_at || "—"} />
                  <DetailField label="变更编号" value={detail.change_id || "—"} mono />
                </dl>
                {(
                  [
                    ["价格配置（price_json）", detail.price_json],
                    ["额度池（quotas_json）", detail.quotas_json],
                    ["抵扣规则（credit_charge_json）", detail.credit_charge_json],
                    ["限速（rate_limits_json）", detail.rate_limits_json],
                    ["超限（overage_json）", detail.overage_json],
                    ["资格（eligibility_json）", detail.eligibility_json],
                  ] as [string, Record<string, unknown>][]
                ).map(([label, value]) => (
                  <div key={label} className="space-y-1.5">
                    <div className="text-[length:var(--text-table)] text-ink-2">{label}</div>
                    <pre className="max-h-[160px] overflow-auto rounded-ctl border border-border/70 bg-white/70 p-3 font-mono text-[length:var(--text-mono)] leading-relaxed whitespace-pre-wrap">{prettyPlanJson(value)}</pre>
                  </div>
                ))}
              </>
            ) : null}
          </div>
          <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
            <Button variant="outline" className="h-8.5" onClick={() => setDetailOpen(false)}>关闭</Button>
          </SheetFooter>
        </FormSheetContent>
      </Sheet>
    </>
  );
}

function DetailField({ label, value, mono = false }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="min-w-0">
      <dt className="text-[length:var(--text-caption)] text-faint">{label}</dt>
      <dd className={"mt-0.5 break-all text-[length:var(--text-section-title)] text-ink-2 " + (mono ? "font-mono" : "")}>{value}</dd>
    </div>
  );
}

function FragmentRow({
  id,
  versions,
  current,
  isOpen,
  canWrite,
  onToggle,
  onDetail,
  onPublish,
}: {
  id: string;
  versions: PlanRow[];
  current: PlanRow;
  isOpen: boolean;
  canWrite: boolean;
  onToggle: () => void;
  onDetail: (row: PlanRow) => void;
  onPublish: () => void;
}) {
  return (
    <>
      <TableRow key={id} className="border-border/60 hover:bg-white/60">
        <TableCell className="px-4.5 py-3">
          <div className="font-mono text-[length:var(--text-page-desc)]">{id}</div>
          <div className="text-[length:var(--text-table)] text-faint">{current.name}</div>
        </TableCell>
        <TableCell>
          <div className="text-[length:var(--text-section-title)] text-ink-2">{providerLabel(current.provider_id, current.provider_name)}</div>
          <div className="text-[length:var(--text-table)] text-faint">{planTierSummary(current)} · {current.currency}</div>
        </TableCell>
        <TableCell>
          <div className="flex items-center gap-1.5">
            <span className="font-mono text-[length:var(--text-section-title)]">v{current.version}</span>
            <StatePill state={current.state} />
          </div>
          <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">{versions.length} 个版本</div>
        </TableCell>
        <TableCell>
          <div className="text-[length:var(--text-table)] text-ink-2">{planPriceSummary(current)}</div>
          <div className="mt-0.5 text-[length:var(--text-table)] text-faint">{planEligibilitySummary(current)}</div>
        </TableCell>
        <TableCell>
          <div className="text-[length:var(--text-table)] leading-relaxed text-ink-2">{planPoolsSummary(current)}</div>
          <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">{planChargeSummary(current)}</div>
        </TableCell>
        <TableCell>
          <div className="text-[length:var(--text-table)] leading-relaxed text-ink-2">{planOverageSummary(current)}</div>
          <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">{planRateSummary(current)}</div>
        </TableCell>
        <TableCell className="text-[length:var(--text-table)] leading-relaxed text-ink-2">{formatPeriod(current.effective_from, current.effective_to)}</TableCell>
        <TableCell className="pr-4.5 text-right">
          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground" onClick={() => onDetail(current)}>
            详情
          </Button>
          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground" onClick={onToggle}>
            {isOpen ? <ChevronDown className="mr-1 size-3.5" /> : <ChevronRight className="mr-1 size-3.5" />}版本历史
          </Button>
          {canWrite ? (
            <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary" onClick={onPublish}>
              发布新版本
            </Button>
          ) : null}
        </TableCell>
      </TableRow>
      {isOpen ? (
        <TableRow className="border-border/60 bg-white/40 hover:bg-white/40">
          <TableCell colSpan={8} className="px-4.5 py-3">
            <div className="overflow-x-auto rounded-ctl border border-border/70 bg-white/60">
              <Table>
                <TableHeader>
                  <TableRow className="border-border hover:bg-transparent">
                    <TableHead className="h-8">版本</TableHead>
                    <TableHead className="h-8">状态</TableHead>
                    <TableHead className="h-8">价格 / 周期</TableHead>
                    <TableHead className="h-8">额度池 / 抵扣</TableHead>
                    <TableHead className="h-8">超限 / 限速</TableHead>
                    <TableHead className="h-8">生效期</TableHead>
                    <TableHead className="h-8">变更说明 / 创建时间</TableHead>
                    <TableHead className="h-8 w-[80px]" />
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {versions.map((item) => (
                    <TableRow key={item.version} className="border-border/50">
                      <TableCell className="py-2 font-mono text-[length:var(--text-mono)]">v{item.version}</TableCell>
                      <TableCell><StatePill state={item.state} /></TableCell>
                      <TableCell className="text-[length:var(--text-table)] text-ink-2">{planPriceSummary(item)}</TableCell>
                      <TableCell className="text-[length:var(--text-table)] text-ink-2">{planPoolsSummary(item)} · {planChargeSummary(item)}</TableCell>
                      <TableCell className="text-[length:var(--text-table)] text-ink-2">{planOverageSummary(item)} · {planRateSummary(item)}</TableCell>
                      <TableCell className="text-[length:var(--text-table)]">{formatPeriod(item.effective_from, item.effective_to)}</TableCell>
                      <TableCell className="text-[length:var(--text-table)] text-ink-2">
                        {item.note || "—"}
                        <div className="text-[length:var(--text-caption)] text-faint">{item.created_at ? utcStamp(item.created_at) : ""}</div>
                      </TableCell>
                      <TableCell className="text-right">
                        <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-table)] text-muted-foreground" onClick={() => onDetail(item)}>
                          查看详情
                        </Button>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          </TableCell>
        </TableRow>
      ) : null}
    </>
  );
}
