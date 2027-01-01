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

// 议题 #245：密钥到期自动失效（页面/对话签发与调整到期、状态与到期展示）。
// 测试方案：docs/test/245-密钥到期自动失效.md；时间全部按当前时间相对生成。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const keys = await import("../../src/lib/keys.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

const pad = (n) => String(n).padStart(2, "0");
function utcZ(ms) {
  const d = new Date(ms);
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}T${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}Z`;
}
function plus8(ms) {
  const d = new Date(ms + 8 * 3600 * 1000);
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}T${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}+08:00`;
}

const FUTURE_Z = utcZ(Date.now() + 30 * 86400 * 1000);
const FUTURE_PLUS8 = plus8(Date.now() + 30 * 86400 * 1000);
const PAST_Z = utcZ(Date.now() - 86400 * 1000);

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

test("AC-3 页面编辑表单在网关未识别到期能力时给出与签发表单同口径的可读提示", () => {
  const formSheet = readSource("components/app/KeyFormSheet.tsx");
  // 签发表单既有口径（守卫）：未识别时说明不会生效并置灰
  assert.match(
    formSheet,
    /expirySupported\s*===\s*false[\s\S]{0,500}?(到期列|expires_at)[\s\S]{0,400}?不会生效/,
    "签发表单缺到期能力时应说明到期时间不会生效"
  );
  assert.match(formSheet, /disabled=\{expirySupported !== true\}/, "签发表单缺到期能力时到期项置灰");

  // 编辑表单必须补与签发表单同口径的可读提示（展示层实现交付，当前 RED）
  const editSheet = readSource("components/app/KeyEditSheet.tsx");
  const capabilityBranch =
    "(?:expirySupported\\s*===\\s*false|!\\s*expirySupported|expirySupported\\s*!==\\s*true|expirySupported\\s*\\?)";
  assert.match(
    editSheet,
    new RegExp(capabilityBranch),
    "编辑钥匙抽屉必须按网关到期能力状态分支"
  );
  for (const [label, pattern] of [
    ["未看到到期列", /(到期列|expires_at)/],
    ["到期时间不会生效", /不会生效/],
    ["补齐后重启路径", /重启/],
  ]) {
    assert.match(editSheet, pattern, `编辑钥匙抽屉在网关未识别到期能力时必须给出可读提示：${label}`);
  }
  assert.match(
    editSheet,
    new RegExp(
      `${capabilityBranch}[\\s\\S]{0,900}?不会生效[\\s\\S]{0,400}?重启|不会生效[\\s\\S]{0,400}?重启[\\s\\S]{0,900}?${capabilityBranch}`
    ),
    "提示要绑定在网关未识别到期能力的分支上（识别时正常显示到期项）"
  );
});

test("AC-1/AC-3 密钥状态与到期展示：过期/到期异常/已吊销可区分，缺列不显示永不过期", () => {
  assert.equal(keys.keyStatusText("active"), "启用中");
  assert.equal(keys.keyStatusText("revoked"), "已吊销");
  assert.equal(keys.keyStatusText("expired"), "已过期");
  assert.equal(keys.keyStatusText("expiry_invalid"), "到期时间无效");
  assert.equal(keys.keyStatusHint("expired"), "已过到期时间");
  assert.equal(keys.keyStatusHint("expiry_invalid"), "到期时间写法无效，按失败关闭");
  assert.equal(keys.keyStatusTone.expired, "off");
  assert.equal(keys.keyStatusTone.expiry_invalid, "pending");
  assert.equal(keys.keyStatusTone.revoked, "off");

  // 到期时刻按浏览器本地时区显示；同一时刻换算结果稳定，读不出来原样显示
  const futureIso = new Date(Date.now() + 3600 * 1000).toISOString().slice(0, 19) + "Z";
  const local = new Date(futureIso);
  const expectedLocal =
    local.getFullYear() +
    "-" +
    pad(local.getMonth() + 1) +
    "-" +
    pad(local.getDate()) +
    " " +
    pad(local.getHours()) +
    ":" +
    pad(local.getMinutes());
  assert.equal(keys.fmtTime(futureIso), expectedLocal);
  assert.equal(keys.fmtTime(null), "—");
  assert.equal(keys.fmtTime("not-a-time"), "not-a-time");

  // 页面列表：库缺 expires_at 键（老库缺列）不显示到期行；列存在且 NULL 显示「永不过期」
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /k\.expires_at !== undefined \?/, "页面列表缺列时不渲染到期行");
  assert.match(
    keysPage,
    /k\.expires_at === null \? "永不过期" : fmtTimeShort\(k\.expires_at\)/,
    "列存在且到期为 NULL 时显示永不过期"
  );
  // 页面详情：缺列显示「库缺到期列」，NULL 显示「永不过期」
  const detail = readSource("pages/KeyDetail.tsx");
  assert.match(
    detail,
    /key\.expires_at === undefined \? "库缺到期列" : key\.expires_at === null \? "永不过期" : fmtTimeShort\(key\.expires_at\)/,
    "详情页到期展示区分缺列与永不过期"
  );
});

