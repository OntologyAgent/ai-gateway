import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { StatusBadge } from "@/components/app/StatusBadge";
import { fetchTeams, type IdentityTeam } from "@/lib/identity";

export function Teams() {
  const [rows, setRows] = useState<IdentityTeam[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [q, setQ] = useState("");

  const load = useCallback(() => {
    setLoading(true);
    fetchTeams({ q: q.trim() })
      .then((payload) => {
        setRows(payload.teams);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [q]);

  useEffect(() => {
    load();
  }, [load]);

  return (
    <>
      <div className="mb-5.5">
        <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">团队管理</h1>
        <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
          团队是核心授权单元：可挂组织或独立存在，拥有成员、项目与团队密钥。点击团队查看成员、项目与活动。
        </p>
      </div>

      <div className="mb-4 flex items-center gap-2.5">
        <Input className="h-8 w-[240px]" placeholder="搜索团队编号 / 名称 / 别名" value={q} onChange={(event) => setQ(event.target.value)} />
        <span className="ml-auto text-[length:var(--text-table)] text-muted-foreground">共 {loading ? "—" : rows.length} 个团队</span>
      </div>

      <div className="glass overflow-hidden rounded-card">
        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取身份库…" />
        ) : error ? (
          <TableState kind="error" title="读取团队失败" description={error} detail={error} onRetry={load} />
        ) : rows.length === 0 ? (
          <TableState kind="empty" title="没有匹配的团队。" description="先运行 admin migrate --keys 补齐身份模型表，或调整筛选条件。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">团队</TableHead>
                  <TableHead>所属组织</TableHead>
                  <TableHead className="w-[80px] text-right">成员数</TableHead>
                  <TableHead className="w-[80px] text-right">项目数</TableHead>
                  <TableHead className="w-[80px] text-right">密钥数</TableHead>
                  <TableHead className="w-[92px]">状态</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((team) => (
                  <TableRow key={team.id} className="border-border/60 hover:bg-white/60">
                    <TableCell className="px-4.5 py-3">
                      <Link to={`/teams/${encodeURIComponent(team.id)}`} className="text-[length:var(--text-page-desc)] font-medium text-primary hover:underline">
                        {team.name || team.team_alias || team.id}
                      </Link>
                      <div className="font-mono text-[length:var(--text-mono)] text-faint">{team.id}</div>
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-muted-foreground">{team.organization_id ?? "独立团队"}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-table)] tabular-nums">{team.member_count}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-table)] tabular-nums">{team.project_count}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-table)] tabular-nums">{team.key_count}</TableCell>
                    <TableCell>
                      <StatusBadge tone={team.enabled ? "ok" : "off"} />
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
