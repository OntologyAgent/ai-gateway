import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Check, CheckCircle2, Copy, Loader2, Mail } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { getRegisterInfo, submitRegistration } from "@/lib/auth";
import {
  REGISTER_NEUTRAL_HINT,
  isValidEmail,
  normalizeEmailInput,
  registerManualVerifyLink,
} from "@/lib/onboarding";

type LoadState = "loading" | "enabled" | "disabled" | "error";

export function Register() {
  const [loadState, setLoadState] = useState<LoadState>("loading");
  const [siteName, setSiteName] = useState("AI Gateway");
  const [supportEmail, setSupportEmail] = useState("");
  const [email, setEmail] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [manualLink, setManualLink] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [busy, setBusy] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    let alive = true;
    getRegisterInfo()
      .then((info) => {
        if (!alive) return;
        setSiteName(info.site_name?.trim() || "AI Gateway");
        setSupportEmail(info.support_email?.trim() || "");
        setLoadState(info.enabled ? "enabled" : "disabled");
      })
      .catch(() => {
        if (alive) setLoadState("error");
      });
    return () => {
      alive = false;
    };
  }, [reloadKey]);

  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = window.setInterval(() => {
      setCooldown((value) => (value <= 1 ? 0 : value - 1));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [cooldown]);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (busy || cooldown > 0 || message) return;
    const normalized = normalizeEmailInput(email);
    if (!isValidEmail(normalized)) {
      setError("邮箱格式无效");
      return;
    }
    setBusy(true);
    setError(null);
    const result = await submitRegistration(normalized);
    setBusy(false);
    if (result.ok) {
      setMessage(result.message || REGISTER_NEUTRAL_HINT);
      setManualLink(registerManualVerifyLink(result.verificationLink, window.location.origin));
      return;
    }
    setError(result.error);
    if (result.retryAfter && result.retryAfter > 0) setCooldown(result.retryAfter);
  }

  async function copyManualLink() {
    if (!manualLink) return;
    try {
      await navigator.clipboard.writeText(manualLink);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div className="relative z-1 grid min-h-dvh place-items-center px-6">
      <div className="glass w-full max-w-[400px] rounded-card p-5">
        <div className="mb-4 flex items-center gap-2.5">
          <div className="grid size-9 place-items-center rounded-xl bg-primary text-[length:var(--text-section-title)] font-extrabold text-primary-foreground">AG</div>
          <div>
            <b className="block text-[length:var(--text-sheet-title)] leading-tight">申请注册</b>
            <small className="text-[length:var(--text-caption)] tracking-[0.14em] text-faint uppercase">{siteName} 控制台</small>
          </div>
        </div>

        {loadState === "loading" ? (
          <div className="flex items-center gap-2 py-6 text-[length:var(--text-section-title)] text-muted-foreground">
            <Loader2 animated={false} className="size-3.5 animate-spin" /> 正在确认注册入口…
          </div>
        ) : loadState === "disabled" ? (
          <div className="space-y-3">
            <p className="text-[length:var(--text-body)] text-ink-2">当前未开放自助注册。</p>
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">
              如需开通账号，请联系平台管理员发送邀请{supportEmail ? "或联系 " + supportEmail : ""}。
            </p>
            <Button asChild type="button" className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
              <Link to="/">返回登录</Link>
            </Button>
          </div>
        ) : loadState === "error" ? (
          <div className="space-y-3">
            <p className="text-[length:var(--text-body)] text-destructive">暂时无法确认注册入口状态。</p>
            <Button
              type="button"
              variant="outline"
              className="h-9 w-full rounded-ctl"
              onClick={() => {
                setLoadState("loading");
                setReloadKey((value) => value + 1);
              }}
            >
              重试
            </Button>
            <Link to="/" className="block text-center text-[length:var(--text-table)] text-muted-foreground underline">返回登录</Link>
          </div>
        ) : message ? (
          <div className="space-y-3" data-testid="register-success">
            <div className="flex items-start gap-2 text-[length:var(--text-body)] text-ok">
              <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
              <span>{message}</span>
            </div>
            {manualLink ? (
              <div className="space-y-2" data-testid="register-manual-link">
                <p className="text-[length:var(--text-section-title)] text-muted-foreground">
                  验证邮件暂时无法发送，请复制以下一次性验证链接完成账号设置。
                </p>
                <div className="flex items-center gap-2 rounded-ctl border border-border bg-white/80 px-3 py-2">
                  <span className="min-w-0 flex-1 break-all text-[length:var(--text-caption)] text-ink-2">{manualLink}</span>
                  <Button
                    type="button"
                    variant="outline"
                    className="h-7 shrink-0 rounded-ctl px-2 text-[length:var(--text-caption)]"
                    onClick={() => void copyManualLink()}
                  >
                    {copied ? <Check className="mr-1 size-3" /> : <Copy className="mr-1 size-3" />}
                    {copied ? "已复制" : "复制"}
                  </Button>
                </div>
              </div>
            ) : (
              <p className="text-[length:var(--text-section-title)] text-muted-foreground">
                {REGISTER_NEUTRAL_HINT}
              </p>
            )}
            <Button asChild type="button" className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
              <Link to="/">返回登录</Link>
            </Button>
          </div>
        ) : (
          <form onSubmit={submit} className="space-y-3">
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">
              使用企业邮箱提交注册申请，符合条件时系统会发送验证邮件。
            </p>
            <div>
              <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="register-email">邮箱</label>
              <div className="flex items-center gap-2 rounded-ctl border border-border bg-white/80 px-3 focus-within:ring-2 focus-within:ring-primary/20">
                <Mail className="size-3.5 shrink-0 text-faint" />
                <input
                  id="register-email"
                  type="text"
                  inputMode="email"
                  autoFocus
                  autoComplete="email"
                  value={email}
                  onChange={(event) => {
                    setEmail(event.target.value);
                    if (error) setError(null);
                  }}
                  className="h-9 flex-1 bg-transparent text-[length:var(--text-control)] outline-none placeholder:text-faint"
                  placeholder="例如 alice@example.com"
                />
              </div>
            </div>
            {error ? <div role="alert" className="text-[length:var(--text-table)] text-destructive">{error}</div> : null}
            <Button
              type="submit"
              disabled={busy || cooldown > 0 || !email.trim()}
              className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]"
            >
              {busy ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
              {busy ? "提交中…" : cooldown > 0 ? `请 ${cooldown} 秒后重试` : "提交注册申请"}
            </Button>
            <Link to="/" className="block text-center text-[length:var(--text-table)] text-muted-foreground underline">返回登录</Link>
          </form>
        )}
      </div>
    </div>
  );
}
