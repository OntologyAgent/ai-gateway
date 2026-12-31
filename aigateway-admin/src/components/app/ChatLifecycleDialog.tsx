import { useEffect, useState } from "react";
import { Loader2 } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { reauthSubscriptionLifecycle } from "@/lib/auth";
import { runSubscriptionLifecycle } from "@/lib/subscriptions";

/** 对话里发起的订阅生命周期检查：先二次验证当前密码，再调用管理面检查接口。 */
export function ChatLifecycleDialog({
  open,
  onOpenChange,
  onDone,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onDone: (message: string) => void;
}) {
  const [password, setPassword] = useState("");
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setPassword("");
    setRunning(false);
    setError(null);
  }, [open]);

  const submit = async () => {
    if (!password || running) return;
    setRunning(true);
    setError(null);
    try {
      const auth = await reauthSubscriptionLifecycle(password);
      if (!auth.ok) {
        setError(auth.error);
        return;
      }
      const report = await runSubscriptionLifecycle(auth.token);
      setPassword("");
      onOpenChange(false);
      if (report.status === "busy") {
        onDone("已有一轮订阅检查正在执行，请稍后再试。");
      } else if (!report.ok) {
        onDone("订阅检查失败：" + (report.detail || report.status || "未知错误"));
      } else {
        onDone(
          "检查完成：检查 " + (report.checked ?? 0) + " 个订阅，续期 " + (report.renewed ?? 0)
          + " 个，失效 " + (report.invalidated ?? 0) + " 个，跳过 " + (report.skipped ?? 0)
          + " 个，失败 " + (report.failed ?? 0) + " 个。",
        );
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "订阅检查失败");
    } finally {
      setRunning(false);
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next && running) return;
        onOpenChange(next);
      }}
    >
      <DialogContent className="glass max-w-[440px] rounded-card border-border sm:max-w-[440px]">
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void submit();
          }}
          className="space-y-4"
        >
          <DialogHeader>
            <DialogTitle className="text-[length:var(--text-dialog-title)]">二次验证</DialogTitle>
            <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
              检查续费与失效可能续期订阅、停用接入方与线路并重载网关，需要输入当前账号密码再次验证。
            </DialogDescription>
          </DialogHeader>
          <div>
            <Label htmlFor="chat-lifecycle-password" className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground">
              当前密码
            </Label>
            <Input
              id="chat-lifecycle-password"
              data-testid="chat-lifecycle-password"
              type="password"
              autoComplete="current-password"
              autoFocus
              value={password}
              onChange={(event) => {
                setPassword(event.target.value);
                if (error) setError(null);
              }}
              placeholder="输入当前账号密码"
              className="h-9 rounded-ctl text-[length:var(--text-control)]"
            />
            <p className="mt-1.5 text-[length:var(--text-caption)] text-faint">
              验证凭证一次性使用，只对本次操作有效；页面不保存密码与凭证。
            </p>
          </div>
          {error ? (
            <div role="alert" className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">
              {error}
            </div>
          ) : null}
          <DialogFooter className="gap-2">
            <Button
              type="button"
              variant="outline"
              className="h-8.5"
              onClick={() => onOpenChange(false)}
              disabled={running}
            >
              取消
            </Button>
            <Button type="submit" data-testid="chat-lifecycle-submit" className="h-8.5 bg-primary" disabled={running || !password}>
              {running ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
              {running ? "检查中…" : "确认检查"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
