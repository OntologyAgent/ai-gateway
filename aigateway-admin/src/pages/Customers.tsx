import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { CustomerFormSheet } from "@/components/app/CustomerFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { useCan } from "@/lib/permissions";
import { customerDisplayName, fetchCustomers, formatSpendMicros, type IdentityCustomer } from "@/lib/identity";

type Pending = { title: string; ops: Record<string, unknown>[] };

/** 客户管理：租户级客户目录；花费列展示库里的 spend_micros，预算编号只读展示。 */
export function Customers() {
  const can = useCan();
  const canWrite = can("identity.write");
  const [rows, setRows] = useState<IdentityCustomer[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [q, setQ] = useState("");
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<IdentityCustomer | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchCustomers({ q: q.trim() })
      .then((payload) => { setRows(payload.customers); setError(null); })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [q]);

  useEffect(() => { load(); }, [load]);

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">客户管理</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            客户是租户级目录：请求头 x-ai-gateway-customer-id 带上客户编号，用量事件与汇总可按客户维度查看。
          </p>
        </div>
        {canWrite ? (
          <div className="ml-auto flex gap-2">
            <Button className="h-8.5 bg-primary" onClick={() => { setEditing(null); setFormOpen(true); }} disabled={loading || error !== null}>
              <Plus className="mr-1.5 size-3.5" /> 新建客户
            </Button>
          </div>
        ) : null}
      </div>

      <div className="mb-4 flex flex-wrap items-center gap-2.5">
        <Input className="h-8 w-[240px]" placeholder="搜索编号 / 名称 / 别名" value={q} onChange={(event) => setQ(event.target.value)} />
        <span className="ml-auto text-[length:var(--text-table)] text-muted-foreground">共 {loading ? "—" : rows.length} 个客户</span>
      </div>

      <div className="glass overflow-hidden rounded-card">
        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取身份库…" />
        ) : error ? (
          <TableState kind="error" title="读取客户失败" description={error} detail={error} onRetry={load} />
        ) : rows.length === 0 ? (
          <TableState kind="empty" title="没有匹配的客户。" description="点右上角「新建客户」登记第一个客户，或调整筛选条件。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">客户</TableHead>
                  <TableHead>别名</TableHead>
                  <TableHead className="w-[140px] text-right">花费（原币）</TableHead>
                  <TableHead>预算编号</TableHead>
                  <TableHead className="w-[92px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((customer) => (
                  <TableRow key={customer.id} className="border-border/60 hover:bg-white/60">
                    <TableCell className="px-4.5 py-3">
                      <Link to={`/customers/${encodeURIComponent(customer.id)}`} className="text-[length:var(--text-page-desc)] font-medium text-primary hover:underline">{customerDisplayName(customer)}</Link>
                      <div className="font-mono text-[length:var(--text-mono)] text-faint">{customer.id}</div>
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-muted-foreground">{customer.alias || "—"}</TableCell>
                    <TableCell className="pr-4.5 text-right font-mono text-[length:var(--text-table)] tabular-nums">{formatSpendMicros(customer.spend_micros)}</TableCell>
                    <TableCell className="font-mono text-[length:var(--text-table)] text-muted-foreground">{customer.budget_id || "—"}</TableCell>
                    <TableCell className="pr-4.5 text-right">
                      {canWrite ? (
                        <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary" onClick={() => { setEditing(customer); setFormOpen(true); }}>编辑</Button>
                      ) : null}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      <CustomerFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        customer={editing}
        onSubmit={(ops) => {
          const title = editing ? "编辑客户 " + editing.id : "新建客户";
          setFormOpen(false);
          setPending({ title, ops });
        }}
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