test("AC-1 页面签发与对话签发按同一 key.create 操作携带带时区到期，留空不携带", async () => {
  const withExpiry = keys.keyCreateOp({ user_id: "u-on", organization_id: "o-on", expires_at: FUTURE_PLUS8 });
  assert.equal(withExpiry.op, "key.create");
  assert.equal(withExpiry.expires_at, FUTURE_PLUS8);
  const noExpiry = keys.keyCreateOp({ user_id: "u-on", organization_id: "o-on", expires_at: "" });
  assert.equal("expires_at" in noExpiry, false, "留空表示永不过期，不携带 expires_at");

  const chat = await buildChatFormOutcome(
    "plan_key_create",
    { user_id: "u-on", organization_id: "o-on", expires_at: FUTURE_PLUS8 },
    {},
    deps
  );
  assert.equal(chat.type, "pending", JSON.stringify(chat));
  assert.deepEqual(chat.ops, [
    { op: "key.create", user_id: "u-on", organization_id: "o-on", expires_at: FUTURE_PLUS8 },
  ]);
  const chatNoExpiry = await buildChatFormOutcome(
    "plan_key_create",
    { user_id: "u-on", organization_id: "o-on", expires_at: "" },
    {},
    deps
  );
  assert.equal(chatNoExpiry.type, "pending");
  assert.equal("expires_at" in chatNoExpiry.ops[0], false);

  const formSheet = readSource("components/app/KeyFormSheet.tsx");
  assert.match(
    formSheet,
    /expires_at: expirySupported === true \? expiresAt\.trim\(\) : ""/,
    "签发表单只在网关识别到期能力时提交到期时间"
  );
  assert.match(
    formSheet,
    /if \(expiresAt && expirySupported === true\) op\.expires_at = expiresAt\.trim\(\)/,
    "签发表单把带时区到期时间拼进 key.create"
  );
});

test("AC-2 对话调整到期表单校验与确认卡展示不重载", async () => {
  const future = await buildChatFormOutcome(
    "plan_key_set_expiry",
    { id: "key-1", expires_at: FUTURE_PLUS8 },
    {},
    deps
  );
  assert.deepEqual(future, {
    type: "pending",
    title: "对话表单：修改密钥到期时间 key-1",
    ops: [{ op: "key.set_expiry", id: "key-1", expires_at: FUTURE_PLUS8 }],
  });
  const cleared = await buildChatFormOutcome("plan_key_set_expiry", { id: "key-1", expires_at: "   " }, {}, deps);
  assert.deepEqual(cleared.ops, [{ op: "key.set_expiry", id: "key-1", expires_at: null }]);
  const past = await buildChatFormOutcome("plan_key_set_expiry", { id: "key-1", expires_at: PAST_Z }, {}, deps);
  assert.equal(past.type, "notice");
  assert.match(past.text, /必须晚于当前时刻/);
  const naive = await buildChatFormOutcome(
    "plan_key_set_expiry",
    { id: "key-1", expires_at: FUTURE_Z.slice(0, 19) },
    {},
    deps
  );
  assert.equal(naive.type, "notice");
  assert.match(naive.text, /带时区的秒级 RFC 3339/);

  const editSheet = readSource("components/app/KeyEditSheet.tsx");
  assert.match(editSheet, /op: "key\.set_expiry"/, "页面编辑表单提交同一 key.set_expiry 操作");
  assert.match(editSheet, /Number\.isFinite\(Date\.parse\(expiresAt\)\)/, "编辑表单拒绝不可解析到期");
  assert.match(editSheet, /Date\.parse\(expiresAt\) <= Date\.now\(\)/, "编辑表单拒绝过去时间");

  const diff = readSource("components/app/ChangeDiff.tsx");
  assert.match(diff, /改到期后立即生效，不需要重载/, "确认卡说明改到期立即生效、不需要重载");
  assert.match(diff, /的到期时间改为/, "确认卡显示改后的到期时刻");
});
