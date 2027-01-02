import { cn } from "@/lib/utils";
import { utcStamp } from "@/lib/time";
import { changedFields, fieldLabel, formatValue, opLabels, operationLabel } from "@/components/app/changeFormat";
import type { ChangeImpactInfo, ChangeRow, MemberImpact, OrgDeleteInfo } from "@/lib/changes";
import { modelGroupChangeLines } from "@/lib/impact";
import { keyTypeOf, keyTypeText } from "@/lib/keys";

/** 签发密钥的归属摘要：用 changes[].after 的归属字段（owner_project_id 即项目）拼出类型与明细。 */
function keyOwnershipOf(after: Record<string, unknown> | null | undefined) {
  const text = (value: unknown) => (typeof value === "string" && value ? value : null);
  const user = text(after?.user_id);
  const team = text(after?.team_id);
  const project = text(after?.owner_project_id) || text(after?.project_id);
  const agent = text(after?.agent_id);
  const organization = text(after?.organization_id);
  const serviceAccount = after?.service_account === true;
  const type = keyTypeOf({ user_id: user, team_id: team, agent_id: agent, is_service_account: serviceAccount });
  const detail = [
    user ? "用户 " + user : "",
    team ? "团队 " + team : "",
    project ? "项目 " + project : "",
    agent ? "Agent " + agent : "",
    organization ? "组织 " + organization : "",
  ].filter(Boolean).join("、");
  return { typeText: type === "unknown" ? "" : keyTypeText(type), detail };
}

/** M2.8 / M8.2 的影响面：模型组、组织、密钥数量。
 *
 * 模型组来自变更本身（接入方的改动会落到它名下每一个接入点上）；组织与密钥来自近 N 天的用量——
 * 密钥和模型在配置上没有绑定关系，只能看谁实际调过这些模型。
 * 算不出来（用量库没接或读不了）时整块变成警示：算不出谁会受影响，这份变更不能确认。
 */
/** 影响面算不出来时的原因与怎么办。按模型估、按组织数两条路共用。 */
const UNAVAILABLE_WHY: Record<string, string> = {
  usage_db_not_configured: "管理面没有接用量库",
  usage_db_unreadable: "用量库读不了",
  registry_unreadable: "登记库读不了，补不全接入方名下的模型",
  keys_store_not_configured: "管理面没有接身份库",
  keys_store_unreadable: "身份库读不了",
};
const UNAVAILABLE_ADVICE: Record<string, string> = {
  usage_db_not_configured: "要先把管理面的 GATEWAY_USAGE_SQLITE_PATH 指向网关落库的用量库。",
  usage_db_unreadable: "查看用量库是否还在、能不能读。",
  registry_unreadable: "查看登记库是否还在、管理面能不能读。",
  keys_store_not_configured: "要先把管理面的 GATEWAY_KEYS_SQLITE_PATH 指向网关用的身份库。",
  keys_store_unreadable: "查看身份库是否还在、能不能读。",
};

