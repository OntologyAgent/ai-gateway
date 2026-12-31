import { useEffect, useState } from "react";
import { CheckCircle2, Loader2, LockKeyhole } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { acceptResetPassword, getResetPasswordInfo, type ResetInfo } from "@/lib/auth";

export function ResetPassword() {
  const params = new URLSearchParams(window.location.hash.replace(/^#/, ""));
  const token = params.get("token") ?? "";
  const [info, setInfo] = useState<ResetInfo | null>(null);
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);

  useEffect(() => {
    let alive = true;
    if (!token) {
      setInfo({ valid: false, reason: "invalid" });
      return;
    }
    getResetPasswordInfo(token).then((next) => alive && setInfo(next));
    return () => { alive = false; };
  }, [token]);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (busy || !password) return;
    if (password !== confirm) {
      setError("两次输入的密码不一致");
      return;
    }
    setBusy(true);
    setError(null);
    const result = await acceptResetPassword(token, password, confirm);
    setBusy(false);
    if (result.ok) setDone(true);
    else setError(result.error);
  }

  return (
    <div className="relative z-1 grid min-h-dvh place-items-center px-6">
      <div className="glass w-full max-w-[380px] rounded-card p-5">
        <div className="mb-4 flex items-center gap-2.5">
          <div className="grid size-9 place-items-center rounded-xl bg-primary text-[length:var(--text-section-title)] font-extrabold text-primary-foreground">AG</div>
          <div>
            <b className="block text-[length:var(--text-sheet-title)] leading-tight">重置密码</b>
            <small className="text-[length:var(--text-caption)] tracking-[0.14em] text-faint uppercase">AiGateway 控制台</small>
          </div>
        </div>

        {done ? (
          <div className="space-y-3">
            <div className="flex items-center gap-2 text-[length:var(--text-body)] text-ok">
              <CheckCircle2 className="size-4" /> 密码已重置，旧会话已全部退出
            </div>
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">现在可以使用新密码登录管理面。</p>
            <Button type="button" onClick={() => window.location.assign("/")} className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">去登录</Button>
          </div>
        ) : info === null ? (
          <p className="text-[length:var(--text-section-title)] text-muted-foreground">正在校验重置链接…</p>
        ) : !info.valid ? (
          <div className="space-y-2">
            <p className="text-[length:var(--text-body)] text-destructive">{info.reason === "expired" ? "重置链接已过期。" : info.reason === "used" ? "重置链接已使用。" : "重置链接无效。"}</p>
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">请回到登录页重新提交找回密码，或联系管理员。</p>
            <Button type="button" onClick={() => window.location.assign("/")} className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">返回登录</Button>
          </div>
        ) : (
          <form onSubmit={submit} className="space-y-3">
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">为账号 <b className="text-foreground">{info.login_name}</b> 设置新密码。</p>
            <div>
              <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="reset-password">新密码</label>
              <div className="flex items-center gap-2 rounded-ctl border border-border bg-white/80 px-3 focus-within:ring-2 focus-within:ring-primary/20">
                <LockKeyhole className="size-3.5 text-faint" />
                <input id="reset-password" type="password" autoFocus autoComplete="new-password" value={password} onChange={(e) => setPassword(e.target.value)} className="h-9 flex-1 bg-transparent text-[length:var(--text-control)] outline-none placeholder:text-faint" placeholder="至少 12 个字符" />
              </div>
            </div>
            <div>
              <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="reset-confirm">确认新密码</label>
              <input id="reset-confirm" type="password" autoComplete="new-password" value={confirm} onChange={(e) => setConfirm(e.target.value)} className="h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none focus:ring-2 focus:ring-primary/20" placeholder="再输入一次" />
            </div>
            {error ? <div className="text-[length:var(--text-table)] text-destructive">{error}</div> : null}
            <Button type="submit" disabled={busy || !password || !confirm} className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
              {busy ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
              {busy ? "设置中…" : "重置密码"}
            </Button>
          </form>
        )}
      </div>
    </div>
  );
}
