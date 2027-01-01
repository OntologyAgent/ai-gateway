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

// 议题 #239：身份模型与密钥生命周期写表单的前端纯函数与接线。
// 设计：docs/design/239-identity-key-write-forms.md。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

let changesModule = {};
try {
  const raw = readFileSync(new URL("../../src/lib/changes.ts", import.meta.url), "utf8")
    .replaceAll("import.meta.env", "({})");
  const js = stripTypeScriptTypes(raw, { mode: "strip" });
  changesModule = await import("data:text/javascript;base64," + Buffer.from(js).toString("base64"));
} catch {
  changesModule = {};
}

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

test("AC-1 对话身份表单提交停用对象保留 enabled=false，显式启用才为 true", async () => {
  const disabledCases = [
    ["plan_user_upsert", { id: "u-off", kind: "internal", login_name: "bob", display_name: "Bob 改", status: "disabled", enabled: "false" }, "user.upsert", {}],
    ["plan_team_upsert", { id: "tm-off", organization_id: "o-on", name: "团队改", enabled: "false" }, "team.upsert", { models_supported: "1" }],
    ["plan_project_upsert", { id: "p-off", team_id: "tm-on", name: "项目改", enabled: "false" }, "project.upsert", { team_id: "tm-on", models_supported: "1" }],
    ["plan_agent_upsert", { id: "a-off", name: "Agent 改", enabled: "false", kill_switch: "false" }, "agent.upsert", {}],
    ["plan_org_member_upsert", { user_id: "u-off", organization_id: "o-on", user_role: "org_member", enabled: "false" }, "org.member.upsert", {}],
    ["plan_team_member_upsert", { team_id: "tm-on", user_id: "u-off", role: "user", enabled: "false" }, "team.member.upsert", {}],
  ];
  for (const [action, values, opName, defaults] of disabledCases) {
    const outcome = await buildChatFormOutcome(action, values, defaults, deps);
    assert.equal(outcome.type, "pending", action);
    assert.equal(outcome.ops[0].op, opName, action);
    assert.equal(outcome.ops[0].enabled, false, `${action} 不应把停用对象按默认值重新启用`);

    // #137：用户显式启用必须同时把状态改成 active，否则与 status=disabled 矛盾被拒
    const enabledValues = action === "plan_user_upsert"
      ? { ...values, status: "active", enabled: "true" }
      : { ...values, enabled: "true" };
    const enabled = await buildChatFormOutcome(action, enabledValues, defaults, deps);
    assert.equal(enabled.type, "pending", action);
    assert.equal(enabled.ops[0].enabled, true, `${action} 显式启用才启用`);
  }

  // 修改项目提交时整行带来的 team_id 与停用状态都保留
  const project = await buildChatFormOutcome(
    "plan_project_upsert",
    { id: "p-off", team_id: "tm-on", name: "项目改名", models: "", enabled: "false" },
    { team_id: "tm-on", models_supported: "1" },
    deps
  );
  assert.equal(project.type, "pending");
  assert.deepEqual(
    { team_id: project.ops[0].team_id, enabled: project.ops[0].enabled, models: project.ops[0].models },
    { team_id: "tm-on", enabled: false, models: [] }
  );
});

