// Playground 浏览器直连网关端到端回归：真实 uvicorn + 真实网关 + 本地假上游 + 临时库 + Playwright。
// 覆盖：系统配置带入网关地址、浏览器 CORS 直连拉 /v1/models、三协议非流式/流式矩阵、
// 流式错误、取消流式、HTTP 错误文案、无效/吊销密钥 401 与不可见模型 404 协议形状、
// 对比模式成功/错误独立通道、密钥零落存（存储/URL/Cookie/IndexedDB/日志/管理库/刷新关闭）、
// 浏览器直连网络与 CORS 证据、按 x-request-id 查用量追踪卡；可选把脱敏证据写到
// AGW_PLAYGROUND_EVIDENCE_DIR（截图 + playground-evidence.json）。
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { allocatePort, createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
import { nowAnchor, utcSeconds, DAY_MS } from "./test-resources.mjs";

validateBaseEnv();

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const GW = path.resolve(process.env.AGW_GATEWAY_ROOT ?? path.join(ROOT, ".."), "gateway");
const BIN = process.env.AGW_GATEWAY_BIN ?? path.join(GW, "target", "debug", "ai-gateway-passthrough");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.join(ROOT, ".local");
function envPick(name) {
  const file = path.join(LOCAL, "env.sh");
  if (!fs.existsSync(file)) return "";
  const text = fs.readFileSync(file, "utf8");
  const m = new RegExp("^export " + name + "=(.*)$", "m").exec(text);
  return m ? m[1].trim().replace(/^['"]|['"]$/g, "") : "";
}
const KEK = process.env.AGW_KEK || envPick("AGW_KEK");
const WORK = createTempDir("agw-playground-");
const ADMIN_DB = path.join(WORK, "admin.db");
const REGISTRY_DB = path.join(WORK, "reg.db");
const KEYS_DB = path.join(WORK, "keys.db");
const USAGE_DB = path.join(WORK, "usage.db");
const ADMIN_LOG = path.join(WORK, "admin.log");
const GW_LOG = path.join(WORK, "gateway.log");
const PORT = await allocatePort();
// 相对当前时刻生成 mock 价格的生效时间，不硬编码绝对日期。
const PAST_AT = utcSeconds(nowAnchor() - 30 * DAY_MS);
const GW_PORT = await allocatePort();
const BASE = "http://127.0.0.1:" + PORT;
const GW_BASE = "http://127.0.0.1:" + GW_PORT;
const KEY = "sk-playground-regress-" + crypto.randomBytes(10).toString("hex");
const KEY_LIMITED = "sk-playground-limited-" + crypto.randomBytes(10).toString("hex");
const KEY_REVOKED = "sk-playground-revoked-" + crypto.randomBytes(10).toString("hex");
const BAD_KEY = "sk-playground-invalid-" + crypto.randomBytes(8).toString("hex");
const UPSTREAM_KEY = "sk-upstream-placeholder-" + crypto.randomBytes(6).toString("hex");
const GATEWAY_ADMIN = "gw-playground-" + crypto.randomBytes(8).toString("hex");
const PROMPT = "回归提示词-" + crypto.randomBytes(4).toString("hex");
const EVIDENCE_DIR = process.env.AGW_PLAYGROUND_EVIDENCE_DIR || "";
const SECRETS = [KEY, KEY_LIMITED, KEY_REVOKED, BAD_KEY, UPSTREAM_KEY, GATEWAY_ADMIN];
if (EVIDENCE_DIR) fs.mkdirSync(EVIDENCE_DIR, { recursive: true });
function redactText(value) {
  let text = typeof value === "string" ? value : JSON.stringify(value);
  for (const secret of SECRETS) {
    if (secret) text = text.split(secret).join("<redacted>");
  }
  return text;
}
function redactJson(value) {
  return JSON.parse(redactText(JSON.stringify(value)));
}
const children = [];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const sql = (file, statement) => execFileSync("sqlite3", [file, statement]).toString().trim();
process.env.ADMIN_DB = ADMIN_DB;
const out = {};
const evidence = { screenshots: [], network: [], browserResponses: [], console: [] };
const consoleMessages = [];
const preflightBodies = [];
async function shot(name) {
  if (!EVIDENCE_DIR || !page) return;
  const file = name + ".png";
  await page.screenshot({ path: path.join(EVIDENCE_DIR, file), fullPage: true });
  evidence.screenshots.push(file);
}

function assert(cond, msg) {
  if (!cond) throw new Error("断言失败：" + msg);
}

// ── 假上游：只实现 Anthropic /v1/messages（静态单上游模式会把三种入口都转到这）──
const upstreamRequests = [];
function lastUserText(body) {
  if (typeof body?.input === "string") return body.input;
  if (Array.isArray(body?.input)) {
    const text = body.input
      .map((item) => (typeof item?.content === "string" ? item.content : typeof item?.text === "string" ? item.text : ""))
      .join("");
    if (text) return text;
  }
  const messages = Array.isArray(body?.messages) ? body.messages : [];
  for (let i = messages.length - 1; i >= 0; i--) {
    const content = messages[i]?.content;
    if (typeof content === "string") return content;
    if (Array.isArray(content)) {
      const text = content.map((part) => (typeof part?.text === "string" ? part.text : "")).join("");
      if (text) return text;
    }
    if (typeof content?.text === "string") return content.text;
  }
  return "";
}

function sseSender(res) {
  return (event, data) => {
    if (res.writableEnded || res.destroyed) return;
    res.write((event ? "event: " + event + "\n" : "") + "data: " + JSON.stringify(data) + "\n\n");
  };
}

const upstreamServer = http.createServer((req, res) => {
  let raw = "";
  req.on("data", (chunk) => {
    raw += chunk;
  });
  req.on("end", () => {
    let body = {};
    try {
      body = JSON.parse(raw);
    } catch {}
    upstreamRequests.push({ url: req.url, body });
    const model = String(body.model ?? "");
    if (req.method !== "POST") {
      res.writeHead(404, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "not found" }));
      return;
    }
    if (model === "mock-fail") {
      res.writeHead(500, { "Content-Type": "application/json" });
      if (req.url === "/anthropic/v1/messages") {
        res.end(JSON.stringify({ type: "error", error: { type: "upstream_error", message: "假上游故意失败" } }));
      } else {
        res.end(JSON.stringify({ error: { type: "upstream_error", message: "假上游故意失败" } }));
      }
      return;
    }
    if (model === "mock-stream-error" && body.stream) {
      res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache", Connection: "keep-alive" });
      if (req.url === "/anthropic/v1/messages") {
        const send = sseSender(res);
        send("message_start", {
          type: "message_start",
          message: { id: "msg_mock", type: "message", role: "assistant", model, content: [], usage: { input_tokens: 3, output_tokens: 0 } },
        });
        send("error", { type: "error", error: { type: "overloaded_error", message: "流式过载" } });
        res.end();
        return;
      }
      if (req.url === "/openai/chat/completions") {
        res.write('data: {"error":{"message":"流式上游错误","type":"server_error"}}\n\n');
        res.end();
        return;
      }
      if (req.url === "/responses/responses") {
        res.write(
          'event: response.failed\ndata: {"type":"response.failed","response":{"status":"failed","error":{"message":"流式失败"}}}\n\n',
        );
        res.end();
        return;
      }
    }

    // Anthropic Messages 原生上游
    if (req.url === "/anthropic/v1/messages") {
      if (body.stream) {
        res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache", Connection: "keep-alive" });
        const send = sseSender(res);
        send("message_start", {
          type: "message_start",
          message: { id: "msg_mock", type: "message", role: "assistant", model, content: [], usage: { input_tokens: 12, output_tokens: 0 } },
        });
        send("content_block_start", { type: "content_block_start", index: 0, content_block: { type: "text", text: "" } });
        const pieces = model === "mock-slow" ? ["慢", "结束"] : ["你好", "，流式", "回复"];
        let index = 0;
        let timer = null;
        const tick = () => {
          if (index < pieces.length) {
            send("content_block_delta", { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: pieces[index] } });
            index += 1;
            timer = setTimeout(tick, model === "mock-slow" ? 4000 : 25);
          } else {
            send("content_block_stop", { type: "content_block_stop", index: 0 });
            send("message_delta", { type: "message_delta", delta: { stop_reason: "end_turn" }, usage: { output_tokens: 9 } });
            send("message_stop", { type: "message_stop" });
            res.end();
          }
        };
        res.on("close", () => {
          if (timer) clearTimeout(timer);
        });
        tick();
        return;
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          id: "msg_mock",
          type: "message",
          role: "assistant",
          model,
          content: [{ type: "text", text: "非流式回复：" + lastUserText(body) }],
          stop_reason: "end_turn",
          stop_sequence: null,
          usage: { input_tokens: 11, output_tokens: 7 },
        }),
      );
      return;
    }

    // OpenAI Chat Completions 原生上游
    if (req.url === "/openai/chat/completions") {
      if (body.stream) {
        res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache", Connection: "keep-alive" });
        const send = sseSender(res);
        send(null, { choices: [{ delta: { reasoning_content: "先想" }, finish_reason: null }] });
        send(null, { choices: [{ delta: { content: "你好" }, finish_reason: null }] });
        send(null, { choices: [{ delta: { content: "，流式回复" }, finish_reason: "stop" }] });
        send(null, { choices: [], usage: { prompt_tokens: 12, completion_tokens: 9 } });
        res.write("data: [DONE]\n\n");
        res.end();
        return;
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          id: "chatcmpl_mock",
          object: "chat.completion",
          model,
          choices: [
            {
              index: 0,
              message: { role: "assistant", content: "非流式回复：" + lastUserText(body), reasoning_content: "先想" },
              finish_reason: "stop",
            },
          ],
          usage: { prompt_tokens: 11, completion_tokens: 7 },
        }),
      );
      return;
    }

    // OpenAI Responses 原生上游
    if (req.url === "/responses/responses") {
      if (body.stream) {
        res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache", Connection: "keep-alive" });
        const send = sseSender(res);
        send("response.created", { type: "response.created", response: { id: "resp_mock", model, status: "in_progress", output: [] } });
        send("response.reasoning_summary_text.delta", { type: "response.reasoning_summary_text.delta", delta: "先想" });
        send("response.output_text.delta", { type: "response.output_text.delta", delta: "你好" });
        send("response.output_text.delta", { type: "response.output_text.delta", delta: "，流式回复" });
        send("response.completed", {
          type: "response.completed",
          response: {
            id: "resp_mock",
            model,
            status: "completed",
            output: [{ type: "message", content: [{ type: "output_text", text: "你好，流式回复" }] }],
            usage: { input_tokens: 12, output_tokens: 9 },
          },
        });
        res.write("data: [DONE]\n\n");
        res.end();
        return;
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          id: "resp_mock",
          object: "response",
          status: "completed",
          model,
          output: [{ type: "message", content: [{ type: "output_text", text: "非流式回复：" + lastUserText(body) }] }],
          usage: { input_tokens: 11, output_tokens: 7 },
        }),
      );
      return;
    }

    res.writeHead(404, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ error: "not found" }));
  });
});
await new Promise((resolve) => upstreamServer.listen(0, "127.0.0.1", resolve));
const UPSTREAM_BASE = "http://127.0.0.1:" + upstreamServer.address().port;

const adminLogFd = fs.openSync(ADMIN_LOG, "a");
const gwLogFd = fs.openSync(GW_LOG, "a");

function startAdmin() {
  const child = spawn(path.join(ROOT, ".venv/bin/python"), ["-m", "uvicorn", "server.main:app", "--port", String(PORT)], {
    cwd: ROOT,
    stdio: ["ignore", adminLogFd, adminLogFd],
    env: {
      ...process.env,
      ADMIN_DB,
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_BASE_URL: GW_BASE,
      GATEWAY_PUBLIC_URL: GW_BASE,
      GATEWAY_BIN: BIN,
      GATEWAY_REGISTRY_SQLITE_PATH: REGISTRY_DB,
      GATEWAY_KEYS_SQLITE_PATH: KEYS_DB,
      GATEWAY_USAGE_SQLITE_PATH: USAGE_DB,
      AGW_KEK: KEK,
      NO_PROXY: "127.0.0.1,localhost",
      no_proxy: "127.0.0.1,localhost",
    },
  });
  children.push(child);
  return child;
}

