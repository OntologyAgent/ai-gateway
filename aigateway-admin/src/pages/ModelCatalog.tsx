import { useEffect, useState } from "react";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import {
  catalogPriceText,
  catalogStatusText,
  catalogTokenText,
  fetchCatalogModels,
  type CatalogPayload,
} from "@/lib/catalog";

/** 门户只读模型目录（M10.5）：只展示发布给当前组织的模型与上下文能力，不显示成本价与路由细节。 */
export function ModelCatalog() {
  const [data, setData] = useState<CatalogPayload | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    fetchCatalogModels()
      .then((payload) => {
        if (!alive) return;
        setData(payload);
        setError(null);
      })
      .catch((e: Error) => {
        if (alive) setError(e.message);
      });
    return () => {
      alive = false;
    };
  }, []);

  return (
    <>
      <div className="mb-5.5">
        <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">模型目录</h1>
        <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
          对外发布的模型与上下文能力；只显示发布给当前组织的模型，不显示成本价、加价规则、接入点与路由；对外单价暂未公开。
        </p>
      </div>
      <div className="glass overflow-hidden rounded-card" data-testid="catalog-models">
        {error ? (
          <TableState kind="error" title={error} />
        ) : !data ? (
          <TableState kind="loading" title="读取中…" />
        ) : data.models.length === 0 ? (
          <TableState kind="empty" title="暂无已发布的模型。" />
        ) : (
          <Table>
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="h-10 px-4.5">模型</TableHead>
                <TableHead>说明</TableHead>
                <TableHead className="w-[120px] text-right">上下文长度</TableHead>
                <TableHead className="w-[120px] text-right">输出上限</TableHead>
                <TableHead className="w-[90px]">状态</TableHead>
                <TableHead className="w-[110px] pr-4.5">对外单价</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.models.map((model) => (
                <TableRow key={model.id} className="border-border/60 hover:bg-white/60">
                  <TableCell className="px-4.5 py-2.5">
                    <div className="font-mono text-[length:var(--text-mono)] text-ink-2">{model.id}</div>
                    {model.display_name && model.display_name !== model.id ? (
                      <div className="text-[length:var(--text-caption)] text-faint">{model.display_name}</div>
                    ) : null}
                  </TableCell>
                  <TableCell className="text-[length:var(--text-table)] text-muted-foreground">{model.description || "—"}</TableCell>
                  <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{catalogTokenText(model.default_context_window)}</TableCell>
                  <TableCell className="py-2.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{catalogTokenText(model.default_max_output_tokens)}</TableCell>
                  <TableCell className="text-[length:var(--text-table)]">{catalogStatusText(model.status)}</TableCell>
                  <TableCell className="pr-4.5 text-[length:var(--text-table)] text-muted-foreground">{catalogPriceText(model.public_price)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
        <div className="border-t border-border/60 px-4.5 py-2 text-[length:var(--text-table)] text-faint">
          {data?.pricing_note ?? "当前未定义对外公开价格口径，不暴露成本价；public_price 暂为 null。"}
        </div>
      </div>
    </>
  );
}
