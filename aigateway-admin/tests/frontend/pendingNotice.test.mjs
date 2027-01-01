import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

import {
  outcomeFromReload,
  reloadDoneText,
  activeReloadFailure,
  pendingNotice,
  dbErrorText,
} from "../../src/lib/pendingNotice.ts";
import * as noticeModule from "../../src/lib/pendingNotice.ts";

const sourceRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "src");

const snapshot = (overrides = {}) => ({
  registry_loaded: true,
  endpoint_count: 2,
  content_hash: "aaa",
  loaded_at: "2026-12-27T10:00:00Z",
  db_sampled_at: "2026-12-27T10:00:05Z",
  db_endpoint_count: 2,
  db_content_hash: "aaa",
  in_sync: true,
  db_error: null,
  db_error_text: null,
  ...overrides,
});
const ok = (snap) => ({ kind: "ok", snapshot: snap });

const FAILURE_REASON = "接入点 d1 的地址必须是 https（只有本机回环地址允许 http）";
const PENDING_HINT = "点「立即重载」让网关换新快照。重载失败会保留旧快照并报错，不会半途而废。";
const SYNCED_HINT = "没有待重载的配置。改完配置后这一页会变成「待重载」。";

test("成功提示：重载完成且快照未换时显示，快照换过后消失", () => {
  const loadedAt = "2026-12-27T10:00:01Z";
  const outcome = outcomeFromReload({ ok: true, loadedAt }, null);
  assert.deepEqual(outcome, { kind: "success", loadedAt });

  const done = ok(snapshot({ loaded_at: loadedAt }));
  assert.equal(reloadDoneText(done, outcome), "重载完成，网关已加载 2 个接入点");
  assert.deepEqual(pendingNotice(done, outcome), {
    tone: "ok",
    text: "重载完成，网关已加载 2 个接入点",
  });

  // 之后又有一次重载或库变了：当前快照不是重载返回的那一份，完成提示不再显示。
  const laterReload = ok(snapshot({ loaded_at: "2026-12-27T10:00:09Z" }));
  assert.equal(reloadDoneText(laterReload, outcome), null);
  assert.deepEqual(pendingNotice(laterReload, outcome), { tone: "muted", text: SYNCED_HINT });

  const drifted = ok(
    snapshot({ loaded_at: loadedAt, db_content_hash: "bbb", db_endpoint_count: 3, in_sync: false }),
  );
  assert.equal(reloadDoneText(drifted, outcome), null);
  assert.deepEqual(pendingNotice(drifted, outcome), { tone: "plain", text: PENDING_HINT });

  // 重载响应没带加载时间时宁可不提示，也不误报完成。
  assert.equal(reloadDoneText(done, outcomeFromReload({ ok: true }, null)), null);
});

test("失败提示：只对失败当时库里的指纹有效，库内容变了提示消失", () => {
  const pendingSnap = snapshot({
    content_hash: "aaa",
    db_content_hash: "bbb",
    db_endpoint_count: 3,
    in_sync: false,
  });
  const outcome = outcomeFromReload({ ok: false, detail: FAILURE_REASON }, ok(pendingSnap));
  assert.deepEqual(outcome, { kind: "failure", reason: FAILURE_REASON, dbHash: "bbb" });

  assert.equal(activeReloadFailure(ok(pendingSnap), outcome), FAILURE_REASON);
  assert.deepEqual(pendingNotice(ok(pendingSnap), outcome), {
    tone: "warn",
    text: `重载失败：${FAILURE_REASON}。网关仍在用旧快照。`,
  });

  // 别人改了库（指纹变了）：旧的失败提示不再冒出来，回到普通的待重载说明。
  const changedLater = snapshot({
    content_hash: "aaa",
    db_content_hash: "ccc",
    db_endpoint_count: 4,
    in_sync: false,
  });
  assert.equal(activeReloadFailure(ok(changedLater), outcome), null);
  assert.deepEqual(pendingNotice(ok(changedLater), outcome), { tone: "plain", text: PENDING_HINT });

  // 别人修好并重载：已同步，失败提示消失。
  const syncedLater = snapshot({ content_hash: "ccc", db_content_hash: "ccc", loaded_at: "2026-12-27T10:05:00Z" });
  assert.equal(activeReloadFailure(ok(syncedLater), outcome), null);
  assert.deepEqual(pendingNotice(ok(syncedLater), outcome), { tone: "muted", text: SYNCED_HINT });
});

