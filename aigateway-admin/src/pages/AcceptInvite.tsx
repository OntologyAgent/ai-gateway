import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { CheckCircle2, Loader2, LockKeyhole } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { acceptInvite, getInviteInfo, getSession, type InviteInfo } from "@/lib/auth";
import {
  inviteAcceptEntersAdmin,
  inviteAcceptOutcome,
  inviteAcceptPayload,
  inviteRequiresPassword,
  inviteTargetSummary,
  tokenFromHash,
  type InviteAcceptOutcome,
} from "@/lib/onboarding";

type DoneState = { outcome: InviteAcceptOutcome; lines: string[]; enterAdmin: boolean };

export function AcceptInvite() {
  const token = tokenFromHash(window.location.hash);
  const [info, setInfo] = useState<InviteInfo | null>(() =>
    token ? null : { valid: false, reason: "invalid" },
  );
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<DoneState | null>(null);

  useEffect(() => {
    let alive = true;
    if (!token) return;
    getInviteInfo(token).then((next) => {
      if (alive) setInfo(next);
    });
    return () => {
      alive = false;
    };
  }, [token]);

  const legacy = (info?.target_type ?? "account") === "account";
  const requiresPassword = info ? inviteRequiresPassword(info) : true;
  const summary = info ? inviteTargetSummary(info) : null;

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (busy || !info?.valid) return;
    if (requiresPassword) {
      if (password.length < 12) {
        setError("密码至少 12 个字符");
        return;
      }
      if (password !== confirm) {
        setError("两次输入的密码不一致");
        return;
      }
    }
    setBusy(true);
    setError(null);
    const payload = inviteAcceptPayload(token, info, password, displayName);
    const result = await acceptInvite(token, {
      password: payload.password,
      display_name: payload.display_name,
    });
    if (!result.ok) {
      setBusy(false);
      setError(result.error);
      return;
    }
    const outcome = inviteAcceptOutcome({ result, info });
    const enterAdmin = inviteAcceptEntersAdmin({ result, info });
    if (enterAdmin) {
      const session = await getSession().catch(() => null);
      if (session?.authenticated) {
        window.location.assign("/");
        return;
      }
    }
    setBusy(false);
    setDone({
      outcome: result.message ? { ...outcome, detail: result.message } : outcome,
      lines: summary?.lines ?? [],
      enterAdmin,
    });
  }

  async function retryAfterFailure() {
    if (busy || !token) return;
    setBusy(true);
    setError(null);
    const result = await acceptInvite(token, {});
    if (!result.ok) {
      setBusy(false);
      setError(result.error);
      return;
    }
    const retryInfo = info ?? {
      valid: true,
      reason: "retry",
      target_type: "team",
      requires_password: false,
    };
    const outcome = inviteAcceptOutcome({ result, info: retryInfo });
    const enterAdmin = inviteAcceptEntersAdmin({ result, info: retryInfo });
    if (enterAdmin) {
      const session = await getSession().catch(() => null);
      if (session?.authenticated) {
        window.location.assign("/");
        return;
      }
    }
    setBusy(false);
    setDone({
      outcome: result.message ? { ...outcome, detail: result.message } : outcome,
      lines: summary?.lines ?? [],
      enterAdmin,
    });
  }

  return (
    <div className="relative z-1 grid min-h-dvh place-items-center px-6">
      <div className="glass w-full max-w-[400px] rounded-card p-5">
        <div className="mb-4 flex items-center gap-2.5">
          <div className="grid size-9 place-items-center rounded-xl bg-primary text-[length:var(--text-section-title)] font-extrabold text-primary-foreground">AG</div>
          <div>
            <b className="block text-[length:var(--text-sheet-title)] leading-tight">{legacy ? "激活账号" : "接受邀请"}</b>
            <small className="text-[length:var(--text-caption)] tracking-[0.14em] text-faint uppercase">AiGateway 控制台</small>
          </div>
        </div>

        {done ? (
          <div className="space-y-3" data-testid="invite-done">
            <div
              className={
                "flex items-start gap-2 text-[length:var(--text-body)] " +
                (done.outcome.tone === "ok" ? "text-ok" : "text-warn")
              }
            >
              <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
              <span>{done.outcome.title}</span>
            </div>
            {!legacy && done.lines.length > 0 ? (
              <div className="rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-table)] text-ink-2">
                {done.lines.map((line) => (
                  <div key={line} className="break-words">{line}</div>
                ))}
              </div>
            ) : null}
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">{done.outcome.detail}</p>
            {done.outcome.tone === "warn" ? (
              <Button
                type="button"
                onClick={() => void retryAfterFailure()}
                disabled={busy}
                className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]"
              >
                {busy ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
                重试开通
              </Button>
            ) : null}
            {error ? <div role="alert" className="text-[length:var(--text-table)] text-destructive">{error}</div> : null}
            <Button asChild type="button" className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
              <Link to="/">{done.enterAdmin ? "进入管理面" : "去登录"}</Link>
            </Button>
          </div>
        ) : info === null ? (
          <p className="text-[length:var(--text-section-title)] text-muted-foreground">正在校验邀请链接…</p>
        ) : !info.valid ? (
          <div className="space-y-2">
            <p className="text-[length:var(--text-body)] text-destructive">
              {info.reason === "unavailable"
                ? (info.message || "身份数据尚未升级，暂时无法接受邀请，请联系管理员先完成迁移。")
                : info.reason === "expired"
                  ? "邀请链接已过期。"
                  : info.reason === "used"
                    ? "邀请链接已使用。"
                    : "邀请链接无效，或账号/目标组织与团队已停用。"}
            </p>
            {info.reason === "unavailable" ? null : (
              <p className="text-[length:var(--text-section-title)] text-muted-foreground">请联系平台超管重新发送邀请链接。</p>
            )}
          </div>
        ) : (
          <form onSubmit={submit} className="space-y-3">
            {info.reason === "retry" ? (
              <p className="text-[length:var(--text-section-title)] text-muted-foreground">
                上次开通未完成，可点击「重试开通」再试。
              </p>
            ) : null}
            {legacy ? (
              <p className="text-[length:var(--text-section-title)] text-muted-foreground">
                为账号 <b className="break-all text-foreground">{info.login_name}</b> 设置登录密码。
              </p>
            ) : (
              <>
                <div className="rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-table)] text-ink-2">
                  {summary?.lines.map((line) => (
                    <div key={line} className="break-words">{line}</div>
                  ))}
                </div>
                <p className="text-[length:var(--text-section-title)] text-muted-foreground">
                  {requiresPassword
                    ? "设置登录密码即可完成账号创建并接受邀请。"
                    : "该邮箱已有账号，接受邀请后不会重置密码，也不会改变你的登录方式。"}
                </p>
              </>
            )}

            {requiresPassword ? (
              <>
                <div>
                  <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="invite-password">
                    {legacy ? "新密码" : "设置密码"}
                  </label>
                  <div className="flex items-center gap-2 rounded-ctl border border-border bg-white/80 px-3 focus-within:ring-2 focus-within:ring-primary/20">
                    <LockKeyhole className="size-3.5 shrink-0 text-faint" />
                    <input
                      id="invite-password"
                      type="password"
                      autoFocus
                      autoComplete="new-password"
                      value={password}
                      onChange={(event) => {
                        setPassword(event.target.value);
                        if (error) setError(null);
                      }}
                      className="h-9 flex-1 bg-transparent text-[length:var(--text-control)] outline-none placeholder:text-faint"
                      placeholder="至少 12 个字符"
                    />
                  </div>
                </div>
                <div>
                  <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="invite-confirm">确认密码</label>
                  <input
                    id="invite-confirm"
                    type="password"
                    autoComplete="new-password"
                    value={confirm}
                    onChange={(event) => {
                      setConfirm(event.target.value);
                      if (error) setError(null);
                    }}
                    className="h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none focus:ring-2 focus:ring-primary/20"
                    placeholder="再输入一次"
                  />
                </div>
                {!legacy ? (
                  <div>
                    <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="invite-display-name">显示名称（可选）</label>
                    <input
                      id="invite-display-name"
                      type="text"
                      autoComplete="name"
                      value={displayName}
                      onChange={(event) => setDisplayName(event.target.value)}
                      className="h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none focus:ring-2 focus:ring-primary/20"
                      placeholder="留空则使用邮箱前缀"
                    />
                  </div>
                ) : null}
              </>
            ) : null}

            {error ? <div role="alert" className="text-[length:var(--text-table)] text-destructive">{error}</div> : null}
            <Button
              type="submit"
              disabled={busy || (requiresPassword && (!password || !confirm))}
              className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]"
            >
              {busy ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
              {busy
                ? requiresPassword
                  ? "设置中…"
                  : "处理中…"
                : info.reason === "retry"
                  ? "重试开通"
                  : legacy
                    ? "设置密码并激活"
                    : requiresPassword
                      ? "设置密码并接受邀请"
                      : "接受邀请"}
            </Button>
          </form>
        )}
      </div>
    </div>
  );
}
