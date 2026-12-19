import { useCallback, useEffect, useState } from "react";
import { Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useCan } from "@/lib/permissions";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { StatusBadge } from "@/components/app/StatusBadge";
import { SubjectFormSheet } from "@/components/app/SubjectFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { fetchSubjects, subjectKindText, type Subject } from "@/lib/subjects";
import { orgKindText } from "@/lib/organizations";
import { cn } from "@/lib/utils";

type Pending = { title: string; ops: Record<string, unknown>[] };

/** 读不了身份库时，把错误码翻成一句人话：[标题, 怎么办]。 */
const STORE_ERRORS: Record<string, [string, string]> = {
  keys_store_not_configured: [
    "管理面没有接身份库",
    "把 GATEWAY_KEYS_SQLITE_PATH 指向网关用的身份库，刷新后就能在这里维护主体。",
  ],
  keys_unreadable: ["身份库读不了", "检查文件在不在、管理面有没有读权限。"],
};

/** 主体管理：新建、改展示名、停用与恢复。写入走变更文档的 subject.upsert / subject.disable，落库在网关二进制里。 */
export function Subjects() {
  const can = useCan();
  const canWrite = can("identity.write");
  const [rows, setRows] = useState<Subject[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<Subject | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchSubjects()
      .then((payload) => {
        setRows(payload.subjects);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const enabledCount = rows.filter((row) => row.enabled).length;
  // 身份库没有展示名列时接口不带这个键
  const hasNameColumn = rows.length === 0 || rows.some((row) => row.name !== undefined);

  const openNew = () => {
    setEditing(null);
    setFormOpen(true);
  };

  const openEdit = (subject: Subject) => {
    setEditing(subject);
    setFormOpen(true);
  };

  const toggle = (subject: Subject) => {
    if (subject.enabled) {
      setPending({ title: "停用主体 " + subject.id, ops: [{ op: "subject.disable", id: subject.id }] });
      return;
    }
    // 恢复是整行替换：类型、所属组织、展示名都得原样带回，漏一个就会被清空或被拒
    setPending({
      title: "恢复主体 " + subject.id,
      ops: [
        {
          op: "subject.upsert",
          id: subject.id,
          kind: subject.kind,
          org_id: subject.org_id,
          enabled: true,
          ...(subject.name !== undefined ? { name: subject.name } : {}),
        },
      ],
    });
  };

  const storeError = error ? (STORE_ERRORS[error] ?? null) : null;

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">主体管理</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            主体是密钥的归属单位，分「人」和「Agent」两类，挂在组织下。停用一个主体，它名下的密钥立刻认证失败。
          </p>
        </div>
        {canWrite ? (
          <div className="ml-auto flex gap-2">
            <Button className="h-8.5 bg-primary" onClick={openNew} disabled={loading || error !== null}>
              <Plus className="mr-1.5 size-3.5" /> 新建主体
            </Button>
          </div>
        ) : null}
      </div>

      <div className="mb-4 flex items-center gap-4 text-[length:var(--text-table)] text-muted-foreground">
        <span>主体共 {loading ? "—" : rows.length} 个</span>
        <span className="text-ok">启用 {loading ? "—" : enabledCount}</span>
        <span className="text-faint">停用 {loading ? "—" : rows.length - enabledCount}</span>
      </div>

      <div className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="shrink-0 whitespace-nowrap text-[length:var(--text-section-title)] font-medium">主体</span>
          <span className="min-w-0 pl-4 text-right text-[length:var(--text-table)] leading-relaxed text-faint">
            {hasNameColumn
              ? "停用不删行；停用后名下密钥立即认证失败，不用重载。列表的「启用中」是现在能认证的把数，确认框的只看密钥自己"
              : "身份库还没有展示名列，补上后这里才会显示展示名"}
          </span>
        </div>

        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取身份库…" />
        ) : error ? (
          <TableState
            kind="error"
            title={storeError ? storeError[0] : "读取失败"}
            description={storeError ? storeError[1] : error}
            detail={error}
          />
        ) : rows.length === 0 ? (
          <TableState kind="empty" title="身份库里还没有主体。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">展示名 / 编号</TableHead>
                  <TableHead className="w-[72px]">类型</TableHead>
                  <TableHead>所属组织</TableHead>
                  <TableHead className="w-[140px] text-right">
                    密钥数（启用中/合计）
                  </TableHead>
                  <TableHead className="w-[92px]">状态</TableHead>
                  <TableHead className="w-[120px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((subject) => (
                  <TableRow key={subject.id} className="border-border/60 hover:bg-white/60">
                    <TableCell className="px-4.5 py-3">
                      {subject.name ? (
                        <>
                          <div className="text-[length:var(--text-page-desc)] text-ink-2">{subject.name}</div>
                          <div className="font-mono text-[length:var(--text-mono)] text-faint">{subject.id}</div>
                        </>
                      ) : (
                        <div className="font-mono text-[length:var(--text-page-desc)]">{subject.id}</div>
                      )}
                    </TableCell>
                    <TableCell className="py-3 text-[length:var(--text-page-desc)] text-ink-2">{subjectKindText(subject.kind)}</TableCell>
                    <TableCell className="py-3">
                      {subject.org_name ? <div className="text-[length:var(--text-page-desc)] text-ink-2">{subject.org_name}</div> : null}
                      <div className={cn("font-mono", subject.org_name ? "text-[length:var(--text-mono)] text-faint" : "text-[length:var(--text-section-title)] text-muted-foreground")}>
                        {subject.org_id}
                        <span className={cn("ml-1.5 font-sans", subject.org_kind === null ? "text-warn" : "text-faint")}>
                          {subject.org_kind === null ? "找不到这个组织" : orgKindText(subject.org_kind)}
                        </span>
                      </div>
                    </TableCell>
                    <TableCell className="pr-4.5 text-right font-mono text-[length:var(--text-page-desc)] tabular-nums">
                      <span className="text-ok">{subject.enabled_key_count}</span>
                      <span className="text-faint"> / {subject.key_count}</span>
                    </TableCell>
                    <TableCell>
                      <StatusBadge tone={subject.enabled ? "ok" : "off"} />
                    </TableCell>
                    <TableCell className="pr-4.5 text-right">
                      {canWrite ? (
                        <>
                          <Button
                            variant="ghost"
                            className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                            onClick={() => openEdit(subject)}
                          >
                            编辑
                          </Button>
                          <Button
                            variant="ghost"
                            className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-warn"
                            onClick={() => toggle(subject)}
                          >
                            {subject.enabled ? "停用" : "恢复"}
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

      <SubjectFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        subject={editing}
        hasNameColumn={hasNameColumn}
        onSubmit={(ops) => {
          const title = editing ? "编辑主体 " + editing.id : "新建主体 " + String(ops[0]?.id ?? "");
          setFormOpen(false);
          setPending({ title, ops });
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
