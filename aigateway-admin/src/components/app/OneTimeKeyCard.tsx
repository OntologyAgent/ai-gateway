import { useEffect, useState } from "react";
import { Check, Copy } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";

/** 明文卡：签发成功后只出现这一次。明文由父页面拿着，关掉这张卡就清空；不进本地存储，也不进任何查询缓存。 */
export function OneTimeKeyCard({
  issued,
  onClose,
}: {
  issued: { secret: string; label: string } | null;
  onClose: () => void;
}) {
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    setCopied(false);
  }, [issued]);

  const copy = async () => {
    if (!issued) return;
    try {
      await navigator.clipboard.writeText(issued.secret);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  };

  return (
    <Dialog
      open={issued !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent className="glass max-w-[560px] rounded-card border-border sm:max-w-[560px]">
        <DialogHeader>
          <DialogTitle className="text-[length:var(--text-dialog-title)]">密钥已签发</DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            {issued?.label ?? ""}。明文只显示这一次，关掉就找不回。
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-2.5 py-1">
          <div className="break-all rounded-ctl border border-dashed border-primary/50 bg-primary/5 px-3.5 py-3 font-mono text-[length:var(--text-body)] leading-relaxed text-ink-2">
            {issued?.secret}
          </div>
          <p className="text-[length:var(--text-section-title)] leading-relaxed text-ink-2">
            填进客户端的 Authorization: Bearer 后面（或 x-api-key）。立刻可用，不需要重载网关。
          </p>
          <p className="text-[length:var(--text-table)] leading-relaxed text-warn">
            库里只存哈希。关掉这张卡之后，任何地方都拿不到明文；没保存只能到列表里把它吊销，再重新签发一把。
          </p>
        </div>
        <DialogFooter className="gap-2">
          <Button variant="outline" className="h-8.5" onClick={() => void copy()}>
            {copied ? <Check className="mr-1.5 size-3.5" /> : <Copy className="mr-1.5 size-3.5" />}
            {copied ? "已复制" : "复制"}
          </Button>
          <Button
            className="h-8.5 bg-primary"
            onClick={() => void copy().then(onClose)}
          >
            复制并关闭
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