test("失败提示：库探测失败、管理接口未开启、网关不可达排在前面", () => {
  const probeFailed = snapshot({
    db_content_hash: "bbb",
    db_endpoint_count: null,
    in_sync: false,
    db_error: "GATEWAY_REGISTRY_SQLITE_PATH is missing a required table or column in endpoints",
    db_error_text: "登记库缺少表或列：endpoints",
  });
  const outcome = outcomeFromReload({ ok: false, detail: FAILURE_REASON }, ok(probeFailed));
  assert.deepEqual(outcome, { kind: "failure", reason: FAILURE_REASON, dbHash: "bbb" });

  assert.equal(activeReloadFailure(ok(probeFailed), outcome), null);
  assert.equal(pendingNotice(ok(probeFailed), outcome).tone, "warn");
  assert.match(pendingNotice(ok(probeFailed), outcome).text, /^先修好库/);

  const disabled = pendingNotice({ kind: "disabled", detail: "网关管理接口未开启（GATEWAY_ADMIN_TOKEN 未配置）" }, outcome);
  assert.equal(disabled.tone, "warn");
  assert.match(disabled.text, /管理接口没开/);

  const unreachable = pendingNotice({ kind: "unreachable", detail: "网关不可达（ConnectError）" }, outcome);
  assert.deepEqual(unreachable, { tone: "warn", text: "网关不可达（ConnectError）" });
});

test("库探测失败原因优先用中文 db_error_text，旧版网关回退 db_error", () => {
  assert.equal(
    dbErrorText({ db_error: "GATEWAY_REGISTRY_SQLITE_PATH is missing ...", db_error_text: "登记库缺少表或列：endpoints" }),
    "登记库缺少表或列：endpoints",
  );
  assert.equal(dbErrorText({ db_error: "old english reason" }), "old english reason");
  assert.equal(dbErrorText({ db_error: "old english reason", db_error_text: null }), "old english reason");
  assert.equal(dbErrorText(null), "");
});

