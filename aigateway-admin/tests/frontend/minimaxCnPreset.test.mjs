import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { fetchProviderModels, groupPresetsForWizard } from "../../src/lib/presets.ts";

// 议题 #549：MiniMax 接入方模板补齐国内版（docs/test/549-MiniMax国内版模板.md）。
// 前端不改：模板目录直接读 gateway/provider-presets.json，其余模板对照基线快照（提交 5b912f32）；
// 页面向导第二步预填官网/取 Key 链接按 ProviderWizard.tsx 源码接线断言；
// 模型列表错误映射用 fetchProviderModels + 临时替换 globalThis.fetch 验证，不连外网。
const repoRoot = fileURLToPath(new URL("../../../", import.meta.url));
const srcRoot = fileURLToPath(new URL("../../src/", import.meta.url));

const readRepo = (relativePath) => {
  const full = join(repoRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少文件 ${relativePath}`);
  return readFileSync(full, "utf8");
};

const readSource = (relativePath) => {
  const full = join(srcRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
};

const OFFICIAL_MODELS = [
  "MiniMax-M4",
  "MiniMax-M4-Highspeed",
  "MiniMax-M3.1-Flash",
  "MiniMax-M3",
  "DeepSeek-Flash",
];
const SECRET_SENTINEL = "sk-sentinel-549-frontend-NOT-A-REAL-KEY-0002";

const catalog = () => JSON.parse(readRepo("gateway/provider-presets.json")).presets;
const baseline = () => JSON.parse(readRepo("gateway/tests/fixtures/presets-549-baseline.json")).presets;

test("AC-1 模板目录含相邻的 MiniMax 国内版与国际版，名称与官网/取 Key 链接区分", () => {
  const presets = catalog();
  const ids = presets.map((item) => item.preset_id);
  assert.ok(ids.includes("minimax-cn"), "目录要包含 minimax-cn");
  assert.ok(ids.includes("minimax"), "目录要保留 minimax");
  assert.equal(ids.indexOf("minimax-cn") + 1, ids.indexOf("minimax"), "minimax-cn 紧邻在 minimax 之前");

  const cn = presets.find((item) => item.preset_id === "minimax-cn");
  const intl = presets.find((item) => item.preset_id === "minimax");
  assert.equal(cn.name, "MiniMax 国内版");
  assert.equal(intl.name, "MiniMax 国际版");
  assert.notEqual(cn.name, intl.name, "两块模板名称要明确区分国内外");
  assert.equal(cn.website, "https://platform.minimax.cn");
  assert.equal(cn.api_key_url, "https://platform.minimax.cn");
  assert.equal(intl.website, "https://platform.minimax.io");
  assert.equal(intl.api_key_url, "https://platform.minimax.io");
  assert.deepEqual(cn.base_urls, {
    openai_chat: "https://api.minimax.cn/v1",
    anthropic_messages: "https://api.minimax.cn/anthropic",
  });
  assert.equal(cn.models_url, "https://api.minimax.cn/v1/models");
  assert.equal(cn.models_auth, "bearer");
  assert.deepEqual(cn.balance, { status: "unsupported", reason: "no_public_api" });
  assert.deepEqual(
    cn.default_models.map((model) => model.client),
    OFFICIAL_MODELS,
  );
  assert.deepEqual(
    intl.default_models.map((model) => model.client),
    ["MiniMax-M4", "MiniMax-M3.1-Flash"],
  );
  assert.equal(intl.models_url, "https://api.minimax.io/v1/models");
});

test("AC-1 向导官方页签保留国内版在前、国际版紧随，卡片展示名称与协议面，第二步预填官网与取 Key 链接", () => {
  const groups = groupPresetsForWizard(catalog());
  const official = groups.tabs.find((tab) => tab.key === "official").presets;
  const officialIds = official.map((item) => item.preset_id);
  assert.ok(officialIds.includes("minimax-cn"), "minimax-cn 在官方页签可选");
  assert.ok(officialIds.includes("minimax"), "minimax 在官方页签可选");
  assert.ok(officialIds.includes("minimax-coding"), "minimax-coding 仍在官方页签可选（不改名、不移动）");
  assert.equal(
    officialIds.indexOf("minimax-cn") + 1,
    officialIds.indexOf("minimax"),
    "官方页签里国内版紧邻在国际版之前",
  );
  const cn = official.find((item) => item.preset_id === "minimax-cn");
  assert.equal(cn.name, "MiniMax 国内版", "卡片按模板名称区分国内外");
  assert.equal(cn.website, "https://platform.minimax.cn");

  const step = readSource("components/app/provider-wizard/WizardTemplateStep.tsx");
  assert.match(step, /\{preset\.name\}/, "模板卡片展示模板名称");
  assert.match(step, /preset\.protocols\.map\(\(protocol\) => protocolLabel\[protocol\]/, "模板卡片展示协议面");
  assert.match(step, /groupPresetsForWizard\(presets\)/, "按分类函数分组模板");

  const wizard = readSource("components/app/ProviderWizard.tsx");
  assert.match(wizard, /setWebsite\(preset\.website \?\? ""\)/, "点模板后预填官网链接");
  assert.match(wizard, /setApiKeyUrl\(preset\.api_key_url \?\? ""\)/, "点模板后预填取 Key 链接");
  assert.match(wizard, /href=\{apiKeyUrl\}/, "第二步展示取 Key 链接");
  assert.match(wizard, /去取密钥/, "取 Key 链接文案");
});

test("AC-2 模型列表接口错误映射可读且不回显密钥，成功返回模型清单", async () => {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return new Response(JSON.stringify({ error: "models_http_error", status: 401 }), {
      status: 502,
      headers: { "content-type": "application/json" },
    });
  };
  try {
    const failed = await fetchProviderModels("minimax-cn", SECRET_SENTINEL);
    assert.deepEqual(failed, { kind: "error", detail: "模型列表接口返回 HTTP 401" });
    assert.equal(calls[0].url, "/api/provider-models");
    assert.deepEqual(JSON.parse(calls[0].init.body), {
      preset_id: "minimax-cn",
      api_key: SECRET_SENTINEL,
    });
    assert.equal(JSON.stringify(failed).includes(SECRET_SENTINEL), false, "错误提示不得回显密钥");
  } finally {
    globalThis.fetch = originalFetch;
  }

  const successCalls = [];
  globalThis.fetch = async (_url, init) => {
    successCalls.push(JSON.parse(init.body));
    return new Response(
      JSON.stringify({ models: OFFICIAL_MODELS.map((id) => ({ id, name: "" })) }),
      { status: 200, headers: { "content-type": "application/json" } },
    );
  };
  try {
    const ok = await fetchProviderModels("minimax-cn", SECRET_SENTINEL);
    assert.equal(ok.kind, "ok");
    assert.deepEqual(
      ok.models.map((model) => model.id),
      OFFICIAL_MODELS,
    );
    assert.equal(successCalls[0].preset_id, "minimax-cn");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("AC-3 其余 13 个模板与基线快照一致，minimax 仅改名", () => {
  const current = catalog();
  const base = baseline();
  const currentIds = current.map((item) => item.preset_id);
  const baselineIds = base.map((item) => item.preset_id);
  assert.deepEqual(
    currentIds.filter((id) => id !== "minimax-cn"),
    baselineIds,
    "既有模板相对顺序不变（仅新增 minimax-cn）",
  );
  assert.deepEqual(
    [...new Set(currentIds)].filter((id) => id !== "minimax-cn").sort(),
    [...baselineIds].sort(),
    "既有模板集合不变（不增删或改名其他模板）",
  );

  const currentById = Object.fromEntries(current.map((item) => [item.preset_id, item]));
  for (const item of base) {
    if (item.preset_id === "minimax") continue;
    assert.deepEqual(currentById[item.preset_id], item, `${item.preset_id} 模板内容与基线一致`);
  }
  const { name: baseName, ...baseRest } = base.find((item) => item.preset_id === "minimax");
  const { name: _nowName, ...nowRest } = currentById.minimax;
  assert.equal(baseName, "MiniMax", "基线 minimax 原名为 MiniMax");
  assert.deepEqual(nowRest, baseRest, "minimax 除名称外字段与基线一致（改名在 AC-1 断言）");
});