function startGateway() {
  const child = spawn(BIN, [], {
    cwd: ROOT,
    stdio: ["ignore", gwLogFd, gwLogFd],
    env: {
      ...process.env,
      GATEWAY_LISTEN_ADDR: "127.0.0.1:" + GW_PORT,
      GATEWAY_TOKEN: KEY,
      DEEPSEEK_API_KEY: UPSTREAM_KEY,
      GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
      GATEWAY_REGISTRY_SQLITE_PATH: REGISTRY_DB,
      GATEWAY_KEYS_STORE: "sqlite",
      GATEWAY_KEYS_SQLITE_PATH: KEYS_DB,
      GATEWAY_UPSTREAM_BASE_URL: UPSTREAM_BASE,
      GATEWAY_UPSTREAM_ALLOW_HTTP: "1",
      GATEWAY_USAGE_SINK: "sqlite",
      GATEWAY_USAGE_SQLITE_PATH: USAGE_DB,
      GATEWAY_CORS_ORIGINS: BASE,
      NO_PROXY: "127.0.0.1,localhost",
      no_proxy: "127.0.0.1,localhost",
      RUST_LOG: "info",
    },
  });
  children.push(child);
  return child;
}

async function waitHealth() {
  for (let i = 0; i < 100; i++) {
    try {
      const r = await fetch(BASE + "/api/health");
      if (r.ok) {
        const body = await r.json();
        if (body.admin_db_ready === true) return;
      }
    } catch {}
    await sleep(200);
  }
  throw new Error("管理面没有起来");
}

async function waitGateway() {
  for (let i = 0; i < 100; i++) {
    try {
      const r = await fetch(GW_BASE + "/healthz");
      if (r.ok) return;
    } catch {}
    await sleep(150);
  }
  throw new Error("网关没有起来");
}

