// 回归脚本统一用本地测试账号登录管理面（共享口令登录已移除）。
// 账号不存在时用 server.bootstrap_admin 在本机管理库创建 / 激活（仅用于本机回归环境的占位口令）。
import { spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
export const TEST_LOGIN = "regress-admin";
export const TEST_PASSWORD = "regress-admin local password 1";
// 临时管理面子进程会继承 process.env，统一指向本机持久管理库，账号才能共用
if (!process.env.ADMIN_DB) process.env.ADMIN_DB = path.join(LOCAL, "db", "gw-admin.db");

let ensured = false;
export function ensureTestAccount() {
  if (ensured) return;
  const db = process.env.ADMIN_DB;
  const res = spawnSync(
    path.join(ROOT, ".venv", "bin", "python"),
    ["-m", "server.bootstrap_admin", "--db", db, "--login-name", TEST_LOGIN, "--display-name", "回归测试管理员", "--password-stdin"],
    { cwd: ROOT, input: TEST_PASSWORD + "\n", encoding: "utf8", env: { ...process.env, ADMIN_DB: db } }
  );
  if (res.status !== 0) {
    throw new Error("初始化回归测试账号失败：" + (res.stderr || res.error || `exit ${res.status}`));
  }
  ensured = true;
}

export async function loginAdmin(page, { waitMs = 1200, waitForUrl = null } = {}) {
  ensureTestAccount();
  const usernameInput = page.getByPlaceholder("例如 zhangsan 或邮箱");
  // 已登录或页面没有登录表单时直接跳过，保持原脚本“有登录表单才登录”的语义
  const deadline = Date.now() + 4000;
  let onLogin = false;
  while (Date.now() < deadline) {
    if (await usernameInput.isVisible().catch(() => false)) { onLogin = true; break; }
    if (await page.locator("#username").count()) { onLogin = true; break; }
    if (await page.locator("table, main").first().isVisible().catch(() => false)) break;
    await page.waitForTimeout(100);
  }
  if (!onLogin) {
    if (await usernameInput.count()) throw new Error("登录页表单元件未就绪");
    return;
  }
  await page.locator("#username").fill(TEST_LOGIN);
  await page.locator("#password").fill(TEST_PASSWORD);
  await page.getByRole("button", { name: "登录", exact: true }).click();
  if (waitForUrl) await page.waitForURL(waitForUrl, { timeout: 15000 });
  else await page.waitForTimeout(waitMs);
}
