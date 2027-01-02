import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { Plus } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { canIssueKeys, canManageKey, useCan, usePermissions } from "@/lib/permissions";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { StatusBadge } from "@/components/app/StatusBadge";
import { KeyFormSheet } from "@/components/app/KeyFormSheet";
import { KeyRotateSheet } from "@/components/app/KeyRotateSheet";
import { OneTimeKeyCard } from "@/components/app/OneTimeKeyCard";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { QuotaFormSheet } from "@/components/app/QuotaFormSheet";
import { BatchActionBar } from "@/components/app/BatchActionBar";
import {
  allowedModelsListText,
  fetchKeys,
  fmtTimeShort,
  keyStatusLabel,
  keyStatusText,
  keyStatusTone,
  keyTypeOf,
  keyTypeText,
  resolveExpirySupported,
  splitAllowedModels,
  subjectKindText,
  usageUnavailableWhy,
  type KeyFilter,
  type KeyStatus,
  type KeyTypeFilter,
  type KeyUsageInfo,
  type VirtualKey,
} from "@/lib/keys";
import { fetchGatewaySchema, type GatewaySchemaState } from "@/lib/gateway";
import { identityErrorText } from "@/lib/identity";
import { fetchQuotas, type QuotaPolicyRow } from "@/lib/v12";
import { formatMicrosAmount } from "@/lib/money";
import { orgKindText } from "@/lib/organizations";
import { cn } from "@/lib/utils";
import { MAX_BATCH_OPS, batchRevokeTexts, summarizeBatchRevoke, toggleAllSelection, toggleSelection } from "@/lib/batch";

type Pending = { title: string; ops: Record<string, unknown>[]; form?: { kind: string; values: Record<string, unknown> }; issuing: boolean; label: string };

/** 读不了身份库时，把错误码翻成一句人话：[标题, 怎么办]。 */
const STORE_ERRORS: Record<string, [string, string]> = {
  keys_store_not_configured: [
    "管理面没有接身份库",
    "把 GATEWAY_KEYS_SQLITE_PATH 指向网关用的身份库，刷新后就能在这里签发和吊销密钥。",
  ],
  keys_unreadable: ["身份库读不了", "检查文件在不在、管理面有没有读权限。"],
};

