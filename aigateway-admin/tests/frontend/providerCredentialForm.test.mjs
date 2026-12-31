import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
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

const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { deriveCredentialRef } = await import("../../src/lib/providers.ts");
const { buildProviderWizardSubmit } = await import("../../src/lib/providerWizardOps.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const requireSource = (...parts) => {
  const full = join(sourceRoot, ...parts);
  assert.ok(existsSync(full), `缺少文件：src/${parts.join("/")}`);
  return readFileSync(full, "utf8");
};

test("AC-1 对话接入方表单提交按编号生成凭证变量名并保留隐藏默认值", async () => {
  assert.equal(deriveCredentialRef("deepseek"), "DEEPSEEK_API_KEY");
  assert.equal(deriveCredentialRef("mini-max"), "MINI_MAX_API_KEY");
  assert.equal(deriveCredentialRef("123-x"), "KEY_123_X_API_KEY");
  assert.equal(deriveCredentialRef("My.Provider-2"), "MY_PROVIDER_2_API_KEY");

  const created = await buildChatFormOutcome("plan_provider_upsert", {
    id: " mini-max ",
    name: " Mini Max ",
    enabled: "true",
  });
  assert.deepEqual(created, {
    type: "pending",
    title: "对话表单：新建 / 修改接入方 mini-max",
    ops: [
      {
        op: "provider.upsert",
        id: "mini-max",
        name: "Mini Max",
        credential_ref: "MINI_MAX_API_KEY",
        enabled: true,
      },
    ],
  });

  const edited = await buildChatFormOutcome(
    "plan_provider_upsert",
    { id: "legacy", name: "Legacy 新名", enabled: "true" },
    { credential_ref: "LEGACY_CUSTOM_API_KEY" }
  );
  assert.ok("ops" in edited, edited.notice);
  assert.equal(edited.ops[0].credential_ref, "LEGACY_CUSTOM_API_KEY");
  assert.equal(edited.ops[0].name, "Legacy 新名");
});

test("AC-1 页面新建向导与编辑抽屉自动生成凭证变量名且无手填字段", () => {
  const template = {
    preset_id: "deepseek",
    name: "DeepSeek",
    family: null,
    protocols: [],
    base_urls: {},
    icon_key: "deepseek",
    brand_color: "#4d6bfe",
    website: null,
    api_key_url: null,
    default_models: [],
  };
  const outcome = buildProviderWizardSubmit({
    template,
    id: "verify-119",
    name: "验证接入方",
    secret: "sk-unique-119-page",
    website: "",
    apiKeyUrl: "",
    sortOrder: "",
    models: [],
    selectedModels: new Set(),
    subTemplates: [],
    subs: [],
    subscriptionId: "",
    providers: [],
    endpoints: [],
  });
  assert.ok("ops" in outcome, outcome.notice);
  const upsert = outcome.ops.find((op) => op.op === "provider.upsert");
  const secret = outcome.ops.find((op) => op.op === "provider.set_secret");
  assert.ok(upsert, "向导提交应生成 provider.upsert");
  assert.ok(secret, "更换密钥应单独生成 provider.set_secret（新建与首次设密钥分两步）");
  assert.equal(upsert.credential_ref, "VERIFY_119_API_KEY");
  assert.equal(upsert.name, "验证接入方");
  assert.ok(outcome.ops.indexOf(upsert) < outcome.ops.indexOf(secret), "先建接入方再落密钥");

  const wizard = requireSource("components/app/ProviderWizard.tsx");
  assert.match(wizard, /id="nw-id"/, "新建向导应有接入方编号输入");
  assert.match(wizard, /id="nw-name"/, "新建向导应有展示名输入");
  assert.match(wizard, /id="nw-secret"/, "新建向导应有密钥输入");
  assert.match(wizard, /type="password"/, "新建向导密钥输入必须是密码框");
  assert.doesNotMatch(wizard, /credential_ref|凭证变量名/, "新建向导不应出现凭证变量名手填字段");

  const editSheet = requireSource("components/app/ProviderEditSheet.tsx");
  assert.match(editSheet, /credential_ref:\s*provider\.credential_ref/, "编辑接入方应原样带回库内凭证变量名");
  assert.doesNotMatch(editSheet, /凭证变量名/, "编辑抽屉不应出现凭证变量名手填字段");
  const editInputs = editSheet.match(/id="[^"]+"/g) ?? [];
  assert.ok(editInputs.includes('id="pv-id"'), "编辑抽屉保留编号只读展示");
  assert.ok(editInputs.includes('id="pv-name"'), "编辑抽屉保留展示名输入");
  assert.ok(!editInputs.some((attr) => attr.includes("credential")), "编辑抽屉没有凭证变量名输入框");

  const providers = requireSource("pages/Providers.tsx");
  assert.match(providers, /const \[create, \.\.\.rest\] = ops;/, "新建向导提交按两段确认拆分");
  assert.match(providers, /给新建的接入方配密钥与线路（第 2 段）/, "新建接入方与首次设密钥分两步确认");
  assert.match(providers, /const steps: Pending\[\] = \[\{ title, ops: \[create\] \}\];/, "第一段先只创建接入方");
});

