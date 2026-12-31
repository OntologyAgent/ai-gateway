import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { fetchPresets, groupPresetsForWizard } from "../../src/lib/presets.ts";

// 议题 #195：新建接入方向导按官方 / 云厂商 / 聚合网关分页签选模板。
// 前端组件不在本进程渲染：纯函数直测，页签渲染、权限与第二步接线按源码断言；
// 页面交互与截图由测试方案的人工验收步骤（FM-06/FM-07）覆盖。
const srcRoot = fileURLToPath(new URL("../../src/", import.meta.url));
const repoRoot = fileURLToPath(new URL("../../../", import.meta.url));

const readSource = (relativePath) => {
  const full = join(srcRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
};

const presetsFromCatalog = () => {
  const file = join(repoRoot, "gateway", "provider-presets.json");
  assert.equal(existsSync(file), true, "缺少内置模板目录 gateway/provider-presets.json");
  const raw = JSON.parse(readFileSync(file, "utf8"));
  return Array.isArray(raw) ? raw : raw.presets;
};

const preset = (preset_id, category, extra = {}) => ({
  preset_id,
  name: preset_id,
  family: null,
  category,
  protocols: ["openai_chat"],
  base_urls: { openai_chat: "https://example.test/v1" },
  icon_key: preset_id,
  brand_color: "#000000",
  website: null,
  api_key_url: null,
  default_models: [],
  ...extra,
});

const withMockFetch = async (handler, run) => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = handler;
  try {
    return await run();
  } finally {
    globalThis.fetch = originalFetch;
  }
};

