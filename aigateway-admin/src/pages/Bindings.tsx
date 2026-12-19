import { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { useCan } from "@/lib/permissions";
import { listAccounts, type AccountRow } from "@/lib/accounts";
import { ROLE_LABEL, fetchBindings, issueResetLink, removeBinding, saveBinding, type BindingsPayload } from "@/lib/v12";

export function Bindings() {
  const can = useCan();
  const canWrite = can("account.write");
  const [data, setData] = useState<BindingsPayload | null>(null);
  const [accounts, setAccounts] = useState<AccountRow[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [accountId, setAccountId] = useState("");
  const [orgId, setOrgId] = useState("");
  const [role, setRole] = useState("org_member");
  const [scopeKind, setScopeKind] = useState("org");
  const [projects, setProjects] = useState("");
  const [resetLink, setResetLink] = useState<{ account?: string; link?: string; expires_at?: string; delivered?: boolean } | null>(null);

  const load = useCallback(() => {
    Promise.all([fetchBindings(), listAccounts().catch(() => [] as AccountRow[])])
      .then(([payload, list]) => { setData(payload); setAccounts(list); setError(null); })
      .catch((e: Error) => setError(e.message));
  }, []);
  useEffect(() => { load(); }, [load]);

  const openNew = () => {
    setAccountId("");
    setOrgId(data?.organizations[0]?.id ?? "");
    setRole("org_member");
    setScopeKind("org");
    setProjects("");
    setOpen(true);
  };

  const submit = () => {
    const projectIds = projects.split(",").map((s) => s.trim()).filter(Boolean);
    saveBinding(accountId, { org_id: orgId, role, scope_kind: scopeKind, project_ids: scopeKind === "project" ? projectIds : [] })
      .then(() => { setOpen(false); setMessage("账号绑定已保存，下一请求生效"); load(); })
      .catch((e: Error) => setError(e.message));
  };

  const issue = (row: AccountRow) => {
    issueResetLink(row.id)
      .then((res) => {
        setResetLink({ account: row.login_name, link: res.link, expires_at: res.expires_at, delivered: res.delivered });
        setMessage(res.delivered ? "重置链接已发送到账号邮箱" : "已生成一次性重置链接（未配置邮件渠道，请人工转发）");
      })
      .catch((e: Error) => setError(e.message));
  };

  return (
    <>
      <div className="mb-5 flex items-start justify-between gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">账号绑定</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">把外部账号绑定到一个组织（整组织或指定项目）；绑定只收窄读取范围、不授予写动作，下一请求生效。</p>
        </div>
        {canWrite ? <Button className="h-8.5 bg-primary" onClick={openNew}>绑定账号</Button> : null}
      </div>
      {error ? <p className="mb-2 text-[length:var(--text-table)] text-[#c0392b]">{error}</p> : null}
      {message ? <p className="mb-2 text-[length:var(--text-table)] text-muted-foreground">{message}</p> : null}
      {resetLink?.link ? (
        <div className="mb-4 rounded-card border border-border bg-white/70 p-3 text-[length:var(--text-table)]">
          <p className="mb-1">账号 <b>{resetLink.account}</b> 的一次性重置链接（{resetLink.expires_at} 过期，只显示一次请复制）：</p>
          <div className="flex items-center gap-2">
            <code id="reset-link-value" className="flex-1 overflow-x-auto rounded bg-muted px-2 py-1 font-mono text-[length:var(--text-table)]">{resetLink.link}</code>
            <Button variant="outline" className="h-7" onClick={() => void navigator.clipboard?.writeText(window.location.origin + resetLink.link).catch(() => undefined)}>复制</Button>
          </div>
        </div>
      ) : null}
      <div className="rounded-card border border-border bg-white/70">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead className="px-4.5">账号</TableHead>
              <TableHead>组织</TableHead>
              <TableHead>角色</TableHead>
              <TableHead>范围</TableHead>
              <TableHead>项目</TableHead>
              <TableHead>状态</TableHead>
              <TableHead className="text-right">操作</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {(data?.bindings ?? []).map((row) => (
              <TableRow key={row.account_id}>
                <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{row.login_name || row.account_id}</TableCell>
                <TableCell className="font-mono text-[length:var(--text-table)]">{row.org?.name ? row.org.name + "（" + row.org_id + "）" : row.org_id}</TableCell>
                <TableCell>{ROLE_LABEL[row.role] ?? row.role}</TableCell>
                <TableCell>{row.scope_kind === "project" ? "指定项目" : "整组织"}</TableCell>
                <TableCell className="font-mono text-[length:var(--text-table)]">{(row.projects ?? []).map((p) => p.id).join("、") || "—"}</TableCell>
                <TableCell>{row.valid === false ? "失效：" + (row.invalid_reason ?? "") : "有效"}</TableCell>
                <TableCell className="pr-4.5 text-right">
                  {canWrite ? (
                    <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-warn" onClick={() => removeBinding(row.account_id).then(() => { setMessage("绑定已解除"); load(); }).catch((e: Error) => setError(e.message))}>解除绑定</Button>
                  ) : null}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
        {!data ? <TableState kind="loading" /> : data.bindings.length === 0 ? <TableState kind="empty" title="还没有账号绑定" /> : null}
      </div>

      {canWrite && accounts.length > 0 ? (
        <div className="mt-5 rounded-card border border-border bg-white/70 p-4">
          <h2 className="mb-3 text-[length:var(--text-sheet-title)] font-semibold">外部账号一次性重置链接</h2>
          <Table>
            <TableHeader><TableRow><TableHead>账号</TableHead><TableHead>类型</TableHead><TableHead>状态</TableHead><TableHead className="text-right">操作</TableHead></TableRow></TableHeader>
            <TableBody>
              {accounts.filter((a) => a.kind === "external").map((row) => (
                <TableRow key={row.id}>
                  <TableCell className="font-mono text-[length:var(--text-table)]">{row.login_name}</TableCell>
                  <TableCell>外部</TableCell>
                  <TableCell>{row.status}</TableCell>
                  <TableCell className="text-right">
                    <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)]" onClick={() => issue(row)}>生成重置链接</Button>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      ) : null}

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-lg">
          <DialogHeader><DialogTitle>绑定账号到组织</DialogTitle><DialogDescription>一个账号只能绑一个组织；内部固定角色账号不绑定组织。</DialogDescription></DialogHeader>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="space-y-1 text-[length:var(--text-table)] sm:col-span-2">账号<Select value={accountId} onValueChange={setAccountId}><SelectTrigger id="binding-account"><SelectValue placeholder="选择外部账号" /></SelectTrigger><SelectContent>{(accounts ?? []).filter((a) => a.kind === "external" || a.role === "org_admin" || a.role === "org_member" || !a.role).map((a) => <SelectItem key={a.id} value={a.id}>{a.login_name}（{a.kind}）</SelectItem>)}</SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">组织<Select value={orgId} onValueChange={setOrgId}><SelectTrigger id="binding-org"><SelectValue placeholder="选择组织" /></SelectTrigger><SelectContent>{(data?.organizations ?? []).map((o) => <SelectItem key={o.id} value={o.id}>{o.name || o.id}{o.enabled ? "" : "（已停用）"}</SelectItem>)}</SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">角色<Select value={role} onValueChange={setRole}><SelectTrigger id="binding-role"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="org_admin">组织管理员</SelectItem><SelectItem value="org_member">组织成员</SelectItem></SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">读取范围<Select value={scopeKind} onValueChange={setScopeKind}><SelectTrigger id="binding-scope"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="org">整组织</SelectItem><SelectItem value="project">指定项目</SelectItem></SelectContent></Select></label>
            {scopeKind === "project" ? <label className="space-y-1 text-[length:var(--text-table)]">项目编号（逗号分隔）<Input id="binding-projects" value={projects} onChange={(e) => setProjects(e.target.value)} placeholder={(data?.projects ?? []).map((p) => p.id).join(",")} /></label> : null}
          </div>
          <DialogFooter><Button variant="outline" onClick={() => setOpen(false)}>取消</Button><Button className="bg-primary" onClick={submit} disabled={!accountId || !orgId}>保存绑定</Button></DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
