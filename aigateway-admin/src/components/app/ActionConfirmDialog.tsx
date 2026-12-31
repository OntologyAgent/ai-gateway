import { useEffect, useState, type ReactNode } from "react";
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
import type { ConfirmActionResult, ConfirmInfo } from "@/lib/confirm";

export type ActionConfirmDialogProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description?: string;
  /** 服务端统一三项投影；缺项时 confirmable=false，确认按钮禁用并展示 missing 原因。 */
  confirm: ConfirmInfo | null;
  loading?: boolean;
  previewError?: string | null;
  /** 敏感操作沿用既有二次验证：未输入当前密码时确认按钮禁用。 */
  reauth?: boolean;
  reauthHint?: string;
  password?: string;
  onPasswordChange?: (value: string) => void;
  /** 调用方额外收集的字段（如重置密码的新临时密码）。 */
  extra?: ReactNode;
  children?: ReactNode;
  confirmLabel?: string;
  runningLabel?: string;
  extraDisabled?: boolean;
  onConfirm: (password: string) => Promise<ConfirmActionResult | void> | ConfirmActionResult | void;
  onRetryReload?: () => Promise<ConfirmActionResult>;
};

function reloadFailedOf(result: ConfirmActionResult): boolean {
  return Boolean(result.reload && result.reload.called === true && result.reload.ok === false);
}

/**
 * 写操作共享确认卡（#235）：页面与 ChatUI 共用。
 * 展示「改了什么 / 影响哪些模型组 / 是否需要重载」，缺项禁确认，可带二次验证密码；
 * 取消只关闭不执行；重载失败时与「已落库」分开提示并提供重试重载，不需要重载的操作不出现重试入口。
 */