test("AC-2 对话可用模型表单按预填现状提交且与页面两线预填一致", async () => {
  const prefilled = await buildChatFormOutcome(
    "plan_key_set_allowed_models",
    { id: "k-active", allowed_models: "m-alpha, m-beta" },
    {},
    deps
  );
  assert.deepEqual(prefilled, {
    type: "pending",
    title: "对话表单：密钥可用模型 k-active",
    ops: [{ op: "key.set_allowed_models", id: "k-active", allowed_models: ["m-alpha", "m-beta"] }],
  });

  const chineseComma = await buildChatFormOutcome(
    "plan_key_set_allowed_models",
    { id: "k-active", allowed_models: " m-alpha，m-beta " },
    {},
    deps
  );
  assert.deepEqual(chineseComma.ops[0].allowed_models, ["m-alpha", "m-beta"]);

  const cleared = await buildChatFormOutcome(
    "plan_key_set_allowed_models",
    { id: "k-active", allowed_models: "   " },
    {},
    deps
  );
  assert.deepEqual(cleared.ops, [{ op: "key.set_allowed_models", id: "k-active", allowed_models: [] }]);

  const keysPage = readSource("pages/Keys.tsx");
  assert.match(
    keysPage,
    /setModelsText\(\(k\.allowed_models \?\? \[\]\)\.join\(","\)\)/,
    "页面密钥「模型」弹窗打开时必须带出当前可用模型"
  );
  assert.match(keysPage, /op: "key\.set_allowed_models"/, "页面提交同一 key.set_allowed_models 操作");

  const editSheet = readSource("components/app/KeyEditSheet.tsx");
  assert.match(
    editSheet,
    /modelsText: \(row\?\.allowed_models \?\? \[\]\)\.join\(", "\)/,
    "密钥编辑抽屉打开时必须带出当前可用模型"
  );
  assert.match(editSheet, /op: "key\.set_allowed_models"/, "密钥编辑抽屉提交同一操作");
});

test("AC-2 对话轮换表单产出新签与宽限到期两个操作，非法宽限被拒", async () => {
  const before = Date.now();
  const outcome = await buildChatFormOutcome(
    "plan_key_rotate",
    {
      target: "agw-act…（k-active）",
      grace_hours: "24",
      project_id: "p-on",
      note: "轮换自 k-active",
      new_expires_at: "",
    },
    {
      id: "k-active",
      user_id: "u-on",
      organization_id: "o-on",
      old_expires_at: "2099-01-01T00:00:00Z",
      service_account: "0",
    },
    deps
  );
  assert.equal(outcome.type, "pending");
  assert.equal(outcome.title, "对话表单：轮换密钥 agw-act…（k-active）");
  assert.equal(outcome.ops.length, 2);
  assert.deepEqual(
    { op: outcome.ops[0].op, user_id: outcome.ops[0].user_id, organization_id: outcome.ops[0].organization_id },
    { op: "key.create", user_id: "u-on", organization_id: "o-on" }
  );
  assert.equal(outcome.ops[1].op, "key.set_expiry");
  assert.equal(outcome.ops[1].id, "k-active");
  const expiryMs = Date.parse(outcome.ops[1].expires_at);
  assert.ok(expiryMs >= before + 23 * 3600 * 1000 && expiryMs <= Date.now() + 25 * 3600 * 1000);

  const badGrace = await buildChatFormOutcome(
    "plan_key_rotate",
    { target: "agw-act…（k-active）", grace_hours: "0" },
    { id: "k-active", user_id: "u-on", old_expires_at: "2099-01-01T00:00:00Z" },
    deps
  );
  assert.equal(badGrace.type, "notice");
  assert.match(badGrace.text, /宽限期/);

  const expired = await buildChatFormOutcome(
    "plan_key_rotate",
    { target: "agw-exp…（k-expired）", grace_hours: "24" },
    { id: "k-expired", user_id: "u-on", old_expires_at: "2020-01-01T00:00:00Z" },
    deps
  );
  assert.equal(expired.type, "notice");
  assert.match(expired.text, /宽限截止已经过去/);

  for (const [action, values, expectedOp] of [
    ["plan_key_set_note", { id: "k-active", note: "新备注" }, "key.set_note"],
    ["plan_key_set_alias", { id: "k-active", key_alias: "新别名" }, "key.set_alias"],
    ["plan_key_block", { id: "k-active" }, "key.block"],
    ["plan_key_unblock", { id: "k-active" }, "key.unblock"],
    ["plan_key_delete", { id: "k-active" }, "key.delete"],
  ]) {
    const result = await buildChatFormOutcome(action, values, {}, deps);
    assert.equal(result.type, "pending", action);
    assert.equal(result.ops[0].op, expectedOp, action);
    assert.equal(result.ops[0].id, "k-active", action);
  }
});

