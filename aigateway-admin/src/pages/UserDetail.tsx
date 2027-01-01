import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Loader2 } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { MetricCard } from "@/components/app/MetricCard";
import { IdentityTimeline } from "@/components/app/IdentityTimeline";
import { EntityUsageTrend } from "@/components/app/EntityUsageTrend";
import { EntityQuotaCard } from "@/components/app/EntityQuotaCard";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TableState } from "@/components/app/TableState";
import { UserFormSheet } from "@/components/app/UserFormSheet";
import { MembershipFormSheet } from "@/components/app/MembershipFormSheet";
import { UserAuthCard } from "@/components/app/UserAuthCard";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { FormField } from "@/components/app/FormField";
import { ActionConfirmDialog } from "@/components/app/ActionConfirmDialog";
import { useWriteConfirm } from "@/hooks/use-write-confirm";
import type { ConfirmActionResult } from "@/lib/confirm";
import { InvitationLinkBox } from "@/components/app/InvitationDialog";
import { InvitationList } from "@/components/app/InvitationList";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import {
  fetchUserDetail,
  identityErrorText,
  identityKindText,
  membershipRoleText,
  userDisplayName,
  userStatusText,
  type UserDetailPayload,
} from "@/lib/identity";
import { useCan } from "@/lib/permissions";
import { disableAccount, enableAccount, type AccountRow } from "@/lib/accounts";
import {
  SsoApiError,
  getAccountSsoIdentities,
  identityLastLoginText,
  identityProviderLabel,
  ssoBindMessage,
  unbindAccountSsoIdentity,
  type ExternalIdentity,
} from "@/lib/sso";
import {
  accountEmailInfo,
  accountInviteBlockedReason,
  emailInputError,
  fetchAccountInvitations,
  invitationErrorTextFrom,
  invitationLinkDisplay,
  normalizeEmailInput,
  reauthForAccountEmail,
  revokeAccountInvitation,
  sendAccountInvite,
  updateAccountEmail,
  type DeliverySummary,
  type InvitationRow,
  type InviteLink,
} from "@/lib/invitations";

type Pending = { title: string; ops: Record<string, unknown>[]; deleting?: boolean };
type LoadError = { code?: string; message: string };
type EditingMembership = { mode: "org" | "team"; user_id: string; role: string; enabled?: boolean; orgId?: string; teamId?: string } | null;
type AccountWithEmail = AccountRow & { email?: string | null; email_verified_at?: string | null };

