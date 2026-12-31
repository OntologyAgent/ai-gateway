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

// 议题 #73：双线只读计划与影响面、确认卡缺项/影响面不可用禁用、应用明文一次性交接。
import { confirmCardReady, describeModelImpact } from "../../src/lib/impact.ts";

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

const ENDPOINT_OPS = [
  {
    op: "endpoint.upsert",
    id: "e1",
    provider_id: "deepseek",
    model_name: "m-beta",
    native_format: "anthropic_messages",
    upstream_model: "m-beta",
    base_url: "https://api.example.com",
    model_kind: "chat",
    priority: 100,
    enabled: true,
  },
];

test("AC-1 页面与对话经同一只读计划接口预览，确认前不调用 apply", async () => {
  const planChange = changesModule.planChange;
  assert.equal(typeof planChange, "function", "changes.ts 应导出 planChange");
  const originalFetch = globalThis.fetch;
  const requests = [];
  globalThis.fetch = async (url, init) => {
    requests.push({ url: String(url), method: init?.method, body: JSON.parse(init?.body ?? "{}") });
    return new Response(
      JSON.stringify({
        change_id: "c-73",
        exit_code: 0,
        report: { ok: true, changes: ENDPOINT_OPS, reload_required: true, errors: [] },
        impact: {
          available: true,
          model_groups: ["m-alpha", "m-beta"],
          organizations: [{ org_id: "org-a", org_kind: "internal", keys: 1, calls: 3 }],
          keys: 1,
          calls: 3,
        },
        change_token: "token-73",
        reauth: { required: false, ops: [] },
        expires_in: 300,
      }),
      { status: 200, headers: { "content-type": "application/json" } }
    );
  };
  try {
    const page = await planChange(ENDPOINT_OPS, "页面修改接入点");
    const chatForm = {
      kind: "endpoint_upsert",
      values: { ...ENDPOINT_OPS[0], priority: "100" },
    };
    const chat = await planChange(ENDPOINT_OPS, "对话修改接入点", undefined, chatForm);
    assert.equal(page.change_token, "token-73");
    assert.deepEqual(page.impact, chat.impact, "两线共用同一计划接口，影响面结构一致");
    assert.deepEqual(page.report.changes, chat.report.changes, "两线改动列表一致");
    assert.equal(requests.length, 2);
    for (const request of requests) {
      assert.match(request.url, /\/api\/change\/plan$/);
      assert.equal(request.method, "POST");
      assert.deepEqual(request.body.ops, ENDPOINT_OPS);
    }
    assert.equal(requests[1].body.form.kind, "endpoint_upsert", "对话线带表单声明走同一完整校验");
    assert.equal(requests.some((request) => request.url.includes("/api/change/apply")), false);
  } finally {
    globalThis.fetch = originalFetch;
  }

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(dialog, /planChange\(ops,\s*title,\s*proposalId,\s*form\)/, "确认框打开时先调只读 planChange");
  assert.match(dialog, /<ChangeDiff changes=\{report\.changes\} \/>/, "确认卡展示改了什么");
  assert.match(dialog, /<ChangeImpact changes=\{report\.changes\} impact=\{impact\} \/>/, "确认卡展示影响面");
  // #235：三项标签已迁入共享确认卡 ActionConfirmDialog，PlanApplyDialog 传 confirm 投影。
  for (const label of ["改了什么：", "影响哪些模型组：", "是否需要重载："]) {
    assert.ok(shared.includes(label), `共享确认卡缺少字段：${label}`);
  }
  assert.match(dialog, /<ActionConfirmDialog[\s\S]*confirm=\{confirmInfo\}/, "PlanApplyDialog 把三项投影交给共享确认卡");
  for (const page of ["components/app/AgentPanel.tsx", "pages/Providers.tsx", "pages/Keys.tsx"]) {
    assert.match(readSource(page), /<PlanApplyDialog/, `${page} 应共用同一确认卡`);
  }
});