test("Pending.tsx 与侧栏接线到纯函数，不内联旧的重载失败判断", () => {
  const pending = readFileSync(join(sourceRoot, "pages/Pending.tsx"), "utf8");
  assert.match(pending, /from "@\/lib\/pendingNotice"/);
  assert.match(pending, /pendingNotice\(/);
  assert.match(pending, /dbErrorText\(/);
  assert.doesNotMatch(pending, /reloadError/);

  const panel = readFileSync(join(sourceRoot, "components/app/GatewayStatusPanel.tsx"), "utf8");
  assert.match(panel, /from "@\/lib\/pendingNotice"/);
  assert.match(panel, /activeReloadFailure\(/);
  assert.match(panel, /dbErrorText\(/);
  assert.doesNotMatch(panel, /reloadError/);
});

// ─── #190 重载跳过接入点的结果说明 ───────────────────────────────────────────

const SKIP_SENTENCE_D2 = "接入点 d2 的凭证环境变量 KEY_D2 没设或为空：已跳过";
const SKIP_SENTENCE_D1_KEK = "接入点 d1 的密钥存在库里，但没配总钥匙（AGW_KEK / AGW_KEK_FILE）：已跳过";
const SKIP_SENTENCE_D3 = "接入点 d3 的密文解不开（总钥匙不对或密文被改过）：已跳过";
const skipOf = (endpointId, reasonText, reason = "credential_env_missing") => ({
  endpointId,
  reason,
  reasonText,
});

test("#190 跳过提示：主句用 loadedEndpointCount 与跳过条数，逐条列出原因不合并", () => {
  const loadedAt = "2026-12-27T10:00:02Z";
  const skippedEndpoints = [
    skipOf("d1", SKIP_SENTENCE_D1_KEK, "credential_missing_kek"),
    skipOf("d2", SKIP_SENTENCE_D2),
    skipOf("d3", SKIP_SENTENCE_D3, "credential_decrypt_failed"),
    // 同一原因的两条也各自成行，不按原因合并；附带字段不得渲染到页面。
    { ...skipOf("d4", SKIP_SENTENCE_D2), credential: "sk-should-not-render", ciphertext: "deadbeef", kek: "kekshouldnotrender" },
  ];
  const outcome = outcomeFromReload(
    { ok: true, loadedAt, loadedEndpointCount: 2, skippedEndpoints, endpointsCleared: false },
    null,
  );
  const state = ok(snapshot({ endpoint_count: 6, loaded_at: loadedAt }));
  const notice = pendingNotice(state, outcome);

  assert.equal(notice.tone, "warn");
  assert.equal(notice.text, "重载完成，网关已加载 2 个接入点；4 个启用接入点未加载（被跳过）：");
  assert.ok(Array.isArray(notice.details), "details 必须是逐条原因数组");
  assert.ok(
    notice.details.every((line) => typeof line === "string"),
    "details 每项是一行原因文本",
  );
  assert.deepEqual(notice.details, [SKIP_SENTENCE_D1_KEK, SKIP_SENTENCE_D2, SKIP_SENTENCE_D3, SKIP_SENTENCE_D2]);

  const rendered = JSON.stringify(notice);
  for (const forbidden of ["sk-should-not-render", "deadbeef", "kekshouldnotrender"]) {
    assert.equal(rendered.includes(forbidden), false, `页面不得渲染凭证值、密文或总钥匙：${rendered}`);
  }
});

test("#190 全部跳过提示：加载 0 个且全部未加载，不当作清空或全部生效", () => {
  const loadedAt = "2026-12-27T10:00:03Z";
  const skippedEndpoints = [
    skipOf("d1", SKIP_SENTENCE_D1_KEK, "credential_missing_kek"),
    skipOf("d2", SKIP_SENTENCE_D2),
  ];
  const outcome = outcomeFromReload(
    { ok: true, loadedAt, loadedEndpointCount: 0, skippedEndpoints },
    null,
  );
  // endpoint_count 仍为 2（含被跳过行），页面不能用它冒充加载成功数。
  const state = ok(snapshot({ endpoint_count: 2, loaded_at: loadedAt }));
  const notice = pendingNotice(state, outcome);

  assert.equal(notice.tone, "warn");
  assert.equal(
    notice.text,
    "重载完成，网关已加载 0 个接入点；全部 2 个启用接入点未加载（被跳过），本次没有启用接入点生效：",
  );
  assert.deepEqual(notice.details, [SKIP_SENTENCE_D1_KEK, SKIP_SENTENCE_D2]);
  assert.doesNotMatch(notice.text, /网关已加载 2 个接入点/, "不得显示成全部生效");
  assert.equal(notice.details?.length, 2, "逐条列出、不遗漏");
});

test("#190 无跳过与旧网关缺字段：仍用原来的完成文案，不出跳过提示", () => {
  const loadedAt = "2026-12-27T10:00:04Z";
  const state = ok(snapshot({ endpoint_count: 2, loaded_at: loadedAt }));

  const noSkip = outcomeFromReload(
    { ok: true, loadedAt, loadedEndpointCount: 2, skippedEndpoints: [] },
    null,
  );
  assert.deepEqual(pendingNotice(state, noSkip), {
    tone: "ok",
    text: "重载完成，网关已加载 2 个接入点",
  });

  // 旧版网关响应缺少两个新字段（gateway.ts 映射后对应字段为 undefined）：按无跳过处理。
  const oldGateway = outcomeFromReload({ ok: true, loadedAt }, null);
  const oldNotice = pendingNotice(state, oldGateway);
  assert.deepEqual(oldNotice, {
    tone: "ok",
    text: "重载完成，网关已加载 2 个接入点",
  });
  assert.equal("details" in oldNotice, false, "旧网关不出现空行或空警告");

  // 只有新计数、没有跳过数组也按无跳过处理。
  const partial = outcomeFromReload({ ok: true, loadedAt, loadedEndpointCount: 2 }, null);
  assert.deepEqual(pendingNotice(state, partial), {
    tone: "ok",
    text: "重载完成，网关已加载 2 个接入点",
  });
});

test("#190 与 #188 互斥：清空提示优先，跳过提示不与清空并排出现", () => {
  const loadedAt = "2026-12-27T10:00:05Z";
  const skipped = skipOf("d1", SKIP_SENTENCE_D1_KEK, "credential_missing_kek");

  // 有跳过时 endpoint_count 大于 0，不是清空：显示跳过提示。
  const allSkipped = outcomeFromReload(
    { ok: true, loadedAt, loadedEndpointCount: 0, skippedEndpoints: [skipped], endpointsCleared: false },
    null,
  );
  const allSkippedNotice = pendingNotice(ok(snapshot({ endpoint_count: 1, loaded_at: loadedAt })), allSkipped);
  assert.equal(allSkippedNotice.tone, "warn");
  assert.match(allSkippedNotice.text, /被跳过/);
  assert.deepEqual(allSkippedNotice.details, [SKIP_SENTENCE_D1_KEK]);

  const state = ok(snapshot({ endpoint_count: 0, loaded_at: loadedAt }));

  // #188 清空响应（endpoints_cleared=true，skipped_endpoints 为空）不出现跳过提示。
  const cleared = outcomeFromReload(
    { ok: true, loadedAt, loadedEndpointCount: 0, skippedEndpoints: [], endpointsCleared: true },
    null,
  );
  const clearedNotice = pendingNotice(state, cleared);
  assert.doesNotMatch(clearedNotice.text, /被跳过/);
  assert.equal("details" in clearedNotice, false);

  // 即使数据异常地同时带了清空标记与跳过清单，也只按清空优先，不并排显示跳过条目。
  const contradictory = outcomeFromReload(
    {
      ok: true,
      loadedAt,
      loadedEndpointCount: 0,
      skippedEndpoints: [skipped],
      endpointsCleared: true,
    },
    null,
  );
  const contradictoryNotice = pendingNotice(state, contradictory);
  assert.doesNotMatch(contradictoryNotice.text, /被跳过/);
  assert.equal("details" in contradictoryNotice, false);
});

test("#190 跳过提示只对本次重载的快照有效，快照换过或库又变了就消失", () => {
  const loadedAt = "2026-12-27T10:00:06Z";
  const skippedEndpoints = [skipOf("d2", SKIP_SENTENCE_D2)];
  const outcome = outcomeFromReload(
    { ok: true, loadedAt, loadedEndpointCount: 1, skippedEndpoints },
    null,
  );
  const current = ok(snapshot({ endpoint_count: 2, loaded_at: loadedAt }));
  assert.equal(pendingNotice(current, outcome).details?.length, 1);

  const laterReload = ok(snapshot({ endpoint_count: 2, loaded_at: "2026-12-27T10:00:09Z" }));
  const afterLater = pendingNotice(laterReload, outcome);
  assert.equal("details" in afterLater, false);
  assert.doesNotMatch(afterLater.text, /被跳过/);

  const drifted = ok(
    snapshot({ endpoint_count: 2, loaded_at: loadedAt, db_content_hash: "bbb", in_sync: false }),
  );
  const afterDrift = pendingNotice(drifted, outcome);
  assert.equal("details" in afterDrift, false);
  assert.doesNotMatch(afterDrift.text, /被跳过/);
});

test("#190 待重载页与网关字段接线：gateway.ts 把网关蛇形 JSON 映射为 camelCase，Pending 逐条渲染原因", () => {
  const gateway = readFileSync(join(sourceRoot, "lib/gateway.ts"), "utf8");
  // 外部契约（网关 JSON）是 snake_case，gateway.ts 负责解析。
  for (const field of [
    "loaded_endpoint_count",
    "skipped_endpoints",
    "endpoint_id",
    "reason_text",
    "endpoints_cleared",
  ]) {
    assert.ok(gateway.includes(field), `gateway.ts 必须解析网关字段 ${field}`);
  }
  // 内部契约（ReloadResult / SkippedEndpoint）统一 camelCase，与现有 loadedAt 一致。
  for (const field of [
    "loadedEndpointCount",
    "skippedEndpoints",
    "endpointId",
    "reasonText",
    "endpointsCleared",
  ]) {
    assert.ok(gateway.includes(field), `gateway.ts 必须产出 camelCase 字段 ${field}`);
  }
  // pendingNotice 只消费 camelCase 内部字段，不把网关蛇形字段透传进来。
  const noticeSource = readFileSync(join(sourceRoot, "lib/pendingNotice.ts"), "utf8");
  for (const field of [
    "loaded_endpoint_count",
    "skipped_endpoints",
    "endpoint_id",
    "reason_text",
    "endpoints_cleared",
  ]) {
    assert.equal(
      noticeSource.includes(field),
      false,
      `pendingNotice.ts 不得直接引用网关蛇形字段 ${field}`,
    );
  }
  const pending = readFileSync(join(sourceRoot, "pages/Pending.tsx"), "utf8");
  assert.match(
    pending,
    /(?:notice\.details|\{[^}]*\bdetails\b[^}]*\}\s*=\s*notice)/,
    "Pending.tsx 必须渲染结果提示卡里的逐条原因 details",
  );
});

// ─── #186：待重载原因句与页面说明 ──────────────────────────────────────────

const CATEGORY_NAMES = [
  ["endpoints", "接入点或接入方（含凭证来源）"],
  ["model_groups", "模型组"],
  ["quotas", "配额策略"],
  ["routing", "选路策略"],
  ["timing", "超时重试"],
  ["circuit", "熔断阈值"],
  ["usage_timezone", "统计时区"],
];
const REASON_TAIL = "有改动，网关还在用启动或上次重载时读进来的快照";
const GENERIC_REASON = `库里的配置${REASON_TAIL}`;
const pendingReason = (...args) => {
  if (typeof noticeModule.pendingReason !== "function") {
    throw new Error("pendingNotice.ts 尚未导出 pendingReason(changed_categories)");
  }
  return noticeModule.pendingReason(...args);
};

test("类别原因句：七类固定中文名，按固定顺序列出", () => {
  for (const [key, name] of CATEGORY_NAMES) {
    assert.equal(pendingReason([key]), `库里的「${name}」${REASON_TAIL}`);
  }
  assert.equal(
    pendingReason(["quotas", "usage_timezone"]),
    `库里的「配额策略、统计时区」${REASON_TAIL}`,
  );
  assert.equal(
    pendingReason(CATEGORY_NAMES.map(([key]) => key)),
    `库里的「接入点或接入方（含凭证来源）、模型组、配额策略、选路策略、超时重试、熔断阈值、统计时区」${REASON_TAIL}`,
  );
});

test("类别原因句：缺失、为空或全是不认识的键退回通用原因句，不回显未知内容", () => {
  for (const value of [undefined, null, [], ["unknown"], ["SECRET-VALUE-186"]]) {
    assert.equal(pendingReason(value), GENERIC_REASON);
  }
  const mixed = pendingReason(["quotas", "SECRET-VALUE-186"]);
  assert.equal(mixed, `库里的「配额策略」${REASON_TAIL}`);
  assert.equal(mixed.includes("SECRET-VALUE-186"), false);
});

test("Pending.tsx 使用 pendingReason 展示原因句并更新指纹说明", () => {
  const pending = readFileSync(join(sourceRoot, "pages/Pending.tsx"), "utf8");
  const compact = pending.replace(/\s+/g, "");
  assert.match(pending, /pendingReason\(/);
  for (const fragment of [
    "指纹覆盖",
    "接入点与接入方（含凭证来源）",
    "模型组属性与可见性",
    "配额策略",
    "选路策略",
    "超时重试",
    "熔断阈值",
    "统计时区",
    "停用的接入点",
    "不影响网关生效结果的展示字段不计入",
  ]) {
    assert.ok(compact.includes(fragment), `指纹说明仍要包含：${fragment}`);
  }
  // #140 共享配额契约 / #485：组织层、密钥层与团队成员预算实时生效、不计入指纹
  assert.ok(compact.includes("实时生效"), "指纹说明要写明组织层、密钥层与团队成员预算实时生效");
  assert.ok(compact.includes("不计入"), "指纹说明要写明这些实时作用域预算不计入指纹");
  assert.match(compact, /组织.{0,20}密钥.{0,20}团队成员/, "指纹说明点名组织层、密钥层与团队成员预算");
  assert.equal(
    compact.includes("只覆盖真正参与选路的行"),
    false,
    "不得保留「只覆盖真正参与选路的行」",
  );
});

test("gateway.ts 的 Snapshot 类型包含 changed_categories", () => {
  const gateway = readFileSync(join(sourceRoot, "lib/gateway.ts"), "utf8");
  assert.match(gateway, /changed_categories\??:\s*string\[\]/);
});
