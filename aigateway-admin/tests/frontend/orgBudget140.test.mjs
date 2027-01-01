import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks, stripTypeScriptTypes } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #140：配置组织预算与组织模型上限（美元口径、免重载说明、双线一致、权限入口）。
// 设计：docs/design/140-配置组织预算与组织模型上限.md。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const {
  buildQuotaUpsertOp,
  emptyQuotaDraft,
  quotaPolicyToDraft,
} = await import("../../src/lib/quotaForm.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const readSource = (relativePath) => {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
};

// changeFormat.ts 依赖 TSX 组件与 import.meta.env；纯函数测试剥掉 import 后用桩加载，避免引入 React。
const changeFormatSource = readSource("components/app/changeFormat.ts")
  .replace(/^import .*from "@\/lib\/endpoints";$/m, "const modalityLabel = {}; const protocolLabel = {};")
  .replace(/^import .*from "@\/components\/app\/ProviderLogo";$/m, "const logoGlyphLabel = (value) => String(value);")
  .replace(/^import .*from "@\/lib\/keys";$/m, "const orgKindLabel = {}; const subjectKindLabel = {};")
  .replace(/^import .*from "@\/lib\/dictionary";$/m, "const dictionaryKindText = (value) => String(value);")
  .replace(/^import .*from "@\/lib\/time";$/m, "const utcStamp = (value) => String(value);");
const changeFormatModule = await import(
  "data:text/javascript;base64," +
    Buffer.from(stripTypeScriptTypes(changeFormatSource, { mode: "strip" })).toString("base64")
);
const { fieldLabel, formatValue } = changeFormatModule;

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

test("共享配额契约：对话配额表单只认 max_amount 美元并整数换算，旧字段不参与拼装", async () => {
  const draft = {
    ...emptyQuotaDraft(),
    period: "month",
    maxRequests: "100",
    maxTokens: "1000",
    maxAmount: "5",
    rpm: "10",
    limitMode: "hard",
    overageAction: "reject",
    reason: "预算",
  };
  const pageOp = buildQuotaUpsertOp("org", "org-fin", draft);
  assert.equal(pageOp.ok, true, JSON.stringify(pageOp));
  const chat = await buildChatFormOutcome(
    "plan_quota_upsert",
    {
      scope_kind: "org",
      scope_id: "org-fin",
      period: "month",
      max_requests: "100",
      max_tokens: "1000",
      max_amount: "5",
      rpm: "10",
      limit_mode: "hard",
      overage_action: "reject",
      reason: "预算",
    },
    {},
    deps
  );
  assert.equal(chat.type, "pending", JSON.stringify(chat));
  assert.deepEqual(chat.ops[0], pageOp.op, "对话与页面配额操作结构一致，op 仍提交整数 max_amount_micros");
  assert.equal(chat.ops[0].max_amount_micros, 5_000_000);
  assert.equal("max_amount" in chat.ops[0], false, "op 不保留 max_amount 美元文本字段");

  // 精确换算：不经过浮点、不丢精度、不四舍五入
  for (const [text, micros] of [
    ["0.000001", 1],
    ["0.1", 100_000],
    ["1.234567", 1_234_567],
    ["12.5", 12_500_000],
    ["0", 0],
    ["-1", -1],
    ["9007199254.740991", 9_007_199_254_740_991],
  ]) {
    const result = await buildChatFormOutcome(
      "plan_quota_upsert",
      { scope_kind: "org", scope_id: "org-fin", period: "month", max_amount: text },
      {},
      deps
    );
    assert.equal(result.type, "pending", `${text}: ${JSON.stringify(result)}`);
    assert.equal(result.ops[0].max_amount_micros, micros, text);
  }
  const blank = await buildChatFormOutcome(
    "plan_quota_upsert",
    { scope_kind: "org", scope_id: "org-fin", period: "month", max_amount: "" },
    {},
    deps
  );
  assert.equal(blank.type, "pending");
  assert.equal("max_amount_micros" in blank.ops[0], false, "留空不出现在 op 里");

  // 非法金额：可读提示并拒绝产出计划
  for (const bad of ["1.0000001", "-2", "abc", "1e3", "12.", "1,000", "9007199254.740992"]) {
    const result = await buildChatFormOutcome(
      "plan_quota_upsert",
      { scope_kind: "org", scope_id: "org-fin", period: "month", max_amount: bad },
      {},
      deps
    );
    assert.equal(result.type, "notice", `${bad}: ${JSON.stringify(result)}`);
    assert.ok(result.text.length > 0, bad);
    assert.match(result.text, /金额/, bad);
  }

  // 旧字段不参与：只带旧字段时不得被当作美元或微单位金额拼进 op
  const legacyOnly = await buildChatFormOutcome(
    "plan_quota_upsert",
    { scope_kind: "org", scope_id: "org-fin", period: "month", max_amount_micros: "5000000" },
    {},
    deps
  );
  if (legacyOnly.type === "pending") {
    assert.equal("max_amount_micros" in legacyOnly.ops[0], false, "旧字段不得被静默解释为金额");
  } else {
    assert.equal(legacyOnly.type, "notice");
  }
  const both = await buildChatFormOutcome(
    "plan_quota_upsert",
    {
      scope_kind: "org",
      scope_id: "org-fin",
      period: "month",
      max_amount: "5",
      max_amount_micros: "5000000",
    },
    {},
    deps
  );
  if (both.type === "pending") {
    assert.equal(both.ops[0].max_amount_micros, 5_000_000, "只按 max_amount 美元换算");
  } else {
    assert.equal(both.type, "notice");
  }
});