const jsonResponse = (body, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

test("AC-1 模板目录按官方 / 云厂商 / 聚合网关分页签且每个模板只归入一个分类", () => {
  const catalog = presetsFromCatalog();
  assert.ok(catalog.length > 0, "内置模板目录不能为空");
  const groups = groupPresetsForWizard(catalog);

  assert.deepEqual(
    groups.tabs.map((tab) => [tab.key, tab.label]),
    [
      ["official", "官方"],
      ["cloud", "云厂商"],
      ["aggregator", "聚合网关"],
    ],
  );

  const allowed = new Set(["official", "cloud", "aggregator"]);
  const buckets = new Map([
    ["official", new Set()],
    ["cloud", new Set()],
    ["aggregator", new Set()],
    ["extras", new Set()],
  ]);
  for (const tab of groups.tabs) {
    for (const item of tab.presets) buckets.get(tab.key).add(item.preset_id);
  }
  for (const item of groups.extras) buckets.get("extras").add(item.preset_id);

  for (const item of catalog) {
    const category = (item.category ?? "").trim().toLowerCase();
    const expected = item.preset_id !== "custom" && allowed.has(category) ? category : "extras";
    assert.ok(buckets.get(expected).has(item.preset_id), `${item.preset_id} 应归入 ${expected}`);
    for (const [key, ids] of buckets) {
      if (key !== expected) {
        assert.equal(ids.has(item.preset_id), false, `${item.preset_id} 不应同时出现在 ${key}`);
      }
    }
  }
  const grouped = groups.tabs.reduce((sum, tab) => sum + tab.presets.length, 0) + groups.extras.length;
  assert.equal(grouped, catalog.length, "每个模板恰好出现一次");
  assert.equal(groups.extras.some((item) => item.preset_id === "custom"), true, "custom 空壳模板归入其他模板");

  const officialIds = groups.tabs.find((tab) => tab.key === "official").presets.map((item) => item.preset_id);
  assert.ok(officialIds.includes("kimi-coding"), "kimi-coding 订阅模板在官方页签可选");
  assert.ok(officialIds.includes("minimax-coding"), "minimax-coding 订阅模板在官方页签可选");

  // 人为构造的异常分类：custom 即使写了 official 也进其他模板；缺分类/未知分类/大小写空白都兜底。
  const synthetic = groupPresetsForWizard([
    preset("custom", "official"),
    preset("missing", undefined),
    preset("null-cat", null),
    preset("unknown", "vendor"),
    preset("upper", " OFFICIAL "),
    preset("cloud-1", "cloud"),
    preset("agg-1", "Aggregator"),
  ]);
  assert.deepEqual(synthetic.tabs[0].presets.map((item) => item.preset_id), ["upper"]);
  assert.deepEqual(synthetic.tabs[1].presets.map((item) => item.preset_id), ["cloud-1"]);
  assert.deepEqual(synthetic.tabs[2].presets.map((item) => item.preset_id), ["agg-1"]);
  assert.deepEqual(synthetic.extras.map((item) => item.preset_id), ["custom", "missing", "null-cat", "unknown"]);
});

test("AC-1 向导第一步渲染三个页签、数量与其他模板区域，点模板卡片进入第二步并保留预览确认链路", () => {
  const step = readSource("components/app/provider-wizard/WizardTemplateStep.tsx");
  assert.match(step, /groupPresetsForWizard\(presets\)/, "第一步按分类函数分组模板");
  assert.match(step, /data-testid="wizard-template-tabs"/, "渲染页签列表容器");
  assert.match(step, /data-testid=\{"wizard-template-tab-" \+ tab\.key\}/, "渲染三个分类页签");
  assert.match(step, /data-count=\{tab\.presets\.length\}/, "页签带分类模板数量");
  assert.match(step, /\{tab\.label\}/, "页签显示分类名称");
  assert.match(step, /\{tab\.presets\.length\}/, "页签显示模板数量文本");
  assert.match(step, /data-testid=\{"wizard-template-panel-" \+ tab\.key\}/, "每个分类有独立模板面板");
  assert.match(step, /data-testid="wizard-template-extras"[\s\S]{0,160}其他模板/, "其他模板区域带明确标题");
  assert.match(step, /data-preset-id=\{preset\.preset_id\}/, "模板卡片带模板编号用于验收核对");
  assert.match(step, /data-testid="wizard-template-card"[\s\S]{0,160}onClick=\{\(\) => onPick\(preset\)\}/, "点击模板卡片触发选择");

  const wizard = readSource("components/app/ProviderWizard.tsx");
  assert.match(
    wizard,
    /<WizardTemplateStep presets=\{presets\} presetsState=\{presetsState\} template=\{template\} onPick=\{pick\}/,
    "第一步接入模板选择回第二步选择函数",
  );
  assert.match(wizard, /const pick = \(preset: Preset\) => \{[\s\S]*?setTemplate\(preset\);[\s\S]*?setStep\(2\);/, "点选模板设置当前模板并进入第二步");
  assert.match(wizard, /预览变更/, "第二步保留预览变更入口");
  assert.match(wizard, /buildProviderWizardSubmit\(/, "提交仍走既有向导提交链路");
  assert.match(wizard, /onSubmit\(outcome\.ops/, "确认后仍交给既有变更计划确认链路");
  assert.match(wizard, /FormSheet open=\{open\} onOpenChange=\{onOpenChange\}/, "向导关闭走既有 FormSheet 回调");
  assert.match(wizard, /setStep\(1\)/, "第二步可返回第一步重新换模板");

  const providers = readSource("pages/Providers.tsx");
  assert.match(providers, /fetchPresets\(\)/, "接入方页从模板目录接口读取模板");
  assert.match(providers, /presetsState=\{presetsState\}/, "模板目录状态传给向导");
});

test("AC-1 无 config.write 权限不显示新增接入方入口，向导只从权限门控按钮打开", () => {
  const providers = readSource("pages/Providers.tsx");
  assert.match(providers, /const canWrite = can\("config\.write"\)/, "新增接入方入口按 config.write 权限控制");
  const triggers = [...providers.matchAll(/setWizardOpen\(true\)/g)];
  assert.ok(triggers.length > 0, "接入方页有打开向导的入口");
  const gated = [...providers.matchAll(/\{canWrite \? \(\s*<Button[^>]*onClick=\{\(\) => setWizardOpen\(true\)\}/g)];
  assert.equal(gated.length, triggers.length, "所有打开向导的按钮都位于 canWrite 条件内");
  assert.match(providers, /<ProviderWizard[\s\S]*presetsState=\{presetsState\}/, "向导由接入方页挂载");
});

test("AC-2 空分类页签显示明确空态而不渲染空卡片，其他分类仍可切换", () => {
  const onlyCloud = groupPresetsForWizard([preset("ali", "cloud")]);
  assert.deepEqual(
    onlyCloud.tabs.map((tab) => [tab.key, tab.presets.length]),
    [
      ["official", 0],
      ["cloud", 1],
      ["aggregator", 0],
    ],
  );
  assert.deepEqual(onlyCloud.extras, []);

  const onlyExtras = groupPresetsForWizard([preset("custom", undefined), preset("legacy", null)]);
  assert.deepEqual(onlyExtras.tabs.map((tab) => tab.presets.length), [0, 0, 0]);
  assert.deepEqual(onlyExtras.extras.map((item) => item.preset_id), ["custom", "legacy"]);

  const step = readSource("components/app/provider-wizard/WizardTemplateStep.tsx");
  assert.match(
    step,
    /tab\.presets\.length > 0 \? \([\s\S]*?<TemplateGrid[\s\S]*?\) : \([\s\S]*?这个分类还没有模板/,
    "空分类展示明确空态而不是空卡片网格",
  );
  assert.match(step, /const hasTabs = groups\.tabs\.some\(\(tab\) => tab\.presets\.length > 0\)/, "所有分类都为空时不渲染分类页签");
  assert.match(step, /hasTabs \? <div[^>]*>其他模板<\/div> : null/, "有页签时才显示其他模板标题");
});

test("AC-2 模板目录为空时第一步显示明确空态而不误导为空白", async () => {
  const state = await withMockFetch(
    async () => jsonResponse({ presets: [] }),
    () => fetchPresets(),
  );
  assert.deepEqual(state, { kind: "ok", presets: [] }, "接口返回空目录应是可用但为空，不是加载失败");

  const step = readSource("components/app/provider-wizard/WizardTemplateStep.tsx");
  assert.match(
    step,
    /presetsState\.kind === "ok"[\s\S]{0,240}presets\.length === 0|presets\.length === 0|presets\.length < 1|!presets\.length/,
    "模板目录为空（kind=ok 且无模板）时需有独立空态分支",
  );
  assert.match(step, /data-testid="wizard-template-empty"/, "空目录空态需有可核对标识 wizard-template-empty");
  assert.match(step, /模板目录为空/, "空目录空态文案需明确说明模板目录为空");
});

test("AC-2 模板目录加载失败给出可读提示并回退自定义模板，不阻断进入第二步与关闭返回", async () => {
  const unavailableCases = [
    [
      async () => {
        throw new TypeError("fetch failed");
      },
      "管理面不可达，模板目录读不到",
    ],
    [async () => new Response("not found", { status: 404 }), "这版网关还没有模板目录，升级网关后出现；现在只能走自定义"],
    [async () => jsonResponse({ error: "gateway_unreachable" }, 502), "网关不可达，模板目录读不到"],
    [async () => jsonResponse({ detail: "上游维护" }, 500), "上游维护"],
    [async () => new Response("", { status: 503 }), "HTTP 503"],
  ];
  for (const [handler, expected] of unavailableCases) {
    const result = await withMockFetch(handler, () => fetchPresets());
    assert.deepEqual(result, { kind: "unavailable", detail: expected });
  }

  let requestedUrl = "";
  let requestedAccept = "";
  const okResult = await withMockFetch(
    async (url, init) => {
      requestedUrl = String(url);
      requestedAccept = init?.headers?.Accept ?? "";
      return jsonResponse({ presets: [preset("ds", "official")] });
    },
    () => fetchPresets(),
  );
  assert.equal(requestedUrl, "/api/presets");
  assert.equal(requestedAccept, "application/json");
  assert.equal(okResult.kind, "ok");
  assert.deepEqual(okResult.presets.map((item) => item.preset_id), ["ds"]);

  // 会话失效：返回可读提示并广播未授权事件。
  const dispatched = [];
  const originalWindow = globalThis.window;
  globalThis.window = { dispatchEvent: (event) => dispatched.push(event.type) };
  try {
    const unauthorized = await withMockFetch(
      async () => jsonResponse({ error: "unauthorized" }, 401),
      () => fetchPresets(),
    );
    assert.deepEqual(unauthorized, { kind: "unavailable", detail: "会话已失效，请重新登录" });
    assert.deepEqual(dispatched, ["agw:unauthorized"]);
  } finally {
    if (originalWindow === undefined) delete globalThis.window;
    else globalThis.window = originalWindow;
  }

  // 失败时向导回退自定义模板（custom 归入其他模板，仍可点选），提示与关闭/返回接线不受阻断。
  const fallback = groupPresetsForWizard([preset("custom", undefined)]);
  assert.deepEqual(fallback.tabs.map((tab) => tab.presets.length), [0, 0, 0]);
  assert.deepEqual(fallback.extras.map((item) => item.preset_id), ["custom"]);

  const wizard = readSource("components/app/ProviderWizard.tsx");
  assert.match(wizard, /const presets = presetsState\.kind === "ok" \? presetsState\.presets : \[CUSTOM\]/, "模板目录加载失败时回退自定义模板");
  assert.match(wizard, /preset_id: "custom"/, "回退模板使用 custom 编号");
  assert.match(wizard, /<FormSheet open=\{open\} onOpenChange=\{onOpenChange\} dirty=\{template !== null\}/, "关闭不受模板目录状态阻断");
  assert.match(wizard, /<WizardTemplateStep presets=\{presets\} presetsState=\{presetsState\}/, "失败态仍渲染第一步");

  const step = readSource("components/app/provider-wizard/WizardTemplateStep.tsx");
  assert.match(step, /presetsState\.kind === "unavailable" \? \([\s\S]*?presetsState\.detail[\s\S]*?\) : null/, "加载失败提示直接展示可读原因");
});
