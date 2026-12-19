import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { MetricCard } from "@/components/app/MetricCard";
import { IdentityTimeline } from "@/components/app/IdentityTimeline";
import { EntityUsageTrend } from "@/components/app/EntityUsageTrend";
import { EntityQuotaCard } from "@/components/app/EntityQuotaCard";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TableState } from "@/components/app/TableState";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import {
  fetchUserDetail,
  identityKindText,
  membershipRoleText,
  userDisplayName,
  userStatusText,
  type UserDetailPayload,
} from "@/lib/identity";

export function UserDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const [data, setData] = useState<UserDetailPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchUserDetail(id)
      .then((payload) => {
        setData(payload);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [id]);

  useEffect(() => {
    load();
  }, [load]);

  if (loading && !data) return <TableState kind="loading" title="读取用户详情…" />;
  if (error || !data) return <TableState kind="error" title="读取用户详情失败" description={error ?? ""} detail={error ?? ""} onRetry={load} />;
  const { user } = data;
  return (
    <>
      <div className="mb-5.5">
        <Link to="/users" className="text-[length:var(--text-table)] text-muted-foreground hover:text-primary">← 返回用户列表</Link>
        <h1 className="mt-1.5 mb-1 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">{userDisplayName(user)}</h1>
        <p className="font-mono text-[length:var(--text-table)] text-faint">{user.id} · {identityKindText(user.kind)} · {userStatusText(user.status)}</p>
      </div>

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <MetricCard label="密钥总数" value={String(user.key_count)} hint="user_id 归属本用户的密钥" />
        <MetricCard label="启用中密钥" value={String(user.enabled_key_count)} hint="当前可认证的密钥" />
        <MetricCard label="组织数" value={String(data.organizations.length)} hint="组织成员关系" />
        <MetricCard label="团队数" value={String(data.teams.length)} hint="团队成员关系" />
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <div className="glass overflow-hidden rounded-card">
          <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">组织与团队</div>
          <div className="space-y-2 px-4.5 py-3 text-[length:var(--text-table)]">
            {data.organizations.length === 0 && data.teams.length === 0 ? <span className="text-faint">未加入任何组织或团队</span> : null}
            {data.organizations.map((org) => (
              <div key={org.organization_id} className="flex items-center justify-between gap-2">
                <span>{org.organization_name ?? org.organization_id}</span>
                <span className="text-muted-foreground">{membershipRoleText(org.user_role)} · {org.enabled ? "启用" : "停用"}</span>
              </div>
            ))}
            {data.teams.map((team) => (
              <div key={team.team_id} className="flex items-center justify-between gap-2">
                <Link to={`/teams/${encodeURIComponent(team.team_id)}`} className="text-primary hover:underline">{team.team_name ?? team.team_id}</Link>
                <span className="text-muted-foreground">{membershipRoleText(team.role)} · {team.enabled ? "启用" : "停用"}</span>
              </div>
            ))}
          </div>
        </div>

        <div className="glass overflow-hidden rounded-card">
          <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">名下的密钥</div>
          {data.keys.length === 0 ? (
            <div className="px-4.5 py-5 text-[length:var(--text-table)] text-faint">名下没有密钥</div>
          ) : (
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-9 px-4.5">密钥</TableHead>
                  <TableHead>团队 / 项目</TableHead>
                  <TableHead className="w-[80px]">状态</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.keys.map((key) => (
                  <TableRow key={key.id} className="border-border/60">
                    <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{key.id}</TableCell>
                    <TableCell className="py-2 text-[length:var(--text-table)] text-muted-foreground">
                      {key.team_id ?? "—"} / {key.project_id ?? "—"}
                    </TableCell>
                    <TableCell>
                      <StatusBadge tone={key.enabled ? "ok" : "off"} />
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>
      </div>

      <EntityUsageTrend kind="user" id={user.id} />

      <EntityQuotaCard
        scopes={[
          { kind: "user", id: user.id },
          ...data.teams.map((team) => ({ kind: "team_member", id: team.team_id + ":" + user.id })),
        ]}
      />

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">活动时间线</div>
        <IdentityTimeline events={data.timeline} />
      </div>
    </>
  );
}
