import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { confirmCardReady, describeModelImpact } from "../../src/lib/impact.ts";

// 议题 #243：确认卡三项与重载失败结果（前端纯函数与双线接线）。
// 设计：docs/design/243-确认卡三项与重载失败结果.md。
// 动态导入新模块：实现未完成时让本文件内用例按条失败，不拖垮其余前端测试。
let changeResultModule = {};
try {
  changeResultModule = await import("../../src/lib/changeResult.ts");
} catch {
  changeResultModule = {};
}

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function exported(name) {
  const value = changeResultModule[name];
  assert.equal(typeof value, "function", `src/lib/changeResult.ts 尚未导出纯函数 ${name}`);
  return value;
}

const available = (patch = {}) => ({
  available: true,
  model_groups: [],
  organizations: [],
  ...patch,
});

test("AC-1 身份库变更确认卡：影响面显示「不涉及」且三项齐备可确认", () => {
  const identityOps = ["user.upsert", "team.upsert", "project.disable", "agent.upsert", "org.member.upsert", "key.revoke"];
  for (const op of identityOps) {
    const changes = [{ op, id: "x" }];
    const whatLine = "1 条——" + op + " x";
    const modelLine = describeModelImpact(available(), changes);
    assert.match(modelLine, /不涉及（这份变更动的是身份库/, op);
    for (const reloadLine of ["不需要重载", "需要，应用后会自动重载"]) {
      assert.equal(confirmCardReady(whatLine, modelLine, reloadLine), true, `${op} / ${reloadLine}`);
    }
  }
  // 密钥与组织影响面带 key_ops / subjects 时同样按身份库显示「不涉及」
  assert.match(describeModelImpact(available({ key_ops: [] }), [{ op: "key.create" }]), /不涉及（这份变更动的是身份库/);
  assert.match(describeModelImpact(available({ subjects: 1 }), [{ op: "org.disable" }]), /不涉及（这份变更动的是身份库/);
});

test("AC-2 确认卡缺项：改了什么/影响面/重载任一缺失时确认卡不可确认", () => {
  const changes = [{ op: "endpoint.upsert", id: "e1" }];
  const modelLine = describeModelImpact(available({ model_groups: ["m-alpha"] }), changes);
  const whatLine = "1 条——新增接入点 e1";
  assert.equal(confirmCardReady("", modelLine, "需要，应用后会自动重载"), false, "缺改了什么");
  assert.equal(confirmCardReady(whatLine, "", "需要，应用后会自动重载"), false, "缺影响面");
  assert.equal(confirmCardReady(whatLine, modelLine, ""), false, "缺是否需要重载");

  const unavailable = available({ available: false, reason: "usage_db_not_configured" });
  const blockedModelLine = describeModelImpact(unavailable, [{ op: "endpoint.upsert" }]);
  assert.equal(blockedModelLine, "");
  assert.equal(confirmCardReady(whatLine, blockedModelLine, "需要，应用后会自动重载"), false);
  assert.equal(confirmCardReady(whatLine, modelLine, "需要，应用后会自动重载"), true, "三项齐备的模型类变更可确认");
});

