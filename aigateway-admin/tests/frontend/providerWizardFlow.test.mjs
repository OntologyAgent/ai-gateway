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

// 议题 #201：从模板目录两步新建接入方并勾选模型开通线路（前端纯函数与源码接线）。
let wizardOpsModule = {};
try {
  wizardOpsModule = await import("../../src/lib/providerWizardOps.ts");
} catch {
  wizardOpsModule = {};
}
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { formErrorMap } = await import("../../src/lib/formValidation.ts");
const { confirmCardReady, describeModelImpact } = await import("../../src/lib/impact.ts");
const { reloadDisplayAfterRetry, reloadDisplayFromApply, reloadDisplayText } = await import("../../src/lib/changeResult.ts");
const { credentialStateOf } = await import("../../src/lib/providers.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(...parts) {
  const full = join(sourceRoot, ...parts);
  assert.equal(existsSync(full), true, `缺少前端源文件 src/${parts.join("/")}`);
  return readFileSync(full, "utf8");
}

function exportedWizard(name) {
  const value = wizardOpsModule[name];
  assert.equal(typeof value, "function", `providerWizardOps.ts 尚未导出纯函数 ${name}`);
  return value;
}

function preset(overrides = {}) {
  return {
    preset_id: "deepseek",
    name: "DeepSeek",
    family: null,
    protocols: ["anthropic_messages", "openai_chat"],
    base_urls: {
      anthropic_messages: "https://api.deepseek.com/anthropic",
      openai_chat: "https://api.deepseek.com",
    },
    icon_key: "deepseek",
    brand_color: "#4d6bfe",
    website: null,
    api_key_url: null,
    models_url: "https://api.deepseek.com/models",
    default_models: [
      {
        client: "deepseek-flash",
        upstream: "deepseek-flash",
        context_window: 1048576,
        max_output_tokens: 393216,
        input_modalities: ["text", "image"],
        effort_levels: ["low", "high"],
        effort_default: "high",
      },
      { client: "deepseek-v4-pro", upstream: "deepseek-v4-pro", context_window: 128000 },
    ],
    ...overrides,
  };
}

function wizardInput(overrides = {}) {
  return {
    template: preset(),
    id: "pv-201",
    name: "回归接入方",
    secret: "sk-201-stage-two-secret",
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
    ...overrides,
  };
}

// ─── AC-1 两段确认：首段只建接入方，次段密钥与所选模型启用线路 ───────────────

