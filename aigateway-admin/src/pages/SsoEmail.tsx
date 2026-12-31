import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { CheckCircle2, Loader2, Mail } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { isValidEmail, tokenFromHash } from "@/lib/onboarding";
import {
  SsoApiError,
  getSsoEmailInfo,
  ssoErrorMessage,
  startSsoEmailVerification,
  verifySsoEmail,
  type SsoEmailInfo,
} from "@/lib/sso";

type Phase = "checking" | "form" | "sending" | "sent" | "verifying" | "done" | "error";

export function SsoEmail() {
  const token = tokenFromHash(window.location.hash);
  const [info, setInfo] = useState<SsoEmailInfo | null>(null);
  const [phase, setPhase] = useState<Phase>(token ? "verifying" : "checking");
  const [email, setEmail] = useState("");
  const [sentTo, setSentTo] = useState("");
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    if (token) {
      verifySsoEmail(token)
        .then(() => {
          if (!alive) return;
          setPhase("done");
          window.location.replace("/");
        })
        .catch((e) => {
          if (!alive) return;
          setPhase("error");
          if (e instanceof SsoApiError && e.code) setError(ssoErrorMessage(e.code));
          else setError(e instanceof Error ? e.message : "邮箱验证失败，请重新发起单点登录。");
        });
      return () => {
        alive = false;
      };
    }
    getSsoEmailInfo()
      .then((next) => {
        if (!alive) return;
        setInfo(next);
        if (next.valid) {
          setPhase("form");
        } else {
          setPhase("error");
          setError(
            next.reason === "expired"
              ? ssoErrorMessage("sso_email_ticket_expired")
              : ssoErrorMessage("sso_email_ticket_invalid"),
          );
        }
      })
      .catch(() => {
        if (!alive) return;
        setPhase("error");
        setError("读取邮箱验证请求失败，请重新发起单点登录。");
      });
    return () => {
      alive = false;
    };
  }, [token]);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (phase === "sending" || phase === "verifying") return;
    const normalized = email.trim().toLowerCase();
    if (!isValidEmail(normalized)) {
      setError("邮箱格式无效。");
      return;
    }
    setPhase("sending");
    setError(null);
    setNotice(null);
    try {
      const result = await startSsoEmailVerification(normalized);
      setSentTo(normalized);
      setNotice(result.message);
      setPhase("sent");
    } catch (e) {
      setPhase("form");
      if (e instanceof SsoApiError && e.code) setError(ssoErrorMessage(e.code));
      else setError(e instanceof Error ? e.message : "发送验证邮件失败，请稍后重试。");
    }
  }

  const siteName = info?.site_name?.trim() || "AiGateway 控制台";

  return (
    <div className="relative z-1 grid min-h-dvh place-items-center px-6">
      <div className="glass w-full max-w-[400px] rounded-card p-5">
        <div className="mb-4 flex items-center gap-2.5">
          <div className="grid size-9 place-items-center rounded-xl bg-primary text-[length:var(--text-section-title)] font-extrabold text-primary-foreground">AG</div>
          <div>
            <b className="block text-[length:var(--text-sheet-title)] leading-tight">单点登录</b>
            <small className="text-[length:var(--text-caption)] tracking-[0.14em] text-faint uppercase">
              {siteName}
            </small>
          </div>
        </div>

        {phase === "checking" ? (
          <p className="text-[length:var(--text-section-title)] text-muted-foreground">正在校验登录请求…</p>
        ) : null}

        {phase === "verifying" ? (
          <div className="flex items-center gap-2 text-[length:var(--text-body)] text-muted-foreground">
            <Loader2 animated={false} className="size-4 animate-spin" />
            <span>正在验证邮箱并完成登录…</span>
          </div>
        ) : null}

        {phase === "done" ? (
          <div className="space-y-3" data-testid="sso-email-done">
            <div className="flex items-start gap-2 text-[length:var(--text-body)] text-ok">
              <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
              <span>邮箱已验证，正在进入管理面…</span>
            </div>
            <Button asChild type="button" className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
              <Link to="/">进入管理面</Link>
            </Button>
          </div>
        ) : null}

        {phase === "error" ? (
          <div className="space-y-3">
            <div role="alert" data-testid="sso-email-error" className="rounded-ctl border border-destructive/30 bg-destructive/5 px-3 py-2 text-[length:var(--text-table)] text-destructive">
              {error}
            </div>
            <Button asChild type="button" className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
              <Link to="/">返回登录页重新发起单点登录</Link>
            </Button>
          </div>
        ) : null}

        {phase === "sent" ? (
          <div className="space-y-3" data-testid="sso-email-sent">
            <div className="flex items-start gap-2 text-[length:var(--text-body)] text-ok">
              <Mail className="mt-0.5 size-4 shrink-0" />
              <span>{notice}</span>
            </div>
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">
              请打开发送到 <b className="break-all text-foreground">{sentTo}</b> 的邮件并点击验证链接完成登录。
              链接只能使用一次，如未收到请检查垃圾邮件或重新发送。
            </p>
            <Button
              type="button"
              variant="outline"
              className="h-9 w-full rounded-ctl text-[length:var(--text-page-desc)]"
              onClick={() => {
                setPhase("form");
                setError(null);
              }}
            >
              重新发送或更换邮箱
            </Button>
          </div>
        ) : null}

        {phase === "form" || phase === "sending" ? (
          <form onSubmit={submit} className="space-y-3" data-testid="sso-email-form">
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">
              当前单点登录未提供已验证邮箱。请输入你的企业邮箱，我们会发送验证链接，验证后继续登录并关联已有账号。
            </p>
            <div>
              <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="sso-email-address">
                邮箱
              </label>
              <div className="flex items-center gap-2 rounded-ctl border border-border bg-white/80 px-3 focus-within:ring-2 focus-within:ring-primary/20">
                <Mail className="size-3.5 shrink-0 text-faint" />
                <input
                  id="sso-email-address"
                  data-testid="sso-email-address"
                  type="email"
                  autoFocus
                  autoComplete="email"
                  value={email}
                  onChange={(event) => {
                    setEmail(event.target.value);
                    if (error) setError(null);
                  }}
                  className="h-9 flex-1 bg-transparent text-[length:var(--text-control)] outline-none placeholder:text-faint"
                  placeholder="例如 name@example.com"
                />
              </div>
            </div>
            {error ? (
              <div role="alert" data-testid="sso-email-inline-error" className="text-[length:var(--text-table)] text-destructive">
                {error}
              </div>
            ) : null}
            <Button
              type="submit"
              data-testid="sso-email-submit"
              disabled={phase === "sending" || !email.trim()}
              className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]"
            >
              {phase === "sending" ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
              {phase === "sending" ? "发送中…" : "发送验证邮件"}
            </Button>
            <Link to="/" className="block text-center text-[length:var(--text-table)] text-muted-foreground underline">
              返回登录
            </Link>
          </form>
        ) : null}
      </div>
    </div>
  );
}