test("AC-2 一次性密钥明文只交给 onSecret，不留在 apply 结果里", async () => {
  const applyChange = changesModule.applyChange;
  assert.equal(typeof applyChange, "function", "changes.ts 应导出 applyChange");
  const originalFetch = globalThis.fetch;
  const sentinel = "agw-tenant-239-" + "c".repeat(64);
  let requestInit = null;
  globalThis.fetch = async (url, init) => {
    requestInit = { url: String(url), init };
    return new Response(
      JSON.stringify({
        exit_code: 0,
        report: { ok: true, changes: [{ op: "key.create", id: "k-new" }], reload_required: false },
        secret: sentinel,
      }),
      { status: 200, headers: { "content-type": "application/json" } }
    );
  };
  try {
    let handed = null;
    const result = await applyChange("token-239", (value) => {
      handed = value;
    });
    assert.equal(handed, sentinel, "明文应只通过 onSecret 回调交出");
    assert.equal("secret" in result, false, "apply 返回值不应保留 secret 字段");
    assert.equal(JSON.stringify(result).includes(sentinel), false, "返回结果不应含明文");
    assert.match(requestInit.url, /\/api\/change\/apply$/);
    assert.equal(requestInit.init.body, JSON.stringify({ change_token: "token-239" }));
  } finally {
    globalThis.fetch = originalFetch;
  }

  const panel = readSource("components/app/AgentPanel.tsx");
  assert.match(panel, /onSecret=\{\(value\) => setSecret\(value\)\}/, "对话面板通过 onSecret 接收一次性明文");
  assert.match(panel, /密钥明文，只显示这一次/, "一次性明文卡片有明确提示");
  assert.match(panel, /关掉或刷新就再也拿不回来/, "一次性明文卡片说明不可找回");
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /onSecret\?\.\(secret\)/, "确认框把明文交给回调");
  assert.match(dialog, /delete body\.secret|onSecret/, "确认框不把明文留在结果状态");
});

test("AC-3 敏感操作二次验证凭证随 apply 请求头发送，验证前不调用 apply", async () => {
  const applyChange = changesModule.applyChange;
  const reauthForChange = changesModule.reauthForChange;
  assert.equal(typeof applyChange, "function");
  assert.equal(typeof reauthForChange, "function", "changes.ts 应导出 reauthForChange");
  const originalFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    if (String(url).endsWith("/api/auth/reauth")) {
      return new Response(JSON.stringify({ reauth_token: "proof-239" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ exit_code: 0, report: { ok: true, changes: [] } }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  try {
    const proof = await reauthForChange("token-239", "current-password");
    assert.equal(proof, "proof-239");
    assert.equal(calls.length, 1, "二次验证先调 /api/auth/reauth，不直接 apply");
    assert.match(calls[0].url, /\/api\/auth\/reauth$/);
    assert.deepEqual(JSON.parse(calls[0].init.body), {
      change_token: "token-239",
      password: "current-password",
    });
    await applyChange("token-239", undefined, proof);
    assert.equal(calls.length, 2);
    assert.match(calls[1].url, /\/api\/change\/apply$/);
    assert.equal(calls[1].init.headers["X-Reauth-Token"], "proof-239");
  } finally {
    globalThis.fetch = originalFetch;
  }

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /if \(needReauth\) \{[\s\S]*?if \(!password\)[\s\S]*?reauthForChange\(usableToken, password\)/, "确认框在需要二次验证时先核对密码再换取凭证");
  assert.match(dialog, /applyChange\([\s\S]*?proof\s*\)/, "确认框把二次验证凭证传给 applyChange");
});
