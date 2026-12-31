import { useEffect, useMemo, useState } from "react";
import { Check, Copy, Loader2, RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { FormField } from "@/components/app/FormField";
import { fetchTeams } from "@/lib/identity";
import {
  createOrgInvitation,
  createTeamInvitation,
  deliverySummaryText,
  emailInputError,
  invitationErrorTextFrom,
  invitationLinkDisplay,
  invitationRolesFor,
  normalizeEmailInput,
  sendAccountInvite,
  type DeliverySummary,
  type InvitationMode,
  type InvitationRow,
  type InvitationTeamOption,
  type InviteLink,
} from "@/lib/invitations";

const selectClass =
  "h-9 w-full rounded-ctl border border-input bg-transparent px-2.5 text-[length:var(--text-control)] outline-none focus-visible:ring-3 focus-visible:ring-ring/50 disabled:opacity-50";

export type InvitationSubmitInput = {
  email: string;
  role: string;
  initial_team_ids: string[];
};

export type InvitationDialogResult = {
  invitation?: InvitationRow | null;
  invite?: InviteLink | null;
  delivery?: DeliverySummary | null;
};

/** 一次性邀请链接展示框：只在创建/重发响应后出现；剪贴板不可用时改为可手动选择的输入框。 */
export function InvitationLinkBox({
  link,
  note,
  delivery,
}: {
  link: string;
  note?: string;
  delivery?: DeliverySummary | null;
}) {
  const [copied, setCopied] = useState(false);
  const [manual, setManual] = useState(false);

  useEffect(() => {
    setCopied(false);
    setManual(false);
  }, [link]);

  if (!link) {
    return (
      <p className="rounded-ctl border border-border bg-muted/30 px-3 py-2 text-[length:var(--text-table)] text-muted-foreground">
        本次响应没有返回一次性链接，请刷新邀请记录查看状态；需要新链接时请重发邀请。
      </p>
    );
  }

  const copy = async () => {
    try {
      if (typeof navigator === "undefined" || !navigator.clipboard?.writeText) {
        throw new Error("clipboard unavailable");
      }
      await navigator.clipboard.writeText(link);
      setCopied(true);
      setManual(false);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
      setManual(true);
    }
  };

  return (
    <div className="rounded-ctl border border-primary/25 bg-primary/5 p-3 text-[length:var(--text-table)]">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 flex-1 space-y-1.5">
          {note ? <p className="text-muted-foreground">{note}</p> : null}
          {manual ? (
            <Input
              id="invitation-link-manual"
              readOnly
              value={link}
              aria-label="一次性邀请链接（可手动复制）"
              className="break-all font-mono text-[length:var(--text-table)]"
              onFocus={(event) => event.currentTarget.select()}
              onClick={(event) => event.currentTarget.select()}
            />
          ) : (
            <code className="block break-all rounded-md bg-white/70 px-2 py-1.5 font-mono text-[length:var(--text-table)]">
              {link}
            </code>
          )}
          {manual ? (
            <p role="status" className="text-warn">
              无法自动写入剪贴板，请手动选择并复制上面的链接。
            </p>
          ) : null}
          <p className="text-muted-foreground">邮件投递：{deliverySummaryText(delivery)}</p>
        </div>
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="h-7 shrink-0 gap-1.5"
          onClick={() => void copy()}
        >
          {copied ? <Check className="size-3" /> : <Copy className="size-3" />}
          {copied ? "已复制" : "复制链接"}
        </Button>
      </div>
    </div>
  );
}

/** 账号 / 组织 / 团队邀请弹窗：校验邮箱与角色，提交后展示一次性链接与邮件投递状态。 */
export function InvitationDialog({
  open,
  onOpenChange,
  mode,
  targetId,
  targetLabel,
  accountEmail,
  teamOptions,
  presetEmail,
  onSubmit,
  onCreated,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  mode: InvitationMode;
  targetId: string;
  targetLabel?: string;
  accountEmail?: string | null;
  teamOptions?: InvitationTeamOption[];
  presetEmail?: string;
  onSubmit?: (input: InvitationSubmitInput) => Promise<InvitationDialogResult>;
  onCreated?: (result: InvitationDialogResult) => void;
}) {
  const roles = useMemo(() => invitationRolesFor(mode), [mode]);
  const defaultRole = roles[0]?.value ?? "";
  const usesExternalTeams = mode === "organization" && teamOptions === undefined;

  const [email, setEmail] = useState("");
  const [role, setRole] = useState(defaultRole);
  const [selectedTeams, setSelectedTeams] = useState<string[]>([]);
  const [loadedTeams, setLoadedTeams] = useState<InvitationTeamOption[]>([]);
  const [teamsLoading, setTeamsLoading] = useState(false);
  const [teamsError, setTeamsError] = useState<string | null>(null);
  const [teamsTick, setTeamsTick] = useState(0);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fieldError, setFieldError] = useState<string | null>(null);
  const [created, setCreated] = useState<{
    email: string;
    link: string;
    delivery: DeliverySummary | null;
  } | null>(null);

  useEffect(() => {
    if (!open) {
      setCreated(null);
      setSubmitting(false);
      setError(null);
      setFieldError(null);
      return;
    }
    setEmail(mode === "account" ? "" : presetEmail ?? "");
    setRole(defaultRole);
    setSelectedTeams([]);
    setLoadedTeams([]);
    setTeamsError(null);
    setTeamsLoading(false);
    setError(null);
    setFieldError(null);
    setCreated(null);
    setSubmitting(false);
  }, [open, mode, presetEmail, defaultRole, targetId]);

  useEffect(() => {
    if (!open || !usesExternalTeams) return;
    let alive = true;
    setTeamsLoading(true);
    setTeamsError(null);
    fetchTeams({ org: targetId })
      .then((payload) => {
        if (!alive) return;
        setLoadedTeams(
          payload.teams
            .filter((team) => team.enabled)
            .map((team) => ({ id: team.id, name: team.name || team.team_alias || team.id })),
        );
      })
      .catch((e: unknown) => {
        if (!alive) return;
        setLoadedTeams([]);
        setTeamsError("读取组织团队失败：" + (e instanceof Error ? e.message : "请稍后重试"));
      })
      .finally(() => {
        if (alive) setTeamsLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [open, usesExternalTeams, targetId, teamsTick]);

  const teamChoices = teamOptions ?? loadedTeams;
  const normalizedEmail = normalizeEmailInput(email);
  const normalizedHint =
    normalizedEmail && normalizedEmail !== email.trim() ? `将按规范化邮箱 ${normalizedEmail} 发送。` : "邮箱会去除首尾空格并转小写。";

  const modeTitle =
    mode === "account" ? "发送账号邀请" : mode === "organization" ? "邀请成员加入组织" : "邀请成员加入团队";
  const modeDescription =
    mode === "account"
      ? "为当前账号生成一次性激活邀请链接；若已设置权威邮箱且系统邮件服务启用，会同时发送邀请邮件。"
      : mode === "organization"
        ? "邀请邮箱加入当前组织并指定组织角色与初始团队；邀请记录与成员列表分开显示。"
        : "邀请邮箱加入当前团队并指定团队成员角色；团队管理员只能邀请已有账号或本组织已有成员。";

  const close = () => {
    setCreated(null);
    setError(null);
    setFieldError(null);
    onOpenChange(false);
  };

  const submit = async () => {
    if (submitting) return;
    setError(null);
    setFieldError(null);
    if (mode === "account") {
      if (!accountEmail) {
        setError("账号还没有权威邮箱，请先设置邮箱后再发送邀请。");
        return;
      }
    } else {
      const invalid = emailInputError(email);
      if (invalid) {
        setFieldError(invalid);
        return;
      }
    }
    const normalized = normalizeEmailInput(email);
    const input: InvitationSubmitInput = {
      email: mode === "account" ? accountEmail ?? "" : normalized,
      role: mode === "account" ? "" : role,
      initial_team_ids: mode === "organization" ? selectedTeams : [],
    };
    setSubmitting(true);
    try {
      const result: InvitationDialogResult = onSubmit
        ? await onSubmit(input)
        : mode === "organization"
          ? await createOrgInvitation(targetId, {
              email: input.email,
              role: input.role,
              initial_team_ids: input.initial_team_ids,
            })
          : mode === "team"
            ? await createTeamInvitation(targetId, { email: input.email, role: input.role })
            : await sendAccountInvite(targetId);
      const link = invitationLinkDisplay(result.invite);
      const delivery = result.delivery ?? result.invitation?.delivery ?? null;
      setCreated({
        email: mode === "account" ? accountEmail ?? "" : normalized,
        link,
        delivery,
      });
      onCreated?.(result);
    } catch (e) {
      setError(invitationErrorTextFrom(e));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) close();
      }}
    >
      <DialogContent className="max-h-[85vh] max-w-lg overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{created ? "邀请已创建" : modeTitle}</DialogTitle>
          <DialogDescription>
            {created
              ? `${targetLabel ? targetLabel + " · " : ""}邀请已写入邀请记录，投递状态与重发/撤销可在邀请记录中查看。`
              : modeDescription}
          </DialogDescription>
        </DialogHeader>
        {created ? (
          <div className="space-y-3 text-[length:var(--text-table)]">
            <InvitationLinkBox
              link={created.link}
              note={`${created.email || "邀请对象"} 的一次性邀请链接只显示这一次，关闭后无法再次查看；请立即复制发给对方。`}
              delivery={created.delivery}
            />
            {created.delivery?.status === "failed" ? (
              <p className="text-[length:var(--text-table)] text-warn">
                邮件投递失败，请复制上面的链接人工发送；需要新链接时可在邀请记录中重发。
              </p>
            ) : null}
          </div>
        ) : (
          <div className="space-y-3 text-[length:var(--text-table)]">
            {mode === "account" ? (
              <div className="space-y-1.5">
                <div className="rounded-ctl border border-border bg-muted/30 px-3 py-2">
                  <span className="text-muted-foreground">邀请邮箱：</span>
                  {accountEmail ? (
                    <span className="break-all font-mono">{accountEmail}</span>
                  ) : (
                    <span className="text-warn">未设置权威邮箱</span>
                  )}
                </div>
                {!accountEmail ? (
                  <p className="text-warn">请先在账号详情设置权威邮箱后再发送账号邀请。</p>
                ) : null}
              </div>
            ) : (
              <FormField id="invitation-email" label="邮箱" required help={normalizedHint} error={fieldError}>
                <Input
                  id="invitation-email"
                  type="email"
                  value={email}
                  onChange={(event) => setEmail(event.target.value)}
                  placeholder="name@example.com"
                  autoComplete="off"
                />
              </FormField>
            )}

            {mode !== "account" ? (
              <FormField id="invitation-role" label={mode === "organization" ? "组织角色" : "团队角色"} required>
                <select
                  id="invitation-role"
                  className={selectClass}
                  value={role}
                  onChange={(event) => setRole(event.target.value)}
                >
                  {roles.map((item) => (
                    <option key={item.value} value={item.value}>
                      {item.label}
                    </option>
                  ))}
                </select>
              </FormField>
            ) : null}

            {mode === "organization" ? (
              <div className="space-y-1.5">
                <div className="font-medium">初始团队（可选）</div>
                <p className="text-muted-foreground">
                  仅列出当前组织启用中的团队；接受邀请后逐项加入，角色为团队成员。
                </p>
                {teamsLoading ? (
                  <p className="text-muted-foreground">正在读取组织团队…</p>
                ) : teamsError ? (
                  <div className="flex flex-wrap items-center gap-2 text-warn">
                    <span>{teamsError}</span>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      className="h-7 gap-1"
                      onClick={() => setTeamsTick((n) => n + 1)}
                    >
                      <RefreshCw className="size-3" /> 重试
                    </Button>
                  </div>
                ) : teamChoices.length === 0 ? (
                  <p className="text-faint">该组织暂无启用中的团队，可不选初始团队直接邀请。</p>
                ) : (
                  <div className="grid gap-1.5 sm:grid-cols-2">
                    {teamChoices.map((team) => (
                      <label key={team.id} className="flex items-center gap-2">
                        <input
                          id={`invitation-team-${team.id}`}
                          type="checkbox"
                          className="size-4"
                          checked={selectedTeams.includes(team.id)}
                          onChange={(event) =>
                            setSelectedTeams((prev) =>
                              event.target.checked ? [...prev, team.id] : prev.filter((id) => id !== team.id),
                            )
                          }
                        />
                        <span className="break-all">{team.name || team.id}</span>
                      </label>
                    ))}
                  </div>
                )}
              </div>
            ) : null}

            {error ? (
              <p
                role="alert"
                className="rounded-ctl border border-destructive/30 bg-destructive/5 px-3 py-2 text-destructive"
              >
                {error}
              </p>
            ) : null}
          </div>
        )}
        <DialogFooter>
          {created ? (
            <Button className="bg-primary" onClick={close}>
              完成
            </Button>
          ) : (
            <>
              <Button variant="outline" onClick={close} disabled={submitting}>
                取消
              </Button>
              <Button className="bg-primary" onClick={() => void submit()} disabled={submitting}>
                {submitting ? <Loader2 animated={false} className="mr-1 size-3 animate-spin" /> : null}发送邀请
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