/** 虚拟密钥：签发、吊销、列表。写入走变更文档的 key.create / key.revoke，落库在网关二进制里；明文只在签发成功时显示一次。 */
export function Keys() {
  const can = useCan();
  const permissions = usePermissions();
  const canWrite = can("key.write") && canIssueKeys(permissions);
  const canQuotaWrite = can("quota.write");
  const [rows, setRows] = useState<VirtualKey[]>([]);
  const [usage, setUsage] = useState<KeyUsageInfo | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<{ code: string; message: string } | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [formGrant, setFormGrant] = useState<"personal" | "service_account">("personal");
  // 正在轮换的那一把（null = 没开弹窗）
  const [rotateFor, setRotateFor] = useState<VirtualKey | null>(null);
  const [quotaFor, setQuotaFor] = useState<VirtualKey | null>(null);
  const [quotaPolicies, setQuotaPolicies] = useState<QuotaPolicyRow[]>([]);
  const [quotaError, setQuotaError] = useState<string | null>(null);
  const [modelsFor, setModelsFor] = useState<VirtualKey | null>(null);
  const [modelsText, setModelsText] = useState("");
  const [pending, setPending] = useState<Pending | null>(null);
  // 明文只放在这一个状态里；明文卡关掉就清空
  const [issued, setIssued] = useState<{ secret: string; label: string } | null>(null);
  // 正在原地确认吊销的那一把
  const [confirming, setConfirming] = useState<string | null>(null);
  // 网关启动时看到的密钥库可选列；探测被拒/失败时回退按密钥行 expires_at 推断，不误报缺列
  const [schemaState, setSchemaState] = useState<GatewaySchemaState | null>(null);
  // 归属筛选：服务端过滤，输入即请求
  const [filterType, setFilterType] = useState("");
  const [filterUser, setFilterUser] = useState("");
  const [filterTeam, setFilterTeam] = useState("");
  const [filterOrg, setFilterOrg] = useState("");
  const [filterProject, setFilterProject] = useState("");
  const [filterAgent, setFilterAgent] = useState("");
  const [filterServiceAccount, setFilterServiceAccount] = useState("");
  const [filterStatus, setFilterStatus] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  // 列表加载请求序号：筛选连续切换时只采用最新一次请求的响应、错误与收尾
  const requestId = useRef(0);

  const filter = useMemo<KeyFilter>(
    () => ({
      type: (filterType || undefined) as KeyTypeFilter | undefined,
      user: filterUser.trim() || undefined,
      team: filterTeam.trim() || undefined,
      org: filterOrg.trim() || undefined,
      project: filterProject.trim() || undefined,
      agent: filterAgent.trim() || undefined,
      service_account:
        filterServiceAccount === "true" ? true : filterServiceAccount === "false" ? false : undefined,
      status: (filterStatus || undefined) as KeyStatus | undefined,
    }),
    [filterType, filterUser, filterTeam, filterOrg, filterProject, filterAgent, filterServiceAccount, filterStatus],
  );

  const loadQuotas = useCallback(() => {
    setQuotaError(null);
    fetchQuotas()
      .then((payload) => setQuotaPolicies(payload.policies))
      .catch((e: Error) => setQuotaError(e.message));
  }, []);

  const load = useCallback(() => {
    const seq = ++requestId.current;
    setSelected(new Set());
    setLoading(true);
    setError(null);
    loadQuotas();
    fetchKeys(filter)
      .then((payload) => {
        if (seq !== requestId.current) return;
        setRows(payload.keys);
        setUsage(payload.usage ?? null);
        setError(null);
      })
      .catch((e: Error & { code?: string }) => {
        if (seq !== requestId.current) return;
        setError({ code: e.code ?? "unknown", message: e.message });
      })
      .finally(() => {
        if (seq !== requestId.current) return;
        setLoading(false);
      });
  }, [filter, loadQuotas]);

  useEffect(() => {
    load();
    return () => {
      requestId.current += 1;
    };
  }, [load]);

  useEffect(() => {
    // 网关启动时看到的密钥库可选列：没看到到期列，签发表单就不收到期时间（收了也不会生效）；
    // 权限被拒/探测失败不算缺列，由 resolveExpirySupported 按密钥行回退，取不到再交预览拒绝兜底
    fetchGatewaySchema()
      .then((state) => setSchemaState(state))
      .catch(() => setSchemaState({ kind: "unreachable", detail: "network" }));
  }, []);

  // null = 还在确认；false = 明确缺到期列；未知时回退为可用，由预览时的网关校验给真实原因
  const expirySupported: boolean | null = resolveExpirySupported(schemaState, rows) ?? true;

  const active = rows.filter((row) => row.status === "active").length;
  const revoked = rows.filter((row) => row.status === "revoked").length;
  const usageWhy = usage && !usage.available ? (usageUnavailableWhy[usage.reason ?? ""] ?? "用量库不可用") : null;
  // 旧身份模型库（identity_model_not_ready）复用身份页共享文案，给出「身份模型尚未迁移 + 先运行 admin migrate --keys」的可读提示
  const storeError = error ? (STORE_ERRORS[error.code] ?? identityErrorText(error.code)) : null;
  const quotaByKey = useMemo(() => {
    const map = new Map<string, QuotaPolicyRow>();
    for (const policy of quotaPolicies) {
      if (policy.scope_kind === "key") map.set(policy.scope_id, policy);
    }
    return map;
  }, [quotaPolicies]);

  const revoke = (row: VirtualKey) => {
    setConfirming(null);
    setPending({
      title: "吊销密钥 " + (row.key_prefix ? row.key_prefix + "…" : row.id),
      ops: [{ op: "key.revoke", id: row.id }],
      issuing: false,
      label: "",
    });
  };

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">虚拟 Key</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">库里只有 SHA-256 哈希。明文仅在签发时显示一次，关闭即无法找回。</p>
        </div>
        <div className="ml-auto flex gap-2">
          {canWrite ? (
            <>
              <Button variant="outline" className="h-8.5" onClick={() => { setFormGrant("service_account"); setFormOpen(true); }} disabled={loading || error !== null}>
                签发服务账号
              </Button>
              <Button className="h-8.5 bg-primary" onClick={() => { setFormGrant("personal"); setFormOpen(true); }} disabled={loading || error !== null}>
                <Plus animated={false} className="mr-1.5 size-3.5" /> 签发 Key
              </Button>
            </>
          ) : null}
        </div>
      </div>

      <div className="mb-3 flex flex-wrap items-center gap-2.5">
        <select
          className="h-8 rounded-md border border-input bg-transparent px-2 text-[length:var(--text-control)]"
          value={filterType}
          onChange={(event) => setFilterType(event.target.value)}
          aria-label="密钥类型"
        >
          <option value="">全部类型</option>
          <option value="personal">个人</option>
          <option value="team_member">团队成员</option>
          <option value="team">团队</option>
          <option value="service_account">服务账号</option>
          <option value="agent">Agent</option>
        </select>
        <Input className="h-8 w-[130px] font-mono" placeholder="用户 id" value={filterUser} onChange={(event) => setFilterUser(event.target.value)} />
        <Input className="h-8 w-[120px] font-mono" placeholder="团队 id" value={filterTeam} onChange={(event) => setFilterTeam(event.target.value)} />
        <Input className="h-8 w-[120px] font-mono" placeholder="组织 id" value={filterOrg} onChange={(event) => setFilterOrg(event.target.value)} />
        <Input className="h-8 w-[120px] font-mono" placeholder="项目 id" value={filterProject} onChange={(event) => setFilterProject(event.target.value)} />
        <Input className="h-8 w-[120px] font-mono" placeholder="Agent id" value={filterAgent} onChange={(event) => setFilterAgent(event.target.value)} />
        <select
          className="h-8 rounded-md border border-input bg-transparent px-2 text-[length:var(--text-control)]"
          value={filterServiceAccount}
          onChange={(event) => setFilterServiceAccount(event.target.value)}
          aria-label="服务账号"
        >
          <option value="">服务账号：全部</option>
          <option value="true">仅服务账号</option>
          <option value="false">排除服务账号</option>
        </select>
        <select
          className="h-8 rounded-md border border-input bg-transparent px-2 text-[length:var(--text-control)]"
          value={filterStatus}
          onChange={(event) => setFilterStatus(event.target.value)}
          aria-label="密钥状态"
        >
          <option value="">全部状态</option>
          {Object.entries(keyStatusLabel).map(([value, label]) => (
            <option key={value} value={value}>{label}</option>
          ))}
        </select>
      </div>

      {quotaError ? (
        <p className="mb-3 rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">配额读不了：{quotaError}</p>
      ) : null}

      <div className="mb-4 flex items-center gap-4 text-[length:var(--text-table)] text-muted-foreground">
        <span>共 {loading ? "—" : rows.length} 个</span>
        <span className="text-ok">启用中 {loading ? "—" : active}</span>
        <span className="text-faint">已吊销 {loading ? "—" : revoked}</span>
      </div>

      {canWrite ? (() => {
        const batchSummary = summarizeBatchRevoke(rows, selected, (row) =>
          can("key.write") && canManageKey(permissions, row.organization_id || row.org_id, row.team_id),
        );
        const batchTexts = batchRevokeTexts(batchSummary);
        const showAction = batchTexts.showAction;
        const picked = batchSummary.revocable;
        return (
          <BatchActionBar
            count={batchSummary.selected}
            summary={batchTexts.bar}
            note={batchTexts.note ?? undefined}
            onClear={() => setSelected(new Set())}
            actions={[
              {
                label: batchTexts.disabled ? `批量吊销（最多 ${MAX_BATCH_OPS} 把）` : "批量吊销",
                tone: "warn" as const,
                disabled: batchTexts.disabled,
                title: batchTexts.disabled ? `一次确认最多吊销 ${MAX_BATCH_OPS} 把，请减少选择后分批吊销` : undefined,
                onClick: () => {
                  if (!picked.length || batchTexts.disabled) return;
                  setPending({
                    title: batchTexts.confirmTitle ?? "",
                    ops: picked.map((row) => ({ op: "key.revoke", id: row.id })),
                    issuing: false,
                    label: "",
                  });
                },
              },
            ].filter(() => showAction)}
          />
        );
      })() : null}

      <div className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="shrink-0 whitespace-nowrap text-[length:var(--text-section-title)] font-medium">密钥</span>
          <span className="min-w-0 pl-4 text-right text-[length:var(--text-table)] leading-relaxed text-faint">
            {usageWhy
              ? `近况算不出来（${usageWhy}），最后使用时间与本月用量先不显示；签发和吊销不受影响`
              : `近况按统计时区 ${usage?.timezone_label ?? "UTC"} 自然日 / 自然月计算；签发和吊销都不用重载，吊销不可逆。状态是现在能不能通过认证：已过期、主体或组织停用时都不通`}
          </span>
        </div>

        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取密钥库…" />
        ) : error ? (
          <TableState
            kind="error"
            title={storeError ? storeError[0] : error.code === "invalid_parameters" ? "筛选参数不合法" : "读取失败"}
            description={storeError ? storeError[1] : error.message}
            detail={error.code === "invalid_parameters" ? undefined : error.code}
          />
        ) : rows.length === 0 ? (
          <TableState
            kind="empty"
            title={
              filterType || filterUser || filterTeam || filterOrg || filterProject || filterAgent || filterServiceAccount || filterStatus
                ? "没有匹配筛选条件的密钥。"
                : "密钥库里还没有密钥。点右上角「签发 Key」签第一把。"
            }
          />
        ) : (
          <div className="overflow-x-auto">
            <Table className="table-fixed">
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="relative h-10 w-[170px] pr-2 pl-8">
                    {canWrite ? (
                      <input
                        type="checkbox"
                        aria-label="全选密钥"
                        className="absolute left-3 top-[13px] size-3.5 accent-[var(--color-primary)]"
                        checked={rows.length > 0 && rows.every((row) => selected.has(row.id))}
                        onChange={(e) => setSelected(toggleAllSelection(selected, rows.map((row) => row.id), e.target.checked))}
                      />
                    ) : null}
                    Key
                  </TableHead>
                  <TableHead className="w-[136px]">归属</TableHead>
                  <TableHead className="w-[76px]">状态</TableHead>
                  <TableHead className="w-[112px]">近况</TableHead>
                  <TableHead className="w-[200px]">配额</TableHead>
                  {/* 右侧 Agent 面板打开时主区只有七百多像素：操作列固定在右边，窄的时候也看得见 */}
                  <TableHead className="sticky right-0 w-[184px] border-l border-border/60 bg-white/95 px-2 text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((k) => {
                  const canWrite = can("key.write") && canManageKey(permissions, k.organization_id || k.org_id, k.team_id);
                  return (
                  <TableRow key={k.id} className="border-border/60 hover:bg-white/60">
                    <TableCell className="relative py-3 pr-2 pl-8 align-top">
                      {canWrite ? (
                        <input
                          type="checkbox"
                          aria-label={"选择密钥 " + k.id}
                          className="absolute left-3 top-3.5 size-3.5 accent-[var(--color-primary)]"
                          checked={selected.has(k.id)}
                          onChange={(e) => setSelected(toggleSelection(selected, k.id, e.target.checked))}
                        />
                      ) : null}
                      {k.key_alias ? <div className="truncate text-[length:var(--text-table)] text-ink-2">{k.key_alias}</div> : null}
                      <Link to={`/keys/${encodeURIComponent(k.id)}`} className="block truncate hover:text-primary hover:underline">
                        {k.key_prefix ? (
                          <>
                            <div className="truncate font-mono text-[length:var(--text-page-desc)]">{k.key_prefix}…</div>
                            <div className="truncate font-mono text-[length:var(--text-mono)] text-faint">{k.id}</div>
                          </>
                        ) : (
                          <div className="font-mono text-[length:var(--text-page-desc)]">{k.id}</div>
                        )}
                      </Link>
                      {/* 创建与到期并进这一格，各占一行：库缺列时接口不带键，就不显示这一行 */}
                      {k.created_at !== undefined ? (
                        <div className="text-[length:var(--text-table)] text-faint">
                          <span>创建 </span>
                          {fmtTimeShort(k.created_at)}
                        </div>
                      ) : null}
                      {k.expires_at !== undefined ? (
                        <div className="text-[length:var(--text-table)] text-faint">
                          <span>到期 </span>
                          {k.expires_at === null ? "永不过期" : fmtTimeShort(k.expires_at)}
                        </div>
                      ) : null}
                      {(() => {
                        const defaults = [k.default_project_id, k.default_application_id, k.default_tool_id].filter(Boolean).join(" · ");
                        const modelsText = allowedModelsListText(k.allowed_models);
                        const summary = [defaults, modelsText].filter(Boolean).join(" · ");
                        if (!summary && !k.note) return null;
                        return (
                          <div className="max-w-full truncate text-[length:var(--text-table)]" title={[defaults, modelsText, k.note].filter(Boolean).join(" · ")}>
                            <span className="text-faint">
                              {summary}
                              {summary && k.note ? " · " : ""}
                            </span>
                            {k.note ? <span className="text-ink-2">{k.note}</span> : null}
                          </div>
                        );
                      })()}
                    </TableCell>
                    <TableCell className="py-3 align-top text-[length:var(--text-table)] text-ink-2">
                      <div className="mb-1 text-[length:var(--text-table)] text-faint">{keyTypeText(keyTypeOf(k))}</div>
                      {k.user_id !== undefined ? (
                        <div className="min-w-0 space-y-0.5">
                          {k.user_id ? (
                            <div className="truncate">
                              <span className="text-faint">用户 </span>
                              <Link to={`/users/${encodeURIComponent(k.user_id)}`} className="font-mono text-primary hover:underline" title={k.user_id}>{k.user_id}</Link>
                            </div>
                          ) : null}
                          {k.team_id ? (
                            <div className="truncate">
                              <span className="text-faint">团队 </span>
                              <Link to={`/teams/${encodeURIComponent(k.team_id)}`} className="font-mono text-primary hover:underline">{k.team_id}</Link>
                            </div>
                          ) : null}
                          {k.project_id ? (
                            <div className="truncate">
                              <span className="text-faint">项目 </span>
                              <Link to={`/projects/${encodeURIComponent(k.project_id)}`} className="font-mono text-primary hover:underline">{k.project_id}</Link>
                            </div>
                          ) : null}
                          {k.agent_id ? <div className="truncate" title={k.agent_id}><span className="text-faint">Agent </span><span className="font-mono">{k.agent_id}</span></div> : null}
                          {k.organization_id || k.org_id ? <div className="truncate" title={k.organization_id || k.org_id || undefined}><span className="text-faint">组织 </span><span className="font-mono">{k.organization_id || k.org_id}</span></div> : null}
                          {k.is_service_account ? <div className="truncate text-[length:var(--text-table)] text-faint">服务账号密钥（无持有人）</div> : null}
                          {!k.user_id && !k.team_id && !k.agent_id ? <div className="text-warn">未绑定归属</div> : null}
                        </div>
                      ) : (
                        <>
                          {/* 旧库没有新归属列：沿用主体/组织展示 */}
                          <div title={k.subject_id}>
                            {k.subject_name ?? (
                              <span className={cn("font-mono", k.subject_kind === null ? "text-warn" : "text-[length:var(--text-section-title)]")}>
                                {k.subject_id}
                              </span>
                            )}
                            {k.subject_kind !== null ? (
                              <span className={cn(k.subject_name ? "ml-1.5 text-[length:var(--text-table)] text-faint" : "ml-1.5 font-sans text-[length:var(--text-table)] text-faint")}>
                                {k.subject_name ? k.subject_id + " · " : ""}
                                {subjectKindText(k.subject_kind)}
                              </span>
                            ) : null}
                          </div>
                          {k.org_id ? (
                            <div title={k.org_id} className={cn(k.org_name ? "text-[length:var(--text-mono)] text-faint" : "font-mono text-[length:var(--text-mono)] text-muted-foreground")}>
                              {k.org_name ?? k.org_id}
                              <span className={cn("ml-1.5 font-sans", k.org_kind === null ? "text-warn" : "text-faint")}>
                                {k.org_kind === null ? "找不到这个组织" : k.org_name ? "· " + orgKindText(k.org_kind) : orgKindText(k.org_kind)}
                              </span>
                            </div>
                          ) : null}
                        </>
                      )}
                    </TableCell>
                    <TableCell className="py-3 align-top">
                      <StatusBadge tone={keyStatusTone[k.status] ?? "off"}>{keyStatusText(k.status)}</StatusBadge>
                    </TableCell>
                    <TableCell className="py-3 align-top text-[length:var(--text-table)] text-ink-2">
                      <div className="whitespace-nowrap">
                        <span className="text-faint">最后 </span>
                        {!usage?.available ? (
                          <span className="text-faint">算不出来</span>
                        ) : k.last_used_at ? (
                          fmtTimeShort(k.last_used_at)
                        ) : (
                          <span className="text-faint">近 {usage.window_days} 天未使用</span>
                        )}
                      </div>
                      <div className="whitespace-nowrap">
                        <span className="text-faint">本月 </span>
                        {!usage?.available ? (
                          <span className="text-faint">算不出来</span>
                        ) : k.month_calls ? (
                          `${k.month_calls} 次 · ${(k.month_tokens_in ?? 0) + (k.month_tokens_out ?? 0)} 令牌`
                        ) : (
                          <span className="text-faint">本月无调用</span>
                        )}
                      </div>
                    </TableCell>
                    <TableCell className="py-3 align-top text-[length:var(--text-table)] text-ink-2">
                      {(() => {
                        if (quotaError) return <span className="text-faint">—</span>;
                        const policy = quotaByKey.get(k.id);
                        if (!policy) return <span className="text-faint">未配置配额</span>;
                        const limitText = (value: number | null) => (value === null ? "继承" : value === -1 ? "不限" : value === 0 ? "禁止" : String(value));
                        const amountLimit = policy.max_amount_micros === null
                          ? "继承"
                          : policy.max_amount_micros === -1
                            ? "不限"
                            : policy.max_amount_micros === 0
                              ? "禁止"
                              : formatMicrosAmount(policy.max_amount_micros, "USD");
                        if (policy.usage_status === "unavailable" || !policy.usage) {
                          return <div className="whitespace-nowrap text-faint">用量暂时无法计算：{policy.usage_reason_text || "原因未知"}</div>;
                        }
                        return (
                          <div className="space-y-0.5">
                            <div className="whitespace-nowrap text-faint">
                              {policy.period} · {policy.limit_mode === "hard" ? "硬限" : "软限"} · 请求 {policy.usage.requests}/{limitText(policy.max_requests)} · 令牌 {policy.usage.tokens}/{limitText(policy.max_tokens)}
                            </div>
                            <div className="whitespace-nowrap">
                              金额 {formatMicrosAmount(policy.usage.spent_micros, "USD")} / {amountLimit}
                            </div>
                          </div>
                        );
                      })()}
                    </TableCell>
                    <TableCell className="sticky right-0 border-l border-border/60 bg-white/95 px-2 py-3 text-right align-top">
                      {k.status === "revoked" ? (
                        <span className="text-[length:var(--text-table)] text-faint">已吊销</span>
                      ) : canWrite && confirming === k.id ? (
                        <div className="flex items-center justify-end gap-0.5">
                          {canWrite ? (
                            <Button variant="ghost" className="h-7 px-1.5 text-[length:var(--text-section-title)] text-muted-foreground" onClick={() => setConfirming(null)}>
                              取消
                            </Button>
                          ) : null}
                          {canWrite ? (
                            <Button variant="ghost" className="h-7 px-1.5 text-[length:var(--text-section-title)] text-warn" onClick={() => revoke(k)}>
                              确认吊销
                            </Button>
                          ) : null}
                        </div>
                      ) : canWrite || canQuotaWrite ? (
                        <div className="flex items-center justify-end gap-0.5">
                          {canQuotaWrite ? (
                            <Button
                              variant="ghost"
                              className="h-7 px-1.5 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                              onClick={() => { setQuotaFor(k); }}
                            >
                              配额
                            </Button>
                          ) : null}
                          {canWrite ? (
                            <Button
                              variant="ghost"
                              className="h-7 px-1.5 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                              onClick={() => { setModelsFor(k); setModelsText((k.allowed_models ?? []).join(",")); }}
                            >
                              模型
                            </Button>
                          ) : null}
                          {canWrite && expirySupported === true && k.status === "active" ? (
                            <Button
                              variant="ghost"
                              className="h-7 px-1.5 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                              onClick={() => setRotateFor(k)}
                            >
                              轮换
                            </Button>
                          ) : null}
                          {canWrite ? (
                            <Button
                              variant="ghost"
                              className="h-7 px-1.5 text-[length:var(--text-section-title)] text-muted-foreground hover:text-warn"
                              onClick={() => setConfirming(k.id)}
                            >
                              吊销
                            </Button>
                          ) : null}
                        </div>
                      ) : null}
                    </TableCell>
                  </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      <KeyFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        expirySupported={expirySupported}
        initialGrantType={formGrant}
        onSubmit={(ops, form) => {
          const op = ops[0] ?? {};
          const ownerLabel = op.service_account
            ? "团队服务账号 " + String(op.team_id ?? "")
            : op.user_id
              ? "用户 " + String(op.user_id)
              : op.team_id
                ? "团队 " + String(op.team_id)
                : "Agent " + String(op.agent_id ?? "");
          setFormOpen(false);
          setPending({ title: "签发密钥 · " + ownerLabel, ops, form, issuing: true, label: ownerLabel });
        }}
      />

      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => {
          if (!open) setPending(null);
        }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        form={pending?.form ?? null}
        onApplied={load}
        onSecret={pending?.issuing ? (secret) => setIssued({ secret, label: pending.label }) : undefined}
      />

      <QuotaFormSheet
        open={quotaFor !== null}
        onOpenChange={(openState) => { if (!openState) setQuotaFor(null); }}
        scopes={quotaFor ? [{ kind: "key", id: quotaFor.id, label: quotaFor.key_prefix ?? quotaFor.id }] : []}
        policies={quotaPolicies}
        initialScopeKey={quotaFor ? "key:" + quotaFor.id : undefined}
        onSubmit={(ops) => {
          const row = quotaFor;
          if (!row) return;
          setQuotaFor(null);
          setPending({
            title: "配置密钥配额 · " + (row.key_prefix ?? row.id),
            ops,
            issuing: false,
            label: "",
          });
        }}
        onRemove={quotaFor ? () => {
          const row = quotaFor;
          setQuotaFor(null);
          setPending({
            title: "移除密钥配额 · " + (row.key_prefix ?? row.id),
            ops: [{ op: "quota.remove", scope_kind: "key", scope_id: row.id }],
            issuing: false,
            label: "",
          });
        } : undefined}
      />

      <KeyRotateSheet
        open={rotateFor !== null}
        keyRow={rotateFor}
        onOpenChange={(openState) => {
          if (!openState) setRotateFor(null);
        }}
        onSubmit={(ops, graceUntil) => {
          const row = rotateFor;
          if (!row) return;
          setRotateFor(null);
          setPending({
            title: "轮换密钥 " + (row.key_prefix ? row.key_prefix + "…" : row.id),
            ops,
            issuing: true,
            label: "密钥 " + (row.key_prefix ?? row.id) + " · 旧密钥宽限到 " + fmtTimeShort(graceUntil),
          });
        }}
      />

      <Dialog open={modelsFor !== null} onOpenChange={(open) => { if (!open) setModelsFor(null); }}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>限制可用模型</DialogTitle>
            <DialogDescription>逗号分隔的模型组名单；留空 = 不限制。该密钥只能调用名单里的模型组，其它按不存在返回 404。</DialogDescription>
          </DialogHeader>
          <label className="block space-y-1 text-[length:var(--text-table)]">可用模型
            <Input id="key-models-edit" value={modelsText} onChange={(e) => setModelsText(e.target.value)} placeholder="deepseek-chat,deepseek-v4-pro" className="font-mono" />
          </label>
          <DialogFooter>
            <Button variant="outline" onClick={() => setModelsFor(null)}>取消</Button>
            <Button className="bg-primary" onClick={() => {
              const row = modelsFor;
              if (!row) return;
              const allowed = splitAllowedModels(modelsText);
              setModelsFor(null);
              setPending({
                title: "设置密钥可用模型 " + (row.key_prefix ? row.key_prefix + "…" : row.id),
                ops: [{ op: "key.set_allowed_models", id: row.id, allowed_models: allowed }],
                issuing: false,
                label: "",
              });
            }}>预览变更</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <OneTimeKeyCard issued={issued} onClose={() => setIssued(null)} />
    </>
  );
}