test("AC-2 确认卡接线：缺项禁用确认按钮、显示缺项提示、取消关闭不落库，页面与对话共用同一确认卡", () => {
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  const changeDiff = readSource("components/app/ChangeDiff.tsx");
  assert.match(dialog, /confirmCardReady\s*\(\s*whatLine\s*,\s*modelLine\s*,\s*reloadLine\s*\)/);
  assert.match(dialog, /!impact\?\.available/, "影响面不可用时确认按钮必须禁用");
  assert.match(dialog, /!threeReady/, "三项不齐时确认按钮必须禁用");
  assert.match(dialog, /!token/, "没有 change_token 时确认按钮必须禁用");
  assert.match(dialog, /!report\?\.ok/, "报告未通过时确认按钮必须禁用");
  assert.match(dialog, /reason\.trim\(\)\.length === 0/, "未填变更原因时确认按钮必须禁用");
  // #235：三项与取消按钮在共享确认卡渲染，PlanApplyDialog 传入 extraDisabled 禁用确认
  for (const text of ["改了什么：", "影响哪些模型组：", "是否需要重载：", "三项必须都有，缺一项不给确认按钮。"]) {
    assert.ok(shared.includes(text), `共享确认卡缺少提示文案：${text}`);
  }
  assert.ok(shared.includes("取消"), "共享确认卡缺少取消按钮");
  assert.ok(changeDiff.includes("影响面算不出来"), "影响面不可用时须显示原因说明");
  assert.match(shared, /onClick=\{\(\) => onOpenChange\(false\)\}/, "取消只关闭确认卡不执行");
  assert.match(shared, /const submit = async \(\) => \{[\s\S]*?await onConfirm\(/, "落库只在确认提交时执行");
  assert.match(dialog, /onConfirm=\{runApply\}/, "PlanApplyDialog 确认走 runApply（applyChange 带确认令牌）");
  assert.match(readSource("components/app/AgentPanel.tsx"), /<PlanApplyDialog/, "对话线使用同一确认卡");
  assert.match(readSource("pages/Upstreams.tsx"), /<PlanApplyDialog/, "页面线使用同一确认卡");
});

test("AC-3 结果卡纯函数：落库成功与重载失败分开，重试成功收起失败提示并显示已重载", () => {
  const fromApply = exported("reloadDisplayFromApply");
  const afterRetry = exported("reloadDisplayAfterRetry");
  const text = exported("reloadDisplayText");

  const failed = fromApply({ called: true, ok: false, detail: "gateway_unreachable: ConnectError" });
  assert.deepEqual(failed, { status: "failed", detail: "gateway_unreachable: ConnectError" });
  assert.equal(text(failed), "已落库、未重载：gateway_unreachable: ConnectError。网关仍在用旧快照。");

  // 重试失败：更新为本次返回的失败原因并保留失败态（仍可重试）
  const failedAgain = afterRetry(failed, { ok: false, detail: "保存计划超时" });
  assert.deepEqual(failedAgain, { status: "failed", detail: "保存计划超时" });
  assert.equal(text(failedAgain), "已落库、未重载：保存计划超时。网关仍在用旧快照。");
  assert.deepEqual(afterRetry(failed, { ok: false, detail: "" }), failed, "本次无原因时保留已有失败原因");

  // 重试成功：改为已重载（有加载接入点数时一并显示），失败提示与重试入口消失
  const recovered = afterRetry(failed, { ok: true, loadedEndpointCount: 2 });
  assert.deepEqual(recovered, { status: "ok", endpointCount: 2 });
  assert.equal(text(recovered), "网关已重载，当前加载 2 个接入点。");
  assert.equal(recovered.status === "failed", false, "重试成功后不再显示失败提示与重试入口");
  const recoveredNoCount = afterRetry(failed, { ok: true });
  assert.deepEqual(recoveredNoCount, { status: "ok", endpointCount: null });
  assert.equal(text(recoveredNoCount), "网关已重载。");

  // 首次应用直接成功 / 不需要重载：不进失败态，也不提供误导性重试
  assert.deepEqual(fromApply({ called: true, ok: true, detail: null, endpoint_count: 3 }), {
    status: "ok",
    endpointCount: 3,
  });
  assert.equal(text({ status: "ok", endpointCount: 3 }), "网关已重载，当前加载 3 个接入点。");
  assert.deepEqual(fromApply({ called: false, ok: null, detail: null }), { status: "none" });
  assert.equal(text({ status: "none" }), null);
  assert.deepEqual(fromApply(null), { status: "none" });
  assert.deepEqual(fromApply({ called: true, ok: false, detail: null }), { status: "failed", detail: "重载失败" });
});

test("AC-3 结果卡接线：重试读取 reload 返回并回写卡片，状态驱动失败提示与重试/完成按钮", () => {
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  // #235：重试走统一确认层——先预览 reload 取一次性确认令牌，再把返回交给共享确认卡回写结果
  assert.match(dialog, /previewConfirm\("reload", "gateway", \{\}\)/, "重试前须预览 reload 取确认令牌");
  assert.match(dialog, /reloadGatewayState\(\{ confirmToken: preview\.confirm_token \}\)/, "重试须带确认令牌并接住返回值");
  assert.match(dialog, /onRetryReload=\{retryAfterFailure\}/, "共享确认卡重试入口接 retryAfterFailure");
  assert.match(shared, /reloadFailedOf\(result\)/, "重载失败状态由 apply/retry 返回统一得出");
  assert.match(shared, /result\.reload\?\.detail \?\? "重载失败"/, "失败提示读取本次重试返回的原因");
  assert.ok(shared.includes("已落库、未重载："), "落库行与重载失败行分开显示");
  assert.ok(shared.includes("重试重载"), "重载失败时提供重试入口");
  assert.ok(shared.includes("重试中…"), "重试中禁用按钮并显示重试中");
  assert.ok(shared.includes("完成"), "重试成功后底部按钮为完成");
  assert.match(shared, /reloadFailed \|\| Boolean\(result\?\.warning\)/, "只有重载失败/告警时显示重试按钮");
  assert.match(shared, /result\.reload\?\.endpoint_count/, "重试成功后显示加载接入点数");
});

test("AC-3 对话线接线：确认后保留结果卡，仅关闭时清空；签发密钥仍交接明文", () => {
  const panel = readSource("components/app/AgentPanel.tsx");
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.doesNotMatch(
    panel,
    /onApplied=\{\(\)\s*=>\s*setPending\(null\)\}/,
    "对话线不得在确认后立刻关闭确认框，导致看不到结果卡与重试入口"
  );
  assert.match(
    panel,
    /onOpenChange=\{\(open\)\s*=>\s*\{[\s\S]{0,160}?if\s*\(!open\)\s*setPending\(null\)/,
    "对话线只在确认框关闭时清空 pending"
  );
  assert.match(panel, /onSecret=/, "签发密钥明文交接路径保持现状");
  assert.match(dialog, /let handedOver = false/, "签发密钥仍标记 handedOver");
  assert.match(dialog, /if \(handedOver\) onOpenChange\(false\)/, "签发密钥仍按现状关闭确认框并显示明文卡");
});
