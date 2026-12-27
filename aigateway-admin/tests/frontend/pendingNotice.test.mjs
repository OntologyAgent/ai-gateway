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
