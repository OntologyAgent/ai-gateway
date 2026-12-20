import { useCallback, useEffect, useState } from "react";
import { Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useCan } from "@/lib/permissions";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { StatusBadge } from "@/components/app/StatusBadge";
import { DictionaryFormSheet } from "@/components/app/DictionaryFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import {
  DICTIONARY_KINDS,
  dictionaryKindText,
  fetchDictionary,
  type DictionaryEntry,
  type DictionaryKind,
} from "@/lib/dictionary";

type Pending = { title: string; ops: Record<string, unknown>[] };

/** 读不了身份库时，把错误码翻成一句人话：[标题, 怎么办]。 */
const STORE_ERRORS: Record<string, [string, string]> = {
  keys_store_not_configured: [
    "管理面没有接身份库",
    "把 GATEWAY_KEYS_SQLITE_PATH 指向网关用的身份库，刷新后就能在这里维护归属字典。",
  ],
  keys_unreadable: ["身份库读不了", "检查文件在不在、管理面有没有读权限。"],
};

const NOT_READY: [string, string] = [
  "身份库还没有归属字典表",
  "运行 admin migrate --keys <身份库路径> 补齐 dictionary_entries 与成本中心列后再刷新；补齐前旧库行为照常。",
];

/** 归属字典（M1.4）：应用 / 工具两类条目维护（项目已迁到项目管理）。写入走 dictionary.upsert / dictionary.disable。 */
export function Dictionary() {
  const can = useCan();
  const canWrite = can("identity.write");
  const [activeKind, setActiveKind] = useState<DictionaryKind>("application");
  const [rows, setRows] = useState<DictionaryEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<DictionaryEntry | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchDictionary()
      .then((payload) => {
        setRows(payload.entries);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const visible = rows.filter((row) => row.kind === activeKind);
  const countOf = (kind: DictionaryKind) => rows.filter((row) => row.kind === kind).length;
  const enabledCount = visible.filter((row) => row.enabled).length;
  const notReady = error === "dictionary_not_ready" || Boolean(error && error.includes("归属字典表"));

  const openNew = () => {
    setEditing(null);
    setFormOpen(true);
  };

  const openEdit = (entry: DictionaryEntry) => {
    setEditing(entry);
    setFormOpen(true);
  };

  const toggle = (entry: DictionaryEntry) => {
    if (entry.enabled) {
      setPending({
        title: "停用" + dictionaryKindText(entry.kind) + " " + entry.id,
        ops: [{ op: "dictionary.disable", kind: entry.kind, id: entry.id }],
      });
      return;
    }
    // 启用是整行替换：名称要原样带回，漏了会被清空
    setPending({
      title: "启用" + dictionaryKindText(entry.kind) + " " + entry.id,
      ops: [
        {
          op: "dictionary.upsert",
          kind: entry.kind,
          id: entry.id,
          enabled: true,
          ...(entry.name ? { name: entry.name } : {}),
        },
      ],
    });
  };

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">归属字典</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            应用、工具两类归属条目：可改名、可停用，不物理删除。新密钥的默认应用 / 工具必须引用这里启用的条目；停用不会让已签发密钥失效。
          </p>
        </div>
        {canWrite ? (
          <div className="ml-auto flex gap-2">
            <Button className="h-8.5 bg-primary" onClick={openNew} disabled={loading || error !== null}>
              <Plus className="mr-1.5 size-3.5" /> 新建{dictionaryKindText(activeKind)}
            </Button>
          </div>
        ) : null}
      </div>

      <div className="mb-4 flex flex-wrap items-center gap-2">
        {DICTIONARY_KINDS.map((kind) => (
          <button
            key={kind}
            type="button"
            data-testid={"dict-tab-" + kind}
            onClick={() => setActiveKind(kind)}
            className={
              "rounded-ctl border px-3 py-1.5 text-[length:var(--text-section-title)] transition-colors " +
              (activeKind === kind
                ? "border-primary/40 bg-primary/10 text-primary"
                : "border-border bg-white/50 text-muted-foreground hover:bg-white/80")
            }
          >
            {dictionaryKindText(kind)}
            <span className="ml-1.5 font-mono text-[length:var(--text-caption)] tabular-nums">{loading ? "—" : countOf(kind)}</span>
          </button>
        ))}
        <span className="ml-auto text-[length:var(--text-table)] text-muted-foreground">
          {dictionaryKindText(activeKind)}共 {loading ? "—" : visible.length} 条
          <span className="ml-3 text-ok">启用 {loading ? "—" : enabledCount}</span>
          <span className="ml-3 text-faint">停用 {loading ? "—" : visible.length - enabledCount}</span>
        </span>
      </div>

      <div className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">{dictionaryKindText(activeKind)}条目</span>
          <span className="text-[length:var(--text-table)] text-faint">停用不删行；默认密钥数按密钥默认归属统计</span>
        </div>

        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取身份库…" />
        ) : error ? (
          (() => {
            const mapped = notReady ? NOT_READY : (STORE_ERRORS[error] ?? null);
            return (
              <TableState
                kind="error"
                title={mapped ? mapped[0] : "读取失败"}
                description={mapped ? mapped[1] : error}
                detail={error}
              />
            );
          })()
        ) : visible.length === 0 ? (
          <TableState kind="empty" title={`身份库里还没有${dictionaryKindText(activeKind)}条目。`} />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">编号</TableHead>
                  <TableHead>名称</TableHead>
                  <TableHead className="w-[120px] text-right">默认密钥数</TableHead>
                  <TableHead className="w-[92px]">状态</TableHead>
                  <TableHead className="w-[120px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {visible.map((entry) => (
                  <TableRow key={entry.kind + "/" + entry.id} className="border-border/60 hover:bg-white/60">
                    <TableCell className="px-4.5 py-3 font-mono text-[length:var(--text-page-desc)]">{entry.id}</TableCell>
                    <TableCell className="text-[length:var(--text-page-desc)] text-ink-2">{entry.name || "—"}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-page-desc)] tabular-nums">{entry.default_key_count}</TableCell>
                    <TableCell>
                      <StatusBadge tone={entry.enabled ? "ok" : "off"} />
                    </TableCell>
                    <TableCell className="pr-4.5 text-right">
                      {canWrite ? (
                        <>
                          <Button
                            variant="ghost"
                            className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                            onClick={() => openEdit(entry)}
                          >
                            编辑
                          </Button>
                          <Button
                            variant="ghost"
                            className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-warn"
                            onClick={() => toggle(entry)}
                          >
                            {entry.enabled ? "停用" : "启用"}
                          </Button>
                        </>
                      ) : null}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      <DictionaryFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        kind={activeKind}
        entry={editing}
        onSubmit={(ops) => {
          const title = (editing ? "编辑" : "新建") + dictionaryKindText(activeKind) + " " + (editing?.id ?? "");
          setFormOpen(false);
          setPending({ title: title.trim(), ops });
        }}
      />

      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => {
          if (!open) setPending(null);
        }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={load}
      />
    </>
  );
}
