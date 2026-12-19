import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { StatusBadge } from "@/components/app/StatusBadge";
import { fetchProjects, type IdentityProject } from "@/lib/identity";

export function Projects() {
  const [rows, setRows] = useState<IdentityProject[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [q, setQ] = useState("");

  const load = useCallback(() => {
    setLoading(true);
    fetchProjects({ q: q.trim() })
      .then((payload) => {
        setRows(payload.projects);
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
        <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">项目管理</h1>
        <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
          项目属于团队，是密钥与用量的子范围。点击项目查看所属团队与项目下密钥。
        </p>
      </div>

      <div className="mb-4 flex items-center gap-2.5">
        <Input className="h-8 w-[240px]" placeholder="搜索项目编号 / 名称 / 别名" value={q} onChange={(event) => setQ(event.target.value)} />
        <span className="ml-auto text-[length:var(--text-table)] text-muted-foreground">共 {loading ? "—" : rows.length} 个项目</span>
      </div>

      <div className="glass overflow-hidden rounded-card">
        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取身份库…" />
        ) : error ? (
          <TableState kind="error" title="读取项目失败" description={error} detail={error} onRetry={load} />
        ) : rows.length === 0 ? (
          <TableState kind="empty" title="没有匹配的项目。" description="先运行 admin migrate --keys 补齐身份模型表，或调整筛选条件。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">项目</TableHead>
                  <TableHead>所属团队</TableHead>
                  <TableHead className="w-[80px]">类型</TableHead>
                  <TableHead className="w-[80px] text-right">密钥数</TableHead>
                  <TableHead className="w-[92px]">状态</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((project) => (
                  <TableRow key={project.id} className="border-border/60 hover:bg-white/60">
                    <TableCell className="px-4.5 py-3">
                      <Link to={`/projects/${encodeURIComponent(project.id)}`} className="text-[length:var(--text-page-desc)] font-medium text-primary hover:underline">
                        {project.name || project.project_alias || project.id}
                      </Link>
                      <div className="font-mono text-[length:var(--text-mono)] text-faint">{project.id}</div>
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-muted-foreground">
                      {project.team_name ?? project.team_id ?? "未归属团队"}
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-muted-foreground">{project.organization_id ?? "—"}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-table)] tabular-nums">{project.key_count}</TableCell>
                    <TableCell><StatusBadge tone={project.enabled ? "ok" : "off"} /></TableCell>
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