const browser = await chromium.launch({ channel: "chrome" });
let page;
try {
  fs.writeFileSync(REGISTRY_DB, "");
  const migrated = spawnSync(BIN, ["admin", "migrate", "--registry", REGISTRY_DB], { encoding: "utf8" });
  assert(migrated.status === 0, "登记库迁移失败：" + (migrated.stderr || migrated.stdout || "").slice(0, 300));
  fs.writeFileSync(USAGE_DB, "");
  const migratedUsage = spawnSync(BIN, ["admin", "migrate", "--usage", USAGE_DB], { encoding: "utf8" });
  assert(migratedUsage.status === 0, "用量库迁移失败：" + (migratedUsage.stderr || migratedUsage.stdout || "").slice(0, 300));
  fs.writeFileSync(KEYS_DB, "");
  const migratedKeys = spawnSync(BIN, ["admin", "migrate", "--keys", KEYS_DB], { encoding: "utf8" });
  assert(migratedKeys.status === 0, "身份库迁移失败：" + (migratedKeys.stderr || migratedKeys.stdout || "").slice(0, 300));
  const keyHash = crypto.createHash("sha256").update(KEY).digest("hex");
  const limitedHash = crypto.createHash("sha256").update(KEY_LIMITED).digest("hex");
  const revokedHash = crypto.createHash("sha256").update(KEY_REVOKED).digest("hex");
  sql(KEYS_DB, "INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-pg', 't1', 'internal', 1, 'Playground 团队');");
  sql(KEYS_DB, "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('user-pg', 't1', 'internal', 'user-pg', 'Playground 用户', 1, 'active');");
  sql(KEYS_DB, "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('user-pg', 'org-pg', 'org_member', 1);");
  sql(KEYS_DB, "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, is_service_account) VALUES ('key-pg', 't1', '" + keyHash + "', 1, 'user-pg', 'org-pg', 0);");
  sql(KEYS_DB, "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, allowed_models, user_id, organization_id, is_service_account) VALUES ('key-limited', 't1', '" + limitedHash + "', 1, '[\"mock-ok\"]', 'user-pg', 'org-pg', 0);");
  sql(KEYS_DB, "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, is_service_account) VALUES ('key-revoked', 't1', '" + revokedHash + "', 0, 'user-pg', 'org-pg', 0);");
  sql(REGISTRY_DB, "INSERT INTO providers (id, name, credential_ref, enabled, type) VALUES ('mock', 'Mock', 'DEEPSEEK_API_KEY', 1, 'deepseek');");
  sql(REGISTRY_DB, "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, max_tokens) VALUES ('key', 'key-pg', 'month', 100, 100000);");
  for (const [id, displayName, published, sortOrder] of [
    ["mock-ok", "Mock OK", 1, 10],
    ["mock-slow", "Mock Slow", 1, 20],
    ["mock-fail", "Mock Fail", 1, 30],
    ["mock-conv", "Mock Conv", 1, 40],
    ["mock-stream-error", "Mock Stream Error", 1, 50],
    ["mock-hidden", "Mock Hidden", 0, 60],
    ["mock-selected", "Mock Selected", 1, 70],
  ]) {
    sql(
      REGISTRY_DB,
      "INSERT INTO model_groups (id, display_name, published, sort_strategy, sort_order) VALUES ('" +
        id + "', '" + displayName + "', " + published + ", 'priority', " + sortOrder + ");",
    );
  }
  sql(REGISTRY_DB, "INSERT INTO model_group_visibility (model_group_id, org_id) VALUES ('mock-selected', 'org-other');");
  for (const [id, modelName, nativeFormat, baseUrl] of [
    ["mock-ok-anthropic", "mock-ok", "anthropic_messages", UPSTREAM_BASE + "/anthropic"],
    ["mock-ok-chat", "mock-ok", "openai_chat", UPSTREAM_BASE + "/openai"],
    ["mock-ok-responses", "mock-ok", "openai_responses", UPSTREAM_BASE + "/responses"],
    ["mock-slow-anthropic", "mock-slow", "anthropic_messages", UPSTREAM_BASE + "/anthropic"],
    ["mock-fail-anthropic", "mock-fail", "anthropic_messages", UPSTREAM_BASE + "/anthropic"],
    ["mock-fail-chat", "mock-fail", "openai_chat", UPSTREAM_BASE + "/openai"],
    ["mock-fail-responses", "mock-fail", "openai_responses", UPSTREAM_BASE + "/responses"],
    ["mock-conv-chat", "mock-conv", "openai_chat", UPSTREAM_BASE + "/openai"],
    ["mock-stream-error-anthropic", "mock-stream-error", "anthropic_messages", UPSTREAM_BASE + "/anthropic"],
    ["mock-stream-error-chat", "mock-stream-error", "openai_chat", UPSTREAM_BASE + "/openai"],
    ["mock-stream-error-responses", "mock-stream-error", "openai_responses", UPSTREAM_BASE + "/responses"],
    ["mock-hidden-anthropic", "mock-hidden", "anthropic_messages", UPSTREAM_BASE + "/anthropic"],
    ["mock-selected-anthropic", "mock-selected", "anthropic_messages", UPSTREAM_BASE + "/anthropic"],
  ]) {
    sql(
      REGISTRY_DB,
      "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, max_output_tokens, effort_levels, effort_default) VALUES ('" +
        id + "', 'mock', '" + modelName + "', '" + nativeFormat + "', '" + modelName + "', '" + baseUrl + "', 'chat', 10, 1, 393216, '[\"low\",\"high\",\"max\"]', 'high');",
    );
  }

  startAdmin();
  startGateway();
  await waitHealth();
  await waitGateway();
  sql(
    ADMIN_DB,
    "INSERT INTO model_prices(id, version, provider_id, model, native_format, currency, input_price_micros, output_price_micros, cache_read_price_micros, cache_write_price_micros, effective_from, effective_to, note, created_at, change_id) " +
      "VALUES ('price-mock-ok', 1, 'mock', 'mock-ok', '', 'USD', 1000000, 2000000, 500000, NULL, '" + PAST_AT + "', NULL, '', '" + PAST_AT + "', '');",
  );

  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
  page = await context.newPage();
  const consoleErrors = [];
  const pagesResponses = [];
  const networkRequests = [];
  const adminApiRawBodies = [];
  const startConsole = (p) => {
    p.on("console", (m) => {
      consoleMessages.push({ type: m.type(), text: redactText(m.text()) });
      if (m.type() === "error" && !/\b(401|403|404|500)\b/.test(m.text())) consoleErrors.push(m.text());
    });
    p.on("pageerror", (e) => consoleErrors.push(String(e)));
  };
  startConsole(page);
  page.on("request", (req) => {
    const url = req.url();
    if (!url.startsWith(GW_BASE) && !url.startsWith(BASE + "/api/")) return;
    const headers = {};
    for (const [k, v] of Object.entries(req.headers())) {
      headers[k] = /^(authorization|x-api-key)$/i.test(k) ? "<redacted>" : redactText(v);
    }
    const rawPostData = req.postData() ?? "";
    const postData = redactText(rawPostData);
    const hasAuth = Boolean(req.headers()["authorization"] || req.headers()["x-api-key"]);
    const entry = { method: req.method(), url, headers, postData, resourceType: req.resourceType(), hasAuth };
    networkRequests.push(entry);
    evidence.network.push(entry);
    if (url.startsWith(BASE + "/api/")) adminApiRawBodies.push({ url, body: rawPostData });
    if (url === BASE + "/api/playground/preflight") preflightBodies.push(rawPostData);
  });
  page.on("response", (r) => {
    const url = r.url();
    if (url.startsWith(GW_BASE)) {
      const h = r.headers();
      const resp = {
        method: r.request().method(),
        url,
        path: new URL(url).pathname,
        status: r.status(),
        contentType: h["content-type"] ?? null,
        allowOrigin: h["access-control-allow-origin"] ?? null,
        exposeHeaders: h["access-control-expose-headers"] ?? null,
        allowMethods: h["access-control-allow-methods"] ?? null,
        allowHeaders: h["access-control-allow-headers"] ?? null,
        maxAge: h["access-control-max-age"] ?? null,
        requestId: h["x-request-id"] ?? null,
      };
      pagesResponses.push(resp);
      evidence.browserResponses.push(resp);
    } else if (url.startsWith(BASE + "/api/usage/events/by-request/")) {
      pagesResponses.push({ url, status: r.status() });
    }
  });
  async function browserFetch(pathname, { method = "POST", headers = {}, body = null } = {}) {
    return page.evaluate(
      async ({ base, pathname, method, headers, body }) => {
        const res = await fetch(base + pathname, {
          method,
          headers,
          body: body === null ? undefined : JSON.stringify(body),
          cache: "no-store",
        });
        const text = await res.text();
        let json = null;
        try {
          json = JSON.parse(text);
        } catch {}
        return {
          status: res.status,
          contentType: res.headers.get("content-type"),
          requestId: res.headers.get("x-request-id"),
          text,
          json,
        };
      },
      { base: GW_BASE, pathname, method, headers, body },
    );
  }

  await page.goto(BASE + "/playground", { waitUntil: "networkidle" });
  await page.waitForFunction(() => Boolean(document.querySelector("#username") || document.querySelector("h1")), null, { timeout: 20000 });
  await loginAdmin(page, { waitMs: 1200 });
  await page.goto(BASE + "/playground", { waitUntil: "networkidle" });
  await page.locator("h1", { hasText: "Playground" }).waitFor({ timeout: 15000 });

  const sidebarText = await page.locator('[data-slot="sidebar"]').innerText();
  out.nav = { hasPlayground: sidebarText.includes("Playground") };

  // 系统配置带入网关地址
  await page.waitForFunction(
    (expected) => document.querySelector("[data-testid=playground-gateway-url]")?.value === expected,
    GW_BASE,
    { timeout: 10000 },
  );
  out.gatewayUrl = await page.locator("[data-testid=playground-gateway-url]").inputValue();

  await page.locator("[data-testid=playground-key]").fill(KEY);
  await page.locator("[data-testid=playground-model]").fill("mock-ok");
  await page.locator("[data-testid=playground-prompt]").fill(PROMPT);

  // 1. 拉取模型：浏览器直连网关（CORS 预检 + 实际响应）
  const modelsResponse = page.waitForResponse((r) => r.url() === GW_BASE + "/v1/models", { timeout: 15000 });
  await page.locator("[data-testid=playground-load-models]").click();
  const modelsResp = await modelsResponse;
  await sleep(300);
  out.models = {
    status: modelsResp.status(),
    errorShown: await page.locator("[data-testid=playground-models-error]").count(),
  };
  assert(out.models.status === 200, "拉模型没有成功：" + out.models.status);
  assert(out.models.errorShown === 0, "拉模型出现错误提示");
  await page.locator("[data-testid=playground-thinking-meta]").waitFor({ timeout: 10000 });
  const thinkingMeta = await page.locator("[data-testid=playground-thinking-meta]").innerText();
  out.models.thinkingMeta = thinkingMeta;
  assert(thinkingMeta.includes("low / high / max"), "思考档位元数据没显示：" + thinkingMeta);

  // 2. Anthropic Messages 流式 + 思考深度 max + 追踪
  await page.getByRole("combobox", { name: "思考深度" }).click();
  await page.getByRole("option", { name: /最高（max）/ }).click();
  await page.locator("[data-testid=playground-prompt]").fill(PROMPT);
  await page.locator("[data-testid=playground-send]").click();
  await page.locator("[data-testid=playground-reply-text]").waitFor({ timeout: 15000 });
  await page.waitForFunction(
    () => document.querySelector("[data-testid=playground-reply-text]")?.innerText.includes("你好，流式回复"),
    null,
    { timeout: 15000 },
  );
  await page.waitForFunction(
    () => document.querySelector("[data-testid=playground-tokens]")?.innerText.includes("输入 12") &&
      document.querySelector("[data-testid=playground-tokens]")?.innerText.includes("输出 9"),
    null,
    { timeout: 10000 },
  );
  const requestId = (await page.locator("[data-testid=playground-request-id]").innerText()).trim();
  await page.locator("[data-testid=playground-trace-event]").waitFor({ timeout: 15000 });
  const traceText = await page.locator("[data-testid=playground-trace-event]").innerText();
  await page.locator("[data-testid=playground-trace-cost]").waitFor({ timeout: 10000 });
  const traceCost = await page.locator("[data-testid=playground-trace-cost]").innerText();
  const anthropicUpstream = [...upstreamRequests].reverse().find((r) => r.url === "/anthropic/v1/messages");
  const chatBubble = await page.locator("[data-testid=playground-user-prompt]").innerText();
  out.layout = {
    userPromptShown: chatBubble === PROMPT,
    hasInspectorTabs: (await page.locator("[data-testid=playground-tab-trace]").count()) === 1 &&
      (await page.locator("[data-testid=playground-tab-snippets]").count()) === 1,
    hasThinkingSelector: (await page.locator("[data-testid=playground-thinking]").count()) === 1,
  };
  out.anthropicStream = {
    reply: await page.locator("[data-testid=playground-reply-text]").innerText(),
    requestId,
    traceShowsModel: traceText.includes("mock-ok"),
    traceShowsStatus200: traceText.includes("200"),
    traceShowsTokens: traceText.includes("12") && traceText.includes("9"),
    traceCost,
    costEstimated: traceCost.includes("估算花费：$0.00003"),
    thinkingSent: anthropicUpstream?.body?.thinking?.type === "enabled" && anthropicUpstream?.body?.output_config?.effort === "max",
  };
  await shot("02-anthropic-stream");
  assert(requestId.length > 0, "响应头没有 x-request-id");
  assert(out.anthropicStream.traceShowsModel && out.anthropicStream.traceShowsStatus200, "追踪卡没有显示用量事件：" + traceText);
  assert(out.anthropicStream.thinkingSent, "Anthropic 请求没带思考开关与深度：" + JSON.stringify(anthropicUpstream?.body));

  // 3. OpenAI Chat 非流式（原生透传）+ 关闭思考
  await page.getByRole("combobox", { name: "协议" }).click();
  await page.getByRole("option", { name: "OpenAI Chat Completions" }).click();
  await page.locator("[data-testid=playground-stream]").uncheck();
  await page.getByRole("combobox", { name: "思考深度" }).click();
  await page.getByRole("option", { name: "关闭思考" }).click();
  await page.locator("[data-testid=playground-model]").fill("mock-ok");
  await page.locator("[data-testid=playground-prompt]").fill("聊天非流式");
  await page.locator("[data-testid=playground-send]").click();
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-reply-text]")?.innerText ?? "").includes("非流式回复：聊天非流式"),
    null,
    { timeout: 15000 },
  );
  const chatUpstream = [...upstreamRequests].reverse().find((r) => r.url === "/openai/chat/completions");
  out.chatNonStream = {
    reply: await page.locator("[data-testid=playground-reply-text]").innerText(),
    tokens: await page.locator("[data-testid=playground-tokens]").innerText(),
    upstreamPath: chatUpstream?.url,
    thinkingOffSent: chatUpstream?.body?.thinking?.type === "disabled" && !("reasoning_effort" in (chatUpstream?.body ?? {})),
  };
  await shot("03b-chat-nonstream");
  assert(out.chatNonStream.thinkingOffSent, "Chat 请求没带关闭思考：" + JSON.stringify(chatUpstream?.body));

  // 4. OpenAI Responses 流式（原生透传）+ 思考深度 high
  await page.getByRole("combobox", { name: "协议" }).click();
  await page.getByRole("option", { name: "OpenAI Responses" }).click();
  await page.locator("[data-testid=playground-stream]").check();
  await page.getByRole("combobox", { name: "思考深度" }).click();
  await page.getByRole("option", { name: "高（high）" }).click();
  await page.locator("[data-testid=playground-model]").fill("mock-ok");
  await page.locator("[data-testid=playground-prompt]").fill("响应流式");
  await page.locator("[data-testid=playground-send]").click();
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-reply-text]")?.innerText ?? "").includes("你好，流式回复"),
    null,
    { timeout: 15000 },
  );
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-reasoning]")?.innerText ?? "").includes("先想"),
    null,
    { timeout: 10000 },
  );
  const responsesUpstream = [...upstreamRequests].reverse().find((r) => r.url === "/responses/responses");
  out.responsesStream = {
    reply: await page.locator("[data-testid=playground-reply-text]").innerText(),
    reasoning: await page.locator("[data-testid=playground-reasoning]").innerText(),
    tokens: await page.locator("[data-testid=playground-tokens]").innerText(),
    upstreamPath: responsesUpstream?.url,
    thinkingHighSent: responsesUpstream?.body?.reasoning?.effort === "high",
  };
  await shot("04b-responses-stream");
  assert(out.responsesStream.thinkingHighSent, "Responses 请求没带思考深度：" + JSON.stringify(responsesUpstream?.body));

  // 5. HTTP 错误文案
  await page.locator("[data-testid=playground-stream]").uncheck();
  await page.locator("[data-testid=playground-model]").fill("mock-fail");
  await page.locator("[data-testid=playground-prompt]").fill("触发错误");
  await page.locator("[data-testid=playground-send]").click();
  await page.locator("[data-testid=playground-error]").waitFor({ timeout: 15000 });
  const errorText = await page.locator("[data-testid=playground-error]").innerText();
  out.httpError = { text: errorText, hasStatus: /HTTP 5\d\d/.test(errorText) };

  // 6. 取消流式
  await page.getByRole("combobox", { name: "协议" }).click();
  await page.getByRole("option", { name: "Anthropic Messages" }).click();
  await page.locator("[data-testid=playground-stream]").check();
  await page.locator("[data-testid=playground-model]").fill("mock-slow");
  await page.locator("[data-testid=playground-prompt]").fill("慢响应取消");
  await page.locator("[data-testid=playground-send]").click();
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-reply-text]")?.innerText ?? "").includes("慢"),
    null,
    { timeout: 10000 },
  );
  await page.locator("[data-testid=playground-cancel]").click();
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-error]")?.innerText ?? "").includes("已取消"),
    null,
    { timeout: 10000 },
  );
  out.cancel = {
    error: await page.locator("[data-testid=playground-error]").innerText(),
    cancelButtonGone: (await page.locator("[data-testid=playground-cancel]").count()) === 0,
  };

  // 6b. 调用片段页签：密钥用占位符
  await page.locator("[data-testid=playground-tab-snippets]").click();
  await page.locator("[data-testid=playground-snippet-curl]").waitFor({ timeout: 10000 });
  const snippetCurl = await page.locator("[data-testid=playground-snippet-curl]").innerText();
  out.snippets = {
    hasPlaceholder: snippetCurl.includes("$GATEWAY_KEY"),
    noRealKey: !snippetCurl.includes(KEY),
  };

  // 6c. P1：多轮上下文 —— 第二轮把第一轮 user/assistant 正文带给上游
  await page.locator("[data-testid=playground-clear]").click();
  await page.locator("[data-testid=playground-stream]").uncheck();
  await page.locator("[data-testid=playground-model]").fill("mock-ok");
  await page.locator("[data-testid=playground-prompt]").fill("多轮第一问");
  await page.locator("[data-testid=playground-send]").click();
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-reply-text]")?.innerText ?? "").includes("非流式回复：多轮第一问"),
    null,
    { timeout: 15000 },
  );
  await page.locator("[data-testid=playground-prompt]").fill("多轮第二问");
  await page.locator("[data-testid=playground-send]").click();
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-reply-text]")?.innerText ?? "").includes("非流式回复：多轮第二问"),
    null,
    { timeout: 15000 },
  );
  const multiTurnUpstream = [...upstreamRequests].reverse().find((r) => r.url === "/anthropic/v1/messages");
  const multiTurnMessages = Array.isArray(multiTurnUpstream?.body?.messages) ? multiTurnUpstream.body.messages : [];
  const turnCount = await page.evaluate(
    () => document.querySelectorAll('[data-testid="playground-turn"], [data-testid="playground-turn-latest"]').length,
  );
  out.multiTurn = {
    turnCount,
    roles: multiTurnMessages.map((m) => m.role),
    historySent:
      multiTurnMessages.length === 3 &&
      JSON.stringify(multiTurnMessages[0]) === JSON.stringify({ role: "user", content: "多轮第一问" }) &&
      typeof multiTurnMessages[1]?.content === "string" &&
      multiTurnMessages[1].content.includes("非流式回复：多轮第一问") &&
      JSON.stringify(multiTurnMessages[2]) === JSON.stringify({ role: "user", content: "多轮第二问" }),
  };

  // 6d. P1：对比模式 + 发送前预检（两个模型/协议并排、各带追踪）
  await page.locator("[data-testid=playground-clear]").click();
  await page.locator("[data-testid=playground-compare-toggle]").check();
  await page.getByRole("combobox", { name: "对比协议" }).click();
  await page.getByRole("option", { name: "OpenAI Chat Completions" }).click();
  await page.locator("[data-testid=playground-compare-model]").fill("mock-ok");
  await page.waitForFunction(
    () => {
      const a = document.querySelector("[data-testid=playground-preflight-route]")?.innerText ?? "";
      const b = document.querySelector("[data-testid=playground-preflight-route-b]")?.innerText ?? "";
      const k = document.querySelector("[data-testid=playground-preflight-key]")?.innerText ?? "";
      return a.includes("命中接入点") && b.includes("命中接入点") && k.includes("key-pg");
    },
    null,
    { timeout: 15000 },
  );
  const preflightRoute = await page.locator("[data-testid=playground-preflight-route]").innerText();
  const preflightRouteB = await page.locator("[data-testid=playground-preflight-route-b]").innerText();
  const preflightKey = await page.locator("[data-testid=playground-preflight-key]").innerText();
  const preflightQuota = await page.locator("[data-testid=playground-preflight-quota]").innerText();
  await page.locator("[data-testid=playground-prompt]").fill("对比同一问");
  await page.locator("[data-testid=playground-send]").click();
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-reply-text]")?.innerText ?? "").includes("非流式回复：对比同一问"),
    null,
    { timeout: 15000 },
  );
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-b-reply-text]")?.innerText ?? "").includes("非流式回复：对比同一问"),
    null,
    { timeout: 15000 },
  );
  await page.locator("[data-testid=playground-tab-trace]").click();
  await page.waitForFunction(
    () =>
      (document.querySelector("[data-testid=playground-request-id]")?.innerText ?? "").trim().length > 0 &&
      (document.querySelector("[data-testid=playground-b-request-id]")?.innerText ?? "").trim().length > 0,
    null,
    { timeout: 15000 },
  );
  await page.locator("[data-testid=playground-trace-event]").waitFor({ timeout: 15000 });
  await page.locator("[data-testid=playground-b-trace-event]").waitFor({ timeout: 15000 });
  const compareIdA = (await page.locator("[data-testid=playground-request-id]").innerText()).trim();
  const compareIdB = (await page.locator("[data-testid=playground-b-request-id]").innerText()).trim();
  const compareTraceA = await page.locator("[data-testid=playground-trace-event]").innerText();
  const compareTraceB = await page.locator("[data-testid=playground-b-trace-event]").innerText();
  const compareRequests = upstreamRequests.slice(-2);
  out.compare = {
    paths: compareRequests.map((r) => r.url).sort(),
    bothGotPrompt: compareRequests.every((r) => lastUserText(r.body) === "对比同一问"),
    replyA: await page.locator("[data-testid=playground-reply-text]").innerText(),
    replyB: await page.locator("[data-testid=playground-b-reply-text]").innerText(),
    idA: compareIdA,
    idB: compareIdB,
    idsDistinct: compareIdA.length > 0 && compareIdB.length > 0 && compareIdA !== compareIdB,
    traceA: compareTraceA,
    traceB: compareTraceB,
    preflight: {
      routeA: preflightRoute,
      routeB: preflightRouteB,
      key: preflightKey,
      quota: preflightQuota,
    },
  };
  await shot("09-compare-success");
  assert(out.multiTurn.historySent, "多轮请求没带历史上下文：" + JSON.stringify(multiTurnMessages));
  assert(out.multiTurn.turnCount === 2, "多轮对话没有保留两轮记录：" + out.multiTurn.turnCount);
  assert(
    out.compare.paths.join(",") === "/anthropic/v1/messages,/openai/chat/completions" && out.compare.bothGotPrompt,
    "对比模式没同时打到两个协议：" + JSON.stringify(compareRequests.map((r) => [r.url, lastUserText(r.body)])),
  );
  assert(
    out.compare.preflight.routeA.includes("mock-ok") &&
      out.compare.preflight.routeB.includes("mock-ok") &&
      out.compare.preflight.key.includes("key-pg") &&
      out.compare.preflight.quota.includes("key/key-pg") &&
      out.compare.preflight.quota.includes("请求 余"),
    "发送前预检缺少路由/密钥/配额：" + JSON.stringify(out.compare.preflight),
  );

  // 6d2. 被拒记录追踪：无效密钥 401 时追踪卡显示被拒原因
  await page.locator("[data-testid=playground-compare-toggle]").uncheck();
  await page.locator("[data-testid=playground-key]").fill(BAD_KEY);
  await page.locator("[data-testid=playground-model]").fill("mock-ok");
  await page.locator("[data-testid=playground-prompt]").fill("被拒追踪测试");
  await page.locator("[data-testid=playground-send]").click();
  await page.locator("[data-testid=playground-error]").waitFor({ timeout: 15000 });
  await page.locator("[data-testid=playground-trace-rejected]").waitFor({ timeout: 15000 });
  const rejectedText = await page.locator("[data-testid=playground-trace-rejected]").innerText();
  const rejectedReason = await page.locator("[data-testid=playground-trace-rejected-reason]").innerText();
  out.rejected = {
    error: await page.locator("[data-testid=playground-error]").innerText(),
    reason: rejectedReason,
    text: rejectedText,
    has401: rejectedText.includes("401"),
    traceCostHidden: (await page.locator("[data-testid=playground-trace-cost]").count()) === 0,
  };
  assert(
    out.rejected.has401 && out.rejected.reason.includes("密钥不存在或无效") && out.rejected.reason.includes("unknown_key"),
    "被拒追踪没有显示原因：" + rejectedText,
  );
  await page.locator("[data-testid=playground-key]").fill(KEY);

  // 6e. P1：签发明文卡一键带入 Playground（密钥只在内存里交接）
  await page.goto(BASE + "/keys", { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "签发 Key" }).waitFor({ timeout: 15000 });
  await page.getByRole("button", { name: "签发 Key" }).click();
  await page.getByText("签发密钥").first().waitFor({ timeout: 10000 });
  await page.locator("#key-grant-type").waitFor({ timeout: 10000 });
  await page.locator("#key-grant-type").selectOption("personal");
  await page.locator("#key-user").selectOption("user-pg");
  if (await page.locator("#key-organization").count()) {
    await page.locator("#key-organization").selectOption("org-pg").catch(() => {});
  }
  await page.locator("#key-note").fill("带入 Playground 回归");
  await page.getByRole("button", { name: "预览变更" }).click();
  const applyButton = page.getByRole("button", { name: "确认并应用" });
  await applyButton.waitFor({ state: "visible", timeout: 20000 });
  // 计划返回前确认卡先渲染禁用按钮且不渲染二次验证框：等计划就绪（按钮可点或二次验证框出现）再填密码
  await page.waitForFunction(
    () => {
      const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("确认并应用"));
      return found && (!found.disabled || Boolean(document.querySelector("#action-confirm-password")));
    },
    null,
    { timeout: 20000 },
  );
  const reauth = page.locator("#action-confirm-password");
  if (await reauth.count()) await reauth.fill(TEST_PASSWORD);
  await page.waitForFunction(
    () => {
      const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("确认并应用"));
      return found && !found.disabled;
    },
    null,
    { timeout: 20000 },
  );
  await applyButton.click();
  const issuedCard = page.locator('[role="dialog"]').filter({ hasText: "密钥已签发" });
  await issuedCard.waitFor({ timeout: 30000 });
  const handoffSecret = (await issuedCard.locator(".break-all").innerText()).trim();
  SECRETS.push(handoffSecret);
  await issuedCard.locator("[data-testid=playground-handoff]").click();
  await page.waitForURL(/\/playground$/, { timeout: 15000 });
  await page.waitForFunction(
    (expected) => document.querySelector("[data-testid=playground-key]")?.value === expected,
    handoffSecret,
    { timeout: 15000 },
  );
  out.handoff = {
    landedOnPlayground: /\/playground$/.test(page.url()),
    carried: (await page.locator("[data-testid=playground-key]").inputValue()) === handoffSecret,
    urlHasSecret: page.url().includes(handoffSecret),
    storageHasSecret: await page.evaluate(
      (secret) => JSON.stringify({ ...localStorage, ...sessionStorage }).includes(secret),
      handoffSecret,
    ),
  };
  assert(out.handoff.landedOnPlayground && out.handoff.carried, "签发卡带入 Playground 失败：" + JSON.stringify(out.handoff));
  assert(!out.handoff.urlHasSecret && !out.handoff.storageHasSecret, "带入的密钥落进了 URL 或存储");

  // 7. 密钥零留存：存储、URL、页面文本片段都不带密钥
  const storage = await page.evaluate(() =>
    JSON.stringify({ local: { ...localStorage }, session: { ...sessionStorage }, href: location.href }),
  );
  out.zeroRetention = {
    storageHasKey: storage.includes(KEY),
    urlHasKey: page.url().includes(KEY),
  };

  // 8. 用量库与日志：事件已落库，日志与事件不含明文密钥/提示词
  const eventCount = Number(sql(USAGE_DB, "SELECT COUNT(*) FROM usage_events;"));
  const eventModels = sql(USAGE_DB, "SELECT DISTINCT model FROM usage_events ORDER BY model;");
  const eventDump = sql(USAGE_DB, "SELECT * FROM usage_events;");
  const adminLog = fs.existsSync(ADMIN_LOG) ? fs.readFileSync(ADMIN_LOG, "utf8") : "";
  const gwLog = fs.existsSync(GW_LOG) ? fs.readFileSync(GW_LOG, "utf8") : "";
  out.usage = {
    eventCount,
    eventModels,
    eventHasRequestId: eventCount > 0 && eventDump.includes(requestId),
    eventHasKey: eventDump.includes(KEY),
    eventHasPrompt: eventDump.includes(PROMPT),
    adminLogHasKey: adminLog.includes(KEY),
    gwLogHasKey: gwLog.includes(KEY),
  };


  // ── 9. 三协议非流式/流式矩阵、流式错误与浏览器直连协议形状 ──────────────────────
  const selectProtocol = async (label) => {
    await page.getByRole("combobox", { name: "协议" }).click();
    await page.getByRole("option", { name: label }).first().click();
  };
  const setStream = async (on) => {
    const box = page.locator("[data-testid=playground-stream]");
    if (on) await box.check();
    else await box.uncheck();
  };
  const clearThread = async () => {
    if (await page.locator("[data-testid=playground-clear]").count()) {
      await page.locator("[data-testid=playground-clear]").click();
    }
  };
  const waitReply = (text) =>
    page.waitForFunction(
      (expected) => (document.querySelector("[data-testid=playground-reply-text]")?.innerText ?? "").includes(expected),
      text,
      { timeout: 15000 },
    );
  const waitTokens = (input, output) =>
    page.waitForFunction(
      ({ input, output }) => {
        const text = document.querySelector("[data-testid=playground-tokens]")?.innerText ?? "";
        return text.includes("输入 " + input) && text.includes("输出 " + output);
      },
      { input, output },
      { timeout: 10000 },
    );
  const waitTraceEvent = (prefix = "playground") =>
    page.locator(`[data-testid=${prefix}-trace-event]`).waitFor({ timeout: 15000 });

  await page.locator("[data-testid=playground-key]").fill(KEY);
  await clearThread();
  await selectProtocol("Anthropic Messages");
  await setStream(false);
  await page.locator("[data-testid=playground-model]").fill("mock-ok");
  await page.locator("[data-testid=playground-prompt]").fill("矩阵-anthropic-非流式");
  await page.locator("[data-testid=playground-send]").click();
  await waitReply("非流式回复：矩阵-anthropic-非流式");
  await waitTokens(11, 7);
  await waitTraceEvent();
  const anthropicNonStreamUpstream = [...upstreamRequests].reverse().find((r) => r.url === "/anthropic/v1/messages");
  const anthropicNonStreamTrace = await page.locator("[data-testid=playground-trace-event]").innerText();
  out.matrix = {
    anthropicNonStream: {
      reply: await page.locator("[data-testid=playground-reply-text]").innerText(),
      tokens: await page.locator("[data-testid=playground-tokens]").innerText(),
      requestId: (await page.locator("[data-testid=playground-request-id]").innerText()).trim(),
      upstreamPath: anthropicNonStreamUpstream?.url,
      upstreamStream: anthropicNonStreamUpstream?.body?.stream,
      traceHasModel200: anthropicNonStreamTrace.includes("mock-ok") && anthropicNonStreamTrace.includes("200"),
    },
  };
  await shot("03-anthropic-nonstream");

  await clearThread();
  await selectProtocol("OpenAI Chat Completions");
  await setStream(true);
  await page.locator("[data-testid=playground-model]").fill("mock-ok");
  await page.locator("[data-testid=playground-prompt]").fill("矩阵-chat-流式");
  await page.locator("[data-testid=playground-send]").click();
  await waitReply("你好，流式回复");
  await waitTokens(12, 9);
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-reasoning]")?.innerText ?? "").includes("先想"),
    null,
    { timeout: 10000 },
  );
  await waitTraceEvent();
  const chatStreamUpstream = [...upstreamRequests].reverse().find((r) => r.url === "/openai/chat/completions");
  const chatStreamTrace = await page.locator("[data-testid=playground-trace-event]").innerText();
  out.matrix.chatStream = {
    reply: await page.locator("[data-testid=playground-reply-text]").innerText(),
    reasoning: await page.locator("[data-testid=playground-reasoning]").innerText(),
    tokens: await page.locator("[data-testid=playground-tokens]").innerText(),
    requestId: (await page.locator("[data-testid=playground-request-id]").innerText()).trim(),
    upstreamPath: chatStreamUpstream?.url,
    upstreamStream: chatStreamUpstream?.body?.stream,
    upstreamMessages: chatStreamUpstream?.body?.messages,
    traceHasModel200: chatStreamTrace.includes("mock-ok") && chatStreamTrace.includes("200"),
  };
  await shot("04-chat-stream");

  await clearThread();
  await selectProtocol("OpenAI Responses");
  await setStream(false);
  await page.locator("[data-testid=playground-model]").fill("mock-ok");
  await page.locator("[data-testid=playground-prompt]").fill("矩阵-responses-非流式");
  await page.locator("[data-testid=playground-send]").click();
  await waitReply("非流式回复：矩阵-responses-非流式");
  await waitTokens(11, 7);
  await waitTraceEvent();
  const responsesNonStreamUpstream = [...upstreamRequests].reverse().find((r) => r.url === "/responses/responses");
  const responsesNonStreamTrace = await page.locator("[data-testid=playground-trace-event]").innerText();
  out.matrix.responsesNonStream = {
    reply: await page.locator("[data-testid=playground-reply-text]").innerText(),
    tokens: await page.locator("[data-testid=playground-tokens]").innerText(),
    requestId: (await page.locator("[data-testid=playground-request-id]").innerText()).trim(),
    upstreamPath: responsesNonStreamUpstream?.url,
    upstreamStream: responsesNonStreamUpstream?.body?.stream,
    upstreamInput: responsesNonStreamUpstream?.body?.input,
    traceHasModel200: responsesNonStreamTrace.includes("mock-ok") && responsesNonStreamTrace.includes("200"),
  };
  await shot("05-responses-nonstream");

  // 三种协议的流式错误：解析器把流内错误事件转成页面错误，不能挂起或吞掉。
  const streamErrors = {};
  for (const [protocolLabel, expectedError, shotName] of [
    ["Anthropic Messages", "流式过载", "06-stream-error-anthropic"],
    ["OpenAI Chat Completions", "流式上游错误", "06-stream-error-chat"],
    ["OpenAI Responses", "流式失败", "06-stream-error-responses"],
  ]) {
    await clearThread();
    await selectProtocol(protocolLabel);
    await setStream(true);
    await page.locator("[data-testid=playground-model]").fill("mock-stream-error");
    await page.locator("[data-testid=playground-prompt]").fill("流式错误-" + protocolLabel);
    await page.locator("[data-testid=playground-send]").click();
    await page.waitForFunction(
      (expected) =>
        (document.querySelector("[data-testid=playground-error]")?.innerText ?? "").includes("流式错误：" + expected),
      expectedError,
      { timeout: 15000 },
    );
    await page.waitForFunction(() => !document.querySelector("[data-testid=playground-cancel]"), null, { timeout: 10000 });
    streamErrors[protocolLabel] = {
      error: await page.locator("[data-testid=playground-error]").innerText(),
      cancelGone: (await page.locator("[data-testid=playground-cancel]").count()) === 0,
    };
    await shot(shotName);
  }
  out.streamErrors = streamErrors;

  // 浏览器直连三协议的原始形状（非流式 + 流式），判断依据是浏览器 fetch 的响应。
  const PROBE_A = "原始形状-anthropic-" + crypto.randomBytes(3).toString("hex");
  const PROBE_C = "原始形状-chat-" + crypto.randomBytes(3).toString("hex");
  const PROBE_R = "原始形状-responses-" + crypto.randomBytes(3).toString("hex");
  const PROBE_CONV = "原始形状-conv-" + crypto.randomBytes(3).toString("hex");
  const rawAnthropicAuth = { "content-type": "application/json", "x-api-key": KEY, "anthropic-version": "2023-06-01" };
  const rawOpenaiAuth = { "content-type": "application/json", authorization: "Bearer " + KEY };
  const rawAnthropicNon = await browserFetch("/v1/messages", {
    headers: rawAnthropicAuth,
    body: { model: "mock-ok", max_tokens: 16, messages: [{ role: "user", content: PROBE_A }] },
  });
  const rawAnthropicStream = await browserFetch("/v1/messages", {
    headers: rawAnthropicAuth,
    body: { model: "mock-ok", max_tokens: 16, messages: [{ role: "user", content: PROBE_A }], stream: true },
  });
  const rawChatNon = await browserFetch("/v1/chat/completions", {
    headers: rawOpenaiAuth,
    body: { model: "mock-ok", messages: [{ role: "user", content: PROBE_C }] },
  });
  const rawChatStream = await browserFetch("/v1/chat/completions", {
    headers: rawOpenaiAuth,
    body: { model: "mock-ok", messages: [{ role: "user", content: PROBE_C }], stream: true },
  });
  const rawResponsesNon = await browserFetch("/v1/responses", {
    headers: rawOpenaiAuth,
    body: { model: "mock-ok", input: PROBE_R, max_output_tokens: 64 },
  });
  const rawResponsesStream = await browserFetch("/v1/responses", {
    headers: rawOpenaiAuth,
    body: { model: "mock-ok", input: PROBE_R, max_output_tokens: 64, stream: true },
  });
  const rawConvStream = await browserFetch("/v1/responses", {
    headers: rawOpenaiAuth,
    body: { model: "mock-conv", input: PROBE_CONV, max_output_tokens: 64, stream: true },
  });
  const sseEvents = (text) =>
    text
      .split("\n")
      .map((line) => line.trim())
      .filter((line) => line.startsWith("event:"))
      .map((line) => line.slice("event:".length).trim());
  const sseDataTypes = (text) => {
    const types = [];
    for (const line of text.split("\n")) {
      const trimmed = line.trim();
      if (!trimmed.startsWith("data:")) continue;
      const raw = trimmed.slice("data:".length).trim();
      if (!raw || raw === "[DONE]") continue;
      try {
        const parsed = JSON.parse(raw);
        if (typeof parsed.type === "string") types.push(parsed.type);
      } catch {}
    }
    return types;
  };
  out.protocolShapes = {
    anthropic: {
      nonStreamStatus: rawAnthropicNon.status,
      nonStreamType: rawAnthropicNon.json?.type,
      nonStreamContent: rawAnthropicNon.json?.content?.[0]?.text,
      nonStreamUsage: rawAnthropicNon.json?.usage,
      nonStreamRequestId: rawAnthropicNon.requestId,
      streamStatus: rawAnthropicStream.status,
      streamContentType: rawAnthropicStream.contentType,
      streamEvents: sseEvents(rawAnthropicStream.text),
    },
    chat: {
      nonStreamStatus: rawChatNon.status,
      nonStreamObject: rawChatNon.json?.object,
      nonStreamContent: rawChatNon.json?.choices?.[0]?.message?.content,
      nonStreamUsage: rawChatNon.json?.usage,
      nonStreamRequestId: rawChatNon.requestId,
      streamStatus: rawChatStream.status,
      streamContentType: rawChatStream.contentType,
      streamDone: rawChatStream.text.includes("data: [DONE]"),
      streamHasDelta: rawChatStream.text.includes('"delta"'),
    },
    responses: {
      nonStreamStatus: rawResponsesNon.status,
      nonStreamObject: rawResponsesNon.json?.object,
      nonStreamStatusField: rawResponsesNon.json?.status,
      nonStreamOutput: rawResponsesNon.json?.output?.[0]?.content?.[0]?.text,
      nonStreamUsage: rawResponsesNon.json?.usage,
      nonStreamRequestId: rawResponsesNon.requestId,
      streamStatus: rawResponsesStream.status,
      streamContentType: rawResponsesStream.contentType,
      streamEvents: sseEvents(rawResponsesStream.text),
      streamDataTypes: sseDataTypes(rawResponsesStream.text),
      streamDone: rawResponsesStream.text.includes("data: [DONE]"),
    },
    responsesViaChatUpstream: {
      status: rawConvStream.status,
      contentType: rawConvStream.contentType,
      eventNames: sseEvents(rawConvStream.text),
      dataTypes: sseDataTypes(rawConvStream.text),
      textContainsReply: rawConvStream.text.includes("你") && rawConvStream.text.includes("好"),
      done: rawConvStream.text.includes("data: [DONE]"),
      dependencyNote: "#294 未合入前转换路径事件名可能仍是短名；Playground 兼容解析保留",
    },
  };
  assert(out.protocolShapes.anthropic.nonStreamStatus === 200, "Anthropic 非流式原始请求失败");
  assert(out.protocolShapes.anthropic.nonStreamType === "message", "Anthropic 非流式响应不是 message");
  assert(out.protocolShapes.anthropic.nonStreamContent.includes("非流式回复：" + PROBE_A), "Anthropic 非流式正文不符");
  assert(out.protocolShapes.anthropic.streamEvents.includes("message_start"), "Anthropic 流式缺 message_start");
  assert(out.protocolShapes.anthropic.streamEvents.includes("content_block_delta"), "Anthropic 流式缺 content_block_delta");
  assert(out.protocolShapes.anthropic.streamEvents.includes("message_stop"), "Anthropic 流式缺 message_stop");
  assert(out.protocolShapes.chat.nonStreamStatus === 200, "Chat 非流式原始请求失败");
  assert(out.protocolShapes.chat.nonStreamObject === "chat.completion", "Chat 非流式对象不符");
  assert(out.protocolShapes.chat.nonStreamContent.includes("非流式回复：" + PROBE_C), "Chat 非流式正文不符");
  assert(out.protocolShapes.chat.streamDone, "Chat 流式缺 [DONE]");
  assert(out.protocolShapes.responses.nonStreamStatus === 200, "Responses 非流式原始请求失败");
  assert(out.protocolShapes.responses.nonStreamObject === "response", "Responses 非流式对象不符");
  assert(out.protocolShapes.responses.nonStreamStatusField === "completed", "Responses 非流式状态不符");
  assert(out.protocolShapes.responses.nonStreamOutput.includes("非流式回复：" + PROBE_R), "Responses 非流式正文不符");
  assert(out.protocolShapes.responses.streamDone, "Responses 流式缺 [DONE]");
  assert(
    out.protocolShapes.responses.streamEvents.length > 0 &&
      out.protocolShapes.responses.streamEvents.every((name) => name.startsWith("response.")),
    "原生 Responses 流式事件名应全部带 response. 前缀：" + JSON.stringify(out.protocolShapes.responses.streamEvents),
  );
  assert(out.protocolShapes.responses.streamDataTypes.every((name) => name.startsWith("response.")), "原生 Responses data.type 应带官方前缀");
  assert(out.protocolShapes.responsesViaChatUpstream.status === 200, "Responses 经 Chat 上游转换失败");
  assert(out.protocolShapes.responsesViaChatUpstream.done, "Responses 转换流缺 [DONE]");
  assert(out.protocolShapes.responsesViaChatUpstream.textContainsReply, "Responses 转换流正文缺失");

  // 转换路径在页面上的兼容解析：解析器仍能显示通过 Chat 上游转出的 Responses 短名事件。
  await clearThread();
  await selectProtocol("OpenAI Responses");
  await setStream(true);
  await page.locator("[data-testid=playground-model]").fill("mock-conv");
  await page.locator("[data-testid=playground-prompt]").fill("转换路径流式");
  await page.locator("[data-testid=playground-send]").click();
  await waitReply("你好，流式回复");
  await waitTokens(12, 9);
  out.responsesConversionUi = {
    reply: await page.locator("[data-testid=playground-reply-text]").innerText(),
    tokens: await page.locator("[data-testid=playground-tokens]").innerText(),
  };
  await shot("07-responses-conv-compat");


  // ── 10. 错误 / 吊销 / 不可见模型、模型可见性与必填校验 ──────────────────────────
  const rawPath = { messages: "/v1/messages", chat: "/v1/chat/completions", responses: "/v1/responses" };
  const rawAuthFor = (entry, key) =>
    entry === "messages"
      ? { "content-type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01" }
      : { "content-type": "application/json", authorization: "Bearer " + key };
  const rawBodyFor = (entry, model, prompt = "hi") =>
    entry === "messages"
      ? { model, max_tokens: 16, messages: [{ role: "user", content: prompt }] }
      : entry === "chat"
        ? { model, messages: [{ role: "user", content: prompt }] }
        : { model, input: prompt, max_output_tokens: 64 };
  const lastGwResponse = (pathname, method, status) => {
    const matches = pagesResponses.filter((r) => r.path === pathname && r.method === method && r.status === status);
    return matches[matches.length - 1] ?? null;
  };
  const assertCors = (pathname, method, status, label) => {
    const r = lastGwResponse(pathname, method, status);
    assert(r, `${label} 缺少浏览器响应记录`);
    assert(r.allowOrigin === BASE, `${label} 缺 CORS allow-origin：${JSON.stringify(r)}`);
    assert(r.exposeHeaders === "x-request-id", `${label} 未暴露 x-request-id：${JSON.stringify(r)}`);
    assert(r.requestId, `${label} 缺 x-request-id`);
  };
  const authErrorShape = (entry, res, expectedType) => {
    if (entry === "messages") {
      return (
        res.json?.type === "error" &&
        res.json?.error?.type === expectedType &&
        typeof res.json?.error?.message === "string" &&
        Object.keys(res.json.error).sort().join(",") === "message,type"
      );
    }
    return (
      res.json?.error?.type === expectedType &&
      typeof res.json?.error?.message === "string" &&
      res.json?.error?.param === null &&
      res.json?.error?.code === null
    );
  };
  const noInternalLeak = (text, secrets) =>
    secrets.every((secret) => !secret || !text.includes(secret)) &&
    ["unknown_key", "key_disabled", "key_hash", "gateway/src", "Backtrace"].every((marker) => !text.includes(marker));

  // 预检 OPTIONS 与 401/404 错误响应的 CORS 头（浏览器直连前提）。
  const preflightChecks = [];
  for (const pathname of ["/v1/messages", "/v1/chat/completions", "/v1/responses", "/v1/models"]) {
    const res = await fetch(GW_BASE + pathname, {
      method: "OPTIONS",
      headers: {
        origin: BASE,
        "access-control-request-method": "POST",
        "access-control-request-headers": "content-type, authorization, x-api-key, anthropic-version",
      },
    });
    preflightChecks.push({
      pathname,
      status: res.status,
      allowOrigin: res.headers.get("access-control-allow-origin"),
      allowMethods: res.headers.get("access-control-allow-methods"),
      allowHeaders: res.headers.get("access-control-allow-headers"),
      maxAge: res.headers.get("access-control-max-age"),
    });
  }
  for (const check of preflightChecks) {
    assert(check.status === 204, `预检 ${check.pathname} 应 204：${check.status}`);
    assert(check.allowOrigin === BASE, `预检 ${check.pathname} allow-origin 不符：${check.allowOrigin}`);
    assert((check.allowMethods ?? "").includes("POST"), `预检 ${check.pathname} 未允许 POST`);
    for (const name of ["content-type", "authorization", "x-api-key", "anthropic-version"]) {
      assert((check.allowHeaders ?? "").includes(name), `预检 ${check.pathname} 未允许 ${name}`);
    }
    assert(check.maxAge === "600", `预检 ${check.pathname} max-age 不符：${check.maxAge}`);
  }
  out.preflight = preflightChecks;

  const errorRaw = { invalid: {}, revoked: {} };
  for (const [label, key] of [
    ["invalid", BAD_KEY],
    ["revoked", KEY_REVOKED],
  ]) {
    for (const entry of ["messages", "chat", "responses"]) {
      const res = await browserFetch(rawPath[entry], {
        headers: rawAuthFor(entry, key),
        body: rawBodyFor(entry, "mock-ok"),
      });
      assert(res.status === 401, `${label} ${entry} 应 401，实际 ${res.status}：${res.text}`);
      assert(authErrorShape(entry, res, "authentication_error"), `${label} ${entry} 401 形状不符：${res.text}`);
      assert(res.json.error.message === "invalid gateway token", `${label} ${entry} 401 文案不符：${res.text}`);
      assert(res.requestId, `${label} ${entry} 401 缺可读的 x-request-id`);
      assert(noInternalLeak(res.text, [key, ...SECRETS]), `${label} ${entry} 401 泄露内部信息：${res.text}`);
      assertCors(rawPath[entry], "POST", 401, `${label} ${entry} 401`);
      errorRaw[label][entry] = {
        status: res.status,
        type: entry === "messages" ? `anthropic:${res.json.error.type}` : `openai:${res.json.error.type}`,
        message: res.json.error.message,
        requestId: res.requestId,
      };
    }
    for (const [shapeName, anthropicShape] of [
      ["openai", false],
      ["anthropic", true],
    ]) {
      const res = await browserFetch("/v1/models", {
        method: "GET",
        headers: anthropicShape
          ? { "x-api-key": key, "anthropic-version": "2023-06-01" }
          : { authorization: "Bearer " + key },
      });
      assert(res.status === 401, `${label} models-${shapeName} 应 401，实际 ${res.status}：${res.text}`);
      assert(authErrorShape(anthropicShape ? "messages" : "chat", res, "authentication_error"), `${label} models-${shapeName} 形状不符：${res.text}`);
      assert(res.requestId, `${label} models-${shapeName} 缺 x-request-id`);
      assert(noInternalLeak(res.text, [key, ...SECRETS]), `${label} models-${shapeName} 泄露内部信息：${res.text}`);
      assertCors("/v1/models", "GET", 401, `${label} models-${shapeName} 401`);
      errorRaw[label][`models-${shapeName}`] = {
        status: res.status,
        type: anthropicShape ? `anthropic:${res.json.error.type}` : `openai:${res.json.error.type}`,
        message: res.json.error.message,
        requestId: res.requestId,
      };
    }
  }
  out.errorRaw = errorRaw;

  // 页面显示无效/吊销密钥的 401 错误与被拒追踪，三协议一致。
  const ui401 = {};
  for (const [label, key, expectedReason, reasonLabel] of [
    ["invalid", BAD_KEY, "unknown_key", "密钥不存在或无效"],
    ["revoked", KEY_REVOKED, "key_disabled", "密钥已吊销或停用"],
  ]) {
    for (const protocolLabel of ["Anthropic Messages", "OpenAI Chat Completions", "OpenAI Responses"]) {
      await clearThread();
      await page.locator("[data-testid=playground-key]").fill(key);
      await selectProtocol(protocolLabel);
      await setStream(false);
      await page.locator("[data-testid=playground-model]").fill("mock-ok");
      await page.locator("[data-testid=playground-prompt]").fill("401-" + label + "-" + protocolLabel);
      await page.locator("[data-testid=playground-send]").click();
      await page.waitForFunction(
        () => (document.querySelector("[data-testid=playground-error]")?.innerText ?? "").includes("HTTP 401：invalid gateway token"),
        null,
        { timeout: 15000 },
      );
      await page.locator("[data-testid=playground-trace-rejected]").waitFor({ timeout: 15000 });
      const err = await page.locator("[data-testid=playground-error]").innerText();
      const reason = await page.locator("[data-testid=playground-trace-rejected-reason]").innerText();
      const rid = (await page.locator("[data-testid=playground-request-id]").innerText()).trim();
      assert(err.includes("HTTP 401：invalid gateway token"), `${label} ${protocolLabel} 错误文案：${err}`);
      assert(reason.includes(expectedReason) && reason.includes(reasonLabel), `${label} ${protocolLabel} 被拒原因：${reason}`);
      assert(rid.length > 0, `${label} ${protocolLabel} 页面缺请求标识`);
      ui401[label + "-" + protocolLabel] = { error: err, reason, requestId: rid };
      if (protocolLabel === "Anthropic Messages") await shot("11-401-" + label);
    }
  }
  out.ui401 = ui401;

  // 不可见/未发布/密钥不允许的模型：三协议 404 形状与页面错误。
  const invisibleRaw = {};
  for (const [label, key, model] of [
    ["unpublished", KEY, "mock-hidden"],
    ["org-only-other", KEY, "mock-selected"],
    ["key-not-allowed", KEY_LIMITED, "mock-slow"],
  ]) {
    for (const entry of ["messages", "chat", "responses"]) {
      const res = await browserFetch(rawPath[entry], {
        headers: rawAuthFor(entry, key),
        body: rawBodyFor(entry, model),
      });
      assert(res.status === 404, `${label} ${entry} 应 404，实际 ${res.status}：${res.text}`);
      assert(authErrorShape(entry, res, "not_found_error"), `${label} ${entry} 404 形状不符：${res.text}`);
      assert(res.json.error.message === "model not found", `${label} ${entry} 404 文案不符：${res.text}`);
      assert(res.requestId, `${label} ${entry} 404 缺 x-request-id`);
      assert(noInternalLeak(res.text, [...SECRETS, model, "org-other"]), `${label} ${entry} 404 泄露内部信息：${res.text}`);
      assertCors(rawPath[entry], "POST", 404, `${label} ${entry} 404`);
      invisibleRaw[label + "-" + entry] = {
        status: res.status,
        type: entry === "messages" ? `anthropic:${res.json.error.type}` : `openai:${res.json.error.type}`,
        message: res.json.error.message,
        requestId: res.requestId,
      };
    }
  }
  out.invisibleRaw = invisibleRaw;

  const ui404 = {};
  for (const protocolLabel of ["Anthropic Messages", "OpenAI Chat Completions", "OpenAI Responses"]) {
    await clearThread();
    await page.locator("[data-testid=playground-key]").fill(KEY);
    await selectProtocol(protocolLabel);
    await setStream(false);
    await page.locator("[data-testid=playground-model]").fill("mock-hidden");
    await page.locator("[data-testid=playground-prompt]").fill("404-" + protocolLabel);
    await page.locator("[data-testid=playground-send]").click();
    await page.waitForFunction(
      () => (document.querySelector("[data-testid=playground-error]")?.innerText ?? "").includes("HTTP 404：model not found"),
      null,
      { timeout: 15000 },
    );
    await waitTraceEvent();
    const err = await page.locator("[data-testid=playground-error]").innerText();
    const trace = await page.locator("[data-testid=playground-trace-event]").innerText();
    const rid = (await page.locator("[data-testid=playground-request-id]").innerText()).trim();
    assert(err.includes("HTTP 404：model not found"), `${protocolLabel} 404 文案：${err}`);
    assert(trace.includes("404"), `${protocolLabel} 404 追踪卡缺状态 404：${trace}`);
    assert(rid.length > 0, `${protocolLabel} 404 页面缺请求标识`);
    ui404[protocolLabel] = { error: err, requestId: rid, traceHas404: trace.includes("404") };
    if (protocolLabel === "Anthropic Messages") await shot("13-404-invisible");
  }
  out.ui404 = ui404;

  // 模型列表按密钥可见性返回（浏览器直连网关），OpenAI / Anthropic 两种形状一致。
  const keyHashValue = crypto.createHash("sha256").update(KEY).digest("hex");
  const modelsOpenAi = await browserFetch("/v1/models", {
    method: "GET",
    headers: { authorization: "Bearer " + KEY },
  });
  const modelsAnthropic = await browserFetch("/v1/models", {
    method: "GET",
    headers: { "x-api-key": KEY, "anthropic-version": "2023-06-01" },
  });
  const modelsLimitedOpenAi = await browserFetch("/v1/models", {
    method: "GET",
    headers: { authorization: "Bearer " + KEY_LIMITED },
  });
  const modelsLimitedAnthropic = await browserFetch("/v1/models", {
    method: "GET",
    headers: { "x-api-key": KEY_LIMITED, "anthropic-version": "2023-06-01" },
  });
  const idsOf = (res) => (Array.isArray(res.json?.data) ? res.json.data.map((item) => item.id) : []);
  const visibleAll = ["mock-ok", "mock-slow", "mock-fail", "mock-conv", "mock-stream-error"].sort();
  const idsOpenAi = idsOf(modelsOpenAi);
  const idsAnthropic = idsOf(modelsAnthropic);
  assert(modelsOpenAi.status === 200, `OpenAI 模型列表应 200：${modelsOpenAi.status}`);
  assert(
    JSON.stringify(idsOpenAi.slice().sort()) === JSON.stringify(visibleAll),
    "OpenAI 模型列表可见性不符：" + JSON.stringify(idsOpenAi),
  );
  assert(
    JSON.stringify(idsAnthropic.slice().sort()) === JSON.stringify(visibleAll),
    "Anthropic 模型列表可见性不符：" + JSON.stringify(idsAnthropic),
  );
  assert(!idsOpenAi.includes("mock-hidden") && !idsOpenAi.includes("mock-selected"), "不可见模型泄露到模型列表");
  assert(modelsOpenAi.json.object === "list", "OpenAI 模型列表 object 应为 list");
  assert(
    modelsAnthropic.json.has_more === false &&
      Array.isArray(modelsAnthropic.json.data) &&
      modelsAnthropic.json.data.every((item) => item.type === "model"),
    "Anthropic 模型列表形状不符",
  );
  assert(
    JSON.stringify(idsOf(modelsLimitedOpenAi)) === JSON.stringify(["mock-ok"]),
    "受限密钥模型列表不符：" + JSON.stringify(idsOf(modelsLimitedOpenAi)),
  );
  assert(
    JSON.stringify(idsOf(modelsLimitedAnthropic)) === JSON.stringify(["mock-ok"]),
    "受限密钥 Anthropic 模型列表不符：" + JSON.stringify(idsOf(modelsLimitedAnthropic)),
  );
  assertCors("/v1/models", "GET", 200, "models 200");
  out.modelVisibility = {
    all: { openai: idsOpenAi, anthropic: idsAnthropic },
    limited: { openai: idsOf(modelsLimitedOpenAi), anthropic: idsOf(modelsLimitedAnthropic) },
  };

  await clearThread();
  await page.locator("[data-testid=playground-key]").fill(KEY);
  const loadAllResp = page.waitForResponse(
    (r) => r.url() === GW_BASE + "/v1/models" && r.request().method() === "GET",
    { timeout: 15000 },
  );
  await page.locator("[data-testid=playground-load-models]").click();
  await loadAllResp;
  await page.waitForFunction(() => document.querySelectorAll("#playground-model-options option").length > 0, null, {
    timeout: 10000,
  });
  const optionsAll = await page.locator("#playground-model-options option").evaluateAll((els) => els.map((e) => e.value));
  assert(
    JSON.stringify(optionsAll.slice().sort()) === JSON.stringify(visibleAll),
    "UI 模型列表可见性不符：" + JSON.stringify(optionsAll),
  );
  await shot("01-models-visible");

  await page.locator("[data-testid=playground-key]").fill(KEY_LIMITED);
  const loadLimitedResp = page.waitForResponse(
    (r) => r.url() === GW_BASE + "/v1/models" && r.request().method() === "GET",
    { timeout: 15000 },
  );
  await page.locator("[data-testid=playground-load-models]").click();
  await loadLimitedResp;
  await page.waitForFunction(() => document.querySelectorAll("#playground-model-options option").length === 1, null, {
    timeout: 10000,
  });
  const optionsLimited = await page.locator("#playground-model-options option").evaluateAll((els) => els.map((e) => e.value));
  assert(JSON.stringify(optionsLimited) === JSON.stringify(["mock-ok"]), "UI 受限密钥模型列表不符：" + JSON.stringify(optionsLimited));

  await page.locator("[data-testid=playground-key]").fill(KEY_REVOKED);
  await page.locator("[data-testid=playground-load-models]").click();
  await page.locator("[data-testid=playground-models-error]").waitFor({ timeout: 15000 });
  const modelsRevokedError = await page.locator("[data-testid=playground-models-error]").innerText();
  assert(modelsRevokedError.includes("HTTP 401：invalid gateway token"), "吊销密钥拉模型错误文案：" + modelsRevokedError);
  out.modelListUi = {
    optionsAll: optionsAll.slice().sort(),
    optionsLimited,
    revokedError: modelsRevokedError,
  };

  // 发送前必填校验：缺密钥 / 模型 / 提示词 / 对比模型都给出明确提示。
  await clearThread();
  await page.locator("[data-testid=playground-key]").fill(KEY);
  await selectProtocol("Anthropic Messages");
  await setStream(false);
  await page.locator("[data-testid=playground-model]").fill("");
  await page.locator("[data-testid=playground-prompt]").fill("必填校验");
  await page.locator("[data-testid=playground-send]").click();
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-error]")?.innerText ?? "").includes("请填写模型名"),
    null,
    { timeout: 10000 },
  );
  const missingModel = await page.locator("[data-testid=playground-error]").innerText();
  await page.locator("[data-testid=playground-model]").fill("mock-ok");
  await page.locator("[data-testid=playground-key]").fill("");
  await page.locator("[data-testid=playground-send]").click();
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-error]")?.innerText ?? "").includes("请填写虚拟密钥"),
    null,
    { timeout: 10000 },
  );
  const missingKey = await page.locator("[data-testid=playground-error]").innerText();
  await page.locator("[data-testid=playground-key]").fill(KEY);
  await page.locator("[data-testid=playground-prompt]").fill("");
  await page.locator("[data-testid=playground-send]").click();
  await page.waitForFunction(
    () => (document.querySelector("[data-testid=playground-error]")?.innerText ?? "").includes("请填写提示词"),
    null,
    { timeout: 10000 },
  );
  const missingPrompt = await page.locator("[data-testid=playground-error]").innerText();
  await page.locator("[data-testid=playground-prompt]").fill("对比必填");
  await page.locator("[data-testid=playground-compare-toggle]").check();
  await page.locator("[data-testid=playground-compare-model]").fill("");
  await page.locator("[data-testid=playground-send]").click();
  await page.waitForFunction(
    () =>
      (document.querySelector("[data-testid=playground-error]")?.innerText ?? "").includes("请填写对比模式下的第二个模型名"),
    null,
    { timeout: 10000 },
  );
  const missingCompareModel = await page.locator("[data-testid=playground-error]").innerText();
  await page.locator("[data-testid=playground-compare-toggle]").uncheck();
  out.requiredValidation = { missingModel, missingKey, missingPrompt, missingCompareModel };

  // 预检只发送密钥 SHA-256 哈希；管理面接口请求体不得出现明文密钥。
  assert(preflightBodies.length > 0, "未捕获到管理员侧预检请求");
  assert(preflightBodies.some((body) => body.includes(keyHashValue)), "预检请求未携带密钥 SHA-256 哈希");
  for (const body of preflightBodies) {
    for (const secret of SECRETS) {
      assert(!body.includes(secret), "预检请求体出现明文密钥");
    }
  }
  assert(
    adminApiRawBodies.every(({ body }) => SECRETS.every((secret) => !body.includes(secret))),
    "管理面接口请求体出现明文密钥",
  );
  out.preflightHash = { preflightCount: preflightBodies.length, carriesKeyHash: true, adminApiNoPlaintext: true };


  // ── 11. 对比模式：一成功一错误，通道、请求标识与用量互不混淆 ────────────────────
  await clearThread();
  await page.locator("[data-testid=playground-key]").fill(KEY);
  await selectProtocol("Anthropic Messages");
  await setStream(false);
  await page.locator("[data-testid=playground-model]").fill("mock-ok");
  await page.locator("[data-testid=playground-compare-toggle]").check();
  await page.getByRole("combobox", { name: "对比协议" }).click();
  await page.getByRole("option", { name: "OpenAI Chat Completions" }).first().click();
  await page.locator("[data-testid=playground-compare-model]").fill("mock-fail");
  await page.locator("[data-testid=playground-prompt]").fill("对比错误同一问");
  await page.locator("[data-testid=playground-send]").click();
  await waitReply("非流式回复：对比错误同一问");
  await page.waitForFunction(
    () =>
      (document.querySelector("[data-testid=playground-b-error]")?.innerText ?? "").includes("HTTP 500") &&
      (document.querySelector("[data-testid=playground-b-error]")?.innerText ?? "").includes("假上游故意失败"),
    null,
    { timeout: 15000 },
  );
  await page.waitForFunction(
    () =>
      (document.querySelector("[data-testid=playground-request-id]")?.innerText ?? "").trim().length > 0 &&
      (document.querySelector("[data-testid=playground-b-request-id]")?.innerText ?? "").trim().length > 0,
    null,
    { timeout: 15000 },
  );
  await waitTraceEvent("playground");
  await waitTraceEvent("playground-b");
  const compareErrIdA = (await page.locator("[data-testid=playground-request-id]").innerText()).trim();
  const compareErrIdB = (await page.locator("[data-testid=playground-b-request-id]").innerText()).trim();
  const compareErrTraceA = await page.locator("[data-testid=playground-trace-event]").innerText();
  const compareErrTraceB = await page.locator("[data-testid=playground-b-trace-event]").innerText();
  const compareErrErrorB = await page.locator("[data-testid=playground-b-error]").innerText();
  const compareErrRequests = upstreamRequests.slice(-2);
  const compareErrDump = sql(USAGE_DB, "SELECT request_id, model, status_code FROM usage_events;");
  assert(compareErrIdA.length > 0 && compareErrIdB.length > 0 && compareErrIdA !== compareErrIdB, "对比错误场景请求标识混淆");
  assert(compareErrTraceA.includes("mock-ok") && compareErrTraceA.includes("200"), "对比通道 A 追踪不符：" + compareErrTraceA);
  assert(!compareErrTraceA.includes("mock-fail"), "对比通道 A 追踪混入通道 B 模型：" + compareErrTraceA);
  assert(compareErrTraceB.includes("mock-fail") && compareErrTraceB.includes("500"), "对比通道 B 追踪不符：" + compareErrTraceB);
  assert(!compareErrTraceB.includes("mock-ok"), "对比通道 B 追踪混入通道 A 模型：" + compareErrTraceB);
  assert(compareErrDump.includes(compareErrIdA) && compareErrDump.includes(compareErrIdB), "对比两条请求的用量事件未分别落库");
  assert(
    compareErrRequests.map((r) => r.url).sort().join(",") === "/anthropic/v1/messages,/openai/chat/completions" &&
      compareErrRequests.every((r) => lastUserText(r.body) === "对比错误同一问"),
    "对比错误场景上游请求不符：" + JSON.stringify(compareErrRequests.map((r) => [r.url, lastUserText(r.body)])),
  );
  out.compareError = {
    replyA: await page.locator("[data-testid=playground-reply-text]").innerText(),
    errorB: compareErrErrorB,
    idA: compareErrIdA,
    idB: compareErrIdB,
    idsDistinct: compareErrIdA !== compareErrIdB,
    traceA: compareErrTraceA,
    traceB: compareErrTraceB,
    paths: compareErrRequests.map((r) => r.url).sort(),
  };
  await shot("10-compare-error");
  await page.locator("[data-testid=playground-compare-toggle]").uncheck();

  // ── 12. 密钥零落存、浏览器直连证据、刷新/关闭不保留 ──────────────────────────────
  await clearThread();
  await page.locator("[data-testid=playground-key]").fill(KEY);
  await page.locator("[data-testid=playground-model]").fill("mock-ok");
  await page.locator("[data-testid=playground-prompt]").fill("零落存探针");
  const zeroPage = await page.evaluate(async (secrets) => {
    const dump = JSON.stringify({
      local: { ...localStorage },
      session: { ...sessionStorage },
      cookie: document.cookie,
      href: location.href,
      title: document.title,
      body: document.body.innerText,
      resources: performance.getEntriesByType("resource").map((e) => e.name),
    });
    let indexedDbNames = [];
    try {
      indexedDbNames = indexedDB.databases ? (await indexedDB.databases()).map((db) => db.name ?? "") : [];
    } catch {}
    return {
      leakedSecrets: secrets.filter((secret) => secret && dump.includes(secret)),
      localStorageKeys: Object.keys(localStorage),
      sessionStorageKeys: Object.keys(sessionStorage),
      cookie: document.cookie,
      href: location.href,
      indexedDbNames,
    };
  }, SECRETS);
  const consoleLeaks = consoleMessages.filter((m) => SECRETS.some((secret) => secret && m.text.includes(secret)));
  const adminApiUrls = networkRequests.filter((r) => r.url.startsWith(BASE + "/api/")).map((r) => r.url);
  const adminModelProxyHits = adminApiUrls.filter((url) => /\/(v1\/)?(messages|chat\/completions|responses)(\?|$)/.test(new URL(url).pathname));
  assert(zeroPage.leakedSecrets.length === 0, "页面存储/URL/Cookie/正文/资源出现密钥：" + JSON.stringify(zeroPage.leakedSecrets));
  assert(consoleLeaks.length === 0, "控制台日志出现密钥：" + JSON.stringify(consoleLeaks));
  assert(adminModelProxyHits.length === 0, "模型请求不应经过管理面代理：" + JSON.stringify(adminModelProxyHits));

  const gwModelPosts = pagesResponses.filter(
    (r) => r.method === "POST" && ["/v1/messages", "/v1/chat/completions", "/v1/responses"].includes(r.path),
  );
  for (const pathname of ["/v1/messages", "/v1/chat/completions", "/v1/responses"]) {
    const hits = gwModelPosts.filter((r) => r.path === pathname);
    assert(hits.length > 0, "浏览器没有直连网关 " + pathname);
    assert(
      hits.every((r) => r.allowOrigin === BASE && r.exposeHeaders === "x-request-id"),
      "网关响应缺 CORS 允许头或未暴露 x-request-id：" + JSON.stringify(hits.find((r) => r.allowOrigin !== BASE || r.exposeHeaders !== "x-request-id")),
    );
    assert(hits.some((r) => r.requestId), "网关响应缺 x-request-id：" + pathname);
  }
  assert(
    gwModelPosts.every((r) => r.allowOrigin === BASE),
    "存在不带 CORS 允许头的模型响应",
  );
  const directPosts = networkRequests.filter(
    (r) => r.method === "POST" && r.url.startsWith(GW_BASE) && ["/v1/messages", "/v1/chat/completions", "/v1/responses"].includes(new URL(r.url).pathname),
  );
  assert(
    directPosts.length > 0 && directPosts.every((r) => r.hasAuth),
    "浏览器直连网关请求未携带鉴权头（或未发往网关）",
  );
  const directProbePrompts = {
    anthropic: directPosts.some((r) => r.url.endsWith("/v1/messages") && r.postData.includes(PROBE_A)),
    chat: directPosts.some((r) => r.url.endsWith("/v1/chat/completions") && r.postData.includes(PROBE_C)),
    responses: directPosts.some((r) => r.url.endsWith("/v1/responses") && r.postData.includes(PROBE_R)),
  };
  assert(directProbePrompts.anthropic && directProbePrompts.chat && directProbePrompts.responses, "三协议模型请求未由浏览器直连网关：" + JSON.stringify(directProbePrompts));
  out.directConnection = {
    origin: BASE,
    gateway: GW_BASE,
    adminModelProxyHits,
    gatewayPosts: {
      messages: gwModelPosts.filter((r) => r.path === "/v1/messages").length,
      chat: gwModelPosts.filter((r) => r.path === "/v1/chat/completions").length,
      responses: gwModelPosts.filter((r) => r.path === "/v1/responses").length,
    },
    directProbePrompts,
    corsOnPosts: true,
    preflightCount: preflightChecks.length,
  };
  out.consoleLeaks = consoleLeaks.length;

  // 管理库、密钥库、登记库、用量库与日志都不含明文密钥（只允许密钥哈希）。
  const fileContainsAnySecret = (file) => {
    if (!fs.existsSync(file)) return [];
    const data = fs.readFileSync(file).toString("latin1");
    return SECRETS.filter((secret) => secret && data.includes(secret));
  };
  const adminLogAll = fs.existsSync(ADMIN_LOG) ? fs.readFileSync(ADMIN_LOG, "utf8") : "";
  const gwLogAll = fs.existsSync(GW_LOG) ? fs.readFileSync(GW_LOG, "utf8") : "";
  const dbLeaks = {
    adminDb: fileContainsAnySecret(ADMIN_DB),
    keysDb: fileContainsAnySecret(KEYS_DB),
    registryDb: fileContainsAnySecret(REGISTRY_DB),
    usageDb: fileContainsAnySecret(USAGE_DB),
  };
  const logLeaks = {
    adminLog: SECRETS.filter((secret) => secret && adminLogAll.includes(secret)),
    gatewayLog: SECRETS.filter((secret) => secret && gwLogAll.includes(secret)),
  };
  assert(Object.values(dbLeaks).every((list) => list.length === 0), "数据库文件出现明文密钥：" + JSON.stringify(dbLeaks));
  assert(Object.values(logLeaks).every((list) => list.length === 0), "日志出现明文密钥：" + JSON.stringify(logLeaks));
  out.zeroRetention = {
    ...out.zeroRetention,
    leakedSecrets: zeroPage.leakedSecrets,
    consoleLeaks: consoleLeaks.length,
    dbLeaks,
    logLeaks,
    indexedDbNames: zeroPage.indexedDbNames,
    localStorageKeys: zeroPage.localStorageKeys,
    sessionStorageKeys: zeroPage.sessionStorageKeys,
    preflightBodiesNoPlaintext: true,
  };
  out.usage = {
    ...out.usage,
    eventDumpHasAnySecret: SECRETS.some((secret) => secret && eventDump.includes(secret)),
  };
  assert(!out.usage.eventDumpHasAnySecret, "用量事件出现明文密钥");

  // 刷新后不保留密钥；关闭页面后在同一浏览器上下文新开页面也不保留。
  await page.reload({ waitUntil: "networkidle" });
  await page.locator("h1", { hasText: "Playground" }).waitFor({ timeout: 15000 });
  const afterReload = await page.evaluate(async (secrets) => {
    const dump = JSON.stringify({
      local: { ...localStorage },
      session: { ...sessionStorage },
      cookie: document.cookie,
      href: location.href,
      body: document.body.innerText,
    });
    let indexedDbNames = [];
    try {
      indexedDbNames = indexedDB.databases ? (await indexedDB.databases()).map((db) => db.name ?? "") : [];
    } catch {}
    return { leakedSecrets: secrets.filter((secret) => secret && dump.includes(secret)), indexedDbNames };
  }, SECRETS);
  const keyAfterReload = await page.locator("[data-testid=playground-key]").inputValue();
  const promptAfterReload = await page.locator("[data-testid=playground-prompt]").inputValue();
  assert(keyAfterReload === "", "刷新后虚拟密钥输入框仍保留：" + keyAfterReload.length);
  assert(promptAfterReload === "", "刷新后提示词仍保留");
  assert(afterReload.leakedSecrets.length === 0, "刷新后存储/URL/Cookie/正文出现密钥：" + JSON.stringify(afterReload.leakedSecrets));
  await shot("14-zero-retention-after-reload");

  await page.close();
  page = await context.newPage();
  startConsole(page);
  await page.goto(BASE + "/playground", { waitUntil: "networkidle" });
  await page.locator("h1", { hasText: "Playground" }).waitFor({ timeout: 15000 });
  const keyAfterReopen = await page.locator("[data-testid=playground-key]").inputValue();
  const afterReopen = await page.evaluate(async (secrets) => {
    const dump = JSON.stringify({
      local: { ...localStorage },
      session: { ...sessionStorage },
      cookie: document.cookie,
      href: location.href,
      body: document.body.innerText,
    });
    let indexedDbNames = [];
    try {
      indexedDbNames = indexedDB.databases ? (await indexedDB.databases()).map((db) => db.name ?? "") : [];
    } catch {}
    return { leakedSecrets: secrets.filter((secret) => secret && dump.includes(secret)), indexedDbNames };
  }, SECRETS);
  assert(keyAfterReopen === "", "关闭重开后虚拟密钥输入框仍保留");
  assert(afterReopen.leakedSecrets.length === 0, "关闭重开后存储/URL/Cookie/正文出现密钥：" + JSON.stringify(afterReopen.leakedSecrets));
  out.reloadCloseRetention = {
    keyAfterReload,
    promptAfterReload,
    reloadLeaks: afterReload.leakedSecrets,
    keyAfterReopen,
    reopenLeaks: afterReopen.leakedSecrets,
  };

  out.extendedChecksPassed = true;
  if (EVIDENCE_DIR) out.evidenceFile = path.join(EVIDENCE_DIR, "playground-evidence.json");

  out.noConsoleErrors = consoleErrors.length === 0;
  out.consoleErrors = consoleErrors;
  out.ok =
    out.nav.hasPlayground && out.gatewayUrl === GW_BASE && out.models.status === 200 &&
    out.layout.userPromptShown && out.layout.hasInspectorTabs && out.layout.hasThinkingSelector &&
    out.anthropicStream.reply.includes("你好，流式回复") &&
    out.anthropicStream.requestId.length > 0 &&
    out.anthropicStream.traceShowsModel && out.anthropicStream.traceShowsStatus200 &&
    out.anthropicStream.costEstimated &&
    out.anthropicStream.thinkingSent &&
    out.chatNonStream.reply.includes("非流式回复：聊天非流式") &&
    out.chatNonStream.upstreamPath === "/openai/chat/completions" &&
    out.chatNonStream.thinkingOffSent &&
    out.responsesStream.reply.includes("你好，流式回复") &&
    out.responsesStream.reasoning.includes("先想") &&
    out.responsesStream.upstreamPath === "/responses/responses" &&
    out.responsesStream.thinkingHighSent &&
    out.httpError.hasStatus && out.httpError.text.includes("假上游故意失败") &&
    out.cancel.error.includes("已取消") && out.cancel.cancelButtonGone &&
    out.snippets.hasPlaceholder && out.snippets.noRealKey &&
    out.multiTurn.historySent && out.multiTurn.turnCount === 2 &&
    out.compare.paths.join(",") === "/anthropic/v1/messages,/openai/chat/completions" &&
    out.compare.bothGotPrompt && out.compare.preflight !== null && out.compare.replyB.includes("非流式回复：对比同一问") &&
    out.compare.traceB.length > 0 &&
    out.compare.preflight.routeA.includes("mock-ok") &&
    out.compare.preflight.routeB.includes("mock-ok") &&
    out.compare.preflight.key.includes("key-pg") &&
    out.compare.preflight.quota.includes("key/key-pg") &&
    out.rejected.has401 && out.rejected.reason.includes("unknown_key") && out.rejected.traceCostHidden &&
    out.handoff.landedOnPlayground && out.handoff.carried &&
    !out.handoff.urlHasSecret && !out.handoff.storageHasSecret &&
    !out.zeroRetention.storageHasKey && !out.zeroRetention.urlHasKey &&
    out.usage.eventCount > 0 && out.usage.eventHasRequestId && !out.usage.eventHasKey && !out.usage.eventHasPrompt &&
    !out.usage.adminLogHasKey && !out.usage.gwLogHasKey &&
    out.compare.idsDistinct &&
    out.extendedChecksPassed &&
    out.noConsoleErrors;
} catch (e) {
  out.ok = false;
  out.failure = String(e).slice(0, 800);
  if (page) {
    try {
      out.debugUrl = page.url();
      out.debugText = (await page.evaluate(() => document.body.innerText)).slice(0, 800);
    } catch {}
  }
  const adminLog = fs.existsSync(ADMIN_LOG) ? fs.readFileSync(ADMIN_LOG, "utf8") : "";
  const gwLog = fs.existsSync(GW_LOG) ? fs.readFileSync(GW_LOG, "utf8") : "";
  out.logTail = (adminLog + "\n" + gwLog).slice(-1500);
} finally {
  await browser.close();
  for (const child of children) {
    try {
      child.kill("SIGTERM");
    } catch {}
  }
  upstreamServer.close();
  try {
    fs.rmSync(WORK, { recursive: true, force: true });
    out.cleaned = true;
  } catch {
    out.cleaned = false;
  }
  if (EVIDENCE_DIR) {
    const safeOut = redactJson(out);
    const safeEvidence = redactJson({
      ...evidence,
      console: consoleMessages,
      preflightBodies: preflightBodies.map((b) => redactText(b)),
    });
    fs.writeFileSync(
      path.join(EVIDENCE_DIR, "playground-evidence.json"),
      JSON.stringify({ out: safeOut, evidence: safeEvidence }, null, 2),
    );
  }
}
console.log(JSON.stringify(redactJson(out), null, 2));
process.exit(out.ok ? 0 : 1);