export function ChangeImpact({ changes, impact }: { changes: ChangeRow[]; impact?: ChangeImpactInfo }) {
  // 动的是密钥（身份库）：要动的是哪一把已经确定，一律算得出来；用量只是提醒，算不出来也允许确认
  if (impact && impact.available && impact.key_ops !== undefined) {
    const onlyCreating = changes.length > 0 && changes.every((change) => change.op === "key.create");
    const creating = changes.some((change) => change.op === "key.create");
    const settingExpiry = changes.some((change) => change.op === "key.set_expiry");
    const clearingExpiry = changes.some((change) => {
      if (change.op !== "key.set_expiry") return false;
      const after = change.after as Record<string, unknown> | null | undefined;
      return typeof after?.expires_at !== "string" || !after.expires_at;
    });
    const rotating = creating && settingExpiry;
    const revokingLive = impact.key_ops.some((item) => item.op === "key.revoke" && item.enabled_before !== false);
    const blocking = changes.some((change) => change.op === "key.block");
    const unblocking = changes.some((change) => change.op === "key.unblock");
    return (
      <div className="space-y-1.5 rounded-ctl border border-border bg-white/60 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
        {impact.key_ops.map((item) => {
          const change = changes.find((row) => row.op === item.op && row.id === item.id);
          const after = change?.after as Record<string, unknown> | null | undefined;
          const expiry = after?.expires_at;
          const clearing = typeof expiry !== "string" || !expiry;
          const ownership = item.op === "key.create" ? keyOwnershipOf(after) : null;
          return (
            <div key={item.op + item.id}>
              {item.op === "key.create" ? (
                <>
                  <span className="text-faint">签发 </span>
                  {ownership?.typeText ? (
                    <>
                      <b className="font-medium">{ownership.typeText}</b>
                      <span className="text-faint"> </span>
                    </>
                  ) : null}
                  <span className="text-faint">密钥</span>
                  {ownership?.detail ? (
                    <span className="text-ink-2">：{ownership.detail}</span>
                  ) : item.subject_id ? (
                    <span className="text-ink-2">：{item.subject_id}</span>
                  ) : null}
                </>
              ) : item.op === "key.set_expiry" ? (
                <>
                  <span className="text-faint">{clearing ? "到期改为永不过期：密钥 " : "把密钥 "}</span>
                  <b className="font-mono font-medium">{item.key_prefix ? item.key_prefix + "…" : item.id}</b>
                  {item.subject_id ? (
                    <>
                      <span className="text-faint">（主体 </span>
                      <b className="font-mono font-medium">{item.subject_id}</b>
                      <span className="text-faint">）</span>
                    </>
                  ) : null}
                  {clearing ? null : (
                    <>
                      <span className="text-faint"> 的到期时间改为 </span>
                      <b className="font-medium">{utcStamp(String(expiry))}</b>
                    </>
                  )}
                </>
              ) : item.op === "key.block" ? (
                <>
                  <span className="text-faint">封禁密钥 </span>
                  <b className="font-mono font-medium">{item.key_prefix ? item.key_prefix + "…" : item.id}</b>
                  <span className="text-faint">（主体 </span>
                  <b className="font-mono font-medium">{item.subject_id}</b>
                  <span className="text-faint">）</span>
                </>
              ) : item.op === "key.unblock" ? (
                <>
                  <span className="text-faint">解封密钥 </span>
                  <b className="font-mono font-medium">{item.key_prefix ? item.key_prefix + "…" : item.id}</b>
                  <span className="text-faint">（主体 </span>
                  <b className="font-mono font-medium">{item.subject_id}</b>
                  <span className="text-faint">）</span>
                </>
              ) : (
                <>
                  <span className="text-faint">吊销密钥 </span>
                  <b className="font-mono font-medium">{item.key_prefix ? item.key_prefix + "…" : item.id}</b>
                  <span className="text-faint">（主体 </span>
                  <b className="font-mono font-medium">{item.subject_id}</b>
                  <span className="text-faint">）</span>
                </>
              )}
            </div>
          );
        })}
        {impact.organizations.length > 0 ? (
          <div>
            <span className="text-faint">所属组织 </span>
            {impact.organizations.map((org, index) => (
              <span key={org.org_id}>
                {index > 0 ? "、" : ""}
                <b className="font-mono font-medium">{org.org_id}</b>
              </span>
            ))}
          </div>
        ) : null}
        {onlyCreating ? null : impact.calls === null ? (
          <div>
            <span className="text-warn">近 {impact.window_days} 天的调用数算不出来（没接用量库或读不了），只是少一个参考</span>
          </div>
        ) : (
          <div>
            <span className="text-faint">近 {impact.window_days} 天调用 </span>
            <b className="font-semibold tabular-nums">{impact.calls}</b>
            <span className="text-faint"> 次</span>
          </div>
        )}
        <p className="text-[length:var(--text-caption)] text-faint">
          {onlyCreating
            ? "签发后立刻可用，不需要重载。明文只在签发成功时显示这一次。"
            : rotating
              ? "轮换：新密钥立刻可用，明文只在成功后显示这一次；旧密钥在宽限期结束前仍可用，到点自动认证失败，不需要重载；原到期更早时保持原到期，不延长。"
              : settingExpiry
                ? clearingExpiry
                  ? "清空到期后立即生效，改为永不过期，不需要重载；以后不再按到期自动失效。"
                  : "改到期后立即生效，不需要重载；到这一刻这把密钥自动认证失败。"
                : blocking
                  ? "封禁后立即认证失败，不需要重载；保留密钥记录，可解封；不是吊销，吊销不可逆"
                  : unblocking
                    ? "解封后按启用、到期与归属校验决定是否恢复可用（如已过期仍不可用），不需要重载"
                    : revokingLive
                      ? "吊销后这把密钥立即认证失败，不需要重载。吊销不可逆，要恢复只能重新签发。"
                      : "这把密钥已经是吊销状态，这次不产生变化。"}
        </p>
      </div>
    );
  }

  // 归属字典变更：不涉及模型组与密钥，确认后立即生效
  if (
    impact &&
    impact.available &&
    changes.length > 0 &&
    changes.every((change) => change.op.startsWith("dictionary."))
  ) {
    return (
      <div className="space-y-1.5 rounded-ctl border border-border bg-white/60 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
        <div>
          <span className="text-faint">归属字典条目 </span>
          <b className="font-semibold tabular-nums">{changes.length}</b>
          <span className="text-faint"> 条改动：不涉及模型组与密钥，确认后立即生效，不需要重载网关。</span>
        </div>
        <p className="text-[length:var(--text-caption)] text-faint">停用条目只影响后续新签发密钥的默认应用／工具引用校验，已签发密钥照常可用。</p>
      </div>
    );
  }

  // 价格表变更：只影响成本计算，不涉及模型组与路由选路，确认后立即生效
  if (
    impact &&
    impact.available &&
    changes.length > 0 &&
    changes.every((change) => change.op.startsWith("price.") || change.op.startsWith("price_rule."))
  ) {
    const onlyRules = changes.every((change) => change.op.startsWith("price_rule."));
    const onlyPrices = changes.every((change) => change.op.startsWith("price."));
    return (
      <div className="space-y-1.5 rounded-ctl border border-border bg-white/60 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
        <div>
          <span className="text-faint">{onlyRules ? "规则集条目 " : onlyPrices ? "价格表条目 " : "价格 / 规则条目 "}</span>
          <b className="font-semibold tabular-nums">{changes.length}</b>
          <span className="text-faint"> 条改动：只影响成本计算，不涉及模型组与路由选路，不需要重载网关。</span>
        </div>
        <p className="text-[length:var(--text-caption)] text-faint">{onlyRules ? "改规则即发布新版本，旧版本保留；类型化原语、条件与 CEL 校验及生效期不重叠由管理面完成。" : "改价即发布新版本，旧版本保留；生效期不重叠由管理面校验。"}</p>
      </div>
    );
  }

  // 停用 / 启用用户（#137）：说明级联密钥与登录账号同步边界
  if (
    impact &&
    impact.available &&
    changes.length > 0 &&
    changes.every((change) => change.op === "user.disable" || change.op === "user.enable")
  ) {
    const disabling = changes.some((change) => change.op === "user.disable");
    const enabling = changes.some((change) => change.op === "user.enable");
    return (
      <div className="space-y-1.5 rounded-ctl border border-border bg-white/60 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
        <div>
          <span className="text-faint">用户停用 / 启用 </span>
          <b className="font-semibold tabular-nums">{changes.length}</b>
          <span className="text-faint"> 条改动：不需要重载网关。</span>
        </div>
        {disabling ? (
          <p className="text-[length:var(--text-caption)] text-faint">
            user.disable：停用后名下非服务账号密钥立即停用并立即认证失败，服务账号密钥与其他用户密钥不受影响，不需要重载；关联登录账号同步停用并使现有会话失效。
          </p>
        ) : null}
        {enabling ? (
          <p className="text-[length:var(--text-caption)] text-faint">
            user.enable：启用只恢复用户与关联登录账号，此前被级联停用的密钥不会自动恢复，需单独启用或重发，不需要重载。
          </p>
        ) : null}
      </div>
    );
  }

  // 维护用户 / 团队 / 项目 / Agent 等身份库对象：不涉及模型组；Agent 停用或隔离会影响名下密钥认证
  if (
    impact &&
    impact.available &&
    changes.length > 0 &&
    changes.every((change) => /^(user|team|project|agent)\./.test(change.op))
  ) {
    const hasAgent = changes.some((change) => change.op.startsWith("agent."));
    return (
      <div className="space-y-1.5 rounded-ctl border border-border bg-white/60 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
        <div>
          <span className="text-faint">身份库条目 </span>
          <b className="font-semibold tabular-nums">{changes.length}</b>
          <span className="text-faint">
            {hasAgent
              ? " 条改动：不涉及模型组，不需要重载网关。"
              : " 条改动：不涉及模型组与密钥，不需要重载网关。"}
          </span>
        </div>
        <p className="text-[length:var(--text-caption)] text-faint">
          {hasAgent
            ? "Agent 的停用或隔离立即影响名下密钥认证，不删除密钥，不需要重载网关。"
            : "用户、团队、项目与 Agent 的改动只影响身份库的归属与可见性。"}
        </p>
      </div>
    );
  }

  // 动的是组织（身份库）：主体和密钥在身份库里是实打实挂着的，数量是数出来的，不按模型从用量里估
  if (impact && impact.available && impact.subjects !== undefined) {
    const orgs = impact.organizations.map((org) => org.org_id);
    return (
      <div className="space-y-1.5 rounded-ctl border border-border bg-white/60 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
        <div>
          <span className="text-faint">影响组织 </span>
          {orgs.map((org, index) => (
            <span key={org}>
              {index > 0 ? "、" : ""}
              <b className="font-mono font-medium">{org}</b>
            </span>
          ))}
          <span className="text-faint">：</span>
          <b className="font-semibold tabular-nums">{impact.subjects}</b>
          <span className="text-faint"> 个主体、</span>
          <b className="font-semibold tabular-nums">{impact.keys}</b>
          <span className="text-faint"> 把密钥（其中 </span>
          <b className="font-semibold tabular-nums">{impact.enabled_keys ?? 0}</b>
          <span className="text-faint"> 把启用中）</span>
        </div>
        <div>
          {impact.calls === null ? (
            <span className="text-warn">近 {impact.window_days} 天调用数算不出来（没接用量库或读不了）</span>
          ) : (
            <>
              <span className="text-faint">近 {impact.window_days} 天调用 </span>
              <b className="font-semibold tabular-nums">{impact.calls}</b>
              <span className="text-faint"> 次</span>
            </>
          )}
        </div>
        <p className="text-[length:var(--text-caption)] text-faint">
          {changes.some((change) => change.op === "org.disable")
            ? "停用后这些密钥立即认证失败，不需要重载。"
            : "组织的改动不需要重载。"}
        </p>
      </div>
    );
  }

  // 每个模型组各自动了几个接入点（新增 / 修改 / 停用）
  const tallyOf = new Map<string, { added: number; edited: number; disabled: number }>();
  for (const change of changes) {
    const model = (change.after?.model_name ?? change.before?.model_name) as string | undefined;
    if (!model) continue;
    const tally = tallyOf.get(model) ?? { added: 0, edited: 0, disabled: 0 };
    if (change.after === null) tally.disabled += 1;
    else if (change.before === null) tally.added += 1;
    else tally.edited += 1;
    tallyOf.set(model, tally);
  }
  const actionsOf = (model: string) => {
    const tally = tallyOf.get(model);
    if (!tally) return "";
    const parts = [
      tally.added ? "新增 " + tally.added : "",
      tally.edited ? "修改 " + tally.edited : "",
      tally.disabled ? "停用 " + tally.disabled : "",
    ].filter(Boolean);
    return parts.length ? "（" + parts.join(" / ") + "）" : "";
  };

  if (!impact || !impact.available) {
    // 管理面没给出影响面时没有原因可查，按「没接用量库」给建议
    const reason = impact?.reason ?? "usage_db_not_configured";
    const why = !impact ? "管理面没有给出影响面" : (UNAVAILABLE_WHY[reason] ?? "管理面没有接用量库");
    const advice = UNAVAILABLE_ADVICE[reason] ?? "查看用量库是否还在、能不能读。";
    return (
      <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] leading-relaxed text-warn">
        影响面算不出来（{why}）。算不出谁会受影响，这份变更不能确认。{advice}
      </div>
    );
  }

  // 模型组属性 / 发布可见性变更：只改模型组自身配置，不直接改变客户端模型路由
  if (
    impact &&
    impact.available &&
    changes.length > 0 &&
    changes.every((change) => change.op.startsWith("model_group."))
  ) {
    const lines = modelGroupChangeLines(changes);
    return (
      <div className="space-y-1.5 rounded-ctl border border-border bg-white/60 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
        <div>
          <span className="text-faint">模型组属性 / 发布可见性变更，不直接改变客户端模型路由。</span>
        </div>
        {lines.map((line) => (
          <div key={line}>{line}</div>
        ))}
        <p className="text-[length:var(--text-caption)] text-faint">
          确认并重载后按新的模型组属性、对外发布与可见范围生效。
        </p>
      </div>
    );
  }

  const days = impact.window_days;
  const models = impact.model_groups;
  const orgKind = (kind: string | null) => (kind === "external" ? "外部" : kind === "internal" ? "内部" : "");
  return (
    <div className="space-y-1.5 rounded-ctl border border-border bg-white/60 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
      <div>
        <span className="text-faint">影响客户端模型 </span>
        <b className="font-semibold tabular-nums">{models.length}</b>
        <span className="text-faint"> 个</span>
        {models.length > 0 ? (
          <>
            <span className="text-faint">：</span>
            {models.map((model, index) => (
              <span key={model}>
                {index > 0 ? "、" : ""}
                <b className="font-mono font-medium">{model}</b>
                <span className="text-faint">{actionsOf(model)}</span>
              </span>
            ))}
          </>
        ) : (
          <span className="text-faint">（这份变更不涉及任何客户端模型，例如新建一个还没有接入点的接入方）</span>
        )}
      </div>
      <div>
        <span className="text-faint">组织 </span>
        <b className="font-semibold tabular-nums">{impact.organizations.length}</b>
        <span className="text-faint"> 个</span>
        {models.length > 0 ? (
          <>
            <span className="text-faint">（近 {days} 天调过这些模型的）</span>
            {impact.organizations.length === 0 ? (
              <span className="text-warn">：近 {days} 天没有调用记录（不代表没人用）</span>
            ) : (
              <>
                <span className="text-faint">：</span>
                {impact.organizations.map((org, index) => (
                  <span key={org.org_id}>
                    {index > 0 ? "、" : ""}
                    <b className="font-mono font-medium">{org.org_id}</b>
                    <span className="text-faint">
                      {orgKind(org.org_kind) ? "（" + orgKind(org.org_kind) + "，" : "（"}
                      {org.keys} 把密钥，{org.calls} 次）
                    </span>
                  </span>
                ))}
              </>
            )}
          </>
        ) : null}
      </div>
      <div>
        <span className="text-faint">密钥 </span>
        <b className="font-semibold tabular-nums">{impact.keys}</b>
        <span className="text-faint"> 把</span>
        {models.length > 0 ? <span className="text-faint">（近 {days} 天）</span> : null}
      </div>
      <p className="text-[length:var(--text-caption)] text-faint">
        密钥和模型在配置上没有绑定关系，所以组织与密钥是按近 {days} 天实际调过这些模型的用量估的。
      </p>
    </div>
  );
}

