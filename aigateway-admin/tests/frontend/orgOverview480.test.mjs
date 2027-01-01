import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #480：组织目录与详情全貌（页面列与空态、配额三态、模型上限三态、近 7 天趋势、对话/A2UI 接线）。
// 测试方案：docs/test/480-组织目录与详情全貌.md
const identity = await import("../../src/lib/identity.ts");
const organizations = await import("../../src/lib/organizations.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function readServerFile(relativePath) {
  const full = join(sourceRoot, "..", "server", relativePath);
  assert.equal(existsSync(full), true, `缺少服务端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

/** 读取页面源码并拼接它从 @/ 引入的本地模块，避免把展示纯函数放去新 lib 时误判。 */
function readWithImports(relativePath, seen = new Set()) {
  const full = join(sourceRoot, relativePath);
  if (!existsSync(full) || seen.has(full)) return "";
  seen.add(full);
  const text = readFileSync(full, "utf8");
  let out = text;
  for (const match of text.matchAll(/from\s+"@\/([^"]+)"/g)) {
    const rel = match[1];
    for (const candidate of [rel + ".ts", rel + ".tsx", rel + "/index.ts", rel + "/index.tsx"]) {
      if (existsSync(join(sourceRoot, candidate))) {
        out += "\n" + readWithImports(candidate, seen);
        break;
      }
    }
  }
  return out;
}

/** 合并错误 message 与共享错误码映射，兼容「fetch 抛可读文案」和「页面按 code 映射」两种实现。 */
function errorReadable(error) {
  const mapped = error && error.code ? identity.identityErrorText(error.code) : null;
  return [error?.message ?? "", ...(Array.isArray(mapped) ? mapped : [])].join(" ");
}

test("AC-1 组织目录列与空态：成员数/团队数/项目数/近 30 天调用量/配额余量，未配置与算不出可区分且不伪造 0", () => {
  const page = readSource("pages/Organizations.tsx");
  const pageWithDeps = readWithImports("pages/Organizations.tsx");
  const header = page.slice(page.indexOf("<TableHeader>"), page.indexOf("</TableHeader>"));
  assert.ok(header.length > 0, "组织目录应有表头");
  assert.match(header, /成员数/, "列名改为「成员数」");
  assert.doesNotMatch(header, /主体数/, "表头不得再出现「主体数」");
  assert.match(header, /团队/, "目录应有团队数列");
  assert.match(header, /项目/, "目录应有项目数列");
  assert.match(header, /近\s*30\s*天|近30天/, "目录应有近 30 天调用量列");
  assert.match(header, /配额/, "目录应有配额余量列");

  for (const token of ["team_count", "project_count", "calls_30d", "usage", "quota"]) {
    assert.ok(page.includes(token), `Organizations.tsx 需读取/渲染 ${token}`);
  }
  assert.match(pageWithDeps, /未配置预算/, "目录与对话同文案「未配置预算」");
  assert.match(pageWithDeps, /暂时无法计算/, "目录与对话同文案「暂时无法计算」");
  assert.match(pageWithDeps, /reason_text/, "不可计算时展示后端统一原因文案 reason_text");
  assert.match(pageWithDeps, /not_configured/, "仅 status=not_configured 才显示未配置预算");
  assert.match(pageWithDeps, /unavailable/, "status=unavailable 显示暂时无法计算");
  assert.doesNotMatch(page, /calls_30d\s*(\?\?|\|\|)\s*0/, "用量算不出来时不得把 calls_30d 兜底成 0");
  assert.match(pageWithDeps, /formatMicrosAmount/, "配额金额按既有美元格式化函数展示");

  const orgLib = readSource("lib/organizations.ts");
  for (const token of ["team_count", "project_count", "calls_30d", "usage", "quota", "reason_text", "policy"]) {
    assert.ok(orgLib.includes(token), `lib/organizations.ts 类型需包含 ${token}`);
  }
});

test("AC-1 目录配额余量展示口径：按正上限维度展示余量，策略无正上限按值显示不限/禁止/未设上限", () => {
  const pageWithDeps = readWithImports("pages/Organizations.tsx");
  for (const token of ["remaining", "max_requests", "max_tokens", "max_amount_micros", "used_percent"]) {
    assert.ok(pageWithDeps.includes(token), `目录配额余量展示需读取 ${token}`);
  }
  for (const text of ["不限", "禁止", "未设上限"]) {
    assert.ok(pageWithDeps.includes(text), `策略在但无正上限时按值显示「${text}」`);
  }
  assert.match(pageWithDeps, /未配置预算/, "无策略显示「未配置预算」");
  assert.match(pageWithDeps, /暂时无法计算/, "算不出来显示「暂时无法计算：原因」");
});

test("AC-2 组织详情概览、模型上限三态、近 7 天趋势与团队/项目行计数接线", () => {
  const detail = readSource("pages/OrganizationDetail.tsx");
  const detailWithDeps = readWithImports("pages/OrganizationDetail.tsx");
  assert.match(detail, /summary/, "详情概览读取接口返回的 summary");
  for (const field of ["subject_count", "key_count", "enabled_key_count", "team_count", "project_count"]) {
    assert.ok(detail.includes(field), `详情概览需接入 summary.${field}`);
  }
  assert.match(detail, /trend_7d/, "详情趋势使用接口返回的 usage.trend_7d");
  assert.match(detailWithDeps, /近\s*7\s*天/, "详情展示近 7 天调用趋势");
  assert.match(detailWithDeps, /unavailable/, "趋势不可读时按 unavailable 显示原因");
  assert.match(detailWithDeps, /reason_text/, "趋势不可读时展示原因文案，不显示假 0");
  assert.match(detail, /未设置（不限）/, "模型上限未设置时显示「未设置（不限）」");
  assert.match(detail, /未迁移/, "旧库缺 models 列时详情提示未迁移");
  assert.match(
    detail,
    /organization\.models\s*(?:===|!==)\s*undefined|["']models["']\s+in\s+organization|models\s*(?:===|!==)\s*undefined/,
    "详情按 models 键是否存在区分未迁移与未设置",
  );
  assert.match(detail, /member_count/, "团队行展示成员数");
  assert.match(detail, /project_count/, "团队行展示项目数");
  assert.match(detail, /key_count/, "团队行/项目行展示密钥数");
  assert.match(detail, /<EntityQuotaCard/, "详情保留配额卡");
  assert.match(detail, /scopes=\{\[\{\s*kind:\s*"org"/, "配额卡仍按组织作用域读取");

  const orgLib = readSource("lib/organizations.ts");
  for (const token of ["summary", "trend_7d", "quota", "OrganizationDetailPayload"]) {
    assert.ok(orgLib.includes(token), `lib/organizations.ts 需包含 ${token}`);
  }
});

test("AC-2 配额卡与 /governance 三态：可读不变、未配置预算、配额不可算、用量不可算", () => {
  const card = readWithImports("components/app/EntityQuotaCard.tsx");
  for (const field of ["read_status", "read_reason_text", "usage_status", "usage_reason_text"]) {
    assert.ok(card.includes(field), `EntityQuotaCard 需使用 /api/quotas 新状态字段 ${field}`);
  }
  assert.match(card, /未配置预算/, "可读且无策略显示「未配置预算」");
  assert.match(card, /配额暂时无法计算/, "read_status=unavailable 显示「配额暂时无法计算：原因」");
  assert.match(card, /用量暂时无法计算/, "usage_status=unavailable 显示「用量暂时无法计算：原因」");
  assert.match(card, /not_configured|未配置预算/, "未配置与不可算分支可区分");
  assert.doesNotMatch(card, /未配置该实体的配额或预算/, "读不到策略不得显示为未配置");

  const governance = readWithImports("pages/Governance.tsx");
  for (const field of ["read_status", "read_reason_text", "usage_status", "usage_reason_text"]) {
    assert.ok(governance.includes(field), `Governance 需使用 /api/quotas 新状态字段 ${field}`);
  }
  assert.match(governance, /配额暂时无法计算/, "/governance 配额读不了显示原因");
  assert.match(governance, /用量暂时无法计算/, "/governance 策略在但用量读不了显示原因");
  assert.match(governance, /formatMicrosAmount\(\s*row\.max_amount_micros\s*,\s*"USD"\s*\)/, "可读时 /governance 表格展示不变");

  const v12 = readSource("lib/v12.ts");
  for (const field of ["read_status", "read_reason", "read_reason_text", "usage_status", "usage_reason", "usage_reason_text"]) {
    assert.ok(v12.includes(field), `lib/v12.ts 配额类型需包含 ${field}`);
  }
});

test("AC-2/AC-4 404 与 503 可读错误文案：组织未找到不泄露、旧库提示 admin migrate --keys", async () => {
  const originalFetch = globalThis.fetch;
  const stubFetch = (status, body) => {
    globalThis.fetch = async () =>
      new Response(JSON.stringify(body), {
        status,
        headers: { "content-type": "application/json" },
      });
  };
  try {
    stubFetch(404, { error: "organization_not_found" });
    let notFoundError = null;
    await assert.rejects(organizations.fetchOrganizationDetail("ghost"), (error) => {
      notFoundError = error;
      return true;
    });
    const orgSource = readWithImports("pages/OrganizationDetail.tsx") + "\n" + readWithImports("lib/organizations.ts");
    const readable404 = errorReadable(notFoundError);
    const mapped404 =
      /organization_not_found[\s\S]{0,400}未找到该组织|未找到该组织[\s\S]{0,400}organization_not_found/.test(orgSource);
    assert.ok(
      (readable404.includes("未找到该组织") && readable404.includes("无权查看")) || mapped404,
      "组织 404 需给可读提示「未找到该组织，或当前账号无权查看」",
    );

    const notReady = {
      error: "identity_model_not_ready",
      detail: "身份库还没有新身份模型表/列（缺：teams），先运行 admin migrate --keys <path> 补齐",
    };
    stubFetch(503, notReady);
    let detailError = null;
    await assert.rejects(organizations.fetchOrganizationDetail("org-old"), (error) => {
      detailError = error;
      return true;
    });
    assert.match(errorReadable(detailError), /admin migrate --keys/, "详情旧库 503 给出迁移提示");

    stubFetch(503, notReady);
    let listError = null;
    await assert.rejects(organizations.fetchOrganizations(), (error) => {
      listError = error;
      return true;
    });
    const orgPage = readSource("pages/Organizations.tsx");
    const readable503 = errorReadable(listError);
    const mapped503 =
      /identity_model_not_ready[\s\S]{0,500}admin migrate --keys|STORE_ERRORS[\s\S]{0,2000}identity_model_not_ready/.test(orgPage);
    assert.ok(
      readable503.includes("admin migrate --keys") || mapped503,
      "目录旧库 503 需可读并提示 admin migrate --keys",
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("AC-4 可见行归属标识脱敏展示接线：页面与 A2UI 的团队/项目列只消费后端行值，不回落 subject_id/default_project_id", () => {
  const detail = readSource("pages/OrganizationDetail.tsx");
  assert.match(detail, /key\.team_id\s*\?\?\s*"—"/, "详情密钥行团队列使用后端 team_id，空值显示 —");
  assert.match(detail, /key\.project_id\s*\?\?\s*"—"/, "详情密钥行项目列使用后端 project_id，空值显示 —");
  assert.doesNotMatch(
    detail,
    /key\.(?:subject_id|subject_name|default_project_id)/,
    "详情页不得从 subject_id/subject_name/default_project_id 回落展示归属标识",
  );

  const a2ui = readServerFile("chat/a2ui.py");
  const start = a2ui.indexOf('if name == "organization_detail":');
  const end = a2ui.indexOf('if name == "list_users":', start);
  assert.ok(start >= 0 && end > start, "a2ui.py 需有 organization_detail 组织详情块");
  const orgBlock = a2ui.slice(start, end);
  assert.match(orgBlock, /key\.get\("team_id"\)\s*or\s*"—"/, "A2UI 团队列消费后端脱敏后的 team_id");
  assert.match(orgBlock, /key\.get\("project_id"\)\s*or\s*"—"/, "A2UI 项目列消费后端脱敏后的 project_id");
  assert.doesNotMatch(
    orgBlock,
    /subject_id|subject_name|default_project_id/,
    "A2UI 组织详情块不得渲染密钥归属人/默认项目等隐藏标识字段",
  );
  assert.doesNotMatch(orgBlock, /contact_name|contact_email/, "A2UI 组织详情块不得渲染联系人");
});

test("AC-3/AC-4 对话组织工具与 A2UI 后端接线：动态注册、只读、无联系人/时间线/凭据，目录与详情块由结果生成", () => {
  const a2ui = readServerFile("chat/a2ui.py");
  assert.match(a2ui, /if name == "list_organizations":/, "A2UI 需为 list_organizations 生成组件");
  assert.match(a2ui, /if name == "organization_detail":/, "A2UI 需为 organization_detail 生成组件");
  for (const token of ["team_count", "project_count", "calls_30d", "reason_text", "未配置预算", "暂时无法计算"]) {
    assert.ok(a2ui.includes(token), `A2UI 组织渲染需包含 ${token}`);
  }
  for (const token of ["summary", "trend_7d", "未设置（不限）"]) {
    assert.ok(a2ui.includes(token), `A2UI 组织详情渲染需包含 ${token}`);
  }
  const tools = readServerFile("chat/tools.py");
  assert.match(tools, /"name": "organization_detail"/, "工具声明需包含 organization_detail");
  assert.match(tools, /def tool_organization_detail|"organization_detail":/, "工具需有 organization_detail 处理函数");
  for (const token of ["scope_for_ctx", "can_see_org", "models_status", "trend_7d"]) {
    assert.ok(tools.includes(token), `对话组织工具需包含 ${token}`);
  }
  assert.match(tools, /CONTEXT_AWARE_TOOLS\s*=\s*\{[\s\S]{0,900}"organization_detail"/, "organization_detail 注册到 CONTEXT_AWARE_TOOLS");
  assert.match(tools, /CONTEXT_AWARE_TOOLS\s*=\s*\{[\s\S]{0,900}"list_organizations"/, "list_organizations 注册到 CONTEXT_AWARE_TOOLS");

  const permissions = readServerFile("auth/permissions.py");
  assert.match(permissions, /"organization_detail":\s*"identity\.read"/, "organization_detail 动作映射 identity.read");

  // 页面、详情、对话与 A2UI 均不渲染密钥哈希/明文/口令字段
  const orgPage = readSource("pages/Organizations.tsx");
  const orgDetail = readSource("pages/OrganizationDetail.tsx");
  for (const [name, source] of [["Organizations.tsx", orgPage], ["OrganizationDetail.tsx", orgDetail]]) {
    assert.doesNotMatch(source, /key_hash|key_prefix|password|reauth_token/, `${name} 不得渲染密钥哈希/口令字段`);
  }
  assert.doesNotMatch(a2ui, /contact_name|contact_email/, "A2UI 组织块不得渲染组织联系人");
});
