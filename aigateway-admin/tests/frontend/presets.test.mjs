import test from "node:test";
import assert from "node:assert/strict";
import { groupPresetsForWizard, presetCategoryLabel, presetName, slugFromName } from "../../src/lib/presets.ts";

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

test("UT-PRESET-01 新建接入方模板按官方 / 云厂商 / 聚合网关分 tab", () => {
  const groups = groupPresetsForWizard([
    preset("ds", "official"),
    preset("ali", "cloud"),
    preset("or", "aggregator"),
    preset("zhipu-coding", "official"),
    preset("custom", undefined),
    preset("legacy", null),
    preset("weird", "vendor"),
  ]);
  assert.deepEqual(
    groups.tabs.map((tab) => [tab.key, tab.label, tab.presets.map((item) => item.preset_id)]),
    [
      ["official", "官方", ["ds", "zhipu-coding"]],
      ["cloud", "云厂商", ["ali"]],
      ["aggregator", "聚合网关", ["or"]],
    ],
  );
  assert.deepEqual(groups.extras.map((item) => item.preset_id), ["custom", "legacy", "weird"]);
});

test("UT-PRESET-02 模板分组对空输入与大小写容错", () => {
  assert.deepEqual(
    groupPresetsForWizard(null).tabs.map((tab) => tab.presets.length),
    [0, 0, 0],
  );
  assert.deepEqual(groupPresetsForWizard(null).extras, []);
  const groups = groupPresetsForWizard([preset("upper", " OFFICIAL ")]);
  assert.deepEqual(groups.tabs[0].presets.map((item) => item.preset_id), ["upper"]);
  assert.equal(groups.tabs[1].presets.length, 0);
  assert.equal(groups.tabs[2].presets.length, 0);
});

test("UT-PRESET-03 分类标签、模板名与编号建议", () => {
  assert.equal(presetCategoryLabel(preset("z", "official")), "官方");
  assert.equal(presetCategoryLabel(preset("z", "cloud")), "云厂商");
  assert.equal(presetCategoryLabel(preset("z", "aggregator")), "聚合网关");
  assert.equal(presetCategoryLabel(preset("z", null, { family: "家族" })), "家族");
  assert.equal(presetName([preset("z", "official", { name: "智谱" })], "z"), "智谱");
  assert.equal(presetName([], "custom"), "自定义");
  assert.equal(presetName([], "missing"), "未分类");
  assert.equal(slugFromName("DeepSeek 官方"), "deepseek");
});