test("AC-2 对话配额预填占位与页面 quotaPolicyToDraft 一致", () => {
  const policy = {
    scope_kind: "org",
    scope_id: "org-a",
    period: "month",
    max_amount_micros: 5_000_000,
    max_tokens: 100_000,
    max_requests: 100,
    rpm: 10,
    tpm: 100,
    concurrency: 5,
    limit_mode: "soft",
    overage_action: "alert",
    reason: "原始组织预算",
    usage: { requests: 0, tokens: 0, spent_micros: 0, unpriced_tokens: 0 },
    used_percent: null,
  };
  const draft = quotaPolicyToDraft(policy, "org", "org-a");
  assert.deepEqual(
    draft,
    {
      period: "month",
      maxRequests: "100",
      maxTokens: "100000",
      maxAmount: "5",
      rpm: "10",
      tpm: "100",
      concurrency: "5",
      limitMode: "soft",
      overageAction: "alert",
      reason: "原始组织预算",
    },
    "页面 quotaPolicyToDraft 的字段与格式是对话预填的对照基准"
  );
});

test("AC-1 对话组织表单提交模型上限：新建/保留/修改/清空/旧库不发空名单", async () => {
  const edited = await buildChatFormOutcome(
    "plan_org_upsert",
    {
      id: "org-a",
      kind: "internal",
      enabled: "true",
      name: "研发部",
      cost_center: "CC-1001",
      models: "m-alpha, m-beta",
    },
    { contact_name: "张三（测试联系人）", contact_email: "owner-140@example.com", models_supported: "1" },
    deps
  );
  assert.equal(edited.type, "pending", JSON.stringify(edited));
  assert.deepEqual(edited.ops[0].models, ["m-alpha", "m-beta"]);
  assert.equal(edited.ops[0].contact_name, "张三（测试联系人）", "联系人仍原样带回");
  assert.equal(edited.ops[0].name, "研发部", "修改模型上限不影响其它字段");
  assert.equal(edited.ops[0].cost_center, "CC-1001");
  assert.equal(edited.ops[0].enabled, true);

  const chineseComma = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-a", kind: "internal", enabled: "true", models: " m-alpha，m-beta " },
    { models_supported: "1" },
    deps
  );
  assert.equal(chineseComma.type, "pending");
  assert.deepEqual(chineseComma.ops[0].models, ["m-alpha", "m-beta"]);

  const cleared = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-a", kind: "internal", enabled: "true", models: "" },
    { models_supported: "1" },
    deps
  );
  assert.equal(cleared.type, "pending");
  assert.deepEqual(cleared.ops[0].models, [], "清空输入提交空名单，表示不再额外限制");

  const created = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-new", kind: "internal", enabled: "true", name: "新组织", models: "m-beta" },
    { models_supported: "1" },
    deps
  );
  assert.equal(created.type, "pending");
  assert.deepEqual(created.ops[0].models, ["m-beta"], "新建组织可同时设置模型上限");

  // 老库缺列（models_supported=0）：未填不发 models，避免误清空/误写
  const oldBlank = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-old", kind: "internal", enabled: "true", name: "老库改名", models: "" },
    { models_supported: "0" },
    deps
  );
  assert.equal(oldBlank.type, "pending");
  assert.equal("models" in oldBlank.ops[0], false, "旧库缺列且未填模型时不发送 models");
  assert.equal(oldBlank.ops[0].name, "老库改名", "其他保存照常");

  // 老库缺列但用户填了模型：提交出去由网关缺列校验拒绝并提示先迁移
  const oldFilled = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-old", kind: "internal", enabled: "true", name: "老库改名", models: "m-alpha" },
    { models_supported: "0" },
    deps
  );
  assert.equal(oldFilled.type, "pending");
  assert.deepEqual(oldFilled.ops[0].models, ["m-alpha"], "填写模型时照常提交，交给网关失败关闭并提示迁移");
});

