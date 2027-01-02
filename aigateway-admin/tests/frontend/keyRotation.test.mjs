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

// 议题 #207：轮换密钥（前端纯函数与页面/对话接线守卫）。
// 测试方案：docs/test/207-密钥轮换.md。时间全部按当前时间相对生成，不写死绝对日期。
// G3 共享纯函数契约（由测试工程师按设计语义定义，页面与对话共用）：
//   `src/lib/keyRotation.ts` 导出
//   - `GRACE_PRESETS`（1h/1d/3d/7d → 1/24/72/168 小时）、`DEFAULT_GRACE_HOURS = 72`、`MAX_GRACE_HOURS = 8760`
//   - `parseGraceHours(raw) -> { ok, hours, error }`
//   - `graceMsFromHours(hours) -> Math.round(hours * 3_600_000)`
//   - `computeGraceDeadline({ oldExpiresAt, graceHours, nowMs }) -> { ok, graceMs, until, oldExpiresEarlier, error }`
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
let keyRotation = {};
try {
  keyRotation = await import("../../src/lib/keyRotation.ts");
} catch {
  keyRotation = {};
}

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function between(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, `找不到源码片段：${startMarker}`);
  const end = source.indexOf(endMarker, start + startMarker.length);
  assert.ok(end > start, `找不到源码片段结束标记：${endMarker}`);
  return source.slice(start, end);
}

