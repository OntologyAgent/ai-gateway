import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

const { MODALITIES, capabilitySummary, modalityText } = await import("../../src/lib/endpoints.ts");
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

const adminRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const sourceRoot = join(adminRoot, "src");
const readSource = (...parts) => readFileSync(join(sourceRoot, ...parts), "utf8");

const ENDPOINT_BASE = {
  id: "ep-1",
  provider_id: "kimi",
  model_name: "m",
  native_format: "openai_chat",
  upstream_model: "m",
  base_url: "https://example.test/v1",
  model_kind: "chat",
  priority: "100",
  enabled: "true",
};

test("AC-1 capabilitySummary 按未登记/仅文本/档位空与有值分别展示输入模态与思考强度", () => {
  assert.deepEqual(
    MODALITIES.map((item) => item.value),
    ["text", "image", "audio", "video", "file"],
  );
  assert.equal(modalityText(["text"]), "仅文本");
  assert.equal(modalityText(["text", "image", "audio"]), "文本+图片+音频");
  const cases = [
    [{}, "多模态与思考强度未登记"],
    [{ input_modalities: null, effort_levels: null, effort_default: null }, "多模态与思考强度未登记"],
    // 空数组模态过不了网关校验，按没登记展示；空档位数组是「登记过、不提供档位」，与没登记分开
    [{ input_modalities: [], effort_levels: [] }, "多模态未登记 · 无思考档位"],
    [{ input_modalities: ["text"] }, "仅文本 · 思考强度未登记"],
    [{ input_modalities: ["text", "image"], effort_levels: [] }, "文本+图片 · 无思考档位"],
    [{ effort_levels: ["low", "high"] }, "多模态未登记 · 思考 low/high"],
    [
      { input_modalities: ["text", "image", "file"], effort_levels: ["low", "high", "max"], effort_default: "high" },
      "文本+图片+文件 · 思考 low/high/max，默认 high",
    ],
  ];
  for (const [endpoint, expected] of cases) {
    assert.equal(capabilitySummary(endpoint), expected, JSON.stringify(endpoint));
  }
});

test("AC-1 对话线登记能力字段按填写顺序落库，清空时不带键，重复项不静默去重", async () => {
  const registered = await buildChatFormOutcome("plan_endpoint_upsert", {
    ...ENDPOINT_BASE,
    input_modalities: "text, image",
    effort_levels: "low, high",
    effort_default: "high",
  });
  assert.equal(registered.type, "pending");
  const op = registered.ops[0];
  assert.deepEqual(op.input_modalities, ["text", "image"]);
  assert.deepEqual(op.effort_levels, ["low", "high"]);
  assert.equal(op.effort_default, "high");

  const cleared = await buildChatFormOutcome("plan_endpoint_upsert", {
    ...ENDPOINT_BASE,
    input_modalities: "",
    effort_levels: "",
    effort_default: "",
  });
  assert.equal(cleared.type, "pending");
  for (const key of ["input_modalities", "effort_levels", "effort_default"]) {
    assert.equal(key in cleared.ops[0], false, `清空后不得写 ${key}`);
  }

  // 对话线不静默去重或重排：重复项原样带进计划，由服务端表单校验或网关拒绝
  const repeated = await buildChatFormOutcome("plan_endpoint_upsert", {
    ...ENDPOINT_BASE,
    input_modalities: "image, text, image",
    effort_levels: "high, low, high",
    effort_default: "high",
  });
  assert.equal(repeated.type, "pending");
  assert.deepEqual(repeated.ops[0].input_modalities, ["image", "text", "image"]);
  assert.deepEqual(repeated.ops[0].effort_levels, ["high", "low", "high"]);
});