test("AC-1 页面组织表单模型字段纳入共享校验并在旧库缺列时隐藏", () => {
  const form = readSource("components/app/OrganizationFormSheet.tsx");
  assert.match(form, /canModels = editing \? organization\.models !== undefined : hasModelsColumn/, "页面按列是否存在控制模型字段显隐");
  assert.match(form, /\{canModels \? \(/, "旧库缺列时隐藏模型上限字段");
  assert.match(form, /validateForm\("org_upsert", values\)/, "提交前走共享表单校验");
  const validateAt = form.indexOf('validateForm("org_upsert", values)');
  const valuesStart = form.lastIndexOf("const values:", validateAt);
  assert.ok(valuesStart >= 0 && validateAt > valuesStart, "应能找到提交值构造与校验调用");
  const valuesBlock = form.slice(valuesStart, validateAt);
  assert.match(valuesBlock, /models:\s*[^,\n]*(modelsText|trimmedModels|models)/, "模型文本要纳入共享表单校验");
  assert.match(form, /mapped\.models|errors\.models|fieldErrors\.models/, "模型字段错误要映射到字段级提示");
  assert.match(form, /error=\{fieldErrors\.models\}/, "模型字段展示字段级错误");
  assert.match(form, /hasModelsColumn/, "页面表单接收身份库是否有 models 列的结论");

  const page = readSource("pages/Organizations.tsx");
  assert.match(page, /hasModelsColumn/, "组织列表页要探测 rows 是否带 models 键");
  assert.match(page, /hasModelsColumn=\{hasModelsColumn\}/, "新建/编辑表单传入旧库缺列结论");
});

test("AC-2 页面配额卡、变更记录与确认卡按美元展示金额", () => {
  assert.equal(fieldLabel("max_amount_micros", "quota.upsert"), "金额上限（美元）");
  assert.equal(formatValue("max_amount_micros", 5_000_000, "quota.upsert"), "$5");
  assert.equal(formatValue("max_amount_micros", 1, "quota.upsert"), "$0.000001");
  assert.equal(formatValue("max_amount_micros", 1_250_000, "quota.upsert"), "$1.25");

  const card = readSource("components/app/EntityQuotaCard.tsx");
  assert.match(card, /import \{[^}]*formatMicrosAmount[^}]*\} from "@\/lib\/money"/, "配额卡复用统一金额格式化");
  assert.doesNotMatch(card, /quotaLimitText\(policy\.max_amount_micros\)/, "配额卡金额上限不得直接显示微单位原值");
  assert.match(
    card,
    /formatMicrosAmount\([^)\n]*max_amount_micros[^)\n]*USD[^)\n]*\)/,
    "配额卡金额上限按美元格式化"
  );
  assert.match(card, /policy\.max_amount_micros === null \? "继承"/, "null 显示继承");

});

test("AC-2 确认卡重载行按计划返回的 reload_required 展示", () => {
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /report\.reload_required/, "确认卡重载行按计划返回的 reload_required 展示");
  assert.match(dialog, /"不需要重载"/, "reload_required=false 显示不需要重载");
  assert.match(dialog, /需要，应用后会自动重载/, "reload_required=true 显示需要重载");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(shared, /是否需要重载：/, "共享确认卡渲染是否需要重载行");
  assert.match(shared, /confirm\.reload/, "共享确认卡按计划投影的 reload 文案展示");
});

