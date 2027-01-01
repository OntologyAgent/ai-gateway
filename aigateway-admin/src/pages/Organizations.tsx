import { useCallback, useEffect, useState } from "react";
import { Plus } from "pulsoicon-react";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { useCan } from "@/lib/permissions";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { StatusBadge } from "@/components/app/StatusBadge";
import { OrganizationFormSheet } from "@/components/app/OrganizationFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { fetchGatewaySchema, type GatewaySchemaState } from "@/lib/gateway";
import { fetchOrganizations, orgHasCostCenterColumn, orgKindText, orgQuotaRemainingText, type Organization } from "@/lib/organizations";

type Pending = { title: string; ops: Record<string, unknown>[]; form?: { kind: string; values: Record<string, unknown> } };
type LoadError = { code?: string; message: string };

/** 读不了身份库时，把错误码翻成一句人话：[标题, 怎么办]。 */
const STORE_ERRORS: Record<string, [string, string]> = {
  keys_store_not_configured: [
    "管理面没有接身份库",
    "把 GATEWAY_KEYS_SQLITE_PATH 指向网关用的身份库，刷新后就能在这里维护组织。",
  ],
  keys_unreadable: ["身份库读不了", "检查文件在不在、管理面有没有读权限。"],
  identity_model_not_ready: [
    "身份模型尚未迁移",
    "身份库缺少新身份模型表或列，先运行 admin migrate --keys <path> 补齐。",
  ],
};

