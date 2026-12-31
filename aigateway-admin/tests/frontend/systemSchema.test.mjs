import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #40：系统信息页数据库卡的只读展示与文案、变更提交失败原因透传。
const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const system = readFileSync(join(sourceRoot, "pages/System.tsx"), "utf8");
const app = readFileSync(join(sourceRoot, "App.tsx"), "utf8");
const sidebar = readFileSync(join(sourceRoot, "components/app/AppSidebar.tsx"), "utf8");
const changes = readFileSync(join(sourceRoot, "lib/changes.ts"), "utf8");

function slice(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, `缺少 ${startMarker}`);
  const end = source.indexOf(endMarker, start);
  assert.ok(end > start, `缺少 ${endMarker}`);
  return source.slice(start, end);
}

const storeRow = slice(system, "function StoreRow", "function DatabaseCard");
const databaseCard = slice(system, "function DatabaseCard", "function EnvRow");
const errorOf = slice(changes, "function errorOf", "export async function fetchProviders");
const applyChange = slice(changes, "export async function applyChange", "export async function fetchChanges");

test("数据库卡文案：本版本统一为本二进制，最近迁移空值显示无迁移记录", () => {
  assert.doesNotMatch(system, /本版本/);
  assert.match(system, /本二进制/);

  const recent = storeRow.slice(storeRow.indexOf("最近迁移"));
  assert.match(recent, /无迁移记录/);
  assert.doesNotMatch(recent, /"无记录"/);
  assert.match(storeRow, /startedLabel\(store\.last_migration_at\)/);
  assert.match(storeRow, /迁移版本/);
});

test("数据库卡逐状态展示：结构齐全、可写入、结构不齐缺项、未配置、打不开与原因", () => {
  assert.match(storeRow, /未配置/);
  assert.match(storeRow, /打不开/);
  assert.match(storeRow, /store\.error/);
  assert.match(storeRow, /结构不齐/);
  assert.match(storeRow, /"缺："\s*\+\s*store\.missing\.join/);
  assert.match(storeRow, /"结构齐全，可写入"/);
  assert.match(storeRow, /"结构齐全"/);
  assert.match(storeRow, /["'`]v["'`]\s*\+\s*store\.migration_version/);
  assert.match(storeRow, /"指纹 "/);
  assert.match(storeRow, /writable \? "结构齐全，可写入" : "结构齐全"/);
});

test("数据库结构区只读：只有刷新按钮，没有迁移、改结构或写入入口", () => {
  const buttons = databaseCard.match(/<Button\b/g) ?? [];
  assert.equal(buttons.length, 1, "数据库卡只允许一个刷新按钮");
  assert.match(databaseCard, /onClick=\{onRefresh\}/);
  assert.match(databaseCard, /刷新/);
  for (const forbidden of ["<Link", "<a ", "<form", "<input", "<select", "<textarea"]) {
    assert.ok(!databaseCard.includes(forbidden), `数据库区不得出现 ${forbidden}`);
  }
  assert.doesNotMatch(databaseCard, /method:\s*["']POST["']/);
  assert.match(databaseCard, /StoreRow label="登记库" store=\{state\.info\.registry\} writable/);
  assert.match(databaseCard, /StoreRow label="密钥库" store=\{state\.info\.keys\} writable=\{false\}/);
});

test("系统信息页路由与侧栏入口要求 system.read", () => {
  assert.match(
    app,
    /path="system" element=\{<RequireAction action="system\.read"><System \/><\/RequireAction>\}/,
  );
  assert.match(sidebar, /\{\s*to:\s*"\/system"[^}]*action:\s*"system\.read"/);
});

test("提交失败把后端 detail 交给前端提示，没有 detail 时保留原错误提示", () => {
  assert.match(errorOf, /const detail = body\.detail;/);
  assert.match(errorOf, /if \(typeof detail === "string" && detail\) return detail;/);
  assert.match(errorOf, /if \(typeof body\.error === "string"\) return body\.error;/);
  assert.match(errorOf, /return "HTTP " \+ res\.status;/);
  assert.match(applyChange, /if \(res\.status >= 500\) throw new Error\(errorOf\(res, body\)\);/);
});