test("AC-1 向导两段拆分：首段仅建接入方，次段密钥与所选模型启用线路落库", () => {
  const buildProviderWizardSubmit = exportedWizard("buildProviderWizardSubmit");
  const models = [
    { id: "deepseek-flash", name: "" },
    { id: "deepseek-v4-pro", name: "" },
  ];
  const outcome = buildProviderWizardSubmit(
    wizardInput({ models, selectedModels: new Set(["deepseek-flash"]) }),
  );
  assert.ok("ops" in outcome, outcome.notice);
  assert.equal(outcome.title, "新建接入方 回归接入方（2 条线路）");
  assert.deepEqual(
    outcome.ops.map((op) => op.op),
    ["provider.upsert", "provider.set_secret", "endpoint.upsert", "endpoint.upsert"],
    "先建接入方、再落密钥、再落所选模型线路",
  );
  const [create, secret, ...lines] = outcome.ops;
  assert.equal(create.id, "pv-201");
  assert.equal(create.name, "回归接入方");
  assert.equal(create.credential_ref, "PV_201_API_KEY");
  assert.equal(create.enabled, true);
  assert.equal(create.type, "deepseek");
  assert.equal(secret.id, "pv-201");
  assert.equal(secret.secret, "sk-201-stage-two-secret");
  assert.deepEqual(
    lines.map((line) => line.id),
    ["pv-201-deepseek-flash-anthropic", "pv-201-deepseek-flash-chat"],
    "只给勾选模型按模板协议生成线路编号",
  );
  for (const line of lines) {
    assert.equal(line.op, "endpoint.upsert");
    assert.equal(line.provider_id, "pv-201");
    assert.equal(line.model_name, "deepseek-flash");
    assert.equal(line.upstream_model, "deepseek-flash");
    assert.equal(line.model_kind, "chat");
    assert.equal(line.enabled, true, "所选模型线路必须启用");
  }
  assert.equal(lines[0].priority, 100);
  assert.equal(lines[1].priority, 99);
  assert.equal(lines[0].base_url, "https://api.deepseek.com/anthropic");
  assert.equal(lines[0].context_window, 1048576);
  assert.equal(lines[1].base_url, "https://api.deepseek.com");
  assert.equal(lines.some((line) => line.model_name === "deepseek-v4-pro"), false, "未勾选模型不生成线路");

  const providers = readSource("pages", "Providers.tsx");
  assert.match(providers, /const \[create, \.\.\.rest\] = ops;/, "向导提交按两段确认拆分");
  assert.match(providers, /const steps: Pending\[\] = \[\{ title, ops: \[create\] \}\]/, "首段只含新建接入方");
  assert.match(providers, /if \(rest\.length > 0\)[\s\S]{0,160}?ops: rest/, "次段含密钥与所选模型线路");
  const dialog = readSource("components", "app", "PlanApplyDialog.tsx");
  const sharedDialog = readSource("components", "app", "ActionConfirmDialog.tsx");
  assert.match(dialog, /<ActionConfirmDialog/, "确认卡复用共享 ActionConfirmDialog（#235/#431）");
  assert.match(
    sharedDialog,
    /onClick=\{\(\) => onOpenChange\(false\)\}\s*disabled=\{running\}\s*>\s*取消\s*<\/Button>/,
    "共享确认卡取消只关闭不落库",
  );
  const confirmPos = dialog.indexOf("const runApply = async");
  const applyPos = dialog.indexOf("await applyChange(");
  assert.ok(confirmPos >= 0 && applyPos > confirmPos, "确认后才调用 apply");
});