test("AC-2 配额表单与通用配额页说明区分实时作用域与其他作用域，并拦截非法金额", () => {
  const sheet = readSource("components/app/QuotaFormSheet.tsx");
  const sheetText = sheet.replace(/\s+/g, "");
  // #485：实时作用域扩展为组织层、密钥层与团队成员预算
  assert.match(sheetText, /组织.{0,16}密钥.{0,16}团队成员/, "配额表单说明要区分组织层、密钥层与团队成员预算实时作用域");
  assert.match(sheetText, /不需要重载|免重载|立即生效/, "实时作用域保存或移除不需要重载");
  assert.match(sheetText, /自动重载|仍需重载/, "其他作用域确认后自动重载");
  assert.doesNotMatch(sheetText, /团队、团队成员、项目/, "不得再写团队成员仍需重载");
  assert.doesNotMatch(sheetText, /生效需要网关重载（确认后会自动重载）/, "不得保留旧的统一重载说明");

  const gov = readSource("pages/Governance.tsx");
  assert.match(gov, /金额上限（美元）/, "通用配额页金额输入标签改美元");
  assert.doesNotMatch(gov, /金额上限（1e-6）/, "通用配额页不得保留微单位标签");
  assert.match(gov, /from "@\/lib\/quotaForm"/, "通用配额页复用页面配额纯函数");
  assert.match(gov, /buildQuotaUpsertOp/, "通用配额页提交前走同一美元校验/换算");
  assert.match(gov, /quotaPolicyToDraft/, "通用配额页编辑预填与页面表单同一映射");
  assert.match(gov, /formatMicrosAmount\(\s*row\.max_amount_micros\s*,\s*"USD"\s*\)/, "表格金额上限按美元展示");
  assert.match(gov, /formatMicrosAmount\(\s*row\.usage\.spent_micros\s*,\s*"USD"\s*\)/, "表格已用金额按美元展示");
  assert.doesNotMatch(gov, /formatNumber\(row\.max_amount_micros\)/, "不得直接显示微单位金额上限");
  assert.doesNotMatch(gov, /金额 \{row\.usage\.spent_micros\}/, "不得直接显示微单位已用金额");
  assert.doesNotMatch(gov, /max_amount_micros: row\.max_amount_micros === null/, "编辑预填不得直接回填微单位字符串");
  assert.doesNotMatch(gov, /for \(const field of \["max_amount_micros"/, "提交循环不得再把 max_amount_micros 当普通整数截断");
});

test("AC-3 待重载页指纹说明注明组织层/密钥层配额与团队成员预算实时生效不计入", () => {
  const pending = readSource("pages/Pending.tsx");
  const compact = pending.replace(/\s+/g, "");
  for (const name of ["接入点", "接入方", "模型组", "配额策略", "选路策略", "超时重试", "熔断阈值", "统计时区"]) {
    assert.ok(compact.includes(name), `指纹说明仍要列出 ${name}`);
  }
  assert.match(compact, /组织.{0,20}密钥.{0,20}团队成员/, "指纹说明点名组织层、密钥层与团队成员预算");
  assert.match(compact, /实时生效/, "指纹说明写明实时生效");
  assert.match(compact, /不计入/, "指纹说明写明这些实时作用域预算不计入指纹");
});

test("AC-4 组织模型上限与组织预算写入口按权限门控", () => {
  const detail = readSource("pages/OrganizationDetail.tsx");
  assert.match(detail, /canWrite=\{can\("quota\.write"\)\}/, "组织详情配额卡按 quota.write 显隐写入口");
  assert.match(detail, /const canWrite = can\("identity\.write"\)/, "组织编辑入口按 identity.write 门控");
  const card = readSource("components/app/EntityQuotaCard.tsx");
  assert.match(card, /canWrite \? \(/, "配额卡配置/编辑/移除按钮按 canWrite 门控");
  assert.match(card, /canWrite = false/, "配额卡默认不显示写入口");
  const sheet = readSource("components/app/QuotaFormSheet.tsx");
  assert.doesNotMatch(sheet, /can\("quota\.write"\)/, "配额表单不自行判权，由入口与后端裁决");
  const page = readSource("pages/Organizations.tsx");
  assert.match(page, /const canWrite = can\("identity\.write"\)/, "组织列表新建/编辑/启停入口按 identity.write 门控");
  assert.doesNotMatch(page, /canWrite \|\||canWrite = true/, "不得绕过权限判断显示组织写入口");
});
