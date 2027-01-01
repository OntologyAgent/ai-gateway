import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { registerHooks, stripTypeScriptTypes } from "node:module";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #249：重复提交与中断后的签发不重签、不再给明文（页面 / 对话共用确认卡与明文出口）。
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

function between(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, `找不到源码片段：${startMarker}`);
  const end = source.indexOf(endMarker, start + startMarker.length);
  assert.ok(end > start, `找不到源码片段结束标记：${endMarker}`);
  return source.slice(start, end);
}

const SENTINEL = "agw-test-sentinel-249-" + "s" * 40;
const REPLAY_NOTE =
  "这份变更之前已经应用过，不重复签发。明文只在第一次应用时给过，这次不再返回。没保存的话，到密钥列表里找到这把密钥、吊销后重新签发。";
const COMPLETE_NOTE =
  "上次的数据其实已经写入，这次只把变更记录补成「已应用」，不重复签发。明文只在第一次应用时给过，这次不再返回。没保存的话，到密钥列表里找到这把密钥、吊销后重新签发。";

test("AC-1/AC-2 重放与中断补完响应不带明文，应用返回的提示进入确认框结果文案", async () => {
  const applyChange = changesModule.applyChange;
  assert.equal(typeof applyChange, "function", "changes.ts 应导出 applyChange");

  const originalFetch = globalThis.fetch;
  const replies = [
    {
      change_id: "c-249",
      exit_code: 0,
      report: { ok: true, mode: "replay", replayed: true, changes: [], errors: [], reload_required: false, notes: [REPLAY_NOTE] },
      reload: { called: false, ok: null, detail: null },
    },
    {
      change_id: "c-249b",
      exit_code: 0,
      report: { ok: true, mode: "apply", replayed: false, changes: [], errors: [], reload_required: false, notes: [COMPLETE_NOTE] },
      reload: { called: false, ok: null, detail: null },
    },
  ];
  let index = 0;
  globalThis.fetch = async () => {
    const body = replies[index++];
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  try {
    const handed = [];
    const replay = await applyChange("token-249", (value) => handed.push(value));
    const completed = await applyChange("token-249", (value) => handed.push(value));
    assert.deepEqual(handed, [], "重放与补完没有明文，不触发一次性明文回调");
    assert.equal("secret" in replay, false);
    assert.equal(replay.report.replayed, true);
    assert.equal(replay.report.mode, "replay");
    assert.deepEqual(replay.report.notes, [REPLAY_NOTE], "重放提示随结果保留");
    assert.equal(completed.report.replayed, false);
    assert.deepEqual(completed.report.notes, [COMPLETE_NOTE], "补完提示随结果保留");
    assert.equal(JSON.stringify([replay, completed]).includes(SENTINEL), false);
  } finally {
    globalThis.fetch = originalFetch;
  }

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  const runApply = between(dialog, "const runApply = async", "const retryAfterFailure = async");
  assert.match(
    runApply,
    /result\.report\?\.replayed/,
    "确认框按 apply 响应识别重放并提示「按幂等重放处理」"
  );
  assert.match(
    runApply,
    /result\.report\?\.notes/,
    "确认框的结果提示取 apply 响应里的 notes（重放与中断补完提示），不能只看预览报告"
  );
  assert.match(runApply, /按幂等重放处理/, "重放结果明确可识别");
});

test("AC-4 同一次确认完成后再次提交返回 422 且不触发第二次明文", async () => {
  const applyChange = changesModule.applyChange;
  assert.equal(typeof applyChange, "function", "changes.ts 应导出 applyChange");
  const originalFetch = globalThis.fetch;
  const requests = [];
  globalThis.fetch = async (url, init) => {
    requests.push({ url: String(url), body: JSON.parse(init?.body ?? "{}") });
    return new Response(
      JSON.stringify({ error: "change_token_used", detail: "这份计划已经应用过" }),
      { status: 422, headers: { "content-type": "application/json" } }
    );
  };
  try {
    const handed = [];
    const refused = await applyChange("token-249", (value) => handed.push(value));
    assert.deepEqual(handed, [], "被拒绝的再次提交不得交回明文");
    assert.equal(refused.error, "change_token_used");
    assert.equal("secret" in refused, false);
    assert.equal(JSON.stringify(refused).includes(SENTINEL), false);
    assert.match(requests[0].url, /\/api\/change\/apply$/);
    assert.equal(requests[0].body.change_token, "token-249");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("AC-4 共享确认卡阻止双击与进行中重复提交：禁用按钮、不重复发送、不关闭确认卡", () => {
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  const submit = between(shared, "const submit = async", "const retryReload = async");
  const guardIndex = submit.indexOf("if (running || !confirm?.confirmable) return;");
  const runningIndex = submit.indexOf("setRunning(true)");
  const awaitIndex = submit.indexOf("await onConfirm(");
  assert.ok(guardIndex >= 0, "提交入口先检查 running/confirmable，第二次点击直接返回");
  assert.ok(runningIndex >= 0, "提交后立即标记 running，阻止进行中重复点击");
  assert.ok(awaitIndex >= 0, "提交调用 onConfirm");
  assert.ok(guardIndex < runningIndex && runningIndex < awaitIndex, "运行标记必须在调用 onConfirm 之前同步置位");
  assert.match(submit, /if \(reauth && !effectivePassword\) return;/, "缺二次验证密码不得提交");
  assert.match(submit, /finally \{\s*setRunning\(false\);/, "执行结束才解除 running");

  const blocked = /const blocked\s*=\s*([\s\S]*?);/.exec(shared)?.[1] ?? "";
  assert.ok(blocked.includes("running"), "确认按钮禁用条件包含 running");
  assert.match(shared, /disabled=\{blocked\}/, "进行中确认按钮禁用");
  assert.match(shared, /onClick=\{\(\) => void submit\(\)\}/, "确认按钮只走受守卫的 submit");
  assert.match(shared, /if \(!next && running\) return;/, "进行中禁止关闭确认卡");
  assert.match(shared, /disabled=\{running\}/, "进行中取消按钮禁用");

  // 页面与对话共用同一确认卡、同一 applyChange 入口与同一明文回调。
  const keysPage = readSource("pages/Keys.tsx");
  const agentPanel = readSource("components/app/AgentPanel.tsx");
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(keysPage, /<PlanApplyDialog/, "页面签发共用同一确认卡");
  assert.match(agentPanel, /<PlanApplyDialog/, "对话签发共用同一确认卡");
  assert.match(dialog, /<ActionConfirmDialog/, "确认卡由共享组件渲染");
  assert.equal((dialog.match(/applyChange\s*\(/g) ?? []).length, 1, "整个确认框只有确认动作调用 applyChange");
  assert.match(dialog, /onSecret\?\.\(secret\)/, "明文只回调一次且不进入确认框状态");
  assert.equal(dialog.includes("setSecret("), false, "确认框状态不保存明文");
});