const pad = (n) => String(n).padStart(2, "0");
function utcZ(ms) {
  const d = new Date(ms);
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}T${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}Z`;
}
const secZ = (ms) => utcZ(Math.floor(ms / 1000) * 1000);

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

test("G3 宽限期纯函数单一来源：预设、默认、小时换算与范围校验", () => {
  assert.equal(typeof keyRotation.parseGraceHours, "function", "src/lib/keyRotation.ts 应导出 parseGraceHours");
  assert.equal(typeof keyRotation.graceMsFromHours, "function", "src/lib/keyRotation.ts 应导出 graceMsFromHours");
  assert.equal(keyRotation.DEFAULT_GRACE_HOURS, 72, "默认宽限期 3 天 = 72 小时");
  assert.equal(keyRotation.MAX_GRACE_HOURS, 8760, "宽限期上限 8760 小时");
  assert.ok(Array.isArray(keyRotation.GRACE_PRESETS), "应导出宽限期预设列表");
  const presets = Object.fromEntries(keyRotation.GRACE_PRESETS.map((item) => [item.value, item]));
  for (const [value, hours, label] of [
    ["1h", 1, "1 小时"],
    ["1d", 24, "1 天"],
    ["3d", 72, "3 天"],
    ["7d", 168, "7 天"],
  ]) {
    assert.ok(presets[value], `缺预设 ${value}`);
    assert.equal(presets[value].hours, hours, `${value} 应换算为 ${hours} 小时`);
    assert.equal(presets[value].label, label);
  }

  for (const raw of ["0.5", "12.5", "8760", 8760, 0.5, "72"]) {
    const parsed = keyRotation.parseGraceHours(raw);
    assert.equal(parsed.ok, true, `合法宽限期应通过：${raw}`);
    assert.ok(Math.abs(parsed.hours - Number(raw)) < 1e-9, `小时值应等于输入：${raw}`);
  }
  for (const raw of ["", "   ", null, undefined, "abc", "0", "0.0", "-1", "8761", "NaN", "Infinity"]) {
    const parsed = keyRotation.parseGraceHours(raw);
    assert.equal(parsed.ok, false, `非法宽限期必须拒绝：${raw}`);
    assert.equal(typeof parsed.error, "string");
    assert.ok(parsed.error.length > 0, `拒绝要给出中文原因：${raw}`);
  }

  for (const [hours, expected] of [
    [1, 3_600_000],
    [24, 86_400_000],
    [72, 259_200_000],
    [168, 604_800_000],
    [0.5, 1_800_000],
    [12.5, 45_000_000],
    [8760, 31_536_000_000],
  ]) {
    assert.equal(keyRotation.graceMsFromHours(hours), expected, `${hours} 小时毫秒换算`);
  }
  assert.equal(
    keyRotation.graceMsFromHours(0.0000002),
    Math.round(0.0000002 * 3_600_000),
    "毫秒换算按 Math.round(小时 × 3,600,000)"
  );

  const sheet = readSource("components/app/KeyRotateSheet.tsx");
  assert.match(sheet, /from\s+["'][^"']*keyRotation["']/, "页面轮换表单必须引用共享纯函数");
  assert.doesNotMatch(sheet, /const\s+GRACE_OPTIONS\s*=/, "页面不得重复定义宽限期预设");
  assert.doesNotMatch(sheet, /3_600_000/, "页面不得重复写毫秒换算常量");
  assert.doesNotMatch(sheet, /function\s+graceEndIso/, "页面不得保留独立的截止计算");
  const ops = readSource("lib/chatFormOps.ts");
  assert.match(ops, /from\s+["'][^"']*keyRotation["']/, "对话 ops 必须引用共享纯函数");
  const rotateBody = between(ops, "const keyRotate: OpsHandler", "const settingUpsert: OpsHandler");
  assert.doesNotMatch(rotateBody, /3_600_000/, "对话轮换不得重复写毫秒换算常量");
  assert.doesNotMatch(rotateBody, /Math\.min\(/, "对话轮换不得重复实现截止 min 计算");
  assert.match(rotateBody, /computeGraceDeadline/, "对话轮换必须调用共享截止计算");
});

test("G3 宽限期截止规则：min(原到期, 现在+宽限期)、UTC 秒取整与取整后不晚于当前整秒拒绝", () => {
  const fn = keyRotation.computeGraceDeadline;
  assert.equal(typeof fn, "function", "src/lib/keyRotation.ts 应导出 computeGraceDeadline");
  const sec = Math.floor(Date.now() / 1000) * 1000;
  const nowMs = sec + 750;

  const never = fn({ oldExpiresAt: "", graceHours: 72, nowMs });
  assert.equal(never.ok, true, JSON.stringify(never));
  assert.equal(never.graceMs, 72 * 3_600_000);
  assert.equal(never.until, secZ(nowMs + 72 * 3_600_000), "永不过期 → 现在 + 宽限期（UTC 秒）");
  assert.equal(never.oldExpiresEarlier, false);
  assert.match(never.until, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/, "截止输出 UTC 秒级");

  const nullOld = fn({ oldExpiresAt: null, graceHours: 1, nowMs });
  assert.equal(nullOld.ok, true);
  assert.equal(nullOld.until, secZ(nowMs + 3_600_000));

  const oldLater = utcZ(sec + 30 * 86_400_000);
  const later = fn({ oldExpiresAt: oldLater, graceHours: 72, nowMs });
  assert.equal(later.ok, true);
  assert.equal(later.until, secZ(nowMs + 72 * 3_600_000), "原到期晚于宽限期 → 设宽限截止");
  assert.equal(later.oldExpiresEarlier, false);

  const oldEarlierMs = sec + 3_600_000;
  const oldEarlier = utcZ(oldEarlierMs);
  const earlier = fn({ oldExpiresAt: oldEarlier, graceHours: 72, nowMs });
  assert.equal(earlier.ok, true);
  assert.equal(earlier.until, secZ(oldEarlierMs), "原到期早于宽限期 → 保持原到期不延长");
  assert.equal(earlier.oldExpiresEarlier, true, "应标记原到期更早用于提示");

  const graceEndMs = nowMs + 72 * 3_600_000;
  const equalOld = secZ(graceEndMs);
  const equal = fn({ oldExpiresAt: equalOld, graceHours: 72, nowMs });
  assert.equal(equal.ok, true, "原到期等于宽限截止按原到期处理");
  assert.equal(equal.until, equalOld);

  const pastOld = utcZ(sec - 1000);
  const past = fn({ oldExpiresAt: pastOld, graceHours: 72, nowMs });
  assert.equal(past.ok, false, "过期旧密钥不能轮换");
  assert.match(past.error, /宽限截止已经过去|宽限期太短|不能轮换/, past.error);
  assert.equal(past.until, null, "拒绝时不产出操作");

  const sameSecond = utcZ(sec);
  const tooShort = fn({ oldExpiresAt: sameSecond, graceHours: 72, nowMs });
  assert.equal(tooShort.ok, false, "取整后不晚于当前整秒（原到期同秒）必须拒绝");

  const tinyGrace = fn({ oldExpiresAt: null, graceHours: 0.00001, nowMs });
  assert.equal(tinyGrace.ok, false, "宽限期过短取整后不晚于当前整秒必须拒绝");
  assert.match(tinyGrace.error, /宽限截止|太短|不能轮换/);

  const nextSecond = utcZ(sec + 1000);
  const barelyFuture = fn({ oldExpiresAt: nextSecond, graceHours: 72, nowMs });
  assert.equal(barelyFuture.ok, true, "下一整秒仍晚于当前整秒，允许");
  assert.equal(barelyFuture.until, nextSecond);

  const badYear = new Date(nowMs).getUTCFullYear() + "-13-40T00:00:00Z";
  for (const bad of ["not-a-time", badYear]) {
    const result = fn({ oldExpiresAt: bad, graceHours: 72, nowMs });
    assert.equal(result.ok, false, `坏原到期必须拒绝：${bad}`);
    assert.match(result.error, /到期|读不出|不能轮换/, result.error);
    assert.equal(result.until, null);
  }
});

test("G3/G2 页面与对话按同一时钟同输入产出相同宽限截止", async () => {
  const fn = keyRotation.computeGraceDeadline;
  assert.equal(typeof fn, "function", "src/lib/keyRotation.ts 应导出 computeGraceDeadline");
  const sec = Math.floor(Date.now() / 1000) * 1000;
  const nowMs = sec + 750;
  const originalNow = Date.now;
  Date.now = () => nowMs;
  try {
    const oldCases = ["", utcZ(sec + 30 * 86_400_000), utcZ(sec + 3_600_000)];
    for (const hours of [1, 24, 72, 168, 0.5, 12.5, 8760]) {
      for (const oldExpiresAt of oldCases) {
        const plan = fn({ oldExpiresAt, graceHours: hours, nowMs });
        assert.equal(plan.ok, true, JSON.stringify({ hours, oldExpiresAt, plan }));
        const outcome = await buildChatFormOutcome(
          "plan_key_rotate",
          {
            target: "agw-act…（k-active）",
            grace_hours: String(hours),
            note: "轮换自 k-active",
            new_expires_at: "",
          },
          {
            id: "k-active",
            user_id: "u-on",
            organization_id: "o-on",
            service_account: "0",
            old_expires_at: oldExpiresAt,
          },
          deps
        );
        assert.equal(
          outcome.type,
          "pending",
          `对话轮换应产出待确认操作：${JSON.stringify({ hours, oldExpiresAt, outcome })}`
        );
        assert.equal(outcome.ops.length, 2, "轮换恰含两条操作");
        assert.equal(outcome.ops[0].op, "key.create");
        assert.equal(outcome.ops[0].user_id, "u-on");
        assert.equal(outcome.ops[0].organization_id, "o-on");
        assert.equal(outcome.ops[1].op, "key.set_expiry");
        assert.equal(outcome.ops[1].id, "k-active");
        assert.equal(
          outcome.ops[1].expires_at,
          plan.until,
          `页面纯函数与对话同输入同时钟应产出相同截止：${JSON.stringify({ hours, oldExpiresAt })}`
        );
      }
    }
    // 页面默认选中 3 天（72 小时）与对话默认 72 同值。
    const sheet = readSource("components/app/KeyRotateSheet.tsx");
    assert.match(sheet, /DEFAULT_GRACE_HOURS|"3d"/, "页面宽限期默认应为 3 天（72 小时）");
  } finally {
    Date.now = originalNow;
  }
});

test("AC-1 页面只为启用中且网关识别到期能力的密钥显示轮换入口", () => {
  const keysPage = readSource("pages/Keys.tsx");
  const rotateAt = keysPage.indexOf("setRotateFor(k)");
  assert.ok(rotateAt > 0, "密钥列表应提供打开轮换表单的入口");
  const preceding = keysPage.slice(Math.max(0, rotateAt - 800), rotateAt);
  assert.match(
    preceding,
    /expirySupported\s*===\s*true\s*&&\s*k\.status\s*===\s*"active"/,
    "轮换入口必须同时要求网关识别到期能力且密钥状态为启用中（active）"
  );
  // #145：操作列按 quota.write/key.write 分权，不再整格只按 key.write 门控；轮换按钮仍只对 key.write 显示。
  assert.doesNotMatch(keysPage, /!\s*canWrite\s*\?\s*null/, "操作列不得整格只按 key.write 门控（quota.write 仍需配额入口）");
  assert.match(
    keysPage,
    /canWrite\s*&&\s*expirySupported\s*===\s*true\s*&&\s*k\.status\s*===\s*"active"[\s\S]{0,650}setRotateFor\(k\)/,
    "无密钥写权限不显示轮换入口（轮换按钮按 key.write 门控）"
  );
  const sheet = readSource("components/app/KeyRotateSheet.tsx");
  assert.match(sheet, /原到期更早[\s\S]{0,30}?保持原到期[\s\S]{0,10}?不延长/, "页面宽限期提示应写明原到期更早不延长");
});

test("AC-1/AC-2 页面与对话轮换都产出两条改动并共用预览确认卡说明不重载", () => {
  const sheet = readSource("components/app/KeyRotateSheet.tsx");
  assert.match(sheet, /keyCreateOp\(/, "页面轮换签发新密钥走 key.create");
  assert.match(sheet, /\{\s*op:\s*"key\.set_expiry",\s*id:\s*keyRow\.id,\s*expires_at:\s*until\s*\}/, "页面轮换把旧密钥到期设为宽限截止");
  const ops = readSource("lib/chatFormOps.ts");
  const rotateBody = between(ops, "const keyRotate: OpsHandler", "const settingUpsert: OpsHandler");
  assert.match(rotateBody, /op:\s*"key\.create"/, "对话轮换签发新密钥走 key.create");
  assert.match(rotateBody, /op:\s*"key\.set_expiry"/, "对话轮换把旧密钥到期设为宽限截止");
  assert.doesNotMatch(rotateBody, /op:\s*"key\.rotate"/, "不新增专用轮换网关协议");

  const diff = readSource("components/app/ChangeDiff.tsx");
  assert.match(
    diff,
    /轮换：新密钥立刻可用[\s\S]{0,200}?旧密钥在宽限期结束前仍可用[\s\S]{0,160}?不需要重载/,
    "确认卡轮换说明要覆盖新密钥立刻可用、旧密钥宽限期与不需要重载"
  );
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(
    keysPage,
    /<KeyRotateSheet[\s\S]{0,900}?onSubmit=\{\(ops,\s*graceUntil\)\s*=>[\s\S]{0,700}?setPending\(\{[\s\S]{0,500}?issuing:\s*true/,
    "页面轮换提交进入共享计划确认卡且标记签发新明文"
  );
  assert.match(keysPage, /<PlanApplyDialog[\s\S]{0,2200}?onSecret=\{pending\?\.issuing/, "轮换明文只经一次性密钥卡交回");
  assert.match(keysPage, /<OneTimeKeyCard issued=\{issued\}/, "新密钥明文只在一次性卡片显示");

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /<ActionConfirmDialog/, "轮换预览确认走共享确认卡");
  assert.match(dialog, /reauth=\{Boolean\(report\?\.ok && reauthRequired\)\}/, "二次验证由计划响应驱动");
  assert.match(dialog, /reauthForChange\(usableToken, password\)/, "二次验证凭证按计划令牌换取");
  assert.match(dialog, /confirmLabel="确认并应用"/, "确认按钮文案与敏感操作一致");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(
    shared,
    /if \(running \|\| !confirm\?\.confirmable\) return;[\s\S]{0,120}?if \(reauth && !effectivePassword\) return;/,
    "共享确认卡缺二次验证密码时拦截提交"
  );
  assert.match(shared, /onClick=\{\(\) => onOpenChange\(false\)\}[\s\S]{0,80}?取消/, "取消只关闭确认卡不执行");
});

test("G2 对话轮换宽限期必填与范围校验：空/0/负数/超限/非数字拒绝，小数与 8760 合法", async () => {
  const defaults = {
    id: "k-active",
    user_id: "u-on",
    organization_id: "o-on",
    old_expires_at: "",
  };
  for (const bad of ["", "   ", "0", "-1", "8761", "abc", "NaN", "Infinity"]) {
    const outcome = await buildChatFormOutcome("plan_key_rotate", { grace_hours: bad }, defaults, deps);
    assert.equal(outcome.type, "notice", `非法宽限期必须拒绝：${bad} -> ${JSON.stringify(outcome)}`);
    assert.match(outcome.text, /宽限期|轮换参数不完整/, outcome.text);
  }
  const missing = await buildChatFormOutcome("plan_key_rotate", {}, defaults, deps);
  assert.equal(missing.type, "notice", "缺少宽限期必须拒绝");
  assert.match(missing.text, /宽限期|轮换参数不完整/, missing.text);

  const sec = Math.floor(Date.now() / 1000) * 1000;
  const nowMs = sec + 750;
  const originalNow = Date.now;
  Date.now = () => nowMs;
  try {
    for (const valid of ["0.5", "12.5", "8760", "72"]) {
      const outcome = await buildChatFormOutcome("plan_key_rotate", { grace_hours: valid }, defaults, deps);
      assert.equal(outcome.type, "pending", `合法宽限期应通过：${valid} -> ${JSON.stringify(outcome)}`);
      assert.equal(outcome.ops[1].op, "key.set_expiry");
      if (typeof keyRotation.graceMsFromHours === "function") {
        const expected = secZ(nowMs + keyRotation.graceMsFromHours(Number(valid)));
        assert.equal(outcome.ops[1].expires_at, expected, `宽限期 ${valid} 小时应按同一公式换算`);
      }
    }
  } finally {
    Date.now = originalNow;
  }
});

test("G4 轮换说明与页面提示写明原到期更早保持原到期不延长", () => {
  const diff = readSource("components/app/ChangeDiff.tsx");
  assert.match(
    diff,
    /轮换：新密钥立刻可用[\s\S]{0,400}?原到期更早时?保持原到期[，,]?不延长/,
    "ChangeDiff 轮换说明缺「原到期更早时保持原到期，不延长」"
  );
  const sheet = readSource("components/app/KeyRotateSheet.tsx");
  assert.match(
    sheet,
    /原到期更早[\s\S]{0,30}?保持原到期[\s\S]{0,10}?不延长/,
    "页面宽限期提示应写明原到期更早保持原到期不延长"
  );
});

test("G5 对话轮换对坏原到期失败关闭，缺必备字段保持既有拒绝", async () => {
  const baseDefaults = { id: "k-active", user_id: "u-on", organization_id: "o-on" };
  const badYear = new Date().getUTCFullYear() + "-13-40T00:00:00Z";
  for (const bad of ["not-a-time", badYear]) {
    const outcome = await buildChatFormOutcome(
      "plan_key_rotate",
      { grace_hours: "72" },
      { ...baseDefaults, old_expires_at: bad },
      deps
    );
    assert.equal(outcome.type, "notice", `坏原到期必须失败关闭：${bad} -> ${JSON.stringify(outcome)}`);
    assert.match(outcome.text, /到期/, outcome.text);
    assert.match(outcome.text, /读不出|不能轮换/, outcome.text);
  }
  for (const [values, defaults] of [
    [{ grace_hours: "72" }, { user_id: "u-on", organization_id: "o-on", old_expires_at: "" }],
    [{ grace_hours: "72" }, { id: "k-active", old_expires_at: "" }],
    [{}, { ...baseDefaults, old_expires_at: "" }],
  ]) {
    const outcome = await buildChatFormOutcome("plan_key_rotate", values, defaults, deps);
    assert.equal(outcome.type, "notice", JSON.stringify(outcome));
    assert.match(outcome.text, /轮换参数不完整|宽限期|编号|归属/, outcome.text);
  }
});

test("AC-1 keyRotation.ts 边界补充：空白/尾零/超限微增/舍入边界/时区等价与整秒边界", () => {
  // 既有用例未覆盖的解析与取整边界（不写死绝对日期，全部相对当前时钟构造）。
  for (const [raw, hours] of [
    [" 72 ", 72],
    ["\t12.5\n", 12.5],
    ["8760.0", 8760],
    [8760, 8760],
  ]) {
    const parsed = keyRotation.parseGraceHours(raw);
    assert.equal(parsed.ok, true, `合法宽限期应通过（含空白/尾零）：${JSON.stringify(raw)}`);
    assert.equal(parsed.hours, hours, `小时值应等于 ${hours}`);
  }
  for (const raw of ["8760.0001", "1e4", "-0.5", "  ", "\t"]) {
    const parsed = keyRotation.parseGraceHours(raw);
    assert.equal(parsed.ok, false, `越界或空白宽限期必须拒绝：${JSON.stringify(raw)}`);
    assert.ok(parsed.error.length > 0, "拒绝要给出中文原因");
  }

  // 毫秒换算按 Math.round：不足 2.5 毫秒向下取整、超过 2.5 毫秒向上取整。
  for (const [hours, expected] of [
    [2.4 / 3_600_000, 2],
    [2.6 / 3_600_000, 3],
    [0.4 / 3_600_000, 0],
  ]) {
    assert.equal(keyRotation.graceMsFromHours(hours), expected, `${hours} 小时舍入边界`);
    assert.equal(keyRotation.graceMsFromHours(hours), Math.round(hours * 3_600_000));
  }

  const fn = keyRotation.computeGraceDeadline;
  const sec = Math.floor(Date.now() / 1000) * 1000;
  const nowMs = sec + 750;

  // 带 +08:00 偏移的原到期与同一时刻的 Z 写法等价；时间两侧空白先裁剪。
  const oldMs = sec + 3_600_000;
  const oldZ = secZ(oldMs);
  const oldPlus8 = utcZ(oldMs + 8 * 3_600_000).replace("Z", "+08:00");
  const viaZ = fn({ oldExpiresAt: oldZ, graceHours: 72, nowMs });
  const viaOffset = fn({ oldExpiresAt: "  " + oldPlus8 + "  ", graceHours: 72, nowMs });
  assert.equal(viaZ.ok, true);
  assert.equal(viaOffset.ok, true, JSON.stringify(viaOffset));
  assert.equal(viaOffset.until, viaZ.until, "+08:00 原到期与同一时刻 Z 写法产出相同截止");
  assert.equal(viaOffset.oldExpiresEarlier, true);

  // 空白原到期等同永不过期（取现在+宽限期），不按坏时间拒绝。
  const blankOld = fn({ oldExpiresAt: "   ", graceHours: 72, nowMs });
  assert.equal(blankOld.ok, true, JSON.stringify(blankOld));
  assert.equal(blankOld.until, secZ(nowMs + 72 * 3_600_000));

  // 当前时刻恰为整秒：原到期同秒取整后不晚于当前整秒 → 拒绝；下一整秒允许。
  const onSecond = fn({ oldExpiresAt: utcZ(sec), graceHours: 72, nowMs: sec });
  assert.equal(onSecond.ok, false, "原到期与当前同整秒必须拒绝");
  assert.equal(onSecond.until, null);
  const nextSecond = fn({ oldExpiresAt: utcZ(sec + 1000), graceHours: 72, nowMs: sec });
  assert.equal(nextSecond.ok, true, "下一整秒允许");
  assert.equal(nextSecond.until, utcZ(sec + 1000));

  // 极短宽限期：毫秒取整为 0 时截止不晚于当前整秒 → 拒绝；取整为 1 毫秒跨到下一秒 → 允许。
  const nearSecondEnd = sec + 999;
  const zeroMs = fn({ oldExpiresAt: "", graceHours: 1e-9, nowMs: nearSecondEnd });
  assert.equal(zeroMs.ok, false, "宽限期取整为 0 毫秒应拒绝");
  assert.equal(zeroMs.until, null);
  const oneMs = fn({ oldExpiresAt: "", graceHours: 1 / 3_600_000, nowMs: nearSecondEnd });
  assert.equal(keyRotation.graceMsFromHours(1 / 3_600_000), 1, "1 毫秒宽限期按 1 毫秒计");
  assert.equal(oneMs.ok, true, "取整为 1 毫秒且跨到下一秒整秒允许");
  assert.equal(oneMs.until, secZ(sec + 1000));
});

test("AC-1 对话轮换自定义参数进入 key.create、主体隐藏继承旧密钥且新到期校验；页面可改范围保持现状", async () => {
  const sec = Math.floor(Date.now() / 1000) * 1000;
  const nowMs = sec + 750;
  const originalNow = Date.now;
  Date.now = () => nowMs;
  try {
    const oldExpires = utcZ(sec + 30 * 86_400_000);
    const newExpires = utcZ(sec + 45 * 86_400_000);
    const defaults = {
      id: "k-active",
      user_id: "u-on",
      team_id: "tm-on",
      organization_id: "o-on",
      agent_id: "",
      service_account: "0",
      old_expires_at: oldExpires,
    };
    const outcome = await buildChatFormOutcome(
      "plan_key_rotate",
      {
        target: "agw-act…（k-active）",
        grace_hours: "12.5",
        project_id: "p-rot",
        application_id: "app-rot",
        tool_id: "tool-rot",
        note: "指定备注",
        new_expires_at: newExpires,
        // 隐藏继承字段不接受表单值覆盖，只认旧密钥 defaults。
        user_id: "u-evil",
        team_id: "tm-evil",
        organization_id: "org-evil",
        old_expires_at: utcZ(sec + 1000),
      },
      defaults,
      deps
    );
    assert.equal(outcome.type, "pending", JSON.stringify(outcome));
    assert.equal(outcome.ops.length, 2, "对话轮换恰含两条操作");
    const create = outcome.ops[0];
    assert.equal(create.op, "key.create");
    assert.equal(create.user_id, "u-on", "主体用户隐藏继承旧密钥");
    assert.equal(create.team_id, "tm-on", "主体团队隐藏继承旧密钥");
    assert.equal(create.organization_id, "o-on", "主体组织隐藏继承旧密钥");
    assert.equal("agent_id" in create, false, "空 Agent 不写入创建操作");
    assert.equal("service_account" in create, false, "非服务账号不写入创建操作");
    assert.equal(create.project_id, "p-rot", "新密钥项目取表单值（须同团队由网关校验）");
    assert.equal(create.application_id, "app-rot");
    assert.equal(create.tool_id, "tool-rot");
    assert.equal(create.note, "指定备注");
    assert.equal(create.expires_at, newExpires, "新密钥到期取表单值");
    const expiry = outcome.ops[1];
    assert.equal(expiry.op, "key.set_expiry");
    assert.equal(expiry.id, "k-active");
    assert.equal(expiry.expires_at, secZ(nowMs + 12.5 * 3_600_000), "旧密钥到期按共享函数计算");
    assert.equal(outcome.title, "对话表单：轮换密钥 agw-act…（k-active）");

    // 新到期必须晚于当前时刻；留空表示永不过期（不写入 expires_at）。
    for (const bad of [utcZ(sec - 1000), "not-a-time"]) {
      const rejected = await buildChatFormOutcome(
        "plan_key_rotate",
        { grace_hours: "72", new_expires_at: bad },
        defaults,
        deps
      );
      assert.equal(rejected.type, "notice", `坏新到期必须拒绝：${bad}`);
      assert.match(rejected.text, /新密钥到期时间要晚于当前时刻/);
    }
    const noExpiry = await buildChatFormOutcome(
      "plan_key_rotate",
      { grace_hours: "72", new_expires_at: "" },
      defaults,
      deps
    );
    assert.equal(noExpiry.type, "pending", JSON.stringify(noExpiry));
    assert.equal("expires_at" in noExpiry.ops[0], false, "新到期留空不写 expires_at（永不过期）");

    // Agent 与服务账号主体隐藏继承；宽限期上限 8760 仍按共享函数计到当前+8760 小时。
    const agentOutcome = await buildChatFormOutcome(
      "plan_key_rotate",
      { grace_hours: "8760" },
      {
        id: "k-agent",
        user_id: "",
        team_id: "",
        organization_id: "o-on",
        agent_id: "a-on",
        service_account: "0",
        old_expires_at: "",
      },
      deps
    );
    assert.equal(agentOutcome.type, "pending", JSON.stringify(agentOutcome));
    assert.equal(agentOutcome.ops[0].agent_id, "a-on");
    assert.equal(agentOutcome.ops[1].expires_at, secZ(nowMs + 8760 * 3_600_000));
    const saOutcome = await buildChatFormOutcome(
      "plan_key_rotate",
      { grace_hours: "72" },
      {
        id: "k-sa",
        user_id: "",
        team_id: "tm-on",
        organization_id: "o-on",
        agent_id: "",
        service_account: "1",
        old_expires_at: "",
      },
      deps
    );
    assert.equal(saOutcome.type, "pending", JSON.stringify(saOutcome));
    assert.equal(saOutcome.ops[0].service_account, true, "服务账号隐藏继承");
    assert.equal("user_id" in saOutcome.ops[0], false);
  } finally {
    Date.now = originalNow;
  }

  // 页面轮换只改宽限期/备注/新到期；项目/应用/工具与主体继承旧密钥不可改。
  const sheet = readSource("components/app/KeyRotateSheet.tsx");
  const fieldIds = [...sheet.matchAll(/<FormField\s+id="([^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(fieldIds, ["rotate-grace", "rotate-note", "rotate-expires"], "页面轮换可改范围保持现状");
  assert.doesNotMatch(sheet, /id="rotate-project"|id="rotate-application"|id="rotate-tool"/, "页面不得提供项目/应用/工具可改输入");
  assert.match(sheet, /project_id:\s*keyRow\.project_id\s*\?\?\s*keyRow\.default_project_id/, "页面继承默认项目");
  assert.match(sheet, /application_id:\s*keyRow\.default_application_id/, "页面继承默认应用");
  assert.match(sheet, /tool_id:\s*keyRow\.default_tool_id/, "页面继承默认工具");
  assert.match(sheet, /service_account:\s*keyRow\.is_service_account\s*===\s*true/, "页面继承服务账号主体");
});
