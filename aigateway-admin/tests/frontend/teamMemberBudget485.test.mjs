import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync } from "node:fs";
import { basename, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { registerHooks } from "node:module";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #485：团队成员预算配置与实时生效（页面入口、三入口一致、文案与权限显隐）。
// 测试方案：docs/test/485-团队成员预算配置与实时生效.md
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { buildQuotaUpsertOp, emptyQuotaDraft } = await import("../../src/lib/quotaForm.ts");
const { quotasForScopes } = await import("../../src/lib/identity.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const readSource = (relativePath) => {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
};

function walkSource(dir) {
  if (!existsSync(dir)) return [];
  const out = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) out.push(...walkSource(full));
    else if (/\.(tsx|ts)$/.test(entry.name)) out.push(full);
  }
  return out;
}

// 团队详情成员预算可由 TeamDetail 直接实现，也可抽到 TeamDetail 引用的新组件；
// 排除既有 EntityQuotaCard / v12 / identity 以免把其他入口的旧标记误算进来。
function teamMemberQuotaText(teamDetail) {
  const candidates = [...walkSource(join(sourceRoot, "components/app")), ...walkSource(join(sourceRoot, "lib"))];
  const extras = candidates.filter((full) => {
    const rel = relative(sourceRoot, full).replace(/\\/g, "/");
    if (rel === "components/app/EntityQuotaCard.tsx" || rel.startsWith("lib/v12") || rel.startsWith("lib/identity")) return false;
    const stem = basename(rel).replace(/\.(tsx|ts)$/, "");
    if (!teamDetail.includes(stem)) return false;
    const content = readFileSync(full, "utf8");
    return content.includes("team_member") && /fetchQuotas|\/api\/quotas/.test(content) && content.includes("未配置预算");
  });
  return [teamDetail, ...extras.map((full) => readFileSync(full, "utf8"))].join("\n");
}

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