/** 组织管理：新建、改名、停用与启用。写入走变更文档的 org.upsert / org.disable，落库在网关二进制里。 */
export function Organizations() {
  const can = useCan();
  const canWrite = can("identity.write");
  const [rows, setRows] = useState<Organization[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<Organization | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [schemaState, setSchemaState] = useState<GatewaySchemaState | null>(null);

  useEffect(() => {
    let alive = true;
    // 空表时行里看不出有没有成本中心列，读既有结构报告判断；取不到回退显示，由网关预览拒绝兜底
    fetchGatewaySchema()
      .then((state) => {
        if (alive) setSchemaState(state);
      })
      .catch(() => {
        if (alive) setSchemaState(null);
      });
    return () => {
      alive = false;
    };
  }, []);

  const load = useCallback(() => {
    setLoading(true);
    fetchOrganizations()
      .then((payload) => {
        setRows(payload.organizations);
        setError(null);
      })
      .catch((e: Error & { code?: string }) => setError({ code: e.code, message: e.message }))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const enabledCount = rows.filter((row) => row.enabled).length;
  // 身份库没有展示名列 / 成本中心列时接口不带对应键
  const hasNameColumn = rows.length === 0 || rows.some((row) => row.name !== undefined);
  const hasCostCenterColumn = orgHasCostCenterColumn(rows, schemaState);
  const hasContactColumn = rows.length === 0 || rows.some((row) => row.contact_name !== undefined || row.contact_email !== undefined);
  const hasModelsColumn = rows.length === 0 || rows.some((row) => row.models !== undefined);

  const openNew = () => {
    setEditing(null);
    setFormOpen(true);
  };

  const openEdit = (org: Organization) => {
    setEditing(org);
    setFormOpen(true);
  };

  const toggle = (org: Organization) => {
    if (org.enabled) {
      setPending({ title: "停用组织 " + org.id, ops: [{ op: "org.disable", id: org.id }] });
      return;
    }
    // 启用是整行替换：类型、展示名、成本中心都得原样带回，漏一个就会被清空
    setPending({
      title: "启用组织 " + org.id,
      ops: [
        {
          op: "org.upsert",
          id: org.id,
          kind: org.kind,
          enabled: true,
          ...(org.name ? { name: org.name } : {}),
          ...(org.cost_center ? { cost_center: org.cost_center } : {}),
          ...(org.contact_name ? { contact_name: org.contact_name } : {}),
          ...(org.contact_email ? { contact_email: org.contact_email } : {}),
        },
      ],
    });
  };

  const storeError = error ? (error.code ? STORE_ERRORS[error.code] ?? null : null) : null;

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">组织管理</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            组织是根：主体挂在组织下，密钥经主体归到组织。停用一个组织，它名下的密钥立刻认证失败。
          </p>
        </div>
        {canWrite ? (
          <div className="ml-auto flex gap-2">
            <Button className="h-8.5 bg-primary" onClick={openNew} disabled={loading || error !== null}>
              <Plus animated={false} className="mr-1.5 size-3.5" /> 新建组织
            </Button>
          </div>
        ) : null}
      </div>

      <div className="mb-4 flex items-center gap-4 text-[length:var(--text-table)] text-muted-foreground">
        <span>组织共 {loading ? "—" : rows.length} 个</span>
        <span className="text-ok">启用 {loading ? "—" : enabledCount}</span>
        <span className="text-faint">停用 {loading ? "—" : rows.length - enabledCount}</span>
      </div>

      <div className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">组织</span>
          <span className="text-[length:var(--text-table)] text-faint">
            {hasNameColumn
              ? "停用不删行；停用后它名下的密钥立即认证失败，不需要重载网关"
              : "身份库还没有展示名列，补上后这里才会显示展示名"}
            {hasCostCenterColumn
              ? ""
              : " 身份库还没有成本中心列（organizations.cost_center），请运行 admin migrate --keys <路径> 完成升级/迁移后才能设置。"}
          </span>
        </div>

        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取身份库…" />
        ) : error ? (
          <TableState
            kind="error"
            title={storeError ? storeError[0] : "读取失败"}
            description={storeError ? storeError[1] : error.message}
            detail={error.message}
          />
        ) : rows.length === 0 ? (
          <TableState kind="empty" title="身份库里还没有组织。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">编号</TableHead>
                  <TableHead>展示名</TableHead>
                  {hasCostCenterColumn ? <TableHead className="w-[130px]">成本中心</TableHead> : null}
                  <TableHead>联系人</TableHead>
                  <TableHead className="w-[80px]">类型</TableHead>
                  <TableHead className="w-[80px] text-right">成员数</TableHead>
                  <TableHead className="w-[140px] text-right">
                    密钥数（启用中/合计）
                  </TableHead>
                  <TableHead className="w-[70px] text-right">团队</TableHead>
                  <TableHead className="w-[70px] text-right">项目</TableHead>
                  <TableHead className="w-[110px] text-right">近 30 天调用</TableHead>
                  <TableHead className="w-[200px]">配额余量</TableHead>
                  <TableHead className="w-[92px]">状态</TableHead>
                  <TableHead className="w-[120px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((org) => (
                  <TableRow key={org.id} className="border-border/60 hover:bg-white/60">
                    <TableCell className="px-4.5 py-3 font-mono text-[length:var(--text-mono)]">
                      <Link to={`/organizations/${encodeURIComponent(org.id)}`} className="text-primary hover:underline">{org.id}</Link>
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-ink-2">
                      <Link to={`/organizations/${encodeURIComponent(org.id)}`} className="hover:text-primary hover:underline">{org.name || "—"}</Link>
                    </TableCell>
                    {hasCostCenterColumn ? (
                      <TableCell className="font-mono text-[length:var(--text-mono)] text-muted-foreground">{org.cost_center || "—"}</TableCell>
                    ) : null}
                    <TableCell className="text-[length:var(--text-table)] text-ink-2">
                      {org.contact_name || org.contact_email ? (
                        <div className="max-w-[180px] truncate" title={[org.contact_name, org.contact_email].filter(Boolean).join(" · ")}>
                          {org.contact_name || "—"}{org.contact_email ? <span className="text-faint"> · {org.contact_email}</span> : null}
                        </div>
                      ) : hasContactColumn ? "—" : <span className="text-faint">未迁移</span>}
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-ink-2">{orgKindText(org.kind)}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">{org.subject_count}</TableCell>
                    <TableCell className="pr-4.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums">
                      <span className="text-ok">{org.enabled_key_count}</span>
                      <span className="text-faint"> / {org.key_count}</span>
                    </TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">{org.team_count}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">{org.project_count}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">
                      {org.usage.status === "ok" ? (
                        org.usage.calls_30d === null ? "—" : org.usage.calls_30d
                      ) : (
                        <span className="font-sans text-[length:var(--text-caption)] text-warn">
                          暂时无法计算：{org.usage.reason_text || "原因未知"}
                        </span>
                      )}
                    </TableCell>
                    <TableCell className="pr-4.5 text-[length:var(--text-caption)] text-muted-foreground">
                      {org.quota.status === "unavailable" ? (
                        <span className="text-warn">暂时无法计算：{org.quota.reason_text || "原因未知"}</span>
                      ) : org.quota.status === "not_configured" ? (
                        <span className="text-faint">未配置预算</span>
                      ) : (
                        <span className="font-mono tabular-nums text-ink-2">{orgQuotaRemainingText(org.quota)}</span>
                      )}
                    </TableCell>
                    <TableCell>
                      <StatusBadge tone={org.enabled ? "ok" : "off"} />
                    </TableCell>
                    <TableCell className="pr-4.5 text-right">
                      {canWrite ? (
                        <>
                          <Button
                            variant="ghost"
                            className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                            onClick={() => openEdit(org)}
                          >
                            编辑
                          </Button>
                          <Button
                            variant="ghost"
                            className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-warn"
                            onClick={() => toggle(org)}
                          >
                            {org.enabled ? "停用" : "启用"}
                          </Button>
                        </>
                      ) : null}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      <OrganizationFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        organization={editing}
        hasNameColumn={hasNameColumn}
        hasCostCenterColumn={hasCostCenterColumn}
        hasContactColumn={hasContactColumn}
        hasModelsColumn={hasModelsColumn}
        onSubmit={(ops, form) => {
          const title = editing ? "编辑组织 " + editing.id : "新建组织";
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
    </>
  );
}
