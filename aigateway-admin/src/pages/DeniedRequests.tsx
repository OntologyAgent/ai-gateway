import { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { DENY_REASON_LABEL, fetchDeniedRequests, type DeniedRow } from "@/lib/v12";

export function DeniedRequests() {
  const [status, setStatus] = useState("all");
  const [rows, setRows] = useState<DeniedRow[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    fetchDeniedRequests(status === "all" ? null : Number(status))
      .then((res) => { setRows(res.rejected); setError(null); })
      .catch((e: Error) => setError(e.message));
  }, [status]);
  useEffect(() => { load(); }, [load]);

  return (
    <>
      <div className="mb-5 flex items-start justify-between gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">被拒请求</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">401、413、415 与配额 429 的轻量记录：来源地址、拒绝原因与脱敏密钥前缀；不含请求体与明文密钥。</p>
        </div>
        <div className="flex items-center gap-2">
          <Select value={status} onValueChange={setStatus}>
            <SelectTrigger id="denied-status" className="w-[140px]"><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="all">全部状态码</SelectItem>
              <SelectItem value="401">401 未授权</SelectItem>
              <SelectItem value="413">413 请求体过大</SelectItem>
              <SelectItem value="415">415 编码不支持</SelectItem>
              <SelectItem value="429">429 配额 / 限流</SelectItem>
            </SelectContent>
          </Select>
          <Button variant="outline" className="h-8.5" onClick={load}>刷新</Button>
        </div>
      </div>
      {error ? <p className="mb-2 text-destructive">{error}</p> : null}
      <div className="rounded-card border border-border bg-white/70">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead className="px-4.5">时间</TableHead>
              <TableHead>状态码</TableHead>
              <TableHead>原因</TableHead>
              <TableHead>路径</TableHead>
              <TableHead>密钥前缀</TableHead>
              <TableHead>来源地址</TableHead>
              <TableHead>客户端</TableHead>
              <TableHead>明细</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {(rows ?? []).map((row) => (
              <TableRow key={row.id}>
                <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{row.ts}</TableCell>
                <TableCell className="font-mono">{row.status_code}</TableCell>
                <TableCell className="text-[length:var(--text-table)]">{DENY_REASON_LABEL[row.reason] ?? row.reason}</TableCell>
                <TableCell className="font-mono text-[length:var(--text-table)]">{row.path}</TableCell>
                <TableCell className="font-mono text-[length:var(--text-table)]">{row.key_prefix || "—"}</TableCell>
                <TableCell className="font-mono text-[length:var(--text-table)]">{row.source_ip || "—"}</TableCell>
                <TableCell className="max-w-[180px] truncate text-[length:var(--text-table)]">{row.client_id || "—"}</TableCell>
                <TableCell className="text-[length:var(--text-table)]">{row.detail || "—"}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
        {!rows ? <TableState kind="loading" /> : rows.length === 0 ? <TableState kind="empty" title="没有被拒请求记录" /> : null}
      </div>
    </>
  );
}
