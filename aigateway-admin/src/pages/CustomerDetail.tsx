import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { MetricCard } from "@/components/app/MetricCard";
import { IdentityTimeline } from "@/components/app/IdentityTimeline";
import { EntityUsageTrend } from "@/components/app/EntityUsageTrend";
import { EntityQuotaCard } from "@/components/app/EntityQuotaCard";
import { TableState } from "@/components/app/TableState";
import { CustomerFormSheet } from "@/components/app/CustomerFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { customerDisplayName, fetchCustomerDetail, formatSpendMicros, type CustomerDetailPayload } from "@/lib/identity";
import { useCan } from "@/lib/permissions";
import { formatMicrosAmount } from "@/lib/money";

type Pending = { title: string; ops: Record<string, unknown>[] };

export function CustomerDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const can = useCan();
  const canWrite = can("identity.write");
  const [data, setData] = useState<CustomerDetailPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchCustomerDetail(id)
      .then((payload) => { setData(payload); setError(null); })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [id]);

  useEffect(() => { load(); }, [load]);

  if (loading && !data) return <TableState kind="loading" title="读取客户详情…" />;
  if (error || !data) return <TableState kind="error" title="读取客户详情失败" description={error ?? ""} detail={error ?? ""} onRetry={load} />;
  const { customer } = data;

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <Link to="/customers" className="text-[length:var(--text-table)] text-muted-foreground hover:text-primary">← 返回客户列表</Link>
          <h1 className="mt-1.5 mb-1 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">{customerDisplayName(customer)}</h1>
          <p className="font-mono text-[length:var(--text-table)] text-faint">{customer.id}{customer.alias ? " · " + customer.alias : ""}</p>
        </div>
        {canWrite ? (
          <div className="ml-auto flex items-center gap-2">
            <Button variant="outline" className="h-8.5" onClick={() => setFormOpen(true)}>编辑客户</Button>
          </div>
        ) : null}
      </div>

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-5">
        <MetricCard label="花费（原币）" value={formatSpendMicros(customer.spend_micros)} hint="customers.spend_micros" />
        <MetricCard label="预算编号" value={customer.budget_id || "—"} hint="customers.budget_id" />
        <MetricCard label="别名" value={customer.alias || "—"} hint="展示别名" />
        <MetricCard label="客户编号" value={customer.id} hint="请求头 x-ai-gateway-customer-id" />
        <MetricCard label="本月估算花费（USD）" value={data.usage ? formatMicrosAmount(data.usage.spent_micros, "USD") : "—"} hint={data.usage ? "调用 " + data.usage.requests + " 次 · 未计价令牌 " + data.usage.unpriced_tokens : "按最新模型价格估算"} />
      </div>

      <EntityUsageTrend kind="customer" id={customer.id} />
      <EntityQuotaCard
        scopes={[{ kind: "customer", id: customer.id, label: customerDisplayName(customer) }]}
        canWrite={can("quota.write")}
        onChanged={load}
      />

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">活动时间线</div>
        <IdentityTimeline events={data.timeline} />
      </div>

      <CustomerFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        customer={customer}
        onSubmit={(ops) => { setFormOpen(false); setPending({ title: "编辑客户 " + customer.id, ops }); }}
      />
      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={load}
      />
    </>
  );
}