test("AC-1 次段无线路标题与确认卡无线路提示（实现前预期失败）", () => {
  const hasLineOps = exportedWizard("hasLineOps");
  const secondStageTitle = exportedWizard("secondStageTitle");
  assert.equal(hasLineOps([{ op: "provider.set_secret" }]), false, "次段只有密钥时没有线路操作");
  assert.equal(hasLineOps([{ op: "provider.set_secret" }, { op: "endpoint.upsert" }]), true);
  assert.equal(
    secondStageTitle([{ op: "provider.set_secret" }]),
    "给新建的接入方配密钥（第 2 段）",
    "无线路时第二段标题不得写「配密钥与线路」",
  );
  assert.equal(
    secondStageTitle([{ op: "provider.set_secret" }, { op: "endpoint.upsert" }]),
    "给新建的接入方配密钥与线路（第 2 段）",
    "有线路时第二段标题保留「配密钥与线路」",
  );
  const providers = readSource("pages", "Providers.tsx");
  const wizardStart = providers.indexOf("<ProviderWizard");
  const wizardBlock = providers.slice(wizardStart, providers.indexOf("<ProviderEditSheet", wizardStart));
  assert.match(wizardBlock, /secondStageTitle\s*\(/, "次段标题由纯函数按本次 ops 是否含 endpoint.upsert 生成");
  assert.doesNotMatch(
    wizardBlock,
    /steps\.push\(\{ title: "给新建的接入方配密钥与线路（第 2 段）", ops: rest \}\)/,
    "不得无条件写「配密钥与线路」",
  );
  const dialog = readSource("components", "app", "PlanApplyDialog.tsx");
  assert.ok(
    dialog.includes("本次不生成任何线路，接入方将缺线路，可稍后在详情页补线路"),
    "确认卡需显式提示本次不生成任何线路/接入方将缺线路",
  );
  assert.match(dialog, /!hasLineOps\s*\(/, "确认卡按本次 ops 是否含 endpoint.upsert 判定无线路提示");
  assert.match(dialog, /from "@\/lib\/providerWizardOps"/, "确认卡复用向导线路判定纯函数");
});

test("AC-1 首段落库与预览框关闭或取消后刷新列表并提示缺密钥缺线路（实现前预期失败）", () => {
  const providers = readSource("pages", "Providers.tsx");
  const dialogStart = providers.indexOf("<PlanApplyDialog");
  const dialogBlock = providers.slice(dialogStart, providers.indexOf("<OfficialPricingDraftSheet", dialogStart));
  assert.ok(dialogStart >= 0 && dialogBlock.includes("title="), "接入方页挂载 PlanApplyDialog");
  assert.match(dialogBlock, /pending\.title[\s\S]{0,160}?segmentTotal[\s\S]{0,100}?段/, "#431 多段标题带第 K/N 段");
  const titlePos = dialogBlock.indexOf("title=");
  const openChangeBlock = dialogBlock.slice(0, titlePos);
  const appliedBlock = dialogBlock.slice(titlePos);
  assert.match(
    openChangeBlock,
    /if \(appliedCount === 0 \|\| appliedCount >= segmentTotal\)[\s\S]{0,120}?finishQueue\(\)/,
    "预览框关闭/取消走 finishQueue 刷新（已有前段落库时先显式确认不静默丢弃）",
  );
  assert.match(
    providers,
    /const finishQueue = \(\) => \{[\s\S]{0,260}?load\(\)/,
    "finishQueue 必须刷新接入方列表，显示新建接入方的缺密钥/缺线路",
  );
  const loadPos = appliedBlock.indexOf("load()");
  const branchPos = appliedBlock.indexOf("queue.length > 1");
  assert.ok(loadPos >= 0, "落库后必须刷新接入方列表");
  assert.ok(branchPos < 0 || loadPos < branchPos, "首段落库后（还有第 2 段）就必须刷新列表，不能等最后一段");
  assert.ok(providers.includes("缺线路"), "接入方清单在 0 条线路时必须明确提示缺线路");
  assert.ok(providers.includes("缺密钥"), "接入方清单保持缺密钥提示");
  assert.match(
    providers,
    /own\.length === 0[\s\S]{0,200}?缺线路|缺线路[\s\S]{0,200}?own\.length === 0/,
    "缺线路提示按该接入方 0 条线路显示",
  );
  const detail = readSource("pages", "ProviderDetail.tsx");
  assert.ok(detail.includes("这台接入方名下还没有线路"), "详情页明确提示缺线路");
  assert.ok(detail.includes("去开一条"), "详情页引导补线路");
  assert.ok(detail.includes("录入密钥"), "缺密钥时详情页提供录入密钥入口");
  assert.ok(detail.includes("添加线路"), "详情页提供添加线路补全入口");
});

// ─── AC-2 ChatUI 四表单：单表单取消、校验字段提示、密码框零回显 ─────────────

test("AC-2 对话四表单提交与单表单取消语义：已落库对象保留、密码框零回显", async () => {
  const provider = await buildChatFormOutcome("plan_provider_upsert", {
    id: "pv-201",
    name: "回归接入方",
    enabled: "true",
  });
  assert.deepEqual(provider, {
    type: "pending",
    title: "对话表单：新建 / 修改接入方 pv-201",
    ops: [
      {
        op: "provider.upsert",
        id: "pv-201",
        name: "回归接入方",
        credential_ref: "PV_201_API_KEY",
        enabled: true,
      },
    ],
  });

  const secret = await buildChatFormOutcome("plan_provider_set_secret", {
    id: "pv-201",
    secret: "sk-201-stage-two-secret",
  });
  assert.equal(secret.type, "pending");
  assert.deepEqual(secret.ops, [
    { op: "provider.set_secret", id: "pv-201", secret: "sk-201-stage-two-secret" },
  ]);
  assert.ok(!secret.title.includes("sk-201-stage-two-secret"), "确认标题不得回显密钥明文");

  const endpoint = await buildChatFormOutcome("plan_endpoint_upsert", {
    id: "pv-201-deepseek-flash-chat",
    provider_id: "pv-201",
    model_name: "deepseek-flash",
    native_format: "openai_chat",
    upstream_model: "deepseek-flash",
    base_url: "https://api.deepseek.com",
    model_kind: "chat",
    priority: "100",
    enabled: "true",
  });
  assert.equal(endpoint.type, "pending");
  assert.deepEqual(endpoint.ops, [
    {
      op: "endpoint.upsert",
      id: "pv-201-deepseek-flash-chat",
      provider_id: "pv-201",
      model_name: "deepseek-flash",
      native_format: "openai_chat",
      upstream_model: "deepseek-flash",
      base_url: "https://api.deepseek.com",
      model_kind: "chat",
      priority: 100,
      enabled: true,
    },
  ]);

  const sync = await buildChatFormOutcome("plan_model_sync", {
    provider_id: "pv-201",
    provider_name: "回归接入方",
  });
  assert.deepEqual(sync, { type: "modelSync", providerId: "pv-201", providerName: "回归接入方" });
  const badSync = await buildChatFormOutcome("plan_model_sync", { provider_id: "Bad ID" });
  assert.equal(badSync.type, "notice");

  // 单表单独立：每个表单只产出自己的 ops，不携带其他表单的操作；共用一个确认框。
  assert.deepEqual(provider.ops.map((op) => op.op), ["provider.upsert"]);
  assert.deepEqual(secret.ops.map((op) => op.op), ["provider.set_secret"]);
  assert.deepEqual(endpoint.ops.map((op) => op.op), ["endpoint.upsert"]);
  const panel = readSource("components", "app", "AgentPanel.tsx");
  assert.match(panel, /validateForm\(actionKind, values\)/, "提交前调用服务端完整校验");
  assert.match(
    panel,
    /if \(!validation\.ok\)[\s\S]{0,260}?setFieldErrors\(errors\)[\s\S]{0,160}?return;/,
    "校验失败停在表单并回填字段错误",
  );
  assert.match(panel, /outcome\.type === "pending"[\s\S]{0,260}?setPending\(/, "校验通过才进入待确认计划");
  assert.match(
    panel,
    /onOpenChange=\{\(open\)\s*=>\s*\{[\s\S]{0,120}?if \(!open\)\s*setPending\(null\)/,
    "取消只清空当前表单待确认状态，已落库对象保留",
  );
  assert.match(panel, /<PlanApplyDialog/, "对话线共用确认卡");
  const dialog = readSource("components", "app", "PlanApplyDialog.tsx");
  const sharedDialog = readSource("components", "app", "ActionConfirmDialog.tsx");
  assert.equal((dialog.match(/applyChange\(/g) ?? []).length, 1, "确认框只有确认操作调用 apply");
  assert.match(
    sharedDialog,
    /onClick=\{\(\) => onOpenChange\(false\)\}\s*disabled=\{running\}\s*>\s*取消\s*<\/Button>/,
    "取消只关闭确认框",
  );

  const syncDialog = readSource("components", "app", "ProviderModelSyncDialog.tsx");
  assert.match(syncDialog, /buildModelSyncOps\(result, selected\)/, "同步模型只生成勾选模型线路");
  assert.match(
    syncDialog,
    /onPropose\(buildModelSyncTitle\(providerName, ops\), ops\)/,
    "同步模型结果交给统一预览确认",
  );
  assert.match(
    panel,
    /<ProviderModelSyncDialog[\s\S]{0,500}?onPropose=\{\(title, ops\) => \{[\s\S]{0,120}?setPending\(\{ title, ops \}\)/,
    "同步模型对话框走同一待确认计划",
  );

  const surface = readSource("components", "app", "a2ui", "A2uiSurface.tsx");
  assert.match(surface, /type=\{field\.type === "password" \? "password" : undefined\}/, "密码字段渲染为密码框");
  assert.match(surface, /if \(field\.type === "password"\) cleared\[field\.name\] = ""/, "提交后清空密码字段");
  assert.match(surface, /setValues\(cleared\)/, "清空写回表单状态");
  assert.match(surface, /role="alert"[\s\S]{0,120}?\{fieldError\}/, "校验失败按字段显示提示");
  const errors = formErrorMap([
    { field: "secret", label: "上游密钥", message: "上游密钥 至少 8 个字符" },
    { field: "priority", label: "优先级", message: "优先级 要是整数" },
  ]);
  assert.equal(errors.secret, "上游密钥 至少 8 个字符");
  assert.equal(errors.priority, "优先级 要是整数");
  assert.equal(JSON.stringify(errors).includes("sk-201-stage-two-secret"), false, "字段错误不回显密钥值");
});

// ─── AC-3 模型列表不可用边界、不静默创建、补齐成功 ───────────────────────────

test("AC-3 模型列表不可用：回退默认模型、拉取失败显式错误、不自动创建未勾选线路", () => {
  const buildProviderWizardSubmit = exportedWizard("buildProviderWizardSubmit");
  const wizard = readSource("components", "app", "ProviderWizard.tsx");
  const modelsSection = readSource("components", "app", "provider-wizard", "WizardModelsSection.tsx");
  assert.match(
    wizard,
    /if \(preset\.models_url\)[\s\S]{0,900}?\} else \{[\s\S]{0,900}?const fallback: ProviderModel\[\] = preset\.default_models\.map/,
    "无 models_url 时回退模板默认模型",
  );
  assert.match(modelsSection, /这个模板没有模型列表接口，也没有推荐模型：先建接入方，再去详情页加线路。/, "无默认模型时明确说明");
  assert.match(
    wizard,
    /if \(result\.kind === "error"\) \{[\s\S]{0,120}?setModelsError\(result\.detail\)[\s\S]{0,80}?return;/,
    "拉取失败在模型区显式记录错误并返回，不当作空列表",
  );
  assert.match(modelsSection, /modelsError \? \(/, "模型区显式展示拉取错误");
  assert.match(modelsSection, /\{modelsError\}/, "拉取失败原因原文展示");
  assert.match(modelsSection, /warn/, "错误按告警样式展示");

  // 拉取失败后继续确认：只提交接入方与密钥，不生成线路。
  const noLines = buildProviderWizardSubmit(
    wizardInput({ id: "pv-201", name: "回归接入方", secret: "sk-201-stage-two-secret", models: null, selectedModels: new Set() }),
  );
  assert.ok("ops" in noLines, noLines.notice);
  assert.deepEqual(
    noLines.ops.map((op) => op.op),
    ["provider.upsert", "provider.set_secret"],
    "拉取失败后继续只提交接入方与密钥，不自动生成线路",
  );
  assert.equal(noLines.title.includes("条线路"), false, "无线路时标题不写线路数");

  // 模板无默认模型（模型为空）也不生成线路。
  const empty = buildProviderWizardSubmit(wizardInput({ models: [], selectedModels: new Set() }));
  assert.ok("ops" in empty, empty.notice);
  assert.deepEqual(empty.ops.map((op) => op.op), ["provider.upsert", "provider.set_secret"]);

  // 不自动创建未勾选模型线路。
  const partial = buildProviderWizardSubmit(
    wizardInput({
      models: [
        { id: "m-a", name: "" },
        { id: "m-b", name: "" },
      ],
      selectedModels: new Set(["m-a"]),
    }),
  );
  assert.ok("ops" in partial, partial.notice);
  assert.deepEqual(
    partial.ops.filter((op) => op.op === "endpoint.upsert").map((op) => op.model_name),
    ["m-a", "m-a"],
    "只生成勾选模型的线路",
  );
  assert.equal(partial.ops.some((op) => op.model_name === "m-b"), false, "未勾选模型不生成线路");

  // 非法输入被拒且零变化。
  for (const [patch, pattern] of [
    [{ id: "Bad ID" }, /编号/],
    [{ name: "  " }, /展示名/],
    [{ secret: "  " }, /密钥/],
    [{ sortOrder: "abc" }, /排序/],
  ]) {
    const rejected = buildProviderWizardSubmit(wizardInput(patch));
    assert.ok("notice" in rejected, JSON.stringify(patch));
    assert.match(rejected.notice, pattern);
  }

  // 补齐成功：补密钥与线路后合法路径生成启用线路。
  const completed = buildProviderWizardSubmit(
    wizardInput({ models: [{ id: "m-a", name: "" }], selectedModels: new Set(["m-a"]) }),
  );
  assert.ok("ops" in completed, completed.notice);
  assert.equal(
    completed.ops.some((op) => op.op === "endpoint.upsert" && op.enabled === true),
    true,
    "补齐后生成启用线路",
  );
  const detail = readSource("pages", "ProviderDetail.tsx");
  assert.match(detail, /<ProviderSecretSheet/, "详情页可补全密钥");
  assert.match(detail, /<EndpointFormSheet/, "详情页可补充线路");
  assert.match(detail, /<PlanApplyDialog/, "补全走统一预览确认");
  const providers = readSource("pages", "Providers.tsx");
  assert.match(providers, /<PlanApplyDialog/, "页面线共用同一确认卡");
  assert.match(panelSource(), /<PlanApplyDialog/, "对话线共用同一确认卡");
});

function panelSource() {
  return readSource("components", "app", "AgentPanel.tsx");
}

// ─── 回归 #243：确认卡三项门禁与重载结果保持 ────────────────────────────────

test("回归 #243：确认卡三项门禁与重载结果保持", () => {
  const changes = [{ op: "endpoint.upsert", id: "e1" }];
  const modelLine = describeModelImpact({ available: true, model_groups: ["g"], organizations: [] }, changes);
  assert.equal(confirmCardReady("1 条——新增接入点 e1", modelLine, "需要，应用后会自动重载"), true);
  assert.equal(confirmCardReady("", modelLine, "需要，应用后会自动重载"), false, "缺改了什么不可确认");
  const failed = reloadDisplayFromApply({ called: true, ok: false, detail: "gateway_unreachable" });
  assert.equal(reloadDisplayText(failed), "已落库、未重载：gateway_unreachable。网关仍在用旧快照。");
  const recovered = reloadDisplayAfterRetry(failed, { ok: true, loadedEndpointCount: 2 });
  assert.equal(reloadDisplayText(recovered), "网关已重载，当前加载 2 个接入点。");
  const dialog = readSource("components", "app", "PlanApplyDialog.tsx");
  const sharedDialog = readSource("components", "app", "ActionConfirmDialog.tsx");
  assert.match(dialog, /confirmCardReady\s*\(\s*whatLine\s*,\s*modelLine\s*,\s*reloadLine\s*\)/);
  assert.match(dialog, /!threeReady/, "三项不齐时确认按钮必须禁用");
  assert.match(dialog, /onRetryReload=\{retryAfterFailure\}/, "确认卡挂载重试重载回调");
  assert.match(dialog, /reloadGatewayState\s*\(/, "重试重载经共享 previewConfirm/reloadGatewayState（#235）");
  assert.match(sharedDialog, /重试重载/, "共享确认卡提供重试重载入口");
  assert.match(sharedDialog, /retryReload\s*\(/, "共享确认卡重试只重载不重复落库");
});


// ─── #201 UAT 三项缺陷回归（2027-01-01） ─────────────────────────────────────

test("回归 #201 无线路未存库接入方判缺密钥，已有线路但读不到凭证清单才为 unknown", () => {
  const base = { id: "pv-201", credential_mode: "env", credential_ref: "PV_201_API_KEY", credential_fingerprint: null };
  assert.equal(
    credentialStateOf(base, new Set(), [], new Map()),
    "missing",
    "无线路且未存库接入方不在网关已加载凭证清单里，必须判缺密钥，不能显示凭证状态未知",
  );
  assert.equal(
    credentialStateOf(base, new Set(), [{ id: "ep-1" }], new Map()),
    "unknown",
    "已有线路但读不到网关凭证清单时保持 unknown（#203 口径）",
  );
  assert.equal(credentialStateOf(base, new Set(), [], new Map([["PV_201_API_KEY", true]])), "env");
  assert.equal(credentialStateOf(base, new Set(), [], new Map([["PV_201_API_KEY", false]])), "missing");
  assert.equal(
    credentialStateOf({ ...base, credential_mode: "stored", credential_fingerprint: "sha256:abcd" }, new Set(), [], new Map()),
    "stored",
  );
  assert.equal(
    credentialStateOf({ ...base, credential_mode: "stored", credential_fingerprint: null }, new Set(), [], new Map()),
    "missing",
  );
  for (const page of ["pages/Providers.tsx", "pages/ProviderDetail.tsx"]) {
    const source = readSource(page);
    assert.ok(source.includes("录入密钥"), `${page} 缺密钥接入方必须显示「录入密钥」入口`);
  }
  const providers = readSource("pages", "Providers.tsx");
  assert.ok(providers.includes("缺线路"), "缺线路提示与刷新保留");
  assert.ok(providers.includes("缺密钥"), "缺密钥汇总/提示保留");
});

test("回归 #201 两段向导首段确认卡不误显无线路提示，真实无线路场景才提示", () => {
  const buildProviderWizardSubmit = exportedWizard("buildProviderWizardSubmit");
  const hasLineOps = exportedWizard("hasLineOps");
  const models = [{ id: "deepseek-flash", name: "" }];
  const twoStage = buildProviderWizardSubmit(
    wizardInput({ models, selectedModels: new Set(["deepseek-flash"]) }),
  );
  assert.ok("ops" in twoStage, twoStage.notice);
  const [create, ...rest] = twoStage.ops;
  assert.equal(create.op, "provider.upsert");
  assert.equal(hasLineOps([create]), false, "首段只有 provider.upsert，不含线路操作");
  assert.equal(hasLineOps(rest), true, "次段含 endpoint.upsert 线路操作");
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(
    dialog,
    /report\.ok && !hasLineOps\(ops \?\? \[\]\) && !hasLineOps\(followingOps \?\? \[\]\)/,
    "无线路提示仅在当前段与后续段都不含 endpoint.upsert 时显示",
  );
  for (const page of ["pages/Providers.tsx", "pages/Subscriptions.tsx"]) {
    const source = readSource(page);
    assert.match(
      source,
      /followingOps=\{queue\.slice\(1\)\.flatMap\(\(step\) => step\.ops\)\}/,
      `${page} 多段队列向确认卡传入后续段 ops`,
    );
  }
  const noLines = buildProviderWizardSubmit(wizardInput({ models: [], selectedModels: new Set() }));
  assert.ok("ops" in noLines, noLines.notice);
  const noLineOps = noLines.ops.filter((op) => op.op === "endpoint.upsert");
  assert.equal(noLineOps.length, 0, "模型不可用仅建接入方与密钥时确实无线路 ops，此时才显示无线路提示");
});

test("回归 #201 向导密钥过短/含空白/控制字符在首段确认前被拒并停在向导零变化", () => {
  const buildProviderWizardSubmit = exportedWizard("buildProviderWizardSubmit");
  const models = [{ id: "deepseek-flash", name: "" }];
  const base = { models, selectedModels: new Set(["deepseek-flash"]) };
  for (const [secret, expected] of [
    ["short", "密钥至少 8 个字符"],
    ["sk-test", "密钥至少 8 个字符"],
    ["sk-201 secret", "密钥里不能有空白或控制字符（多半是复制时带了换行）"],
    ["sk-201\nsecret", "密钥里不能有空白或控制字符（多半是复制时带了换行）"],
    ["sk-201\tsecret", "密钥里不能有空白或控制字符（多半是复制时带了换行）"],
  ]) {
    const outcome = buildProviderWizardSubmit(wizardInput({ ...base, secret }));
    assert.equal(outcome.notice, expected, `密钥 ${JSON.stringify(secret)} 应被首段前置校验拒绝：${expected}`);
    assert.equal("ops" in outcome, false, "校验失败不生成任何 ops（停在向导零变化）");
  }
  const tooLong = buildProviderWizardSubmit(wizardInput({ ...base, secret: "sk-" + "a".repeat(510) }));
  assert.match(tooLong.notice ?? "", /密钥太长/, "超过 512 字符被拒");
  assert.equal("ops" in tooLong, false);
  const ok = buildProviderWizardSubmit(wizardInput({ ...base, secret: "sk-test-secret" }));
  assert.ok("ops" in ok, ok.notice);
  const secretOp = ok.ops.find((op) => op.op === "provider.set_secret");
  assert.equal(secretOp.secret, "sk-test-secret", "合法 >=8 字符密钥通过并原样进次段");
});
