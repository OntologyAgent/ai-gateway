import { useEffect, useState } from "react";
import { Loader2 } from "lucide-react";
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
import { Label } from "@/components/ui/label";
import {
  exportFile,
  reauthExport,
  triggerDownload,
  type ExportDownload,
  type ExportRequest,
} from "@/lib/settlements";

/** 导出 / 下载结算单前的二次验证：当前密码换取一次性导出凭证并触发浏览器下载。 */
export function ExportReauthDialog({
  open,
  onOpenChange,
  request,
  title,
  description,
  onDone,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  request: ExportRequest | null;
  title: string;
  description: string;
  onDone?: (download: ExportDownload) => void;
}) {
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setPassword("");
    setBusy(false);
    setError(null);
  }, [open]);

  const confirm = async () => {
    if (!request) return;
    if (!password) {
      setError("请输入当前账号密码再次验证。");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const issued = await reauthExport({ ...request, password });
      const download = await exportFile(request, issued.reauth_token);
      triggerDownload(download);
      onDone?.(download);
      onOpenChange(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "导出失败");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="glass max-w-[480px] rounded-card border-border sm:max-w-[480px]">
        <DialogHeader>
          <DialogTitle className="text-[length:var(--text-dialog-title)]">{title}</DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            {description}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-1.5 py-1">
          <Label htmlFor="export-reauth-password" className="text-[length:var(--text-table)] text-ink-2">
            当前密码（导出二次验证）
          </Label>
          <Input
            id="export-reauth-password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => {
              setPassword(e.target.value);
              if (error) setError(null);
            }}
            placeholder="输入当前账号密码"
            className="h-9 rounded-ctl text-[length:var(--text-control)]"
          />
          <p className="text-[length:var(--text-caption)] text-faint">
            导出会写入留痕（操作人、行数、SHA-256 与签名）；验证凭证一次性使用，页面不保存密码。
          </p>
          {error ? (
            <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">{error}</div>
          ) : null}
        </div>
        <DialogFooter className="gap-2">
          <Button variant="outline" className="h-8.5" onClick={() => onOpenChange(false)} disabled={busy}>
            取消
          </Button>
          <Button className="h-8.5 bg-primary" onClick={() => void confirm()} disabled={busy}>
            {busy ? <Loader2 className="mr-1.5 size-3.5 animate-spin" /> : null}
            验证并导出
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