export function ActionConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  confirm,
  loading = false,
  previewError = null,
  reauth = false,
  reauthHint,
  password = "",
  onPasswordChange,
  extra,
  children,
  confirmLabel = "确认",
  runningLabel,
  extraDisabled = false,
  onConfirm,
  onRetryReload,
}: ActionConfirmDialogProps) {
  const [running, setRunning] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const [result, setResult] = useState<ConfirmActionResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [innerPassword, setInnerPassword] = useState("");

  useEffect(() => {
    if (!open) {
      setRunning(false);
      setRetrying(false);
      setResult(null);
      setError(null);
      setInnerPassword("");
    }
  }, [open]);

  const effectivePassword = onPasswordChange ? password : innerPassword;
  const changePassword = (value: string) => {
    if (onPasswordChange) onPasswordChange(value);
    else setInnerPassword(value);
  };

  const submit = async () => {
    if (running || !confirm?.confirmable) return;
    if (reauth && !effectivePassword) return;
    setRunning(true);
    setError(null);
    setResult(null);
    try {
      const returned = await onConfirm(effectivePassword);
      if (returned) setResult(returned);
    } catch (e) {
      setError(e instanceof Error ? e.message : "执行失败");
    } finally {
      setRunning(false);
    }
  };

  const retryReload = async () => {
    if (!onRetryReload || retrying) return;
    setRetrying(true);
    setError(null);
    try {
      const res = await onRetryReload();
      setResult(res);
    } catch (e) {
      setError(e instanceof Error ? e.message : "重载失败");
    } finally {
      setRetrying(false);
    }
  };

  const done = result?.ok === true;
  const reloadFailed = result ? reloadFailedOf(result) : false;
  const reloadOk = Boolean(result?.reload && result.reload.called === true && result.reload.ok === true);
  const blocked =
    running ||
    loading ||
    !confirm ||
    !confirm.confirmable ||
    (reauth && !effectivePassword) ||
    Boolean(extraDisabled);

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next && running) return;
        onOpenChange(next);
      }}
    >
      <DialogContent className="glass max-w-[560px] rounded-card border-border sm:max-w-[560px]">
        <DialogHeader>
          <DialogTitle className="text-[length:var(--text-dialog-title)]">{title}</DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            {description ?? "确认后才执行；落库仍走既有受控执行路径，取消不产生任何变化。"}
          </DialogDescription>
        </DialogHeader>

        <div className="max-h-[52vh] overflow-y-auto py-1">
          {loading ? (
            <div className="flex items-center gap-2 py-8 text-[length:var(--text-page-desc)] text-muted-foreground">
              <Loader2 animated={false} className="size-4 animate-spin" /> 正在生成确认信息…
            </div>
          ) : null}

          {!loading && previewError ? (
            <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">
              {previewError}
            </div>
          ) : null}

          {!loading && !previewError && !done ? (
            <div className="space-y-3">
              {running ? (
                <div className="flex items-center gap-2 py-2 text-[length:var(--text-page-desc)] text-muted-foreground">
                  <Loader2 animated={false} className="size-4 animate-spin" /> {runningLabel ?? "正在执行…"}
                </div>
              ) : null}
              {extra ? <div className="space-y-2">{extra}</div> : null}

              {reauth ? (
                <div className="space-y-1.5 rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2.5">
                  <Label htmlFor="action-confirm-password" className="text-[length:var(--text-table)] text-ink-2">
                    当前密码（敏感操作二次验证）
                  </Label>
                  <Input
                    id="action-confirm-password"
                    type="password"
                    autoComplete="current-password"
                    value={effectivePassword}
                    onChange={(e) => {
                      changePassword(e.target.value);
                      if (error) setError(null);
                    }}
                    placeholder="输入当前账号密码"
                    className="h-9 rounded-ctl text-[length:var(--text-control)]"
                  />
                  <p className="text-[length:var(--text-caption)] text-faint">
                    {reauthHint ?? "敏感操作执行前要再次验证当前账号；验证凭证一次性使用，页面不保存密码。"}
                  </p>
                </div>
              ) : null}

              {confirm ? (
                <div className="space-y-1 rounded-ctl border border-border bg-white/70 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
                  <div>
                    <span className="text-faint">改了什么：</span>
                    <span className={confirm.what ? "" : "text-warn"}>{confirm.what || "未生成"}</span>
                  </div>
                  <div>
                    <span className="text-faint">影响哪些模型组：</span>
                    <span className={confirm.model_groups ? "" : "text-warn"}>{confirm.model_groups || "未生成"}</span>
                  </div>
                  <div>
                    <span className="text-faint">是否需要重载：</span>
                    <span className={confirm.reload ? "" : "text-warn"}>{confirm.reload || "未生成"}</span>
                  </div>
                  {confirm.missing.length > 0 ? (
                    <ul className="space-y-0.5 text-[length:var(--text-caption)] text-warn">
                      {confirm.missing.map((reason) => (
                        <li key={reason}>{reason}</li>
                      ))}
                    </ul>
                  ) : null}
                  {confirm.confirmable ? null : (
                    <p className="text-[length:var(--text-caption)] text-warn">三项必须都有，缺一项不给确认按钮。</p>
                  )}
                </div>
              ) : null}

              {children}

              {result && !result.ok ? (
                <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">
                  {result.failure ?? result.message ?? "执行失败"}
                </div>
              ) : null}
              {error ? (
                <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">
                  {error}
                </div>
              ) : null}
            </div>
          ) : null}

          {done && result ? (
            <div className="space-y-2.5">
              <div className="rounded-ctl border border-ok/30 bg-ok/8 px-3 py-2 text-[length:var(--text-page-desc)] text-ok">
                {result.message ?? "已落库"}
              </div>
              {reloadOk ? (
                <div className="rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-page-desc)] text-ink-2">
                  网关已重载
                  {typeof result.reload?.endpoint_count === "number"
                    ? "，当前加载 " + result.reload.endpoint_count + " 个接入点"
                    : ""}
                  。
                </div>
              ) : null}
              {reloadFailed ? (
                <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">
                  已落库、未重载：{result.reload?.detail ?? "重载失败"}。网关仍在用旧快照。
                </div>
              ) : null}
              {result.warning ? (
                <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">
                  {result.warning}
                </div>
              ) : null}
              {error ? (
                <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-page-desc)] text-warn">
                  {error}
                </div>
              ) : null}
            </div>
          ) : null}
        </div>

        <DialogFooter className="gap-2">
          {done ? (
            <>
              {(reloadFailed || Boolean(result?.warning)) && onRetryReload ? (
                <Button variant="outline" className="h-8.5" onClick={() => void retryReload()} disabled={retrying}>
                  {retrying ? "重试中…" : result?.retryLabel ?? "重试重载"}
                </Button>
              ) : null}
              <Button className="h-8.5 bg-primary" onClick={() => onOpenChange(false)}>
                完成
              </Button>
            </>
          ) : (
            <>
              <Button
                variant="outline"
                className="h-8.5"
                onClick={() => onOpenChange(false)}
                disabled={running}
              >
                取消
              </Button>
              <Button
                className="h-8.5 bg-primary"
                disabled={blocked}
                onClick={() => void submit()}
              >
                {running ? (
                  <>
                    <Loader2 animated={false} className="mr-1.5 size-3.5 animate-spin" /> 执行中…
                  </>
                ) : (
                  confirmLabel
                )}
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
