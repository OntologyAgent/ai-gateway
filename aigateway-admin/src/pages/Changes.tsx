import { Fragment, useEffect, useState } from "react";
import { ChevronDown, ChevronRight, RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { fetchChanges, type ChangeDiffEntry, type ChangeRecord, type OrgDeleteSnapshot } from "@/lib/changes";
import { changedFields, fieldLabel, formatValue, operationLabel } from "@/components/app/changeFormat";
import { cn } from "@/lib/utils";

/** 审计分类（M9.1）。前五类对应五类管理操作，重载是它自己的一类。 */
const CATEGORY: Record<string, string> = {
  config: "配置",
  key: "密钥",
  quota: "配额",
  price: "价格",
  permission: "权限",
  reload: "重载",
};
/** 与管理面的 CHANGE_IMPACT_WINDOW_DAYS 默认值一致，只用于文案。 */
const IMPACT_WINDOW_DAYS = 30;
/** M9.10：分类筛选；permission 来自管理库账号审计（admin_auth_events），其余来自登记库变更审计。 */
const CATEGORY_TABS: Array<[string, string]> = [
  ["all", "全部"],
  ["config", "配置"],
  ["key", "密钥"],
  ["permission", "权限"],
  ["reload", "重载"],
  ["price", "价格"],
  ["quota", "配额"],
];

function SourceTag({ source }: { source: string | undefined }) {
  const permission = source === "admin_auth_events";
  const pricing = source === "pricing_changes";
  const tracking = source === "tracking_changes";
  return (
    <span
      className={cn(
        "inline-flex rounded-chip border px-1.5 py-0.5 text-[length:var(--text-caption)] whitespace-nowrap",
        permission
          ? "border-primary/25 bg-primary/8 text-primary"
          : pricing
            ? "border-warn/25 bg-warn/10 text-warn"
            : tracking
              ? "border-ok/25 bg-ok/10 text-ok"
              : "border-border/60 bg-white/60 text-faint",
      )}
    >
      {permission ? "账号与权限审计" : pricing ? "管理库计价审计" : tracking ? "上游跟踪审计" : "登记库变更审计"}
    </span>
  );
}

/** M15.11：上游跟踪生命周期事件的结果标签；未知事件回落通用结果。 */
const TRACKING_RESULT: Record<string, { label: string; tone: string; dot: string }> = {
  discovered: { label: "已发现", tone: "text-primary", dot: "bg-primary" },
  merged: { label: "已合并", tone: "text-primary", dot: "bg-primary" },
  edited: { label: "已编辑", tone: "text-primary", dot: "bg-primary" },
  applying: { label: "确认中", tone: "text-warn", dot: "bg-warn" },
  applied: { label: "已生效", tone: "text-ok", dot: "bg-ok" },
  apply_failed: { label: "生效失败", tone: "text-destructive", dot: "bg-destructive" },
  ignored: { label: "已忽略", tone: "text-faint", dot: "bg-foreground/40" },
  rejected: { label: "已驳回", tone: "text-warn", dot: "bg-warn" },
};

function trackingEventOf(row: ChangeRecord): string {
  if (row.event) return row.event;
  const firstOp = row.ops?.[0]?.op;
  if (typeof firstOp === "string" && firstOp.startsWith("tracking.")) return firstOp.slice("tracking.".length);
  return "";
}

function when(ts: string): string {
  const date = new Date(ts);
  if (Number.isNaN(date.getTime())) return ts;
  return date.toLocaleString("zh-CN", { hour12: false });
}

function opChip(op: Record<string, unknown>): string {
  const kind = typeof op.op === "string" ? op.op : "op";
  const id = typeof op.id === "string" ? op.id : "";
  return operationLabel(kind) + " " + id;
}

function CategoryTag({ category }: { category: string | undefined }) {
  const reload = category === "reload";
  return (
    <span
      className={cn(
        "inline-flex rounded-chip border px-1.5 py-0.5 text-[length:var(--text-caption)] whitespace-nowrap",
        reload ? "border-primary/25 bg-primary/8 text-primary" : "border-border/70 bg-white/70 text-ink-2",
      )}
    >
      {CATEGORY[category ?? "config"] ?? category}
    </span>
  );
}

/** applied / failed / rejected / pending 四种结果分清：重载失败不是「被拒绝」；
 * pending 是改身份库时占了位、还没写完（进程中途挂了），用同一份内容重新提交会接着写完。 */
function ResultLabel({ row }: { row: ChangeRecord }) {
  if (row.source === "tracking_changes") {
    const meta = TRACKING_RESULT[trackingEventOf(row)];
    if (meta) {
      return (
        <span className={cn("inline-flex items-center gap-1.5 text-[length:var(--text-table)] whitespace-nowrap", meta.tone)}>
          <span className={cn("size-1.5 rounded-full", meta.dot)} />
          {meta.label}
        </span>
      );
    }
  }
  if (row.result === "applied") {
    return (
      <span className="inline-flex items-center gap-1.5 text-[length:var(--text-table)] whitespace-nowrap text-ok">
        <span className="size-1.5 rounded-full bg-ok" />
        已应用
      </span>
    );
  }
  if (row.result === "failed") {
    return (
      <span className="inline-flex items-center gap-1.5 text-[length:var(--text-table)] whitespace-nowrap text-destructive">
        <span className="size-1.5 rounded-full bg-destructive" />
        {row.category === "reload" ? "重载失败" : "失败"}
      </span>
    );
  }
  if (row.result === "pending") {
    return (
      <span
        className="inline-flex items-center gap-1.5 text-[length:var(--text-table)] whitespace-nowrap text-warn"
        title="改身份库时占了位、还没写完；用同一份内容重新提交会接着写完"
      >
        <span className="size-1.5 rounded-full border border-warn" />
        未完成
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 text-[length:var(--text-table)] whitespace-nowrap text-warn">
      <span className="size-1.5 rounded-full bg-warn" />
      被拒绝
    </span>
  );
}

/** 数据范围（这次变更影响哪些组织）：未知和「没有人用」是两回事。 */
function ScopeLine({ row }: { row: ChangeRecord }) {
  if (row.category === "reload" || row.category === "permission" || row.source === "tracking_changes") return null;
  let text: string;
  if (row.scope === undefined || row.scope === null) text = "影响范围未知（没接用量库，估不出来）";
  else if (row.scope.length === 0) text = "近 " + IMPACT_WINDOW_DAYS + " 天没有这些模型的调用记录";
  else {
    // 组织类变更的范围就是被改的那个组织本身，说「影响到」读起来像波及了别人；
    // 主体类变更记的是主体所在的组织，也不是波及
    const ops = row.ops ?? [];
    const every = (prefix: string) => ops.length > 0 && ops.every((op) => String(op.op ?? "").startsWith(prefix));
    const lead = every("org.") ? "改的组织：" : every("subject.") ? "主体所在组织：" : "影响到 ";
    text = lead + row.scope.join("、");
  }
  return <span className="text-faint">{text}</span>;
}

type DiffPair = { field: string; before: unknown; after: unknown };

/** 把一条改动的差异统一成字段对：优先用字段级 diff；计价类审计行只给整行 before / after 时按同一套展示规则算差异。 */
function diffPairs(change: ChangeDiffEntry): DiffPair[] {
  const diff = change.diff;
  if (diff && typeof diff === "object" && !Array.isArray(diff)) {
    return Object.entries(diff)
      .filter(([field]) => field !== "tenant_id")
      .map(([field, pair]) => ({
        field,
        before: Array.isArray(pair) ? pair[0] : undefined,
        after: Array.isArray(pair) ? pair[1] : undefined,
      }));
  }
  const before = change.before && typeof change.before === "object" ? change.before : null;
  const after = change.after && typeof change.after === "object" ? change.after : null;
  if (before === null && after === null) return [];
  return changedFields(before, after, change.op).map((field) => ({
    field,
    before: before?.[field],
    after: after?.[field],
  }));
}

/** #481：组织删除成功审计的删除前快照与成员关系影响面（旧审计行无这些字段，仍按 diff 展示）。 */
function OrgDeleteSnapshotPanel({ changes }: { changes: ChangeDiffEntry[] }) {
  const entries = changes.filter((change) => change.op === "org.delete" && (change.snapshot || change.member_impact));
  if (entries.length === 0) return null;
  return (
    <div className="space-y-2.5">
      {entries.map((change) => {
        const snapshot = change.snapshot as OrgDeleteSnapshot | undefined;
        const impact = change.member_impact;
        return (
          <div key={change.op + change.id}>
            <div className="text-[length:var(--text-caption)] text-faint">
              {operationLabel(change.op)}
              <b className="ml-2 font-mono text-[length:var(--text-mono)] text-ink-2">{change.id}</b>
              <span className="ml-2">删除前快照与成员影响面</span>
            </div>
            {snapshot ? (
              <dl className="mt-1 grid max-w-[640px] grid-cols-[max-content_1fr] gap-x-4 gap-y-0.5 text-[length:var(--text-table)]">
                <dt className="text-muted-foreground">所属租户</dt>
                <dd className="break-all font-mono text-[length:var(--text-mono)] text-ink-2">{snapshot.tenant_id ?? "—"}</dd>
                <dt className="text-muted-foreground">类型</dt>
                <dd className="break-all font-mono text-[length:var(--text-mono)] text-ink-2">{snapshot.kind ?? "—"}</dd>
                <dt className="text-muted-foreground">状态</dt>
                <dd className="break-all font-mono text-[length:var(--text-mono)] text-ink-2">{snapshot.enabled === false ? "已停用" : snapshot.enabled === true ? "启用中" : "—"}</dd>
                <dt className="text-muted-foreground">展示名</dt>
                <dd className="break-all font-mono text-[length:var(--text-mono)] text-ink-2">{snapshot.name ?? "—"}</dd>
                <dt className="text-muted-foreground">成本中心</dt>
                <dd className="break-all font-mono text-[length:var(--text-mono)] text-ink-2">{snapshot.cost_center ?? "—"}</dd>
                <dt className="text-muted-foreground">联系人</dt>
                <dd className="break-all font-mono text-[length:var(--text-mono)] text-ink-2">{snapshot.contact_name ?? "—"}{snapshot.contact_email ? " · " + snapshot.contact_email : ""}</dd>
                <dt className="text-muted-foreground">模型上限</dt>
                <dd className="break-all font-mono text-[length:var(--text-mono)] text-ink-2">{snapshot.models && snapshot.models.length > 0 ? snapshot.models.join("、") : "—"}</dd>
                <dt className="text-muted-foreground">组织编号</dt>
                <dd className="break-all font-mono text-[length:var(--text-mono)] text-ink-2">{snapshot.id}</dd>
              </dl>
            ) : null}
            {impact ? (
              <div className="mt-2 space-y-1 text-[length:var(--text-table)]">
                <div className="text-muted-foreground">
                  随删除清理的成员关系 <b className="font-semibold tabular-nums">{impact.count}</b> 人
                </div>
                {impact.members.length > 0 ? (
                  <ul className="space-y-0.5 font-mono text-[length:var(--text-table)] text-ink-2">
                    {impact.members.map((member) => (
                      <li key={member.user_id}>
                        {member.user_id}
                        {member.login_name ? " · " + member.login_name : ""}
                        {member.display_name ? " · " + member.display_name : ""}
                        {member.user_role ? " · " + member.user_role : ""}
                        {" · " + (member.enabled ? "启用" : "停用")}
                      </li>
                    ))}
                  </ul>
                ) : null}
              </div>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}

/** 改前改后：只有关键字段的差异，字段旧值划掉、新值在后；团队删除带改前快照时按同一套字段标签展示。 */
function DiffPanel({ changes }: { changes: ChangeDiffEntry[] }) {
  const withDiff = changes
    .map((change) => ({ change, pairs: diffPairs(change) }))
    .filter((item) => item.pairs.length > 0 || (item.change.op === "team.delete" && Boolean(item.change.snapshot)));
  if (withDiff.length === 0) {
    return (
      <p className="text-[length:var(--text-table)] text-faint">这条记录没有存改前改后（审计补全之前的记录只存了操作内容）。</p>
    );
  }
  return (
    <div className="space-y-2.5">
      {withDiff.map(({ change, pairs }) => (
        <div key={change.op + change.id}>
          <div className="text-[length:var(--text-caption)] text-faint">
            {operationLabel(change.op)}
            <b className="ml-2 font-mono text-[length:var(--text-mono)] text-ink-2">{change.id}</b>
          </div>
          {pairs.length > 0 ? (
            <dl className="mt-1 grid max-w-[640px] grid-cols-[max-content_1fr] gap-x-4 gap-y-0.5">
              {pairs.map(({ field, before, after }) => (
                <Fragment key={field}>
                  <dt className="text-[length:var(--text-table)] text-muted-foreground">{fieldLabel(field, change.op)}</dt>
                  <dd className="break-all font-mono text-[length:var(--text-mono)] tabular-nums">
                    <span className="text-faint line-through decoration-faint/60">{formatValue(field, before, change.op)}</span>
                    <span className="mx-1.5 text-faint">→</span>
                    <span className="text-ink-2">{formatValue(field, after, change.op)}</span>
                  </dd>
                </Fragment>
              ))}
            </dl>
          ) : null}
          {change.op === "team.delete" && change.snapshot ? (
            <dl className="mt-1 grid max-w-[640px] grid-cols-[max-content_1fr] gap-x-4 gap-y-0.5">
              {Object.entries(change.snapshot)
                .filter(([field]) => field !== "id")
                .map(([field, value]) => (
                  <Fragment key={field}>
                    <dt className="text-[length:var(--text-table)] text-muted-foreground">{fieldLabel(field, change.op)}</dt>
                    <dd className="break-all font-mono text-[length:var(--text-mono)]">{formatValue(field, value, change.op)}</dd>
                  </Fragment>
                ))}
            </dl>
          ) : null}
        </div>
      ))}
    </div>
  );
}

export function Changes() {
  const [rows, setRows] = useState<ChangeRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [category, setCategory] = useState("all");

  const load = (nextCategory = category) => {
    setLoading(true);
    fetchChanges(100, nextCategory === "all" ? undefined : nextCategory)
      .then((list) => {
        setRows(list);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  };

  useEffect(() => {
    load(category);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [category]);

  const toggle = (id: string) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">变更记录</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            审计行与数据在同一个事务里写。每条有分类、影响范围、改前改后、原因和来源。
            操作者记录为已登录账号（展示名 / 登录名）与来源 IP。
          </p>
        </div>
        <div className="ml-auto flex items-center gap-2">
          <div className="flex flex-wrap gap-1.5" role="group" aria-label="审计分类筛选">
            {CATEGORY_TABS.map(([value, label]) => (
              <button
                key={value}
                type="button"
                onClick={() => setCategory(value)}
                className={cn(
                  "rounded-full border px-2.5 py-1 text-[length:var(--text-table)] transition",
                  category === value
                    ? "border-primary/40 bg-primary/10 text-primary"
                    : "border-border/70 bg-white/60 text-ink-2 hover:bg-white/90",
                )}
              >
                {label}
              </button>
            ))}
          </div>
          <Button variant="outline" className="h-8.5" onClick={() => load()} disabled={loading}>
            <RefreshCw className={cn("mr-1.5 size-3.5", loading && "animate-spin")} /> 刷新
          </Button>
        </div>
      </div>

      <div className="glass overflow-hidden rounded-card">
        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取审计表…" />
        ) : error ? (
          <TableState kind="error" title={`读取失败：${error}`} description="检查管理面的 GATEWAY_REGISTRY_SQLITE_PATH。" />
        ) : rows.length === 0 ? (
          <TableState kind="empty" title="还没有变更。改一次配置就会出现在这里。" />
        ) : (
          <Table>
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="h-10 px-4.5">时间</TableHead>
                <TableHead className="w-[64px]">分类</TableHead>
                <TableHead className="w-[92px]">结果</TableHead>
                <TableHead className="w-full">改了什么</TableHead>
                <TableHead className="w-[180px]">原因</TableHead>
                <TableHead className="w-[132px] pr-4.5 text-right">操作者 / 来源</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => {
                const open = expanded.has(row.change_id);
                const hasDiff = (row.changes ?? []).some((change) => diffPairs(change).length > 0);
                const hasSnapshot = (row.changes ?? []).some(
                  (change) => change.op === "org.delete" && (Boolean(change.snapshot) || Boolean(change.member_impact)),
                );
                const expandable = hasDiff || hasSnapshot;
                return (
                  <Fragment key={row.change_id}>
                    <TableRow className="border-border/60 hover:bg-white/60">
                      <TableCell className="px-4.5 py-3 font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{when(row.ts)}</TableCell>
                      <TableCell className="py-3">
                        <CategoryTag category={row.category} />
                        <div className="mt-1">
                          <SourceTag source={row.source} />
                        </div>
                      </TableCell>
                      <TableCell className="py-3">
                        <ResultLabel row={row} />
                      </TableCell>
                      <TableCell className="w-full py-3 whitespace-normal [overflow-wrap:anywhere]">
                        {row.category === "reload" ? (
                          <div className="text-[length:var(--text-section-title)] text-ink-2">
                            {row.detail || (row.result === "applied" ? "网关已换新快照" : "—")}
                          </div>
                        ) : (
                          <>
                            <div className="flex flex-wrap items-center gap-1.5">
                              {row.ops.map((op, index) => (
                                <code
                                  key={index}
                                  className="rounded-tag bg-foreground/5 px-1.5 py-0.5 font-mono text-[length:var(--text-caption)] text-ink-2"
                                >
                                  {opChip(op)}
                                </code>
                              ))}
                              {expandable ? (
                                <button
                                  type="button"
                                  onClick={() => toggle(row.change_id)}
                                  className="inline-flex items-center gap-1 rounded-tag px-1.5 py-0.5 text-[length:var(--text-caption)] text-primary transition hover:bg-primary/8"
                                >
                                  {open ? <ChevronDown className="size-3" /> : <ChevronRight className="size-3" />}
                                  {hasDiff ? "改前 → 改后" : "删除快照与影响面"}
                                </button>
                              ) : row.result === "rejected" && row.detail ? (
                                <span className="text-[length:var(--text-caption)] text-warn">{row.detail}</span>
                              ) : row.category === "permission" && row.detail ? (
                                <span className="text-[length:var(--text-caption)] text-faint">{row.detail}</span>
                              ) : row.ops.length > 0 ? (
                                <span className="text-[length:var(--text-caption)] text-faint">没有存改前改后</span>
                              ) : null}
                            </div>
                            <div className="mt-1 text-[length:var(--text-caption)]">
                              <ScopeLine row={row} />
                            </div>
                          </>
                        )}
                        <small className="mt-0.5 block font-mono text-[length:var(--text-caption)] text-faint">{row.change_id}</small>
                      </TableCell>
                      <TableCell className="w-[180px] py-3 text-[length:var(--text-table)] whitespace-normal break-all text-ink-2">{row.reason || "—"}</TableCell>
                      <TableCell className="py-3 pr-4.5 text-right text-[length:var(--text-table)] text-muted-foreground">
                        {row.actor || "—"}
                        <small className="mt-0.5 block font-mono text-[length:var(--text-caption)] text-faint">{row.source_ip || "—"}</small>
                      </TableCell>
                    </TableRow>
                    {open && expandable ? (
                      <TableRow className="border-border/60 bg-white/40 hover:bg-white/40">
                        <TableCell colSpan={6} className="space-y-3 px-4.5 py-3">
                          {hasDiff ? <DiffPanel changes={row.changes ?? []} /> : null}
                          {hasSnapshot ? <OrgDeleteSnapshotPanel changes={row.changes ?? []} /> : null}
                        </TableCell>
                      </TableRow>
                    ) : null}
                  </Fragment>
                );
              })}
            </TableBody>
          </Table>
        )}
      </div>
    </>
  );
}
