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

// 议题 #91：签发时默认应用 / 工具引用（页面与 ChatUI 两线、确认卡拒绝文案、列表/详情与字典引用数展示）。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { keyCreateOp } = await import("../../src/lib/keys.ts");

let changesModule = {};
try {
  const raw = readFileSync(new URL("../../src/lib/changes.ts", import.meta.url), "utf8")
    .replaceAll("import.meta.env", "({})");
  const js = stripTypeScriptTypes(raw, { mode: "strip" });
  changesModule = await import("data:text/javascript;base64," + Buffer.from(js).toString("base64"));
} catch {
  changesModule = {};
}

const adminRoot = fileURLToPath(new URL("../..", import.meta.url));
const sourceRoot = join(adminRoot, "src");

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function readAdminFile(relativePath) {
  const full = join(adminRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少管理面文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

test("AC-1 页面与 ChatUI 签发默认应用/工具产出同一 key.create，表单与列表/详情展示接线齐全", async () => {
  const pageOp = keyCreateOp({
    user_id: "user-1",
    organization_id: "org-fin",
    project_id: "payment-gateway",
    application_id: "payment-ui",
    tool_id: "billing-bot",
    note: "默认归属",
  });
  assert.deepEqual(pageOp, {
    op: "key.create",
    user_id: "user-1",
    organization_id: "org-fin",
    project_id: "payment-gateway",
    application_id: "payment-ui",
    tool_id: "billing-bot",
    note: "默认归属",
  });
  const chatOutcome = await buildChatFormOutcome("plan_key_create", {
    user_id: "user-1",
    organization_id: "org-fin",
    project_id: "payment-gateway",
    application_id: "payment-ui",
    tool_id: "billing-bot",
    note: "默认归属",
  });
  assert.equal(chatOutcome.type, "pending");
  assert.deepEqual(chatOutcome.ops[0], pageOp, "页面与 ChatUI 两线产出同一 key.create 操作");
  assert.equal(chatOutcome.title, "对话表单：签发密钥 user-1");

  // 只填默认应用或只填默认工具时，未填的项不带键
  const onlyApp = await buildChatFormOutcome("plan_key_create", {
    user_id: "user-1",
    organization_id: "org-fin",
    application_id: "payment-ui",
  });
  assert.deepEqual(onlyApp.ops[0], keyCreateOp({ user_id: "user-1", organization_id: "org-fin", application_id: "payment-ui" }));
  assert.equal("tool_id" in onlyApp.ops[0], false);
  const onlyTool = await buildChatFormOutcome("plan_key_create", {
    user_id: "user-1",
    organization_id: "org-fin",
    tool_id: "billing-bot",
  });
  assert.equal(onlyTool.ops[0].tool_id, "billing-bot");
  assert.equal("application_id" in onlyTool.ops[0], false);

  // 页面签发抽屉：两个输入、服务端共享校验、逐字段错误回填与 key.create 组装
  const formSheet = readSource("components/app/KeyFormSheet.tsx");
  for (const marker of [
    'id="key-application"',
    'id="key-tool"',
    'fetchFormSpec("key_create")',
    'validateForm("key_create", values)',
    "application_id: application",
    "tool_id: tool",
    "next.application = mapped.application_id",
    "next.tool = mapped.tool_id",
    "application_id: application || undefined",
    "tool_id: tool || undefined",
  ]) {
    assert.ok(formSheet.includes(marker), `KeyFormSheet 缺少默认应用/工具接线：${marker}`);
  }
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /<KeyFormSheet[\s\S]*?onSubmit=/, "Keys 页把签发表单结果交给确认框");
  assert.match(keysPage, /<PlanApplyDialog[\s\S]*?onSecret=/, "Keys 页把一次性明文回调传给确认框");
  const configForms = readAdminFile("server/chat/forms/config_forms.py");
  const keyCreateStart = configForms.indexOf('"key_create": {');
  const keyCreateEnd = configForms.indexOf('"key_revoke": {', keyCreateStart);
  assert.ok(keyCreateStart >= 0 && keyCreateEnd > keyCreateStart, "config_forms.py 缺少 key_create 表单");
  const keyCreateBlock = configForms.slice(keyCreateStart, keyCreateEnd);
  assert.ok(keyCreateBlock.includes('_field("application_id"'), "ChatUI key_create 表单应有默认应用字段");
  assert.ok(keyCreateBlock.includes('_field("tool_id"'), "ChatUI key_create 表单应有默认工具字段");
  const prefills = readAdminFile("server/chat/prefills/config_prefills.py");
  assert.match(prefills, /"application_id": str\(args\.get\("application_id"\) or ""\)/);
  assert.match(prefills, /"tool_id": str\(args\.get\("tool_id"\) or ""\)/);

  // 密钥列表 / 详情展示默认应用与默认工具
  assert.ok(keysPage.includes("k.default_application_id") && keysPage.includes("k.default_tool_id"), "密钥列表展示默认应用/工具");
  const keyDetail = readSource("pages/KeyDetail.tsx");
  // #98 设计 §1：详情页把默认归属拆成默认项目/默认应用/默认工具三项并列。
  assert.ok(
    keyDetail.includes("默认项目") && keyDetail.includes("默认应用") && keyDetail.includes("默认工具"),
    "密钥详情并列展示默认项目、默认应用与默认工具",
  );
  assert.ok(
    keyDetail.includes("key.default_project_id") &&
      keyDetail.includes("key.default_application_id") &&
      keyDetail.includes("key.default_tool_id"),
    "密钥详情读取默认项目、默认应用与默认工具字段",
  );

  // 归属字典默认密钥数按条目实时展示
  const dictionaryPage = readSource("pages/Dictionary.tsx");
  assert.ok(dictionaryPage.includes("默认密钥数"), "归属字典页有默认密钥数列");
  assert.ok(dictionaryPage.includes("entry.default_key_count"), "归属字典页渲染每条条目的默认密钥数");
});

test("AC-2 预览拒绝文案在共享确认卡展示且确认按钮禁用，表单校验错误可读", async () => {
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /report\.errors\.length > 0/, "报告有错误时展示拒绝区域");
  assert.match(dialog, /report\.errors\.map\(\(item\)/, "逐条渲染网关拒绝原因");
  assert.match(dialog, /校验没通过/, "拒绝区域有可读标题");
  assert.match(dialog, /extraDisabled=\{!report\?\.ok/, "报告未通过时确认按钮禁用");
  assert.match(dialog, /previewError=\{planError\}/, "计划请求错误（如形状校验 422）交给共享确认卡展示");
  assert.match(dialog, /setPlanError\(e\.message\)/, "计划失败时记录服务端返回的原因");

  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(shared, /!loading && previewError \?/, "共享确认卡展示 previewError");
  assert.match(shared, /\{previewError\}/, "共享确认卡输出 previewError 文本");
  assert.match(shared, /!confirm\.confirmable/, "确认信息不可确认时禁用确认按钮");
  assert.match(shared, /Boolean\(extraDisabled\)/, "extraDisabled 参与确认按钮禁用");

  // changes.planChange：422 形状校验错误带出服务端原因；通过时原样返回 report.errors
  const planChange = changesModule.planChange;
  assert.equal(typeof planChange, "function", "changes.ts 应导出 planChange");
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({
          error: "form_validation_failed",
          detail: "应用编号 非法（1 到 64 字节，只含字母、数字和 - _ . / :）：Bad App",
        }),
        { status: 422, headers: { "content-type": "application/json" } },
      );
    await assert.rejects(
      () => planChange([{ op: "key.create", user_id: "user-1" }], "签发", undefined, { kind: "key_create", values: {} }),
      /应用编号 非法/,
    );
    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({
          change_id: "c-91",
          exit_code: 2,
          report: {
            ok: false,
            changes: [],
            errors: [
              "应用不在归属字典：app-none（先在归属字典里建好并启用）",
              "工具 tool-off 已停用，不能作为新密钥的默认工具：tool-off",
            ],
            reload_required: false,
          },
          change_token: null,
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    const planned = await planChange([{ op: "key.create", application_id: "app-none", tool_id: "tool-off" }], "签发");
    assert.equal(planned.report.ok, false);
    assert.equal(planned.change_token, null);
    assert.ok(planned.report.errors.some((item) => item.includes("应用不在归属字典")));
    assert.ok(planned.report.errors.some((item) => item.includes("工具") && item.includes("已停用")));
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("AC-3 停用条目后字典页仍展示条目与引用数，提示已签发密钥照常可用", () => {
  const dictionaryPage = readSource("pages/Dictionary.tsx");
  assert.match(dictionaryPage, /rows\.filter\(\(row\) => row\.kind === activeKind\)/, "字典页按类型过滤，不按启用状态隐藏停用条目");
  assert.ok(dictionaryPage.includes("entry.default_key_count"), "停用条目仍显示默认密钥数");
  assert.ok(dictionaryPage.includes("新密钥的默认应用 / 工具必须引用这里启用的条目；停用不会让已签发密钥失效"));
  const formSheet = readSource("components/app/DictionaryFormSheet.tsx");
  assert.ok(formSheet.includes("停用后不能再作为新密钥的默认应用 / 工具；已签发密钥照常可用。"));
});

test("AC-4 旧库缺字典能力时字典页展示迁移提示，签发抽屉不依赖字典接口", () => {
  const dictionaryPage = readSource("pages/Dictionary.tsx");
  assert.ok(dictionaryPage.includes("dictionary_not_ready"), "字典页识别缺字典能力错误码");
  assert.match(dictionaryPage, /admin migrate --keys/, "字典页提示先运行迁移命令");
  const formSheet = readSource("components/app/KeyFormSheet.tsx");
  assert.equal(formSheet.includes("fetchDictionary"), false, "签发表单不提前查归属字典");
  assert.equal(formSheet.includes("/api/dictionary"), false, "签发表单不直接调用归属字典接口");
});
