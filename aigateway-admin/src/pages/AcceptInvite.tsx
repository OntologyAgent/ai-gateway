import { useEffect, useState } from "react";
import { CheckCircle2, Loader2, LockKeyhole } from "lucide-react";
import { Button } from "@/components/ui/button";
import { acceptInvite, getInviteInfo, type InviteInfo } from "@/lib/auth";

export function AcceptInvite() {
  const params = new URLSearchParams(window.location.hash.replace(/^#/, ""));
  const token = params.get("token") ?? "";
  const [info, setInfo] = useState<InviteInfo | null>(null);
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
    getInviteInfo(token).then((next) => alive && setInfo(next));
    return () => {
      alive = false;
    };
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
    const result = await acceptInvite(token, password);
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
            <b className="block text-[length:var(--text-sheet-title)] leading-tight">激活账号</b>
            <small className="text-[length:var(--text-caption)] tracking-[0.14em] text-faint uppercase">AiGateway 控制台</small>
          </div>
        </div>

        {done ? (
          <div className="space-y-3">
            <div className="flex items-center gap-2 text-[length:var(--text-body)] text-[#1e6b45]">
              <CheckCircle2 className="size-4" /> 密码已设置，账号已激活
            </div>
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">现在可以关闭此页，使用登录名和刚才设置的密码登录管理面。</p>
            <Button type="button" onClick={() => window.location.assign("/")} className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
              去登录
            </Button>
          </div>
        ) : info === null ? (
          <p className="text-[length:var(--text-section-title)] text-muted-foreground">正在校验邀请链接…</p>
        ) : !info.valid ? (
          <div className="space-y-2">
            <p className="text-[length:var(--text-body)] text-[#c0392b]">邀请链接无效、已过期或已使用。</p>
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">请联系平台超管重新发送邀请链接。</p>
          </div>
        ) : (
          <form onSubmit={submit} className="space-y-3">
            <p className="text-[length:var(--text-section-title)] text-muted-foreground">
              为账号 <b className="text-foreground">{info.login_name}</b> 设置登录密码。
            </p>
            <div>
              <label className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground" htmlFor="invite-password">新密码</label>
              <div className="flex items-center gap-2 rounded-ctl border border-border bg-white/80 px-3 focus-within:ring-2 focus-within:ring-primary/20">
                <LockKeyhole className="size-3.5 text-faint" />
                <input
                  id="invite-password"
                  type="password"
                  autoFocus
                  autoComplete="new-password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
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
                onChange={(e) => setConfirm(e.target.value)}
                className="h-9 w-full rounded-ctl border border-border bg-white/80 px-3 text-[length:var(--text-control)] outline-none focus:ring-2 focus:ring-primary/20"
                placeholder="再输入一次"
              />
            </div>
            {error ? <div className="text-[length:var(--text-table)] text-[#c0392b]">{error}</div> : null}
            <Button type="submit" disabled={busy || !password || !confirm} className="h-9 w-full rounded-ctl bg-primary text-[length:var(--text-page-desc)]">
              {busy ? <Loader2 className="size-3.5 animate-spin" /> : null}
              {busy ? "设置中…" : "设置密码并激活"}
            </Button>
          </form>
        )}
      </div>
    </div>
  );
}