test("AC-1/AC-2 页面线接入点表单：文本固定、清空不写键、默认档位只随现有档位选择", () => {
  const sheet = readSource("components/app/EndpointFormSheet.tsx");
  assert.match(sheet, /function parseEffortLevels\(text: string\): string\[\] \{/, "档位文本按分隔符拆分");
  assert.match(sheet, /return text\.split\(\/\[,，\\s\]\+\/\)\.filter\(Boolean\);/, "档位文本只拆分去空项，不去重");
  assert.match(sheet, /const fixed = item\.value === "text";/, "文本模态固定选中");
  assert.match(sheet, /if \(value === "text"\) return;/, "文本模态取消不了");
  assert.match(sheet, /disabled=\{!displayColumns \|\| fixed\}/, "老库缺列或文本固定时禁用");
  assert.match(
    sheet,
    /MODALITIES\.map\(\(item\) => item\.value\)\.filter\(\(value\) => value === "text" \|\| modalities\.includes\(value\)\)/,
    "页面按固定枚举顺序提交输入模态并保证含文本",
  );
  assert.match(sheet, /onClick=\{\(\) => setModalities\(null\)\}[\s\S]{0,220}?清除登记/, "清除多模态登记回到未登记");
  assert.match(sheet, /onClick=\{\(\) => setModalities\(\["text"\]\)\}[\s\S]{0,220}?登记为仅文本/, "登记为仅文本");
  assert.match(sheet, /setEffortLevels\(\[\]\)[\s\S]{0,220}?登记为不提供档位/, "登记为不提供档位保留空数组");
  assert.match(sheet, /setEffortLevels\(null\)[\s\S]{0,220}?清除登记/, "清除思考档位回到未登记");
  assert.match(
    sheet,
    /if \(effortDefault && !parsed\.includes\(effortDefault\)\) setEffortDefault\(""\)/,
    "档位被移除时默认档位跟着清空",
  );
  assert.match(sheet, /disabled=\{!displayColumns \|\| effortState !== "levels"\}/, "没有档位时默认档位不可选");
  assert.match(sheet, /\(effortLevels \?\? \[\]\)\.map\(\(level\) =>/, "默认档位只列现有档位");

  assert.match(sheet, /input_modalities: modalityList \?\? "",/, "校验值带空串表达清空");
  assert.match(sheet, /effort_levels: effortLevels \?\? "",/);
  assert.match(sheet, /effort_default: effortDefault,/);
  assert.match(sheet, /const checked = await validateForm\("endpoint_upsert", values\);/, "提交前调服务端校验");
  assert.match(sheet, /effort: mapped\.effort_levels,/, "思考档位错误回填到表单字段");
  assert.match(sheet, /effortDefault: mapped\.effort_default,/, "默认档位错误回填到表单字段");
  assert.match(sheet, /if \(modalityList\) op\.input_modalities = modalityList;/, "未登记多模态时不写键");
  assert.match(sheet, /if \(effortLevels\) op\.effort_levels = effortLevels;/, "未登记档位时不写键，空数组仍写 []");
  assert.match(sheet, /if \(effortDefault\) op\.effort_default = effortDefault;/, "未设默认档位时不写键");
  assert.match(sheet, /onSubmit\(\[op\], \{ kind: "endpoint_upsert", values \}\)/, "页面线提交同一 endpoint.upsert 与表单值");
  assert.match(sheet, /<FormSheetCancel \/>/, "取消只关闭表单，不提交变更");
});

test("AC-1 接入方详情线路列表用 capabilitySummary 展示能力摘要，老库缺列时禁用登记字段", () => {
  const detail = readSource("pages/ProviderDetail.tsx");
  const upstreams = readSource("pages/Upstreams.tsx");
  const sheet = readSource("components/app/EndpointFormSheet.tsx");
  assert.match(detail, /import \{[^}]*capabilitySummary[^}]*\} from "@\/lib\/endpoints"/, "接入方详情引用能力摘要函数");
  assert.match(detail, /\{capabilitySummary\(endpoint\)\}/, "线路列表展示能力摘要");
  assert.match(
    detail,
    /const endpointDisplayColumns = own\.length === 0 \|\| own\.some\(\(row\) => row\.input_modalities !== undefined\);/,
    "接入方详情按列表接口是否带展示列决定表单是否可用",
  );
  assert.match(detail, /<EndpointFormSheet[\s\S]*?displayColumns=\{endpointDisplayColumns\}/, "接入方详情把展示列状态传给表单");
  assert.match(
    upstreams,
    /const endpointDisplayColumns = rows\.length === 0 \|\| rows\.some\(\(row\) => row\.input_modalities !== undefined\);/,
    "模型与路由页按列表接口是否带展示列决定表单是否可用",
  );
  assert.match(upstreams, /<EndpointFormSheet[\s\S]*?displayColumns=\{endpointDisplayColumns\}/, "模型与路由页把展示列状态传给表单");
  assert.match(sheet, /disabled=\{!displayColumns\}/, "老库缺列时登记控件禁用");
  assert.match(sheet, /登记库还没有多模态与思考档位这三列/, "老库缺列时给出明确提示");
});