export function UserDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const can = useCan();
  const canWriteUser = can("user.write");
  const canWriteOrgMember = can("team.write");
  const canWriteTeamMember = can("team.write");
  const [data, setData] = useState<UserDetailPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<LoadError | null>(null);
  const [userFormOpen, setUserFormOpen] = useState(false);
  const [memberFormOpen, setMemberFormOpen] = useState(false);
  const [editingMember, setEditingMember] = useState<EditingMembership>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [authAccount, setAuthAccount] = useState<AccountRow | null | undefined>(undefined);
  const [authRefresh, setAuthRefresh] = useState(0);
  const [authBusy, setAuthBusy] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchUserDetail(id)
      .then((payload) => { setData(payload); setError(null); })
      .catch((e: unknown) => {
        const err = e as { code?: string; message?: string };
        setError({ code: err.code, message: err.message || "读取用户详情失败" });
      })
      .finally(() => setLoading(false));
  }, [id]);

  useEffect(() => { load(); }, [load]);

  const errorText = identityErrorText(error?.code);
  const errorTitle = errorText ? errorText[0] : "读取用户详情失败";
  const errorDescription = errorText ? errorText[1] : (error?.message ?? "");

  if (loading && !data) return <TableState kind="loading" title="读取用户详情…" />;
  if (error || !data) return (<TableState kind="error" title={errorTitle} description={errorDescription} detail={error?.message ?? errorDescription} onRetry={load} />);
  const { user } = data;

  const toggleUser = async () => {
    if (authAccount) {
      setAuthBusy(true);
      setAuthError(null);
      try {
        const shouldEnable = !(user.enabled && user.status !== "disabled");
        if (shouldEnable) await enableAccount(user.id);
        else await disableAccount(user.id);
        load();
        setAuthRefresh((n) => n + 1);
      } catch (e) {
        setAuthError(e instanceof Error ? e.message : "操作失败");
      } finally {
        setAuthBusy(false);
      }
      return;
    }
    if (user.enabled && user.status !== "disabled") setPending({ title: "停用用户 " + user.id, ops: [{ op: "user.disable", id: user.id }] });
    else setPending({ title: "启用用户 " + user.id, ops: [{ op: "user.enable", id: user.id }] });
  };
  const removeOrg = (orgId: string) => setPending({ title: "移除组织成员 " + user.id + "@" + orgId, ops: [{ op: "org.member.remove", user_id: user.id, organization_id: orgId }] });
  const removeTeam = (teamId: string) => setPending({ title: "移除团队成员 " + user.id + "@" + teamId, ops: [{ op: "team.member.remove", team_id: teamId, user_id: user.id }] });

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <Link to="/users" className="text-[length:var(--text-table)] text-muted-foreground hover:text-primary">← 返回用户列表</Link>
          <h1 className="mt-1.5 mb-1 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">{userDisplayName(user)}</h1>
          <p className="font-mono text-[length:var(--text-table)] text-faint">{user.id} · {identityKindText(user.kind)} · {userStatusText(user.status)}</p>
        </div>
        {canWriteUser ? (
          <div className="ml-auto flex items-center gap-2">
            <Button variant="outline" className="h-8.5" onClick={() => setUserFormOpen(true)}>编辑用户</Button>
            <Button variant="ghost" className="h-8.5 text-warn" onClick={() => void toggleUser()} disabled={authBusy}>{user.enabled && user.status !== "disabled" ? "停用" : "启用"}</Button>
            <Button variant="ghost" className="h-8.5 text-warn" onClick={() => setPending({ title: "删除用户 " + user.id, ops: [{ op: "user.delete", id: user.id }], deleting: true })}>删除</Button>
          </div>
        ) : null}
      </div>
      {authError ? <p className="mb-3 rounded-ctl border border-destructive/30 bg-destructive/5 px-3 py-2 text-[length:var(--text-table)] text-destructive">{authError}</p> : null}

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <MetricCard label="密钥总数" value={String(user.key_count)} hint="user_id 归属本用户的密钥" />
        <MetricCard label="启用中密钥" value={String(user.enabled_key_count)} hint="当前可认证的密钥" />
        <MetricCard label="组织数" value={String(data.organizations.length)} hint="组织成员关系" />
        <MetricCard label="团队数" value={String(data.teams.length)} hint="团队成员关系" />
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <div className="glass overflow-hidden rounded-card">
          <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
            <span className="text-[length:var(--text-section-title)] font-medium">组织与团队</span>
            <div className="flex gap-1">
              {canWriteOrgMember ? <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-primary" onClick={() => { setEditingMember(null); setMemberFormOpen(true); }}>加入组织</Button> : null}
              {canWriteTeamMember ? (
                <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-primary" onClick={() => { setEditingMember({ mode: "team", user_id: user.id, role: "user", enabled: true }); setMemberFormOpen(true); }}>加入团队</Button>
              ) : null}
            </div>
          </div>
          <div className="space-y-2 px-4.5 py-3 text-[length:var(--text-table)]">
            {data.organizations.length === 0 && data.teams.length === 0 ? <span className="text-faint">未加入任何组织或团队</span> : null}
            {data.organizations.map((org) => (
              <div key={org.organization_id} className="flex items-center justify-between gap-2">
                <span>{org.organization_name ?? org.organization_id}</span>
                <span className="flex items-center gap-1.5 text-muted-foreground">
                  {membershipRoleText(org.user_role)} · {org.enabled ? "启用" : "停用"}
                  {canWriteOrgMember ? (
                    <>
                      <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)]" onClick={() => { setEditingMember({ mode: "org", user_id: user.id, role: org.user_role, enabled: org.enabled, orgId: org.organization_id }); setMemberFormOpen(true); }}>改角色</Button>
                      <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)] text-warn" onClick={() => removeOrg(org.organization_id)}>移除</Button>
                    </>
                  ) : null}
                </span>
              </div>
            ))}
            {data.teams.map((team) => (
              <div key={team.team_id} className="flex items-center justify-between gap-2">
                <Link to={`/teams/${encodeURIComponent(team.team_id)}`} className="text-primary hover:underline">{team.team_name ?? team.team_id}</Link>
                <span className="flex items-center gap-1.5 text-muted-foreground">
                  {membershipRoleText(team.role)} · {team.enabled ? "启用" : "停用"}
                  {canWriteTeamMember ? (
                    <>
                      <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)]" onClick={() => { setEditingMember({ mode: "team", user_id: user.id, role: team.role, enabled: team.enabled, teamId: team.team_id }); setMemberFormOpen(true); }}>改角色</Button>
                      <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-caption)] text-warn" onClick={() => removeTeam(team.team_id)}>移除</Button>
                    </>
                  ) : null}
                </span>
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
                    <TableCell className="py-2 text-[length:var(--text-table)] text-muted-foreground">{key.team_id ?? "—"} / {key.project_id ?? "—"}</TableCell>
                    <TableCell><StatusBadge tone={key.enabled ? "ok" : "off"} /></TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>
      </div>

      <UserAuthCard
        userId={user.id}
        userKind={user.kind}
        defaultLoginName={user.login_name}
        defaultDisplayName={user.display_name}
        refreshSignal={authRefresh}
        onChanged={() => { load(); }}
        onAuthState={setAuthAccount}
      />

      <AccountEmailInvitationsCard
        key={user.id}
        userId={user.id}
        account={authAccount}
        canRead={can("account.read")}
        canWrite={can("account.write")}
        onAccountChanged={() => { setAuthRefresh((n) => n + 1); load(); }}
      />

      <AccountIdentitiesCard
        userId={user.id}
        account={authAccount}
        canRead={can("account.read")}
        canWrite={can("sso.write")}
      />

      <EntityUsageTrend kind="user" id={user.id} />
      <EntityQuotaCard
        scopes={[
          { kind: "user", id: user.id, label: userDisplayName(user) },
          ...data.teams.map((team) => ({
            kind: "team_member" as const,
            id: team.team_id + ":" + user.id,
            label: (team.team_name || team.team_id) + " · " + userDisplayName(user),
          })),
        ]}
        canWrite={can("quota.write")}
        onChanged={load}
      />

      <div className="glass mt-4 overflow-hidden rounded-card">
        <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">活动时间线</div>
        <IdentityTimeline events={data.timeline} />
      </div>

      <UserFormSheet
        open={userFormOpen}
        onOpenChange={setUserFormOpen}
        user={user}
        onSubmit={(ops) => { setUserFormOpen(false); setPending({ title: "编辑用户 " + user.id, ops }); }}
      />
      <MembershipFormSheet
        open={memberFormOpen}
        onOpenChange={setMemberFormOpen}
        mode={editingMember?.mode ?? "org"}
        fixedUserId={user.id}
        fixedOrgId={editingMember?.mode === "org" ? editingMember.orgId : undefined}
        fixedTeamId={editingMember?.mode === "team" ? editingMember.teamId : undefined}
        editing={editingMember ? { user_id: user.id, role: editingMember.role, enabled: editingMember.enabled } : null}
        onSubmit={(ops) => {
          setMemberFormOpen(false);
          setPending({ title: (editingMember ? "修改成员关系 " : "添加成员关系 ") + user.id, ops });
        }}
      />
      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={pending?.deleting ? () => { setPending(null); navigate("/users"); } : () => { load(); setAuthRefresh((n) => n + 1); }}
      />
    </>
  );
}

