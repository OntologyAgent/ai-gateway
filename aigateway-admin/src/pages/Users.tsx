import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { StatusBadge } from "@/components/app/StatusBadge";
import { fetchUsers, userDisplayName, userStatusText, type IdentityUser } from "@/lib/identity";

export function Users() {
  const [rows, setRows] = useState<IdentityUser[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [q, setQ] = useState("");
  const [status, setStatus] = useState("");

  const load = useCallback(() => {
    setLoading(true);
    fetchUsers({ q: q.trim(), status })
      .then((payload) => {
        setRows(payload.users);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [q, status]);

  useEffect(() => {
    load();
  }, [load]);

  return (
    <>
      <div className="mb-5.5">
        <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">用户管理</h1>
        <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
          内部用户是全局身份：可加入多个组织与团队，密钥与花费按用户归属汇总。点击用户查看成员关系、名下密钥与活动。
        </p>
      </div>

      <div className="mb-4 flex flex-wrap items-center gap-2.5">
        <Input
          className="h-8 w-[240px]"
          placeholder="搜索编号 / 登录名 / 展示名"
          value={q}
          onChange={(event) => setQ(event.target.value)}
        />
        <select
          className="h-8 rounded-md border border-border bg-transparent px-2 text-[length:var(--text-table)]"
          value={status}
          onChange={(event) => setStatus(event.target.value)}
        >
          <option value="">全部状态</option>
          <option value="active">启用中</option>
          <option value="invited">待激活</option>
          <option value="disabled">已停用</option>
        </select>
        <span className="ml-auto text-[length:var(--text-table)] text-muted-foreground">
          共 {loading ? "—" : rows.length} 个用户
        </span>
      </div>

      <div className="glass overflow-hidden rounded-card">
        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取身份库…" />
        ) : error ? (
          <TableState kind="error" title="读取用户失败" description={error} detail={error} onRetry={load} />
        ) : rows.length === 0 ? (
          <TableState kind="empty" title="没有匹配的用户。" description="先运行 admin migrate --keys 补齐身份模型表，或调整筛选条件。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">用户</TableHead>
                  <TableHead className="w-[80px]">类型</TableHead>
                  <TableHead>组织</TableHead>
                  <TableHead>团队</TableHead>
                  <TableHead className="w-[140px] text-right">密钥数（启用中/合计）</TableHead>
                  <TableHead className="w-[92px]">状态</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((user) => (
                  <TableRow key={user.id} className="border-border/60 hover:bg-white/60">
                    <TableCell className="px-4.5 py-3">
                      <Link to={`/users/${encodeURIComponent(user.id)}`} className="text-[length:var(--text-page-desc)] font-medium text-primary hover:underline">
                        {userDisplayName(user)}
                      </Link>
                      <div className="font-mono text-[length:var(--text-mono)] text-faint">{user.id}</div>
                    </TableCell>
                    <TableCell className="text-[length:var(--text-page-desc)] text-ink-2">{userStatusText(user.status)}</TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-muted-foreground">{user.org_ids.length > 0 ? user.org_ids.join("、") : "—"}</TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-muted-foreground">{user.team_ids.length > 0 ? user.team_ids.join("、") : "—"}</TableCell>
                    <TableCell className="pr-4.5 text-right font-mono text-[length:var(--text-page-desc)] tabular-nums">
                      <span className="text-ok">{user.enabled_key_count}</span>
                      <span className="text-faint"> / {user.key_count}</span>
                    </TableCell>
                    <TableCell>
                      <StatusBadge tone={user.enabled ? "ok" : "off"}>{userStatusText(user.status)}</StatusBadge>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </div>
    </>
  );
}
