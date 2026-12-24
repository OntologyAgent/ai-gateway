// 管理面 V1.6 企业 SSO 自包含检查：本地单元/集成测试 + 纯函数 + 关键契约静态检查。
// 不访问真实钉钉 / 飞书 / Microsoft Entra / OIDC，也不宣称真实第三方登录已通过。
// 用法：node scripts/check-sso.mjs（可先 npm run build；脚本本身不依赖浏览器或常驻服务）
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const failures = [];

function fail(message) {
  failures.push(message);
  console.error(`✗ ${message}`);
}

function ok(message) {
  console.log(`✓ ${message}`);
}

function resolvePython() {
  const candidates = [
    process.env.PYTHON,
    path.join(ROOT, ".venv/bin/python"),
    "python3",
  ].filter(Boolean);
  for (const candidate of candidates) {
    const probe = spawnSync(candidate, ["-c", "import fastapi, cryptography"], { encoding: "utf8" });
    if (probe.status === 0) return candidate;
  }
  return process.env.PYTHON || path.join(ROOT, ".venv/bin/python");
}

const PYTHON = resolvePython();
const env = {
  ...process.env,
  ADMIN_MAIL_WORKER_DISABLED: "1",
  NO_PROXY: "127.0.0.1,localhost",
  no_proxy: "127.0.0.1,localhost",
};

function run(label, command, args, options = {}) {
  const result = spawnSync(command, args, {
    cwd: ROOT,
    encoding: "utf8",
    env,
    maxBuffer: 32 * 1024 * 1024,
    ...options,
  });
  if (result.status !== 0) {
    const output = `${result.stdout || ""}\n${result.stderr || ""}`.trim().split("\n").slice(-40).join("\n");
    fail(`${label} 失败（退出码 ${result.status}）\n${output}`);
    return null;
  }
  ok(label);
  return `${result.stdout || ""}\n${result.stderr || ""}`;
}

// 1) 后端 SSO 测试：schema/store、OIDC 验签、适配器、首次登录决策、路由与权限
const backend = run("后端 SSO 测试（test_sso_*.py）", PYTHON, [
  "-m", "unittest", "discover", "-s", "tests/backend", "-p", "test_sso_*.py", "-v",
]);
if (backend !== null) {
  const match = backend.match(/Ran (\d+) tests?/);
  const count = match ? Number(match[1]) : 0;
  if (count < 45) fail(`后端 SSO 测试数量异常：${count}（期望至少 45）`);
  if (/skipped=(\d+)/.test(backend) && !/skipped=0/.test(backend)) {
    fail("后端 SSO 测试存在 skipped 用例，门禁要求全部执行");
  }
  if (!/^OK/m.test(backend)) fail("后端 SSO 测试未以 OK 结束");
}

