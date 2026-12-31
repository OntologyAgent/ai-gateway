import { useEffect, useState } from "react";
import { Check, Copy, FlaskConical } from "pulsoicon-react";
import { useNavigate } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { fetchSystemConfig } from "@/lib/changes";
import { setPlaygroundHandoffKey } from "@/lib/playgroundHandoff";

type CopyTarget = "secret" | "url";

/** 明文卡：签发成功后只出现这一次。明文由父页面拿着，关掉这张卡就清空；不进本地存储，也不进任何查询缓存。 */
export function OneTimeKeyCard({
  issued,
  onClose,
}: {
  issued: { secret: string; label: string } | null;
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const [copied, setCopied] = useState<CopyTarget | null>(null);
  const [gatewayUrl, setGatewayUrl] = useState<string | null>(null);

  useEffect(() => {
    setCopied(null);
  }, [issued]);

  useEffect(() => {
    if (!issued) return;
    let alive = true;
    fetchSystemConfig()
      .then((config) => {
        if (!alive) return;
        const url = (config.gateway_public_url || config.gateway_base_url || "").trim().replace(/\/+$/, "");
        setGatewayUrl(url || null);
      })
      .catch(() => {
        if (alive) setGatewayUrl(null);
      });
    return () => {
      alive = false;
    };
  }, [issued]);

  const copy = async (target: CopyTarget) => {
    if (!issued) return;
    const text = target === "secret" ? issued.secret : gatewayUrl;
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      setCopied(target);
    } catch {
      setCopied(null);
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
          {gatewayUrl ? (
            <div className="space-y-1.5">
              <div className="text-[length:var(--text-section-title)] text-muted-foreground">网关地址</div>
              <div className="flex items-center gap-2 rounded-ctl border border-border bg-muted/40 px-3.5 py-2.5">
                <code className="min-w-0 flex-1 font-mono text-[length:var(--text-body)] leading-relaxed text-ink-2 [overflow-wrap:anywhere]">
                  {gatewayUrl}
                </code>
                <Button variant="outline" className="h-7.5 shrink-0 px-2.5" onClick={() => void copy("url")}>
                  {copied === "url" ? <Check className="mr-1.5 size-3.5" /> : <Copy className="mr-1.5 size-3.5" />}
                  {copied === "url" ? "已复制" : "复制网关地址"}
                </Button>
              </div>
              <p className="text-[length:var(--text-table)] leading-relaxed text-faint">
                客户端 Base URL 填这个地址；OpenAI 兼容 SDK 在后面加 /v1。
              </p>
            </div>
          ) : null}
          <p className="text-[length:var(--text-table)] leading-relaxed text-warn">
            库里只存哈希。关掉这张卡之后，任何地方都拿不到明文；没保存只能到列表里把它吊销，再重新签发一把。
          </p>
        </div>
        <DialogFooter className="gap-2">
          <Button variant="outline" className="h-8.5" onClick={() => void copy("secret")}>
            {copied === "secret" ? <Check className="mr-1.5 size-3.5" /> : <Copy className="mr-1.5 size-3.5" />}
            {copied === "secret" ? "已复制" : "复制密钥"}
          </Button>
          <Button
            variant="outline"
            className="h-8.5"
            data-testid="playground-handoff"
            onClick={() => {
              if (!issued) return;
              setPlaygroundHandoffKey(issued.secret);
              navigate("/playground");
            }}
          >
            <FlaskConical className="mr-1.5 size-3.5" />
            带入 Playground
          </Button>
          <Button
            className="h-8.5 bg-primary"
            onClick={() => void copy("secret").then(onClose)}
          >
            复制并关闭
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