function AccountEmailInvitationsCard({
  userId,
  account,
  canRead,
  canWrite,
  onAccountChanged,
}: {
  userId: string;
  account: AccountRow | null | undefined;
  canRead: boolean;
  canWrite: boolean;
  onAccountChanged: () => void;
}) {
  const hasAccount = account !== null && account !== undefined;
  const info = accountEmailInfo(account as AccountWithEmail | null | undefined);
  const [invitations, setInvitations] = useState<InvitationRow[]>([]);
  const [invLoading, setInvLoading] = useState(false);
  const [invError, setInvError] = useState<string | null>(null);
  const [inviteResult, setInviteResult] = useState<{ link: string; delivery: DeliverySummary | null } | null>(null);
  const [emailOpen, setEmailOpen] = useState(false);
  const [emailValue, setEmailValue] = useState("");
  const [verified, setVerified] = useState(false);
  const [password, setPassword] = useState("");
  const [emailFieldError, setEmailFieldError] = useState<string | null>(null);
  const [emailError, setEmailError] = useState<string | null>(null);
  const [emailBusy, setEmailBusy] = useState(false);
  const writer = useWriteConfirm();

  const loadInvitations = useCallback(() => {
    if (!canRead || !hasAccount) {
      setInvitations([]);
      setInvLoading(false);
      setInvError(null);
      return;
    }
    setInvLoading(true);
    fetchAccountInvitations(userId)
      .then((rows) => { setInvitations(rows); setInvError(null); })
      .catch((e: unknown) => { setInvitations([]); setInvError(invitationErrorTextFrom(e)); })
      .finally(() => setInvLoading(false));
  }, [canRead, hasAccount, userId]);

  useEffect(() => { loadInvitations(); }, [loadInvitations]);

  const openAccountInvite = (title: string, confirmLabel: string) => {
    writer.open({
      kind: "account_invite",
      target: userId,
      params: {},
      title,
      confirmLabel,
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        const res = await sendAccountInvite(userId, token);
        return {
          ok: true,
          message: "已发送账号邀请；一次性链接只在本次结果区显示。",
          data: { invite: res.invite ?? null, delivery: res.delivery ?? null },
        };
      },
      onDone: (result) => {
        const invite = result.data?.invite as InviteLink | null | undefined;
        const delivery = (result.data?.delivery as DeliverySummary | null | undefined) ?? null;
        setInviteResult({ link: invitationLinkDisplay(invite), delivery });
        loadInvitations();
        onAccountChanged();
      },
    });
  };

  if (!canRead) return null;

  const blockedReason = account
    ? accountInviteBlockedReason({ hasAccount: true, email: info.email, status: account.status })
    : null;

  const openEmailDialog = () => {
    setEmailValue(info.email ?? "");
    setVerified(false);
    setPassword("");
    setEmailFieldError(null);
    setEmailError(null);
    setEmailOpen(true);
  };

  const closeEmailDialog = () => {
    setEmailOpen(false);
    setPassword("");
    setEmailFieldError(null);
    setEmailError(null);
  };

  const submitEmail = async () => {
    if (emailBusy) return;
    setEmailError(null);
    const field = emailInputError(emailValue);
    setEmailFieldError(field);
    if (field) return;
    if (!password) {
      setEmailError("请输入当前登录密码以完成二次验证。");
      return;
    }
    setEmailBusy(true);
    try {
      const token = await reauthForAccountEmail(userId, password);
      await updateAccountEmail(userId, { email: normalizeEmailInput(emailValue), verified }, token);
      setPassword("");
      setEmailOpen(false);
      onAccountChanged();
    } catch (e) {
      setEmailError(invitationErrorTextFrom(e));
    } finally {
      setEmailBusy(false);
    }
  };

  return (
    <div className="glass mt-4 overflow-hidden rounded-card">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4.5 py-3">
        <div>
          <div className="text-[length:var(--text-section-title)] font-medium">账号邮箱与邀请</div>
          <div className="mt-0.5 text-[length:var(--text-table)] text-muted-foreground">
            权威邮箱用于账号邀请；邀请记录与成员列表分开，一次性链接只在创建/重发时显示。
          </div>
        </div>
        {hasAccount && canWrite ? (
          <Button variant="outline" size="sm" className="h-7" onClick={openEmailDialog}>编辑邮箱</Button>
        ) : null}
      </div>
      {account === undefined ? (
        <div className="px-4.5 py-4 text-[length:var(--text-table)] text-faint">正在读取账号邮箱…</div>
      ) : account === null ? (
        <div className="px-4.5 py-4 text-[length:var(--text-table)] text-faint">该用户还没有登录账号，无法设置权威邮箱或发送账号邀请；请先在上方“登录账号”区开通登录账号。</div>
      ) : (
        <div className="space-y-4 px-4.5 py-4 text-[length:var(--text-table)]">
          <div className="flex flex-wrap items-center gap-x-6 gap-y-2">
            <div>
              <span className="text-muted-foreground">权威邮箱：</span>
              {info.email ? <span className="break-all font-mono">{info.email}</span> : <span className="text-warn">未设置</span>}
            </div>
            <div>
              <span className="text-muted-foreground">验证状态：</span>
              {info.email ? (
                info.verified ? (
                  <span className="text-ok">已验证{info.verifiedAt ? `（${info.verifiedAt}）` : ""}</span>
                ) : (
                  <span className="text-warn">未验证</span>
                )
              ) : (
                "—"
              )}
            </div>
          </div>
          {blockedReason ? <p className="text-muted-foreground">{blockedReason}</p> : null}
          {inviteResult ? (
            <div className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <b>一次性邀请链接</b>
                <Button type="button" size="sm" variant="ghost" className="h-7" onClick={() => setInviteResult(null)}>关闭</Button>
              </div>
              <InvitationLinkBox
                link={inviteResult.link}
                delivery={inviteResult.delivery}
                note="链接只显示这一次，关闭或刷新页面后不再可见；重发邀请后旧链接立即失效。"
              />
            </div>
          ) : null}
          <div>
            <div className="mb-1 flex flex-wrap items-center justify-between gap-2">
              <span className="font-medium">账号邀请记录</span>
              {canWrite ? (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-[length:var(--text-section-title)] text-primary"
                  onClick={() => openAccountInvite("确认发送账号邀请", "确认发送邀请")}
                  disabled={Boolean(blockedReason)}
                  title={blockedReason ?? undefined}
                >
                  发送邀请
                </Button>
              ) : null}
            </div>
            <InvitationList
              mode="account"
              invitations={invitations}
              loading={invLoading}
              error={invError}
              onRefresh={loadInvitations}
              onResend={() => {
                openAccountInvite("确认重发邀请", "确认重发");
                return Promise.resolve();
              }}
              resendDisabledReason={blockedReason}
              onRevoke={async (row) => {
                await revokeAccountInvitation(userId, row.id);
              }}
              emptyHint="发送账号邀请后，这里会显示待接受/已接受/已撤销与投递状态；不会与成员列表混在一起。"
            />
          </div>
        </div>
      )}
      {account ? (
        <>
          <Dialog open={emailOpen} onOpenChange={(next) => { if (!next) closeEmailDialog(); else setEmailOpen(true); }}>
            <DialogContent className="max-w-lg">
              <DialogHeader>
                <DialogTitle>编辑权威邮箱</DialogTitle>
                <DialogDescription>
                  邮箱会去除首尾空格并转小写后保存为账号权威邮箱；保存前需要再次输入当前登录密码完成二次验证，密码不保存。
                </DialogDescription>
              </DialogHeader>
              <div className="space-y-3 text-[length:var(--text-table)]">
                <FormField
                  id="account-email-input"
                  label="权威邮箱"
                  required
                  help="保存后会刷新账号详情里的权威邮箱与验证状态。"
                  error={emailFieldError}
                >
                  <Input
                    id="account-email-input"
                    type="email"
                    value={emailValue}
                    onChange={(event) => setEmailValue(event.target.value)}
                    placeholder="name@example.com"
                    autoComplete="off"
                  />
                </FormField>
                <label className="flex items-center gap-2">
                  <input
                    id="account-email-verified"
                    type="checkbox"
                    className="size-4"
                    checked={verified}
                    onChange={(event) => setVerified(event.target.checked)}
                  />
                  同时标记邮箱已验证（写入验证时间）
                </label>
                <FormField id="account-email-password" label="当前登录密码" required help="仅用于本次二次验证，不保存。">
                  <Input
                    id="account-email-password"
                    type="password"
                    value={password}
                    onChange={(event) => setPassword(event.target.value)}
                    autoComplete="current-password"
                  />
                </FormField>
                {emailError ? (
                  <p role="alert" className="rounded-ctl border border-destructive/30 bg-destructive/5 px-3 py-2 text-destructive">
                    {emailError}
                  </p>
                ) : null}
              </div>
              <DialogFooter>
                <Button variant="outline" onClick={closeEmailDialog} disabled={emailBusy}>取消</Button>
                <Button className="bg-primary" onClick={() => void submitEmail()} disabled={emailBusy}>
                  {emailBusy ? <Loader2 animated={false} className="mr-1 size-3 animate-spin" /> : null}保存邮箱
                </Button>
              </DialogFooter>
            </DialogContent>
          </Dialog>
        </>
      ) : null}
      <ActionConfirmDialog {...writer.dialogProps} />
    </div>
  );
}


