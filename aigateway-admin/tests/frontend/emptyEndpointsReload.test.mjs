import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #188：清空启用接入点后的重载保护（前端纯函数与接线）。
// 动态导入新导出的纯函数：实现未完成时让本文件内的用例按条失败，不拖垮其余前端测试。
const pendingModule = await import("../../src/lib/pendingNotice.ts");
const { outcomeFromReload, reloadDoneText, pendingNotice, emptyEndpointsConfirm } = pendingModule;

const sourceRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "src");

const snapshot = (overrides = {}) => ({
  registry_loaded: true,
  endpoint_count: 2,
  content_hash: "aaa",
  loaded_at: "2026-12-29T10:00:00Z",
  db_sampled_at: "2026-12-29T10:00:05Z",
  db_endpoint_count: 2,
  db_content_hash: "aaa",
  in_sync: true,
  db_error: null,
  db_error_text: null,
  ...overrides,
});
const ok = (snap) => ({ kind: "ok", snapshot: snap });

function readSources(dir) {
  const out = [];
  for (const name of readdirSync(dir)) {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) out.push(...readSources(full));
    else if (/\.(ts|tsx)$/.test(name)) out.push([full, readFileSync(full, "utf8")]);
  }
  return out;
}

/** 从入口文件沿本地 import 收集待重载页实际用到的源码，避免把全仓库里的「取消」「确认」当成接线证据。 */
function pageImportClosure(entry, byName) {
  const seen = new Set();
  const queue = [entry];
  const texts = [];
  while (queue.length > 0) {
    const file = queue.shift();
    if (seen.has(file)) continue;
    seen.add(file);
    const text = byName.get(file);
    if (!text) continue;
    texts.push(text);
    for (const match of text.matchAll(/from\s+["']([^"']+)["']/g)) {
      const spec = match[1];
      let base;
      if (spec.startsWith("@/")) base = join(sourceRoot, spec.slice(2));
      else if (spec.startsWith(".")) base = join(dirname(file), spec);
      else continue;
      for (const suffix of ["", ".ts", ".tsx", "/index.ts", "/index.tsx"]) {
        const candidate = base + suffix;
        if (byName.has(candidate)) {
          queue.push(candidate);
          break;
        }
      }
    }
  }
  return texts.join("\n");
}

test("清空确认成功提示：endpointsCleared 为 true 显示单上游兜底文案，缺省或 false 保持旧文案", () => {
  const loadedAt = "2026-12-29T10:00:01Z";
  const zeroSnap = snapshot({
    endpoint_count: 0,
    content_hash: "ccc",
    db_content_hash: "ccc",
    db_endpoint_count: 0,
    loaded_at: loadedAt,
    in_sync: true,
  });
  const clearedOutcome = outcomeFromReload({ ok: true, loadedAt, endpointsCleared: true }, null);
  const clearedText = "重载完成，网关已加载 0 个启用接入点；后续模型请求会退到单上游兜底。";
  assert.equal(reloadDoneText(ok(zeroSnap), clearedOutcome), clearedText);
  assert.deepEqual(pendingNotice(ok(zeroSnap), clearedOutcome), { tone: "ok", text: clearedText });

  // 旧网关响应没有 endpoints_cleared 时，gateway.ts 解析后的 endpointsCleared 按 false 处理，沿用旧成功文案。
  const legacyOutcome = outcomeFromReload({ ok: true, loadedAt }, null);
  assert.equal(reloadDoneText(ok(zeroSnap), legacyOutcome), "重载完成，网关已加载 0 个接入点");
  const falseOutcome = outcomeFromReload({ ok: true, loadedAt, endpointsCleared: false }, null);
  assert.equal(reloadDoneText(ok(zeroSnap), falseOutcome), "重载完成，网关已加载 0 个接入点");

  // 其余成功文案不变；快照换过之后旧提示消失。
  const twoSnap = snapshot({ endpoint_count: 2, loaded_at: loadedAt, db_endpoint_count: 2, in_sync: true });
  assert.equal(
    reloadDoneText(ok(twoSnap), outcomeFromReload({ ok: true, loadedAt, endpointsCleared: false }, null)),
    "重载完成，网关已加载 2 个接入点",
  );
  const laterSnap = snapshot({
    endpoint_count: 0,
    content_hash: "ccc",
    db_content_hash: "ccc",
    db_endpoint_count: 0,
    loaded_at: "2026-12-29T10:00:09Z",
    in_sync: true,
  });
  assert.equal(reloadDoneText(ok(laterSnap), clearedOutcome), null);
});

