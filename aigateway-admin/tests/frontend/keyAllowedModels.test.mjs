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

// 议题 #99：限制密钥可用模型（前端纯函数与源码接线）。
// 测试方案：docs/test/99-限制密钥可用模型.md。
// React 组件不在本进程渲染；浏览器行为与截图由测试方案的人工验收步骤覆盖。
const keysModule = await import("../../src/lib/keys.ts");
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

test("AC-1/AC-3 密钥可用模型文本拆分：中英文逗号、逐项去空白丢空项、不静默去重", () => {
  const split = keysModule.splitAllowedModels;
  assert.equal(typeof split, "function", "keys.ts 应导出统一的 splitAllowedModels");

  assert.deepEqual(split("m-alpha, m-beta"), ["m-alpha", "m-beta"]);
  assert.deepEqual(split("  m-alpha ， m-beta ,m-gamma  "), ["m-alpha", "m-beta", "m-gamma"]);
  assert.deepEqual(split("m-alpha，m-beta,m-gamma"), ["m-alpha", "m-beta", "m-gamma"]);
  assert.deepEqual(split(" , ， , "), []);
  assert.deepEqual(split(""), []);
  assert.deepEqual(split("   "), []);
  assert.deepEqual(split("*, m-alpha"), ["*", "m-alpha"], "通配原样保留");
  assert.deepEqual(split("m-alpha， m-alpha"), ["m-alpha", "m-alpha"], "重复项保留交校验层指名拒绝，不静默去重");

  const sixteen = Array.from({ length: 16 }, (_, i) => `m-${String(i).padStart(2, "0")}`).join("，");
  const seventeen = Array.from({ length: 17 }, (_, i) => `m-${String(i).padStart(2, "0")}`).join(",");
  assert.equal(split(sixteen).length, 16, "16 项不在前缀层丢弃");
  assert.equal(split(seventeen).length, 17, "17 项原样交校验层拒绝");
});

test("AC-3/AC-1 展示口径：空或含通配显示不限制，列表不显示模型限制", () => {
  const { isAllowedModelsUnrestricted, allowedModelsDetailText, allowedModelsListText } = keysModule;
  for (const name of ["isAllowedModelsUnrestricted", "allowedModelsDetailText", "allowedModelsListText"]) {
    assert.equal(typeof keysModule[name], "function", `keys.ts 应导出 ${name}`);
  }

  for (const models of [null, undefined, [], ["*"], ["*", "m-alpha"]]) {
    assert.equal(isAllowedModelsUnrestricted(models), true, `不受限：${JSON.stringify(models)}`);
    assert.equal(allowedModelsDetailText(models), "不限制", `详情显示不限制：${JSON.stringify(models)}`);
    assert.equal(allowedModelsListText(models), "", `列表不显示模型限制：${JSON.stringify(models)}`);
  }
  assert.equal(isAllowedModelsUnrestricted(["m-alpha"]), false);
  assert.equal(isAllowedModelsUnrestricted(["m-alpha", "m-beta"]), false);
  assert.equal(allowedModelsDetailText(["m-alpha", "m-beta"]), "m-alpha、m-beta");
  assert.equal(allowedModelsListText(["m-alpha", "m-beta"]), "模型限制：m-alpha,m-beta");

  // 列表与详情使用统一展示函数，空或含 * 不显示「模型限制」
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /allowedModelsListText\(k\.allowed_models\)/, "列表 Key 单元格应调用 allowedModelsListText");
  assert.equal(keysPage.includes('"模型限制：" +'), false, "列表不得再内联拼接模型限制文案");

  const detail = readSource("pages/KeyDetail.tsx");
  assert.match(detail, /allowedModelsDetailText\(key\.allowed_models\)/, "详情可用模型应调用 allowedModelsDetailText");
  assert.equal(
    detail.includes("key.allowed_models && key.allowed_models.length > 0"),
    false,
    "详情不得再按非空数组原样展示 *"
  );
});