test("AC-1 AC-4 团队详情成员行按 team_member:<team>:<user> 展示预算摘要与写入口，读取失败不阻塞", () => {
  const teamDetail = readSource("pages/TeamDetail.tsx");
  const quotaText = teamMemberQuotaText(teamDetail);

  assert.match(quotaText, /fetchQuotas/, "团队详情成员区复用 fetchQuotas 读取 /api/quotas");
  const initialFetch =
    /useEffect\(\(\)\s*=>\s*\{[\s\S]{0,1200}?(fetchQuotas|loadQuotas|reloadQuotas)/.test(quotaText) ||
    /useCallback\(\(\)\s*=>\s*\{[\s\S]{0,1500}?(fetchQuotas|loadQuotas|reloadQuotas)/.test(quotaText);
  assert.ok(initialFetch, "成员区加载时读取一次 /api/quotas，而不是逐成员请求");
  assert.match(quotaText, /team_member/, "成员预算按 team_member 作用域索引");
  assert.match(
    quotaText,
    /scope_kind\s*===\s*["']team_member["']|scope_kind\s*==\s*["']team_member["']|team_member:/,
    "预算索引使用 team_member 作用域（team_member:<团队>:<用户>）",
  );
  assert.match(quotaText, /member\.user_id/, "成员行用成员用户编号拼出 team_member scope_id");
  assert.match(quotaText, /未配置预算/, "未配置成员预算显示「未配置预算」而非 0");
  assert.match(quotaText, /配额读不了/, "读取失败显示「配额读不了」不伪造，不阻塞团队详情");
  assert.equal(
    /setError\([^)]*quota|quotaError[\s\S]{0,120}?setError\(/.test(quotaText),
    false,
    "配额读取失败不得写入团队详情整页错误态",
  );
  assert.match(quotaText, /QuotaFormSheet/, "成员预算复用共享 QuotaFormSheet 单作用域表单");
  assert.match(quotaText, /PlanApplyDialog/, "成员预算复用共享 PlanApplyDialog 预览确认与二次验证");
  assert.match(quotaText, /quota\.remove/, "移除成员预算产出 quota.remove 走预览确认与二次验证");
  assert.match(quotaText, /formatMicrosAmount|quotaLimitText/, "成员预算展示复用既有美元/上限格式化口径（与 #483 同源）");
  const refreshOk =
    (quotaText.match(/fetchQuotas/g) || []).length >= 2 ||
    /onApplied[\s\S]{0,400}?(fetchQuotas|loadQuotas|reloadQuotas|refreshQuotas|loadMemberQuotas|\w*[Qq]uota\w*\()/.test(quotaText) ||
    /onChanged[\s\S]{0,400}?(fetchQuotas|loadQuotas|reloadQuotas|refreshQuotas|loadMemberQuotas|\w*[Qq]uota\w*\()/.test(quotaText);
  assert.ok(refreshOk, "应用成功后刷新团队详情与配额（与用户详情同源同一策略行）");

  assert.match(quotaText, /QuotaFormSheet/, "团队详情引入共享配额表单");
  assert.match(quotaText, /can\("quota\.write"\)|canQuotaWrite/, "成员预算写入口按 quota.write 门控");
  assert.match(quotaText, /disabled=/, "团队停用或成员关系停用时写入口禁用");
  assert.match(
    quotaText,
    /团队成员关系已停用|成员关系已停用|成员已停用|团队已停用/,
    "写入口禁用需说明停用原因",
  );
  assert.match(quotaText, /配置预算|配置成员预算|配置配额/, "成员行提供配置入口");
  assert.match(quotaText, /编辑预算|编辑配额/, "已配置成员提供编辑入口");
  assert.match(quotaText, /移除配额|移除预算|onRemove/, "已配置成员提供移除入口");

  // 用户详情复用既有成员预算卡（同一 /api/quotas 与同一表单/确认链路）。
  const userDetail = readSource("pages/UserDetail.tsx");
  assert.match(userDetail, /kind:\s*"team_member"/, "用户详情成员预算卡覆盖 team_member 作用域");
  assert.match(userDetail, /team\.team_id\s*\+\s*":"\s*\+\s*user\.id|`team_member:\$\{/, "用户详情用 team:user 组合成员预算 scope_id");
  assert.match(userDetail, /canWrite=\{can\("quota\.write"\)\}/, "用户详情成员预算卡写入口按 quota.write 门控");
  const card = readSource("components/app/EntityQuotaCard.tsx");
  assert.match(card, /fetchQuotas/, "用户详情配额卡读取 /api/quotas（与团队详情同源）");
  assert.match(card, /QuotaFormSheet/, "用户详情配额卡复用共享表单");
  assert.match(card, /PlanApplyDialog/, "用户详情配额卡复用共享确认卡");
});

test("AC-1 AC-2 团队成员预算页面与聊天配额表单产出同一 quota.upsert / quota.remove 操作", async () => {
  const page = buildQuotaUpsertOp("team_member", "tm-a:u1", {
    ...emptyQuotaDraft(),
    period: "month",
    maxRequests: "180",
    maxTokens: "180000",
    maxAmount: "15",
    rpm: "18",
    tpm: "180",
    concurrency: "5",
    limitMode: "hard",
    overageAction: "reject",
    reason: "成员预算-485",
  });
  assert.equal(page.ok, true, JSON.stringify(page));
  assert.deepEqual(page.op, {
    op: "quota.upsert",
    scope_kind: "team_member",
    scope_id: "tm-a:u1",
    period: "month",
    limit_mode: "hard",
    overage_action: "reject",
    max_requests: 180,
    max_tokens: 180000,
    max_amount_micros: 15_000_000,
    rpm: 18,
    tpm: 180,
    concurrency: 5,
    reason: "成员预算-485",
  });

  const chat = await buildChatFormOutcome(
    "plan_quota_upsert",
    {
      scope_kind: "team_member",
      scope_id: "tm-a:u1",
      period: "month",
      max_requests: "180",
      max_tokens: "180000",
      max_amount: "15",
      rpm: "18",
      tpm: "180",
      concurrency: "5",
      limit_mode: "hard",
      overage_action: "reject",
      reason: "成员预算-485",
    },
    {},
    deps,
  );
  assert.equal(chat.type, "pending", JSON.stringify(chat));
  assert.equal(chat.ops.length, 1);
  assert.deepEqual(chat.ops[0], page.op, "对话表单与页面产出同一 quota.upsert 操作（金额美元换算整数微美元）");

  const remove = await buildChatFormOutcome(
    "plan_quota_remove",
    { scope_kind: "team_member", scope_id: "tm-a:u1" },
    {},
    deps,
  );
  assert.equal(remove.type, "pending", JSON.stringify(remove));
  assert.deepEqual(remove.ops, [{ op: "quota.remove", scope_kind: "team_member", scope_id: "tm-a:u1" }]);

  const sheet = readSource("components/app/QuotaFormSheet.tsx");
  assert.match(sheet, /team_member:\s*"团队成员"/, "配额表单范围标签含团队成员");
  assert.match(sheet, /buildQuotaUpsertOp\(currentScope\.kind, currentScope\.id, draft\)/, "配额表单产出同 quota.upsert 操作");
  assert.match(sheet, /op:\s*"quota\.remove"|onRemove/, "移除继续走 quota.remove 确认链路");
});

test("AC-1 AC-4 三处说明：组织层、密钥层与团队成员预算实时生效，其余作用域仍自动重载", () => {
  const sheet = readSource("components/app/QuotaFormSheet.tsx");
  const sheetText = sheet.replace(/\s+/g, "");
  assert.match(sheetText, /组织[^；。]{0,16}密钥[^；。]{0,16}团队成员/, "配额表单说明点名组织、密钥与团队成员预算");
  assert.match(sheetText, /不需要重载|免重载|立即生效/, "实时作用域保存或移除后立即生效、不需要重载");
  assert.match(sheetText, /自动重载|仍需重载/, "其他作用域确认后仍自动重载");
  assert.doesNotMatch(sheetText, /团队、团队成员、项目/, "不得再写团队成员仍需重载");
  assert.match(sheetText, /团队、项目、用户、Agent/, "其他作用域仍列出团队、项目、用户、Agent");

  const pending = readSource("pages/Pending.tsx");
  const compact = pending.replace(/\s+/g, "");
  assert.match(compact, /组织.{0,20}密钥.{0,20}团队成员/, "待重载页指纹说明点名组织层、密钥层与团队成员预算实时生效");
  assert.match(compact, /实时生效/, "指纹说明写明实时生效");
  assert.match(compact, /不计入/, "指纹说明写明不计入指纹");
  assert.doesNotMatch(compact, /组织层与密钥层配额实时生效/, "不得保留只列组织层与密钥层的旧指纹说明");
});

test("AC-4 可见行归属标识：团队成员预算只展示当前团队与当前成员标识，不渲染跨范围归属/来源字段", () => {
  // D-3 同根因（COO 2027-01-02 新规 + 设计补充）：
  // 受限角色可见行不展示可见范围外的团队/项目/归属人/来源标识；团队详情成员行与用户详情配额卡
  // 只按当前实体（当前团队 + 当前成员 / 当前用户 + 当前用户已加入团队）精确匹配策略行；
  // 可见性与计数不变（仅取匹配行）；平台超管/内部不受限角色由后端原始返回、前端原样匹配。
  const forbiddenFieldPattern = /\.(updated_by|team_id|team_name|project_id|project_name|default_project_id|owner|owner_id|subject_id|subject_name|organization_id|org_id)\b/;

  const teamDetail = readSource("pages/TeamDetail.tsx");
  assert.match(
    teamDetail,
    /policy\.scope_kind\s*===\s*["']team_member["']\s*&&\s*policy\.scope_id\s*===\s*memberScopeId\(userId\)/,
    "团队详情成员行只匹配当前页面团队 + 当前成员行的 team_member 策略，不泛匹配其他团队/项目行",
  );
  assert.match(
    teamDetail,
    /const memberScopeId = \(userId: string\) => team\.id \+ ":" \+ userId/,
    "成员预算 scope_id 只由当前页面团队编号与当前成员用户编号组成",
  );
  const memberSummary = teamDetail.match(/成员预算：[\s\S]{0,500}?<\/span>/);
  assert.ok(memberSummary, "团队详情成员行渲染预算摘要");
  assert.doesNotMatch(
    memberSummary[0],
    /scope_id|team_id|project_id|organization_id|owner|subject_id|team_name|project_name|updated_by/,
    "成员行预算摘要只显示数值与用量，不渲染跨范围归属/来源字段",
  );
  assert.match(
    teamDetail,
    /onClick=\{\(\) => openMemberQuotaForm\(member\.user_id, label\)\}/,
    "成员预算配置入口只使用当前成员行编号与展示名",
  );
  assert.match(
    teamDetail,
    /scopes=\{quotaFormMember \? \[\{ kind: "team_member", id: memberScopeId\(quotaFormMember\.user_id\), label: quotaFormMember\.label \}\] : \[\]\}/,
    "成员预算表单只带当前团队 + 当前成员的单作用域，不附带其他团队/项目作用域",
  );
  assert.doesNotMatch(
    teamDetail,
    /memberPolicies[\s\S]{0,120}?\.(team_id|project_id|owner|subject_id|updated_by|team_name|project_name)\b/,
    "成员预算渲染不读取跨范围归属/来源字段",
  );

  const userDetail = readSource("pages/UserDetail.tsx");
  const userCard = userDetail.match(/<EntityQuotaCard[\s\S]{0,800}?\/>/);
  assert.ok(userCard, "用户详情成员预算卡复用 EntityQuotaCard");
  assert.match(userCard[0], /data\.teams\.map\(/, "用户详情成员预算作用域只来自当前用户已加入团队");
  assert.match(
    userCard[0],
    /id:\s*team\.team_id\s*\+\s*":"\s*\+\s*user\.id/,
    "用户详情成员预算 scope_id 由当前用户已加入团队与当前用户编号组成",
  );
  assert.doesNotMatch(
    userCard[0],
    /project_id|project_name|owner|owner_id|subject_id|updated_by/,
    "用户详情成员预算卡作用域只引用当前用户已加入团队与当前用户，不引用项目/归属人/来源字段",
  );

  const card = readSource("components/app/EntityQuotaCard.tsx");
  assert.match(card, /quotasForScopes\(allPolicies, scopes\)/, "配额卡只渲染与当前实体作用域匹配的策略行");
  assert.doesNotMatch(card, forbiddenFieldPattern, "配额卡不渲染跨范围归属/来源字段");
  const sheet = readSource("components/app/QuotaFormSheet.tsx");
  assert.doesNotMatch(sheet, forbiddenFieldPattern, "配额表单只展示作用域编号与配额字段，不渲染归属/来源字段");

  // 纯函数：即使 /api/quotas 返回了带归属/来源字段的跨范围行，配额卡也按当前实体作用域精确过滤，
  // 跨范围团队/项目行不渲染、不参与计数；匹配行原样保留。
  const policies = [
    { scope_kind: "user", scope_id: "u1", period: "month" },
    {
      scope_kind: "team_member", scope_id: "tm-a:u1", period: "month",
      team_id: "tm-a", project_id: "p-a", owner: "u1", updated_by: "root",
    },
    {
      scope_kind: "team_member", scope_id: "tm-b:u1", period: "month",
      team_id: "tm-b", team_name: "团队 B", project_id: "p-b", project_name: "项目 B",
      owner: "u1", subject_id: "tm-b:u1", updated_by: "root",
    },
    { scope_kind: "team", scope_id: "tm-a", period: "month" },
  ];
  const scopes = [
    { kind: "user", id: "u1", label: "Alice" },
    { kind: "team_member", id: "tm-a:u1", label: "团队 A · Alice" },
  ];
  const picked = quotasForScopes(policies, scopes);
  assert.deepEqual(
    picked.map((row) => row.scope_kind + ":" + row.scope_id),
    ["user:u1", "team_member:tm-a:u1"],
    "仅渲染当前用户与当前团队/当前成员的作用域行，跨范围团队/项目行不渲染",
  );
  assert.equal(picked.length, 2, "可见行计数只含当前实体作用域，不因跨范围行变化");
  const pickedText = JSON.stringify(picked);
  for (const foreign of ["tm-b", "p-b", "团队 B", "项目 B", "subject_id"]) {
    assert.equal(pickedText.includes(foreign), false, `前端可见行不展示范围外/归属来源标识：${foreign}`);
  }
});