test("清空确认条件：已加载大于 0 且库侧为 0 或网关 409 才提示，保留接入点与已加载为 0 不提示", () => {
  assert.equal(typeof emptyEndpointsConfirm, "function", "需要纯函数 emptyEndpointsConfirm 判断确认框");

  const pendingSnap = snapshot({
    endpoint_count: 2,
    db_endpoint_count: 0,
    db_content_hash: "bbb",
    in_sync: false,
  });
  const prompt = emptyEndpointsConfirm(ok(pendingSnap));
  assert.ok(prompt, "库侧已 0 而网关仍加载 2 个时应弹出确认");
  assert.equal(prompt.keptCount, 2);
  assert.match(prompt.text, /库里的启用接入点已是 0 个，当前加载 2 个/);
  assert.match(prompt.text, /继续会加载 0 个启用接入点/);
  assert.match(prompt.text, /所有模型请求会退到单上游兜底/);
  assert.match(prompt.text, /登记里的选路、协议和凭证配置不再生效/);
  assert.match(prompt.text, /取消则保持当前快照和线路/);

  // 保留至少一个启用接入点（AC-3）：不弹确认。
  assert.equal(
    emptyEndpointsConfirm(
      ok(snapshot({ endpoint_count: 2, db_endpoint_count: 1, db_content_hash: "bbb", in_sync: false })),
    ),
    null,
  );
  // 已加载就是 0：不弹确认。
  assert.equal(
    emptyEndpointsConfirm(
      ok(snapshot({ endpoint_count: 0, db_endpoint_count: 0, db_content_hash: "bbb", in_sync: false })),
    ),
    null,
  );
  // 库探测失败或状态不可用：不弹确认。
  assert.equal(
    emptyEndpointsConfirm(
      ok(
        snapshot({
          endpoint_count: 2,
          db_endpoint_count: null,
          db_content_hash: null,
          in_sync: false,
          db_error: "bad",
        }),
      ),
    ),
    null,
  );
  assert.equal(emptyEndpointsConfirm({ kind: "unreachable", detail: "x" }), null);
  assert.equal(emptyEndpointsConfirm(null), null);

  // 采样后库又变了，网关仍返回 409：用响应里的 kept_endpoint_count 弹同一个确认框。
  const driftSnap = snapshot({
    endpoint_count: 2,
    db_endpoint_count: 1,
    db_content_hash: "ccc",
    in_sync: false,
  });
  const from409 = emptyEndpointsConfirm(ok(driftSnap), {
    error: "empty_endpoints_confirmation_required",
    reason: "endpoints_would_be_empty",
    reason_text: "…",
    kept_endpoint_count: 2,
    kept_content_hash: "aaa",
    next_endpoint_count: 0,
  });
  assert.ok(from409, "409 确认体要能再次弹出确认框");
  assert.equal(from409.keptCount, 2);
  assert.match(from409.text, /当前加载 2 个/);
  // 其他失败不弹清空确认，只走普通失败提示。
  assert.equal(
    emptyEndpointsConfirm(ok(driftSnap), { error: "registry_reload_failed", reason_text: "坏" }),
    null,
  );
});

test("待重载页与网关接线：确认框、取消/确认、确认字段与 409 兜底字段", () => {
  const sources = readSources(sourceRoot);
  const byName = new Map(sources.map(([full, text]) => [full, text]));
  const pendingFile = join(sourceRoot, "pages", "Pending.tsx");
  const pending = byName.get(pendingFile) ?? "";
  const gateway = byName.get(join(sourceRoot, "lib", "gateway.ts")) ?? "";
  const pendingNoticeSource = byName.get(join(sourceRoot, "lib", "pendingNotice.ts")) ?? "";
  const pageClosure = pageImportClosure(pendingFile, byName);
  const reloadFlow = [gateway, pendingNoticeSource, pending].join("\n");

  assert.match(pendingNoticeSource, /export function emptyEndpointsConfirm\(/);
  assert.match(pending, /emptyEndpointsConfirm\(/, "待重载页须调用确认判断");
  assert.match(pageClosure, /<Dialog|DialogContent|DialogFooter/, "确认框须用 Dialog 呈现");
  assert.match(pageClosure, /取消/, "待重载页确认框须有取消入口");
  assert.match(pageClosure, /确认|继续/, "待重载页确认框须有确认入口");
  assert.match(gateway, /confirm_empty_endpoints/, "前端重载请求须能带 confirm_empty_endpoints");
  assert.match(gateway, /endpoints_cleared/, "gateway.ts 须解析网关蛇形字段 endpoints_cleared");
  assert.match(gateway, /endpointsCleared/, "gateway.ts 解析后须产出 camelCase 内部字段 endpointsCleared");
  assert.match(reloadFlow, /kept_endpoint_count/, "409 兜底确认须读网关响应里的 kept_endpoint_count");
});
