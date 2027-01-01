import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks, stripTypeScriptTypes } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    // changeFormat.ts 只从 ProviderLogo / dictionary 取展示辅助；测试不渲染 React，给最小桩即可执行真实纯函数。
    if (specifier === "@/components/app/ProviderLogo" || /\/ProviderLogo(?:\.tsx?)?$/.test(specifier)) {
      return {
        url: "data:text/javascript,export function logoGlyphLabel(value) { return value; }",
        shortCircuit: true,
      };
    }
    if (specifier === "@/lib/dictionary" || /\/dictionary(?:\.ts)?$/.test(specifier)) {
      return {
        url: "data:text/javascript,export function dictionaryKindText(value) { return value; }",
        shortCircuit: true,
      };
    }
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #92：在组织上标注成本中心（页面/对话成本中心拼装、旧库缺列降级、展示与权限入口）。
// 设计：docs/design/92-组织成本中心标注.md（design-review PASS，提交 7901742c）。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { formErrorMap } = await import("../../src/lib/formValidation.ts");
const changeFormat = await import("../../src/components/app/changeFormat.ts");

// organizations.ts 顶部读 Vite 的 import.meta.env；剥离类型并替换后按 ESM 导入，测真实纯函数。
let organizationsLib = {};
try {
  const raw = readFileSync(new URL("../../src/lib/organizations.ts", import.meta.url), "utf8")
    .replaceAll("import.meta.env", "({})");
  const js = stripTypeScriptTypes(raw, { mode: "strip" });
  organizationsLib = await import("data:text/javascript;base64," + Buffer.from(js).toString("base64"));
} catch {
  organizationsLib = {};
}

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function assertSourceMatches(source, pattern, message) {
  assert.ok(pattern.test(source), message);
}

function assertSourceNotMatches(source, pattern, message) {
  assert.ok(!pattern.test(source), message);
}

function requireOrgHelper(name) {
  const fn = organizationsLib[name];
  assert.equal(
    typeof fn,
    "function",
    `src/lib/organizations.ts 需导出纯函数 ${name}（#92 页面成本中心口径契约）`
  );
  return fn;
}

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

test("AC-1/AC-2 对话成本中心设置/修改/留空清空省略字段且不误清空其他字段（既有口径守住）", async () => {
  const defaults = {
    contact_name: "  张三（测试联系人）  ",
    contact_email: "legacy@@bad",
    models: "m-alpha",
  };

  // 设置 / 修改：新值进入 op；隐藏联系人原样带回（不 trim、不校验）；models 不提交
  const set = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-a", kind: "internal", enabled: "true", name: "财务部（测试）", cost_center: "CC-3003" },
    defaults,
    deps
  );
  assert.equal(set.type, "pending");
  assert.deepEqual(set.ops, [
    {
      op: "org.upsert",
      id: "org-a",
      kind: "internal",
      enabled: true,
      name: "财务部（测试）",
      cost_center: "CC-3003",
      contact_name: "  张三（测试联系人）  ",
      contact_email: "legacy@@bad",
    },
  ]);
  assert.equal("models" in set.ops[0], false, "对话绝不提交模型上限，由网关保留原值");

  // 正常值两侧空白按既有口径 trim
  const trimmed = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-a", kind: "internal", enabled: "true", name: "财务部（测试）", cost_center: " CC-3004 " },
    {},
    deps
  );
  assert.equal(trimmed.ops[0].cost_center, "CC-3004");

  // 留空（空串）＝清空：省略 cost_center 字段；名称/类型/启用/联系人保留，models 不提交
  const cleared = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-a", kind: "internal", enabled: "true", name: "财务部（测试）", cost_center: "" },
    defaults,
    deps
  );
  assert.equal(cleared.type, "pending");
  assert.equal("cost_center" in cleared.ops[0], false, "留空清空应省略 cost_center 字段");
  assert.equal(cleared.ops[0].name, "财务部（测试）");
  assert.equal(cleared.ops[0].kind, "internal");
  assert.equal(cleared.ops[0].enabled, true);
  assert.equal(cleared.ops[0].contact_name, "  张三（测试联系人）  ", "只改成本中心不得误清联系人");
  assert.equal(cleared.ops[0].contact_email, "legacy@@bad");
  assert.equal("models" in cleared.ops[0], false);

  // 未提供 cost_center（旧库预填不返回键时只提交其他字段）：op 不带该键，其他字段照常
  const omitted = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-old", kind: "internal", enabled: "true", name: "老组织（测试）" },
    defaults,
    deps
  );
  assert.equal(omitted.type, "pending");
  assert.equal("cost_center" in omitted.ops[0], false);
  assert.equal(omitted.ops[0].name, "老组织（测试）");
  assert.equal(omitted.ops[0].contact_name, "  张三（测试联系人）  ");

  // 旧库对话表单仍保留成本中心输入框：用户填值会进入 op，由网关预览按缺列拒绝
  const oldDbFilled = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-old", kind: "internal", enabled: "true", name: "老组织（测试）", cost_center: "CC-OLD" },
    {},
    deps
  );
  assert.equal(oldDbFilled.ops[0].cost_center, "CC-OLD");
});