test("AC-1 编辑抽屉不再静默去重，签发/列表弹窗/对话统一拆分并原样回显", async () => {
  const editSheet = readSource("components/app/KeyEditSheet.tsx");
  assert.equal(editSheet.includes("new Set("), false, "编辑抽屉不得再静默去重");
  assert.match(editSheet, /splitAllowedModels\(modelsText\)/, "编辑抽屉使用统一拆分");
  assert.match(editSheet, /modelsText: \(row\?\.allowed_models \?\? \[\]\)\.join\(", "\)/, "编辑抽屉按存储值原样回显");

  const formSheet = readSource("components/app/KeyFormSheet.tsx");
  assert.match(formSheet, /splitAllowedModels\(allowedModels\)/, "签发抽屉使用统一拆分");
  assert.match(formSheet, /allowed_models:\s*allowedModels/, "签发预览 values 携带 allowed_models 供服务端同规则校验");
  assert.match(formSheet, /next\.allowedModels = mapped\.allowed_models/, "签发抽屉映射服务端 allowed_models 错误");
  assert.equal(formSheet.includes('allowedModels.split(",")'), false, "签发抽屉不得只按英文逗号拆分");

  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /splitAllowedModels\(modelsText\)/, "列表模型弹窗使用统一拆分");
  assert.equal(keysPage.includes('modelsText.split(",")'), false, "列表模型弹窗不得只按英文逗号拆分");

  const chatFormOps = readSource("lib/chatFormOps.ts");
  assert.match(chatFormOps, /splitAllowedModels/, "对话表单与页面共用同一拆分规则");

  // 对话表单提交：中英文逗号、去空白丢空项、不静默去重、* 原样保留、空清空
  const mixed = await buildChatFormOutcome(
    "plan_key_set_allowed_models",
    { id: "k-a", allowed_models: " m-alpha，m-beta ,, * " },
    {},
    deps
  );
  assert.deepEqual(mixed.ops, [
    { op: "key.set_allowed_models", id: "k-a", allowed_models: ["m-alpha", "m-beta", "*"] },
  ]);
  const duplicate = await buildChatFormOutcome(
    "plan_key_set_allowed_models",
    { id: "k-a", allowed_models: "m-alpha，m-alpha" },
    {},
    deps
  );
  assert.deepEqual(duplicate.ops[0].allowed_models, ["m-alpha", "m-alpha"], "重复项不在前端合并");
  const cleared = await buildChatFormOutcome(
    "plan_key_set_allowed_models",
    { id: "k-a", allowed_models: "  ，, " },
    {},
    deps
  );
  assert.deepEqual(cleared.ops[0].allowed_models, [], "空白输入按清空提交");

  // 编辑抽屉与列表弹窗回显：* 显示 *、空显示空，便于修改或清空
  assert.match(keysPage, /setModelsText\(\(k\.allowed_models \?\? \[\]\)\.join\(","\)\)/);
});

test("AC-4 模型设置入口只在 key.write 操作区渲染，权限页展示服务端说明", () => {
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /const canWrite = can\("key\.write"\)/);
  // #145 AC-4：操作列按 quota.write/key.write 分按钮分权，不再整格只按 key.write 门控；
  // 模型设置入口仍只按 key.write 渲染（#99 语义保留）。
  assert.doesNotMatch(keysPage, /!\s*canWrite\s*\?\s*null/, "操作列不整格只按 key.write 门控（quota.write 仍需配额入口）");
  assert.match(
    keysPage,
    /canWrite\s*\|\|\s*canQuotaWrite|canQuotaWrite\s*\|\|\s*canWrite/,
    "操作列按 quota.write/key.write 分权渲染"
  );
  assert.match(
    keysPage,
    /canWrite\s*\?\s*\(\s*<Button[\s\S]{0,420}setModelsFor\(k\)/,
    "模型设置入口只在 key.write 操作区渲染"
  );
  assert.match(keysPage, /限制可用模型/, "模型弹窗口径说明保留");
  assert.doesNotMatch(
    keysPage,
    /can\("model_catalog\.write"\)[\s\S]{0,80}模型/,
    "模型设置入口不得挂到模型目录写权限"
  );

  const detail = readSource("pages/KeyDetail.tsx");
  assert.match(detail, /const canWrite = can\("key\.write"\)/);
  assert.match(detail, />编辑密钥</, "编辑密钥入口仍在 key.write 操作区");

  const permissions = readSource("pages/Permissions.tsx");
  assert.match(permissions, /action\.label/, "权限对照页直接展示服务端动作说明");
});