// 2) 前端 SSO 纯函数测试
const frontend = run("前端 SSO 纯函数测试（sso.test.mjs）", "node", ["--test", "tests/frontend/sso.test.mjs"]);
if (frontend !== null && /# fail [1-9]/.test(frontend)) fail("前端 SSO 纯函数测试存在失败");

// 3) 路由权限分类与公开地址解析契约（纯本地 import，无网络）
const contractPy = `
from server.auth.permissions import classify_route
assert classify_route("GET", "/api/auth/sso/providers") == ("public", None)
assert classify_route("GET", "/api/auth/sso/dingtalk/start") == ("public", None)
assert classify_route("GET", "/api/auth/sso/dingtalk/callback") == ("public", None)
assert classify_route("POST", "/api/auth/sso/email/info") == ("public", None)
assert classify_route("POST", "/api/auth/sso/email/start") == ("public", None)
assert classify_route("POST", "/api/auth/sso/email/verify") == ("public", None)
assert classify_route("GET", "/api/auth/sso/identities") == ("self", None)
assert classify_route("POST", "/api/auth/sso/bind/dingtalk/start") == ("self", None)
assert classify_route("DELETE", "/api/auth/sso/identities/dingtalk") == ("self", None)
assert classify_route("GET", "/api/auth/accounts/u1/identities") == ("action", "account.read")
assert classify_route("DELETE", "/api/auth/accounts/u1/identities/dingtalk") == ("action", "sso.write")
print("permission classification ok")
`;
run("SSO 权限路由分类", PYTHON, ["-c", contractPy]);

// 4) 关键文件静态契约检查
function read(rel) {
  return fs.readFileSync(path.join(ROOT, rel), "utf8");
}

try {
  const routes = read("server/onboarding/sso_routes.py");
  if (!routes.includes('_redirect_error("/"') || !routes.includes('sso_error=')) {
    fail("回调登录失败重定向未固定到 /?sso_error=");
  }
  if (!routes.includes('_redirect_error("/security"')) {
    fail("回调绑定失败重定向未固定到 /security?sso_error=");
  }
  if (/query_params\.get\(\s*["']return_to["']/.test(routes)) fail("回调路由不应接受 return_to 参数");
  if (/request\.url\.hostname|headers\.get\(["']host["']/i.test(routes)) fail("公开地址不应使用请求 Host 拼接");
  if (!routes.includes("SSO_PUBLIC_BASE_URL")) fail("sso_routes.py 未读取 SSO_PUBLIC_BASE_URL");
  for (const token of [
    "SSO_CSRF_COOKIE",
    "_login_csrf_error",
    "_clear_sso_csrf_cookie",
    "_enforce_start_rate_limit",
    "_SSO_START_LIMITER",
  ]) {
    if (!routes.includes(token)) fail(`sso_routes.py 缺少 CSRF/限流实现：${token}`);
  }
  if (!routes.includes("httponly=True") || !routes.includes('samesite="lax"') || !routes.includes("path=SSO_CSRF_PATH")) {
    fail("SSO 登录 start 未按 HttpOnly + SameSite=Lax + 窄 Path 写入 CSRF Cookie");
  }
  if (!routes.includes("Retry-After") || !routes.includes("too_many_attempts")) {
    fail("SSO start 缺少来源 IP 限流 429 响应");
  }
  if (!routes.includes("_clear_sso_csrf_cookie")) fail("SSO 回调未清理 CSRF Cookie");
  for (const token of ["SSO_EMAIL_COOKIE", "SSO_EMAIL_COOKIE_PATH", "/api/auth/sso/email/info", "/api/auth/sso/email/start", "/api/auth/sso/email/verify", "_SSO_EMAIL_LIMITER", "/sso/email"]) {
    if (!routes.includes(token)) fail(`sso_routes.py 缺少 M17.22 邮箱补录实现：${token}`);
  }
  ok("SSO 路由固定重定向、公开地址来源、CSRF Cookie 与限流");

  const ssoEmail = read("server/onboarding/sso_email.py");
  for (const token of ["create_pending_request", "request_verification", "consume_verification", "sso_email_verify", "sso_email_delivery_unavailable"]) {
    if (!ssoEmail.includes(token)) fail(`sso_email.py 缺少 M17.22 编排能力：${token}`);
  }
  if (/token_hash.*=.*token[^_]|ticket_hash.*=.*ticket[^_]/.test(ssoEmail)) {
    fail("sso_email.py 不应把明文票据或令牌写入存储字段");
  }
  const emailPage = read("src/pages/SsoEmail.tsx");
  for (const token of ["sso-email-form", "sso-email-address", "sso-email-submit", "sso-email-error", "verifySsoEmail", "startSsoEmailVerification"]) {
    if (!emailPage.includes(token)) fail(`SsoEmail 页面缺少补录交互：${token}`);
  }
  if (/localStorage|sessionStorage|console\.(log|debug|info)/.test(emailPage)) {
    fail("SsoEmail 页面不应把票据或令牌写入浏览器存储或打印日志");
  }
  ok("SSO 邮箱补录编排、页面与零存储契约");

  const sso = read("server/onboarding/sso.py");
  for (const event of ["identity_bind", "identity_unbind", "sso_login_success", "sso_login_denied", "sso_provider_error"]) {
    if (!sso.includes(`"${event}"`)) fail(`sso.py 缺少契约审计事件 ${event}`);
  }
  if (/"state"\s*:/.test(sso)) fail("sso.py 不应保存或返回 state 明文");
  for (const token of [
    "_AUDIT_DETAIL_WHITELIST",
    "_safe_audit_detail",
    "_csrf_binding",
    "cleanup_expired_sso_transactions",
  ]) {
    if (!sso.includes(token)) fail(`sso.py 缺少审计白名单/状态清理实现：${token}`);
  }
  if (!sso.includes("sso_account_disabled") || !sso.includes("identity_account_conflict") || !sso.includes("last_login_method")) {
    fail("sso.py 缺少拒绝分支审计原因");
  }
  ok("SSO 审计事件常量、detail 白名单与事务清理");

  const front = read("src/lib/sso.ts");
  if (/localStorage|sessionStorage|console\.(log|debug|info)/.test(front)) {
    fail("sso.ts 不应把提供商信息写入浏览器存储或打印日志");
  }
  if (!/safeAuthorizationUrl/.test(front)) fail("sso.ts 缺少授权地址协议校验");
  ok("前端 SSO 零存储/零日志与跳转校验");

  const readme = read("README.md");
  for (const name of [
    "SSO_PUBLIC_BASE_URL", "SSO_DINGTALK_CLIENT_ID", "SSO_FEISHU_APP_ID",
    "SSO_ENTRA_TENANT_ID", "SSO_OIDC_PROVIDERS",
  ]) {
    if (!readme.includes(name)) fail(`README 缺少 SSO 环境变量说明：${name}`);
  }
  if (!readme.includes("/api/auth/sso/{provider_id}/callback")) fail("README 缺少统一回调地址说明");
  ok("README SSO 配置与回调文档");
} catch (error) {
  fail(`静态契约检查异常：${error instanceof Error ? error.message : String(error)}`);
}

console.log("----");
console.log("边界：本脚本仅使用本地假提供商/临时库/纯函数，不连接真实钉钉、飞书、Entra 或 OIDC，不验证真实第三方登录。");
if (failures.length > 0) {
  console.error(`SSO 检查未通过（${failures.length} 项）`);
  process.exit(1);
}
console.log("SSO 本地检查全部通过");