test("AC-2 对话仅空白成本中心原样带入不视为清空", async () => {
  const defaults = {
    contact_name: "  张三（测试联系人）  ",
    contact_email: "legacy@@bad",
  };
  const blank = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-a", kind: "internal", enabled: "true", name: "财务部（测试）", cost_center: "   " },
    defaults,
    deps
  );
  assert.equal(blank.type, "pending");
  assert.equal(blank.ops[0].cost_center, "   ", "仅空白不得被 trim 成空串或省略（不能当清空）");
  assert.equal(blank.ops[0].contact_name, "  张三（测试联系人）  ", "只改成本中心不得误清联系人");
  assert.equal("models" in blank.ops[0], false);

  const tabOnly = await buildChatFormOutcome(
    "plan_org_upsert",
    { id: "org-a", kind: "internal", enabled: "true", name: "财务部（测试）", cost_center: "\t" },
    {},
    deps
  );
  assert.equal(tabOnly.ops[0].cost_center, "\t", "制表符等仅空白同样原样带入");
});

test("AC-1 表单成本中心错误按字段映射与预览差异文案/清空显示 —（既有口径守住）", () => {
  const longError = "成本中心 最长 64 个字（现在 65 个）";
  const controlError = "成本中心 不能包含控制字符";
  const longMapped = formErrorMap([{ field: "cost_center", label: "成本中心（可选）", message: longError }]);
  assert.ok(longMapped.cost_center?.includes(longError), "超长按 cost_center 字段映射到表单错误");
  const controlMapped = formErrorMap([{ field: "cost_center", label: "成本中心（可选）", message: controlError }]);
  assert.ok(controlMapped.cost_center?.includes(controlError), "控制字符按 cost_center 字段映射到表单错误");

  // 预览确认框与变更记录页共用 changeFormat：字段名「成本中心」、改前改后、清空显示 —
  assert.equal(changeFormat.fieldLabel("cost_center", "org.upsert"), "成本中心");
  assert.equal(changeFormat.formatValue("cost_center", "CC-1001", "org.upsert"), "CC-1001");
  assert.equal(changeFormat.formatValue("cost_center", null, "org.upsert"), "—");
  assert.equal(changeFormat.formatValue("cost_center", "", "org.upsert"), "—");
  assert.deepEqual(
    changeFormat.changedFields(
      { cost_center: "CC-1001", name: "财务部（测试）", kind: "internal", contact_name: "张三（测试联系人）" },
      { cost_center: "CC-9002", name: "财务部（测试）", kind: "internal", contact_name: "张三（测试联系人）" },
      "org.upsert"
    ),
    ["cost_center"],
    "只改成本中心时差异只列成本中心，不误列名称/类型/联系人"
  );
  assert.deepEqual(
    changeFormat.changedFields(
      { cost_center: "CC-9002", name: "财务部（测试）", kind: "internal" },
      { cost_center: null, name: "财务部（测试）", kind: "internal" },
      "org.upsert"
    ),
    ["cost_center"],
    "清空成本中心进入差异，改后显示 —"
  );
});

test("AC-1/AC-3 页面成本中心纯函数契约：空串省略、仅空白原样、清空显示 —、旧库缺列探测", () => {
  const forOp = requireOrgHelper("orgCostCenterForOp");
  assert.equal(forOp("CC-1001"), "CC-1001");
  assert.equal(forOp(" CC-1001 "), "CC-1001");
  assert.equal(forOp(""), undefined, "留空（空串）省略字段＝清空");
  assert.equal(forOp("   "), "   ", "仅空白原样带入，交给网关预览拒绝");
  assert.equal(forOp("\t"), "\t");
  assert.equal(forOp(null), undefined);
  assert.equal(forOp(undefined), undefined);

  const display = requireOrgHelper("orgCostCenterDisplay");
  assert.equal(display({ id: "org-a", cost_center: "CC-9002" }), "CC-9002");
  assert.equal(display({ id: "org-a", cost_center: null }), "—", "有列未填或清空后显示 —");
  assert.equal(display({ id: "org-a", cost_center: "" }), "—");
  assert.equal(display({ id: "org-a" }), null, "接口缺 cost_center 键时不显示");
  assert.equal(display(null), null);

  const hasColumn = requireOrgHelper("orgHasCostCenterColumn");
  assert.equal(hasColumn([{ id: "org-a", cost_center: "CC-1" }], null), true);
  assert.equal(hasColumn([{ id: "org-a", cost_center: null }], null), true, "有列未填（null）仍算有列");
  assert.equal(hasColumn([{ id: "org-a" }], null), false, "行缺 cost_center 键即旧库缺列");
  const schemaWithout = {
    kind: "ok",
    info: {
      keys: {
        tables: [
          {
            name: "organizations",
            columns: ["id", "tenant_id", "kind", "enabled", "name", "contact_name", "contact_email", "models"],
          },
        ],
      },
    },
  };
  assert.equal(
    hasColumn([], schemaWithout),
    false,
    "空表时按 GET /api/gateway/schema 的 keys.tables 中 organizations 列清单判断缺列"
  );
  const schemaWith = {
    kind: "ok",
    info: { keys: { tables: [{ name: "organizations", columns: ["id", "name", "cost_center"] }] } },
  };
  assert.equal(hasColumn([], schemaWith), true);
  for (const unavailable of [
    null,
    undefined,
    { kind: "unreachable" },
    { kind: "ok", info: { keys: { tables: [] } } },
    { kind: "ok", info: {} },
  ]) {
    assert.equal(
      hasColumn([], unavailable),
      true,
      "取不到结构报告（或报告里没有 organizations 列清单）按 #199 回退为显示，由网关预览拒绝兜底"
    );
  }
});