test("AC-2 影响面不可用或缺项时前端禁用确认并说明原因，取消不触发应用", () => {
  const changes = [{ op: "endpoint.upsert" }];
  const unavailable = { available: false, reason: "usage_db_not_configured", model_groups: [], organizations: [] };
  assert.equal(describeModelImpact(unavailable, changes), "", "影响面不可用时模型组行留空，确认按钮保持禁用");
  assert.equal(describeModelImpact(undefined, changes), "");
  assert.equal(confirmCardReady("1 条——修改接入点 e1", "", "需要，应用后会自动重载"), false);
  assert.equal(confirmCardReady("", "m-alpha", "不需要重载"), false);
  assert.equal(confirmCardReady("1 条——修改接入点 e1", "m-alpha", ""), false);
  assert.equal(confirmCardReady("1 条——修改接入点 e1", "m-alpha", "需要，应用后会自动重载"), true);

  const diff = readSource("components/app/ChangeDiff.tsx");
  assert.match(diff, /const UNAVAILABLE_WHY: Record<string, string> = \{/);
  assert.ok(diff.includes('usage_db_not_configured: "管理面没有接用量库"'), "影响面不可用要说明原因");
  assert.ok(diff.includes("影响面算不出来（"), "确认卡要显示影响面算不出来的原因");
  assert.ok(diff.includes("这份变更不能确认"), "说明为什么不能确认");

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  // #235：PlanApplyDialog 通过 extraDisabled 传门禁条件，共享确认卡合成 blocked 到 disabled。
  assert.match(
    dialog,
    /extraDisabled=\{[^}]*!report\?\.ok[^}]*!impact\?\.available[^}]*!threeReady[^}]*\}/,
    "影响面不可用或缺项/报告未通过时 extraDisabled 必须为真"
  );
  assert.match(shared, /const blocked =[\s\S]*?Boolean\(extraDisabled\)/, "共享确认卡将 extraDisabled 合成 blocked");
  assert.match(shared, /disabled=\{blocked\}/, "确认按钮 disabled 绑定合成 blocked");
  assert.match(diff, /影响面算不出来（/, "影响面不可用时模型组行显示影响面算不出来的原因");
  assert.ok(shared.includes("三项必须都有，缺一项不给确认按钮。"), "共享确认卡缺项要显示原因");
  const applyCalls = dialog.match(/applyChange\s*\(/g) ?? [];
  assert.equal(applyCalls.length, 1, "只有确认动作调用 applyChange");
  const cancelButton = shared.match(
    /<Button[^>]*onClick=\{\(\) => onOpenChange\(false\)\}[^>]*>[\s\S]*?取消\s*<\/Button>/
  );
  assert.ok(cancelButton, "共享确认卡取消按钮只关闭确认框");
  assert.equal(cancelButton[0].includes("applyChange"), false, "取消不得触发应用");
  assert.equal(cancelButton[0].includes("confirm("), false, "取消不得触发确认流程");
});

test("AC-3 密钥明文只经 apply 首次成功响应顶层交一次，不留在结果或后续响应里", async () => {
  const applyChange = changesModule.applyChange;
  assert.equal(typeof applyChange, "function", "changes.ts 应导出 applyChange");
  const originalFetch = globalThis.fetch;
  const sentinel = "agw-tenant-73-" + "s".repeat(32);
  const requests = [];
  let mode = "success";
  globalThis.fetch = async (url, init) => {
    requests.push({ url: String(url), body: JSON.parse(init?.body ?? "{}") });
    if (mode === "success") {
      return new Response(
        JSON.stringify({
          change_id: "c-73",
          exit_code: 0,
          report: { ok: true, changes: [{ op: "key.create", id: "k-new" }], reload_required: false },
          reload: { called: false, ok: null, detail: null },
          secret: sentinel,
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    return new Response(
      JSON.stringify({ error: "change_token_invalid", detail: "先预览再应用" }),
      { status: 422, headers: { "content-type": "application/json" } }
    );
  };
  try {
    const handed = [];
    const result = await applyChange("token-73", (value) => handed.push(value));
    assert.deepEqual(handed, [sentinel], "明文只通过 onSecret 回调交出一次");
    assert.equal("secret" in result, false, "apply 返回值不得保留 secret 字段");
    assert.equal(JSON.stringify(result).includes(sentinel), false, "结果对象不得含明文");
    assert.match(requests[0].url, /\/api\/change\/apply$/);
    assert.equal(requests[0].body.change_token, "token-73");

    mode = "reuse";
    const handedOnReplay = [];
    const replay = await applyChange("token-73", (value) => handedOnReplay.push(value));
    assert.equal(replay.error, "change_token_invalid");
    assert.deepEqual(handedOnReplay, [], "重复使用被拒时不交出明文");
    assert.equal(JSON.stringify(replay).includes(sentinel), false);
  } finally {
    globalThis.fetch = originalFetch;
  }

  const changesSource = readSource("lib/changes.ts");
  assert.ok(changesSource.includes("delete body.secret"), "明文从 apply 结果中摘除后才返回");
  assert.ok(changesSource.includes("onSecret?.(secret)"), "明文只经回调交接");
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.ok(dialog.includes("onSecret?.(secret)"), "确认框把明文交给调用方");
  assert.equal(dialog.includes("setSecret("), false, "确认框状态不保存明文");
});