test("AC-2 对话与页面更换密钥表单均为密码框且提交后清空", async () => {
  const outcome = await buildChatFormOutcome("plan_provider_set_secret", {
    id: " deepseek ",
    secret: "sk-unique-119-chat",
  });
  assert.deepEqual(outcome, {
    type: "pending",
    title: "对话表单：更换接入方 deepseek 的上游密钥",
    ops: [{ op: "provider.set_secret", id: "deepseek", secret: "sk-unique-119-chat" }],
  });
  assert.ok(!outcome.title.includes("sk-unique-119-chat"), "确认标题不能回显密钥明文");

  const surface = requireSource("components/app/a2ui/A2uiSurface.tsx");
  assert.match(surface, /type=\{field\.type === "password" \? "password" : undefined\}/, "A2UI 表单密码字段必须渲染为密码框");
  assert.match(surface, /if \(field\.type === "password"\) cleared\[field\.name\] = ""/, "密码框提交后必须清空");
  assert.match(surface, /setValues\(cleared\)/, "清空后的值要写回表单状态");
  const submitAt = surface.indexOf("onAction(");
  const clearAt = surface.indexOf('if (field.type === "password") cleared[field.name] = ""');
  assert.ok(submitAt >= 0 && clearAt > submitAt, "清空必须在提交之后执行");

  const secretSheet = requireSource("components/app/ProviderSecretSheet.tsx");
  const passwordInputs = secretSheet.match(/type="password"/g) ?? [];
  assert.ok(passwordInputs.length >= 2, "页面换密钥的密钥与再输一遍都必须是密码框");
  assert.match(secretSheet, /setSecret\(""\)/, "打开/切换接入方时清空密钥输入");
  assert.match(secretSheet, /setAgain\(""\)/, "打开/切换接入方时清空确认输入");
  assert.match(secretSheet, /\{ op: "provider\.set_secret", id: provider\.id, secret: value \}/, "页面换密钥生成同一 provider.set_secret 操作");
  assert.match(secretSheet, /只写不读|界面只显示掩码与指纹/, "页面换密钥文案应说明只写不读与只显示掩码/指纹");
});

test("AC-3 双线共用计划确认与当前密码二次验证接线", () => {
  const agent = requireSource("components/app/AgentPanel.tsx");
  assert.match(agent, /<PlanApplyDialog/, "对话线确认框使用统一 PlanApplyDialog");
  assert.match(agent, /ops=\{pending\?\.ops \?\? null\}/, "对话线把 provider.set_secret 操作交给统一确认框");
  assert.match(agent, /onSecret=/, "对话线确认框保留签发明文回调");

  const providers = requireSource("pages/Providers.tsx");
  const detail = requireSource("pages/ProviderDetail.tsx");
  for (const [name, source] of [
    ["Providers.tsx", providers],
    ["ProviderDetail.tsx", detail],
  ]) {
    assert.match(source, /from "@\/components\/app\/ProviderSecretSheet"/, `${name} 使用密码框换密钥抽屉`);
    assert.match(source, /from "@\/components\/app\/PlanApplyDialog"/, `${name} 使用统一确认框`);
    assert.match(source, /<ProviderSecretSheet/, `${name} 挂载换密钥抽屉`);
    assert.match(source, /<PlanApplyDialog/, `${name} 挂载统一确认框`);
    assert.match(source, /\{ op: "provider\.set_secret"|ProviderSecretSheet[\s\S]*setPending\(/, `${name} 换密钥操作进入统一计划确认`);
  }
  assert.match(providers, /const canWrite = can\("config\.write"\)/, "接入方清单按 config.write 控制写入口");
  assert.match(providers, /\{canWrite \? \(/, "接入方清单写入口按配置写权限显示");
  assert.match(providers, /\(canWrite \|\| canProbe\) \? <DropdownMenu>/, "卡片操作菜单按写/探测权限控制显示");

  const dialog = requireSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /reauthForChange\(usableToken, password\)/, "敏感操作应用前必须用当前密码换一次性再验证凭证");
  assert.match(dialog, /import \{ ActionConfirmDialog \}/, "计划确认框复用共享确认卡");
  assert.match(dialog, /reauth=\{Boolean\(report\?\.ok && reauthRequired\)\}/, "计划确认框把敏感操作标记交给共享确认卡");
  assert.match(dialog, /敏感操作（/, "确认框说明敏感操作需要二次验证");

  const shared = requireSource("components/app/ActionConfirmDialog.tsx");
  assert.match(shared, /id="action-confirm-password"/, "共享确认卡提供当前密码二次验证输入");
  assert.match(shared, /autoComplete="current-password"/, "二次验证输入是当前密码框");
  assert.match(shared, /type="password"/, "二次验证密码框遮罩显示");
  assert.match(shared, /setInnerPassword\(""\)/, "关闭确认卡时清空密码状态");
  assert.match(shared, /reauth && !effectivePassword/, "未输入当前密码时禁止确认应用");
  assert.match(shared, /敏感操作执行前要再次验证当前账号/, "二次验证说明敏感操作需要再次验证");
});