function AccountIdentitiesCard({
  userId,
  account,
  canRead,
  canWrite,
}: {
  userId: string;
  account: AccountRow | null | undefined;
  canRead: boolean;
  canWrite: boolean;
}) {
  const hasAccount = account !== null && account !== undefined;
  const [identities, setIdentities] = useState<ExternalIdentity[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(() => {
    if (!canRead || !hasAccount) {
      setIdentities([]);
      setLoading(false);
      setError(null);
      return;
    }
    setLoading(true);
    setError(null);
    getAccountSsoIdentities(userId)
      .then((rows) => { setIdentities(rows); })
      .catch((e: unknown) => {
        setIdentities([]);
        setError(e instanceof Error ? e.message : "读取外部身份失败");
      })
      .finally(() => setLoading(false));
  }, [canRead, hasAccount, userId]);

  useEffect(() => { load(); }, [load]);

  if (!canRead) return null;

  const unbind = async (providerId: string) => {
    if (busy) return;
    setBusy(providerId);
    setError(null);
    setNotice(null);
    try {
      await unbindAccountSsoIdentity(userId, providerId);
      setNotice("外部身份已解绑。");
      load();
    } catch (e) {
      setError(
        e instanceof SsoApiError && e.code
          ? ssoBindMessage(e.code)
          : e instanceof Error
            ? e.message
            : "解绑失败，请稍后重试",
      );
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="glass mt-4 overflow-hidden rounded-card">
      <div className="border-b border-border px-4.5 py-3">
        <div className="text-[length:var(--text-section-title)] font-medium">外部身份绑定</div>
        <div className="mt-0.5 text-[length:var(--text-table)] text-muted-foreground">
          查看账号绑定的企业单点登录方式；解绑仍受至少保留一种登录方式约束。
        </div>
      </div>
      <div className="space-y-2 px-4.5 py-4 text-[length:var(--text-table)]">
        {account === undefined ? (
          <div className="text-faint">正在读取账号信息…</div>
        ) : account === null ? (
          <div className="text-faint">该用户还没有登录账号，无法查看或解绑外部身份。</div>
        ) : loading ? (
          <div className="text-muted-foreground">正在读取外部身份…</div>
        ) : error ? (
          <div className="flex flex-wrap items-center gap-2 text-destructive">
            <span>{error}</span>
            <Button variant="ghost" size="sm" className="h-7 px-2" onClick={load}>重试</Button>
          </div>
        ) : identities.length === 0 ? (
          <div className="text-faint">该账号尚未绑定外部身份。</div>
        ) : (
          <>
            {notice ? <div className="text-ok">{notice}</div> : null}
            {identities.map((identity) => (
              <div key={`${identity.provider}:${identity.external_subject}`} className="flex flex-wrap items-center justify-between gap-2 border-b border-border/50 pb-2 last:border-b-0 last:pb-0">
                <div className="min-w-0">
                  <span className="font-medium">{identityProviderLabel(identity.provider)}</span>
                  <span className="ml-2 break-all font-mono text-muted-foreground">{identity.email_at_provider || "未返回邮箱"}</span>
                  <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">
                    绑定时间：{identity.created_at || "—"} · 最近登录：{identityLastLoginText(identity)}
                  </div>
                </div>
                {canWrite ? (
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-7 px-2 text-[length:var(--text-caption)] text-warn"
                    disabled={busy !== null}
                    onClick={() => void unbind(identity.provider)}
                  >
                    {busy === identity.provider ? "处理中…" : "解绑"}
                  </Button>
                ) : null}
              </div>
            ))}
          </>
        )}
      </div>
    </div>
  );
}
