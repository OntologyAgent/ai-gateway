// 对 aigateway-admin/scripts 下全部 .mjs 做 node --check 静态语法检查。
// 只解析语法，不执行脚本、不连服务，CI 与本地 pre-push 共用。
// 用法：node scripts/check-script-syntax.mjs（在 aigateway-admin 目录下，或传绝对路径）
import { spawnSync } from "node:child_process";
import { readdirSync, realpathSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SCRIPTS_DIR = path.dirname(fileURLToPath(import.meta.url));

export function collectMjsFiles(root = SCRIPTS_DIR) {
  const found = [];
  const walk = (dir) => {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        walk(full);
      } else if (entry.isFile() && entry.name.endsWith(".mjs")) {
        found.push(full);
      }
    }
  };
  walk(root);
  return found.sort();
}

export function checkFiles(files, { node = process.execPath } = {}) {
  const failures = [];
  for (const file of files) {
    const result = spawnSync(node, ["--check", file], { encoding: "utf8" });
    if (result.status !== 0) {
      const detail = (result.stderr || result.stdout || result.error?.message || "").trim();
      failures.push({ file, detail });
    }
  }
  return { checked: files.length, failures };
}

function isMainModule() {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return false;
  }
}

function main() {
  const { checked, failures } = checkFiles(collectMjsFiles());
  for (const { file, detail } of failures) {
    console.error(`[script-syntax] 语法检查未通过：${path.relative(process.cwd(), file)}`);
    if (detail) console.error(detail);
  }
  console.log(`[script-syntax] 已检查 ${checked} 个 .mjs，${failures.length} 个未通过`);
  if (failures.length > 0) process.exit(1);
}

if (isMainModule()) {
  main();
}