/** #481：随删除一并清理的成员关系影响面（页面与对话共用）。 */
function MemberImpactList({ impact }: { impact: MemberImpact }) {
  return (
    <div className="space-y-1">
      <div className="text-[length:var(--text-table)] text-ink-2">
        随删除一并清理的成员关系 <b className="font-semibold tabular-nums">{impact.count}</b> 人（含已停用成员关系）
      </div>
      {impact.members.length > 0 ? (
        <ul className="space-y-0.5 font-mono text-[length:var(--text-table)] text-muted-foreground">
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
  );
}

/** #481：组织删除预览/阻断清单：一次列全团队与密钥引用，并列出随删成员影响面。 */
function OrgDeletePreview({ info }: { info: OrgDeleteInfo }) {
  const teams = info.blocking.teams;
  const keys = info.blocking.keys;
  return (
    <div className="space-y-2 text-[length:var(--text-table)] leading-relaxed text-ink-2">
      {info.enabled ? (
        <p className="text-warn">启用中的组织不可删除，请先停用：{info.id}</p>
      ) : null}
      <div className="space-y-1">
        <div className="text-faint">
          团队引用 <b className="font-semibold tabular-nums">{teams.length}</b> 个
          {teams.length > 0 ? "（项目随团队列出，请先按既有规则清理项目再删团队）" : ""}
        </div>
        {teams.length > 0 ? (
          <ul className="space-y-0.5 font-mono text-[length:var(--text-table)]">
            {teams.map((team) => (
              <li key={team.id}>
                {team.name || team.team_alias || team.id}（{team.id}） · 项目 {team.project_count} 个 · {team.enabled ? "启用中" : "已停用"}
              </li>
            ))}
          </ul>
        ) : null}
      </div>
      <div className="space-y-1">
        <div className="text-faint">
          密钥引用 <b className="font-semibold tabular-nums">{keys.length}</b> 个
        </div>
        {keys.length > 0 ? (
          <ul className="space-y-0.5 font-mono text-[length:var(--text-table)]">
            {keys.map((key) => (
              <li key={key.id}>
                {key.key_prefix || key.id}（{key.id}） · {key.enabled ? "启用中" : "已停用"}
              </li>
            ))}
          </ul>
        ) : null}
      </div>
      <MemberImpactList impact={info.member_impact} />
    </div>
  );
}

export function ChangeDiff({ changes }: { changes: ChangeRow[] }) {
  if (changes.length === 0) {
    return <p className="text-[length:var(--text-section-title)] text-muted-foreground">这份变更没有可展示的差异。</p>;
  }

  return (
    <div className="space-y-2.5">
      {changes.map((change) => {
        if (change.org_delete) {
          return (
            <div key={change.op + change.id} className="rounded-ctl border border-border bg-white/70 px-3.5 py-3">
              <div className="mb-2 flex items-center gap-2">
                <span className="rounded-tag bg-warn/12 px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium text-warn">
                  删除
                </span>
                <span className="text-[length:var(--text-table)] text-faint">{operationLabel(change.op)}</span>
                <b className="font-mono text-[length:var(--text-section-title)] font-semibold">{change.id}</b>
              </div>
              <OrgDeletePreview info={change.org_delete} />
            </div>
          );
        }
        const meta = opLabels[change.op];
        const created = change.before === null && change.after !== null;
        const removed = change.after === null;
        const kind = removed ? "停用" : created ? "新增" : meta?.verb || "修改";
        const label = operationLabel(change.op);
        const legacyPairs = change.diff
          ? Object.entries(change.diff)
              .filter(([field]) => field !== "tenant_id")
              .map(([field, pair]) => ({ field, before: Array.isArray(pair) ? pair[0] : undefined, after: Array.isArray(pair) ? pair[1] : undefined }))
          : [];
        const fields = changedFields(change.before, change.after, change.op);
        const revokingRevoked = change.op === "key.revoke" && change.before?.enabled === false;
        return (
          <div key={change.op + change.id} className="rounded-ctl border border-border bg-white/70 px-3.5 py-3">
            <div className="mb-2 flex items-center gap-2">
              <span
                className={cn(
                  "rounded-tag px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium",
                  kind === "停用" || kind === "吊销" ? "bg-warn/12 text-warn" : created ? "bg-primary/10 text-primary" : "bg-foreground/6 text-ink-2",
                )}
              >
                {kind}
              </span>
              <span className="text-[length:var(--text-table)] text-faint">{label}</span>
              <b className="font-mono text-[length:var(--text-section-title)] font-semibold">{change.id}</b>
            </div>
            {legacyPairs.length > 0 ? (
              <dl className="grid grid-cols-1 gap-1.5">
                {legacyPairs.map((pair) => (
                  <div key={pair.field} className="flex items-baseline gap-2 text-[length:var(--text-section-title)]">
                    <dt className="w-[76px] shrink-0 text-faint">{fieldLabel(pair.field, change.op)}</dt>
                    <dd className="flex flex-wrap items-baseline gap-1.5 font-mono text-[length:var(--text-mono)]">
                      <span className="text-faint line-through decoration-faint/60">{formatValue(pair.field, pair.before, change.op)}</span>
                      <span className="text-faint">→</span>
                      <span className="text-ink-2">{formatValue(pair.field, pair.after, change.op)}</span>
                    </dd>
                  </div>
                ))}
              </dl>
            ) : removed ? (
              <p className="text-[length:var(--text-section-title)] text-muted-foreground">标记为停用（不删行，历史用量仍可回溯）。</p>
            ) : (
              <dl className="grid grid-cols-1 gap-1.5">
                {fields.map((field) => (
                  <div key={field} className="flex items-baseline gap-2 text-[length:var(--text-section-title)]">
                    <dt className="w-[76px] shrink-0 text-faint">{fieldLabel(field, change.op)}</dt>
                    {created ? (
                      <dd className="font-mono text-[length:var(--text-mono)] text-ink-2">{formatValue(field, change.after?.[field], change.op)}</dd>
                    ) : (
                      <dd className="flex flex-wrap items-baseline gap-1.5 font-mono text-[length:var(--text-mono)]">
                        <span className="text-faint line-through decoration-faint/60">
                          {formatValue(field, change.before?.[field], change.op)}
                        </span>
                        <span className="text-faint">→</span>
                        <span className="text-ink-2">{formatValue(field, change.after?.[field], change.op)}</span>
                      </dd>
                    )}
                  </div>
                ))}
                {fields.length === 0 ? <p className="text-[length:var(--text-section-title)] text-muted-foreground">内容与库里一致，不会产生改动。</p> : null}
              </dl>
            )}
            {revokingRevoked ? (
              <p className="mt-1.5 text-[length:var(--text-table)] text-faint">已经是吊销状态，这次不产生变化。</p>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}