test("AC-1/AC-3 页面与详情接线：旧库隐藏列与输入并显示迁移说明、详情按接口键展示成本中心", () => {
  const page = readSource("pages/Organizations.tsx");
  assertSourceMatches(page, /fetchGatewaySchema|gateway\/schema/, "空表时读取既有 GET /api/gateway/schema");
  assertSourceMatches(page, /orgHasCostCenterColumn/, "列表用统一纯函数判定成本中心列");
  const header = page.slice(page.indexOf("<TableHeader>"), page.indexOf("</TableHeader>"));
  assertSourceMatches(header, /hasCostCenterColumn/, "成本中心表头按列能力条件渲染");
  assertSourceMatches(header, /成本中心/);
  const body = page.slice(page.indexOf("<TableBody>"), page.indexOf("</TableBody>"));
  assertSourceMatches(body, /hasCostCenterColumn/, "成本中心单元格按列能力条件渲染");
  assertSourceMatches(body, /cost_center/, "单元格展示 org.cost_center（空显示 —）");
  assertSourceMatches(page, /admin migrate --keys/, "缺列时列表显示升级/迁移说明");
  assertSourceMatches(page, /hasCostCenterColumn=\{hasCostCenterColumn\}/, "列表把列能力传给新建/编辑表单");

  const form = readSource("components/app/OrganizationFormSheet.tsx");
  assertSourceMatches(form, /canCostCenter \?/, "缺列时隐藏成本中心输入项");
  assertSourceMatches(form, /admin migrate --keys/, "表单旧库文案带升级/迁移指引（admin migrate --keys）");

  const detail = readSource("pages/OrganizationDetail.tsx");
  assertSourceMatches(detail, /orgCostCenterDisplay\(organization\)/, "详情页按接口键展示成本中心（缺键不显示）");
  const labelAt = detail.indexOf("成本中心：");
  assert.ok(labelAt >= 0, "详情头部显示「成本中心：{值}」（未填 —）");
  const snippet = detail.slice(Math.max(0, labelAt - 400), labelAt + 400);
  assertSourceMatches(
    snippet,
    /orgCostCenterDisplay|\?|&&|!== null|!== undefined/,
    "详情页仅在接口带 cost_center 键时渲染，缺键不显示"
  );
});

test("AC-1/AC-2 页面组织表单成本中心拼装接线：使用统一口径且不把仅空白当清空", () => {
  const form = readSource("components/app/OrganizationFormSheet.tsx");
  assertSourceMatches(
    form,
    /orgCostCenterForOp/,
    "页面表单用统一成本中心拼装口径（空串省略、仅空白原样、与对话同口径）"
  );
  assertSourceNotMatches(
    form,
    /if \(canCostCenter && trimmedCostCenter\) op\.cost_center = trimmedCostCenter;/,
    "不得把仅空白 trim 成空串后当清空（省略字段）"
  );
  assertSourceMatches(form, /validateForm\("org_upsert", values\)/, "提交前走共享表单校验（超长/控制字符按字段拒绝）");
  assertSourceMatches(form, /mapped\.cost_center/, "表单校验错误按 cost_center 字段展示");
  assertSourceMatches(form, /if \(canContact && trimmedContactName\) op\.contact_name = trimmedContactName;/);
  assertSourceMatches(form, /if \(canContact && trimmedContactEmail\) op\.contact_email = trimmedContactEmail;/);
  assertSourceMatches(form, /if \(canModels && /, "编辑/提交保留模型上限，不误清空");
  assertSourceMatches(form, /留空保存即清空/, "表单说明区分留空清空");
});

test("AC-4 页面组织写入口按 identity.write 门控（既有口径守住）", () => {
  const page = readSource("pages/Organizations.tsx");
  const detail = readSource("pages/OrganizationDetail.tsx");
  for (const [name, source] of [
    ["pages/Organizations.tsx", page],
    ["pages/OrganizationDetail.tsx", detail],
  ]) {
    assertSourceMatches(source, /const canWrite = can\("identity\.write"\);/, `${name} 按 identity.write 门控写入口`);
    assertSourceNotMatches(source, /canWrite = true|canWrite \|\|/, `${name} 不得绕过权限判断显示写入口`);
  }
  assertSourceMatches(page, /<OrganizationFormSheet/, "列表页复用组织表单");
  assertSourceMatches(detail, /<OrganizationFormSheet/, "详情页复用组织表单");
});
