// Playground 浏览器直连网关端到端回归：真实 uvicorn + 真实网关 + 本地假上游 + 临时库 + Playwright。
// 覆盖：系统配置带入网关地址、浏览器 CORS 直连拉 /v1/models、三种协议发送（流式/非流式）、
// 取消流式、HTTP 错误文案、按 x-request-id 查用量追踪卡、密钥不落存储与日志。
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
const UPSTREAM_KEY = "sk-upstream-placeholder-" + crypto.randomBytes(6).toString("hex");
const GATEWAY_ADMIN = "gw-playground-" + crypto.randomBytes(8).toString("hex");
const PROMPT = "回归提示词-" + crypto.randomBytes(4).toString("hex");
const children = [];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const sql = (file, statement) => execFileSync("sqlite3", [file, statement]).toString().trim();
process.env.ADMIN_DB = ADMIN_DB;
const out = {};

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
    if (req.method !== "POST" || model === "mock-fail") {
      res.writeHead(model === "mock-fail" ? 500 : 404, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: { type: "upstream_error", message: "假上游故意失败" } }));
      return;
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
  sql(KEYS_DB, "INSERT INTO organizations (id, tenant_id, kind, enabled, name) VALUES ('org-pg', 't1', 'internal', 1, 'Playground 团队');");
  sql(KEYS_DB, "INSERT INTO users (id, tenant_id, kind, login_name, display_name, enabled, status) VALUES ('user-pg', 't1', 'internal', 'user-pg', 'Playground 用户', 1, 'active');");
  sql(KEYS_DB, "INSERT INTO organization_memberships (user_id, organization_id, user_role, enabled) VALUES ('user-pg', 'org-pg', 'org_member', 1);");
  sql(KEYS_DB, "INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, user_id, organization_id, is_service_account) VALUES ('key-pg', 't1', '" + keyHash + "', 1, 'user-pg', 'org-pg', 0);");
  sql(REGISTRY_DB, "INSERT INTO providers (id, name, credential_ref, enabled, type) VALUES ('mock', 'Mock', 'DEEPSEEK_API_KEY', 1, 'deepseek');");
  sql(REGISTRY_DB, "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, max_tokens) VALUES ('key', 'key-pg', 'month', 100, 100000);");
  for (const [id, modelName, nativeFormat, baseUrl] of [
    ["mock-ok-anthropic", "mock-ok", "anthropic_messages", UPSTREAM_BASE + "/anthropic"],
    ["mock-ok-chat", "mock-ok", "openai_chat", UPSTREAM_BASE + "/openai"],
    ["mock-ok-responses", "mock-ok", "openai_responses", UPSTREAM_BASE + "/responses"],
    ["mock-slow-anthropic", "mock-slow", "anthropic_messages", UPSTREAM_BASE + "/anthropic"],
    ["mock-fail-responses", "mock-fail", "openai_responses", UPSTREAM_BASE + "/responses"],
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
  page.on("console", (m) => {
    if (m.type() === "error" && !m.text().includes("401") && !m.text().includes("500")) consoleErrors.push(m.text());
  });
  page.on("pageerror", (e) => consoleErrors.push(String(e)));
  page.on("response", (r) => {
    if (r.url().startsWith(GW_BASE) || r.url().startsWith(BASE + "/api/usage/events/by-request/")) {
      pagesResponses.push({ url: r.url(), status: r.status() });
    }
  });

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
    () => (document.querySelector("[data-testid=playground-b-request-id]")?.innerText ?? "").trim().length > 0,
    null,
    { timeout: 15000 },
  );
  const compareRequests = upstreamRequests.slice(-2);
  out.compare = {
    paths: compareRequests.map((r) => r.url).sort(),
    bothGotPrompt: compareRequests.every((r) => lastUserText(r.body) === "对比同一问"),
    replyA: await page.locator("[data-testid=playground-reply-text]").innerText(),
    replyB: await page.locator("[data-testid=playground-b-reply-text]").innerText(),
    traceB: (await page.locator("[data-testid=playground-b-request-id]").innerText()).trim(),
    preflight: {
      routeA: preflightRoute,
      routeB: preflightRouteB,
      key: preflightKey,
      quota: preflightQuota,
    },
  };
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
  const BAD_KEY = "sk-playground-invalid-" + crypto.randomBytes(8).toString("hex");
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
}
console.log(JSON.stringify(out, null, 2));
process.exit(out.ok ? 0 : 1);
