import test from "node:test";
import assert from "node:assert/strict";
import {
  TRACKING_ID_RE,
  buildTrackingRunOutcome,
  formatTrackingRunNotice,
  trackingRunTargetLabel,
} from "../../src/lib/trackingChat.ts";

test("buildTrackingRunOutcome：允许留空（全量运行）", () => {
  const result = buildTrackingRunOutcome({ provider_id: "", source_id: "  " });
  assert.deepEqual(result, { ok: true, outcome: { type: "trackingRun" } });
});

test("buildTrackingRunOutcome：接入方 / 数据源过滤", () => {
  assert.deepEqual(buildTrackingRunOutcome({ provider_id: "deepseek", source_id: "" }), {
    ok: true,
    outcome: { type: "trackingRun", providerId: "deepseek" },
  });
  assert.deepEqual(buildTrackingRunOutcome({ provider_id: " deepseek ", source_id: " pricing " }), {
    ok: true,
    outcome: { type: "trackingRun", providerId: "deepseek", sourceId: "pricing" },
  });
});

test("buildTrackingRunOutcome：编号格式与来源必须带接入方", () => {
  assert.equal(TRACKING_ID_RE.test("deepseek"), true);
  assert.equal(TRACKING_ID_RE.test("Bad ID"), false);
  const badProvider = buildTrackingRunOutcome({ provider_id: "Bad ID" });
  assert.equal(badProvider.ok, false);
  assert.match(badProvider.notice, /接入方编号非法/);
  const badSource = buildTrackingRunOutcome({ provider_id: "deepseek", source_id: "a b" });
  assert.equal(badSource.ok, false);
  assert.match(badSource.notice, /数据源编号非法/);
  const orphan = buildTrackingRunOutcome({ provider_id: "", source_id: "pricing" });
  assert.equal(orphan.ok, false);
  assert.match(orphan.notice, /必须同时填写接入方编号/);
});

test("formatTrackingRunNotice：成功、重试与失败文案", () => {
  const result = {
    ok: true,
    run_id: "tr_1",
    status: "completed",
    source_count: 2,
    changed_count: 1,
    failed_count: 0,
    proposals_created: 1,
    proposals_merged: 2,
  };
  assert.equal(
    formatTrackingRunNotice(result),
    "运行完成：来源 2 · 变化 1 · 失败 0 · 提案新建 1 · 合并 2"
  );
  assert.equal(
    formatTrackingRunNotice(result, { providerId: "deepseek" }),
    "运行完成（deepseek）：来源 2 · 变化 1 · 失败 0 · 提案新建 1 · 合并 2"
  );
  assert.equal(
    formatTrackingRunNotice(result, { providerId: "deepseek", sourceId: "pricing" }),
    "重试完成：deepseek/pricing · 来源 2 · 变化 1 · 失败 0 · 提案新建 1 · 合并 2"
  );
  assert.equal(formatTrackingRunNotice({ ok: false, status: "busy" }), "已有一个跟踪运行在进行中，请稍后再试。");
  assert.equal(formatTrackingRunNotice({ ok: false, status: "failed", error_summary: "模板不可用" }), "跟踪运行失败：模板不可用");
  assert.equal(trackingRunTargetLabel(), "全量跟踪");
  assert.equal(trackingRunTargetLabel("deepseek", "pricing"), "deepseek/pricing");
});
