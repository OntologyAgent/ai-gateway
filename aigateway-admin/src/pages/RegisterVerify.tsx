import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { CheckCircle2, Loader2, LockKeyhole } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { acceptRegistration, getRegisterVerifyInfo, type RegisterVerifyInfo } from "@/lib/auth";
import { provisioningText, registerInvalidReasonText, tokenFromHash } from "@/lib/onboarding";

type DoneState = { provisioning: string };

export function RegisterVerify() {
  const token = tokenFromHash(window.location.hash);
  const [info, setInfo] = useState<RegisterVerifyInfo | null>(() =>
    token ? null : { valid: false, reason: "invalid" },
  );
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<DoneState | null>(null);
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    let alive = true;
    if (!token) return;
    getRegisterVerifyInfo(token).then((next) => {
      if (alive) setInfo(next);
    });
    return () => {
      alive = false;
    };
  }, [token, reloadKey]);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (busy || !info?.valid) return;
    if (password.length < 12) {
      setError("密码至少 12 个字符");
      return;
    }
    if (password !== confirm) {
      setError("两次输入的密码不一致");
      return;
    }
    setBusy(true);
    setError(null);
    const result = await acceptRegistration(token, password, displayName.trim());
    setBusy(false);
    if (result.ok) {
      setDone({ provisioning: result.provisioning });
    } else {
      setError(result.error);
    }
  }

  const title = done
    ? done.provisioning === "applied"
      ? "账号已激活"
      : done.provisioning === "failed"
        ? "账号已激活，但默认开通失败"
        : "账号已激活，默认开通处理中"
    : "";

  return (
    <div className="relative z-1 grid min-h-dvh place-items-center px-6">
      <div className="glass w-full max-w-[400px] rounded-card p-5">
        <div className="mb-4 flex items-center gap-2.5">
          <div className="grid size-9 place-items-center rounded-xl bg-primary text-[length:var(--text-section-title)] font-extrabold text-primary-foreground">AG</div>
          <div>
            <b className="block text-[length:var(--text-sheet-title)] leading-tight">激活账号</b>
            <small className="text-[length:var(--text-caption)] tracking-[0.14em] text-faint uppercase">
              {info?.site_name?.trim() || "AiGateway 控制台"}
            </small>
          </div>
        </div>

        {done ? (
          <div className="space-y-3" data-testid="register-verify-done">
            <div className="flex items-start gap-2 text-[length:var(--text-body)] text-ok">
              <CheckCircle2 className="mt-0.5 size-4 shrink-0" />
              <span>{title}</span>
            </div>
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">
              {done.provisioning === "applied"
                ? "现在可以使用该邮箱和刚才设置的密码登录管理面。"
                : done.provisioning === "failed"
                  ? "账号已激活，但默认开通失败（" + provisioningText(done.provisioning) + "），请联系平台管理员重试开通任务。"
                  : "账号已创建，默认组织 / 团队 / 模型的开通仍在处理中（" + provisioningText(done.provisioning) + "），请稍后登录或联系管理员。"}
            </p>
            <Button asChild type="button" className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
              <Link to="/">去登录</Link>
            </Button>
          </div>
        ) : info === null ? (
          <p className="text-[length:var(--text-section-title)] text-muted-foreground">正在校验验证链接…</p>
        ) : !info.valid ? (
          <div className="space-y-3">
            <p className="text-[length:var(--text-body)] text-destructive">{registerInvalidReasonText(info.reason)}</p>
            {info.reason === "unavailable" ? (
              <Button
                type="button"
                className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]"
                onClick={() => {
                  setInfo(null);
                  setReloadKey((value) => value + 1);
                }}
              >
                重试
              </Button>
            ) : null}
            <div className="flex gap-2">
              {info.reason === "unavailable" ? null : (
                <Button asChild type="button" className="h-9 flex-1 rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
                  <Link to="/register">重新申请注册</Link>
                </Button>
              )}
              <Button asChild type="button" variant="outline" className="h-9 flex-1 rounded-ctl">
                <Link to="/">返回登录</Link>
              </Button>
            </div>
          </div>
        ) : (
          <form onSubmit={submit} className="space-y-3">
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">
              为邮箱 <b className="break-all text-foreground">{info.email}</b> 设置登录密码。
            </p>
            <div>
              <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="register-verify-password">设置密码</label>
              <div className="flex items-center gap-2 rounded-ctl border border-border bg-white/80 px-3 focus-within:ring-2 focus-within:ring-primary/20">
                <LockKeyhole className="size-3.5 shrink-0 text-faint" />
                <input
                  id="register-verify-password"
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
              <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="register-verify-confirm">确认密码</label>
              <input
                id="register-verify-confirm"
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
            <div>
              <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="register-verify-display-name">显示名称（可选）</label>
              <input
                id="register-verify-display-name"
                type="text"
                autoComplete="name"
                value={displayName}
                onChange={(event) => setDisplayName(event.target.value)}
                className="h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none focus:ring-2 focus:ring-primary/20"
                placeholder="留空则使用邮箱前缀"
              />
            </div>
            {error ? <div role="alert" className="text-[length:var(--text-table)] text-destructive">{error}</div> : null}
            <Button
              type="submit"
              disabled={busy || !password || !confirm}
              className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]"
            >
              {busy ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
              {busy ? "激活中…" : "设置密码并激活"}
            </Button>
          </form>
        )}
      </div>
    </div>
  );
}
