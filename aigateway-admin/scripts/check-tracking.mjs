// 管理面上游动态跟踪（V1.2 WP5A/5B）端到端回归：真实 uvicorn + 临时管理库/登记库 + 本地假官网/假网关模板/假模型 + Playwright。
// 覆盖：模板来源同步与用户覆盖保护、自定义来源、跟踪范围显式开关、手动触发单飞运行、首次基线不生成提案、
// 内容不变不存快照不调用模型、内容变化保存快照并分析生成提案、同逻辑键合并、模型不可用时规则回退、
// 连续三次失败与解析失败告警事件、/tracking 页面运行记录/单源结果/失败原因/提案详情、
// 提案编辑、错配拒绝、按提案预填价格表单并二次认证确认生效、版本落库、页面驳回、概览卡片与空状态、
// 忽略提案、写入失败恢复待处理状态、模型类提案页面预填接入点表单并确认生效（网关二进制写登记库与重载）、零敏感明文泄露。
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { chromium } from "./browser-runtime.mjs";
import { allocatePort, createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
import { confirmTokenInPage } from "./confirm-helper.mjs";
import { nowAnchor, utcSeconds, HOUR_MS, DAY_MS } from "./test-resources.mjs";

validateBaseEnv();

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const GW = path.resolve(process.env.AGW_GATEWAY_ROOT ?? path.join(ROOT, ".."), "gateway");
const BIN = process.env.AGW_GATEWAY_BIN ?? path.join(GW, "target", "debug", "ai-gateway-passthrough");
const WORK = createTempDir("agw-tracking-");
const ADMIN_DB = path.join(WORK, "admin.db");
const REGISTRY_DB = path.join(WORK, "reg.db");
const USAGE_DB = path.join(WORK, "usage.db");
const LOG_FILE = path.join(WORK, "admin.log");
const PORT = await allocatePort();
const BASE = "http://127.0.0.1:" + PORT;
const GATEWAY_ADMIN = "gw-track-" + crypto.randomBytes(8).toString("hex");
const LLM_KEY = "sk-track-regress-" + crypto.randomBytes(8).toString("hex");
process.env.ADMIN_DB = ADMIN_DB;
const secrets = [TEST_PASSWORD, GATEWAY_ADMIN, LLM_KEY];
const children = [];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const sql = (file, statement) => execFileSync("sqlite3", [file, statement]).toString().trim();
const logFd = fs.openSync(LOG_FILE, "a");
const out = {};
// 相对当前时刻生成提案生效时间与观察时间夹具，不硬编码绝对日期。
const ANCHOR = nowAnchor();
const PROPOSAL_AT = utcSeconds(ANCHOR - HOUR_MS);
const MISMATCH_AT = utcSeconds(ANCHOR - 2 * HOUR_MS);
const FAIL_AT = utcSeconds(ANCHOR - 2 * HOUR_MS);
const CONFLICT_AT = utcSeconds(ANCHOR + 30 * DAY_MS);
const OBSERVED_AT = utcSeconds(ANCHOR - 1 * DAY_MS);

function assert(cond, msg) {
  if (!cond) throw new Error("断言失败：" + msg);
}

const siteState = {
  pricing: "<html><head><title>DeepSeek 定价</title></head><body><table><tr><th>模型</th><th>输入</th></tr><tr><td>deepseek-v4</td><td>$0.30</td></tr></table></body></html>",
  custom: "<html><head><title>自定义页面</title></head><body><p>产品说明 v1</p></body></html>",
  models: "<html><head><title>DeepSeek 模型</title></head><body><p>deepseek-v4</p></body></html>",
  mode: "html",
  hits: [],
};
const siteServer = http.createServer((req, res) => {
  siteState.hits.push(req.url);
  if (req.url === "/pricing") {
    if (siteState.mode === "error") {
      res.writeHead(500, { "Content-Type": "text/plain; charset=utf-8" });
      res.end("upstream failure");
      return;
    }
    if (siteState.mode === "binary") {
      res.writeHead(200, { "Content-Type": "image/png" });
      res.end(Buffer.from([0x89, 0x50, 0x4e, 0x47]));
      return;
    }
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(siteState.pricing);
    return;
  }
  if (req.url === "/custom") {
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(siteState.custom);
    return;
  }
  if (req.url === "/models") {
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(siteState.models);
    return;
  }
  res.writeHead(404, { "Content-Type": "text/plain" });
  res.end("not found");
});
await new Promise((resolve) => siteServer.listen(0, "127.0.0.1", resolve));
const SITE_BASE = "http://127.0.0.1:" + siteServer.address().port;

const gatewayState = {
  reloads: 0,
  presets: [
    {
      preset_id: "deepseek",
      name: "DeepSeek",
      data_sources: [
        {
          source_id: "price", kind: "price", url: SITE_BASE + "/pricing",
          label: "DeepSeek 定价", extract_hint: "提取模型单价", enabled_by_default: true,
        },
        {
          source_id: "models", kind: "model", url: SITE_BASE + "/models",
          label: "DeepSeek 模型", enabled_by_default: false,
        },
      ],
    },
  ],
};
const gatewayServer = http.createServer((req, res) => {
  if (req.method === "GET" && req.url === "/admin/presets") {
    if (req.headers.authorization !== "Bearer " + GATEWAY_ADMIN) {
      res.writeHead(401, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "unauthorized" }));
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ presets: gatewayState.presets }));
    return;
  }
  if (req.method === "POST" && req.url === "/admin/reload") {
    if (req.headers.authorization !== "Bearer " + GATEWAY_ADMIN) {
      res.writeHead(401, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "unauthorized" }));
      return;
    }
    gatewayState.reloads += 1;
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: true, reloaded: true }));
    return;
  }
  res.writeHead(404, { "Content-Type": "application/json" });
  res.end(JSON.stringify({ error: "not_found" }));
});
await new Promise((resolve) => gatewayServer.listen(0, "127.0.0.1", resolve));
const GATEWAY_BASE = "http://127.0.0.1:" + gatewayServer.address().port;

const llmState = { mode: "valid", summary: "输入单价从 0.30 调整到 0.25 美元。", calls: [] };
function llmFinding() {
  return {
    change_type: "price",
    change_level: "warning",
    title: "DeepSeek 输入价格变化",
    logical_key_hint: "deepseek-v4",
    summary: llmState.summary,
    proposed_fields: { id: "deepseek-v4", input_price_micros: 250000 },
    effective_from: PROPOSAL_AT,
    effective_to: null,
    evidence: [{ excerpt: "deepseek-v4 $0.30 -> $0.25", url: SITE_BASE + "/pricing", source_id: "price" }],
    confidence: 0.9,
    requires_review: false,
  };
}
function llmModelFinding() {
  return {
    change_type: "model",
    change_level: "info",
    title: "DeepSeek 新模型 deepseek-v5",
    logical_key_hint: "deepseek-v5",
    summary: "官网发布新模型 deepseek-v5。",
    proposed_fields: {
      id: "deepseek-v5-openai",
      provider_id: "deepseek",
      model_name: "deepseek-v5",
      native_format: "openai_chat",
      upstream_model: "deepseek-v5",
      base_url: "https://api.deepseek.com",
      model_kind: "chat",
      priority: 100,
      enabled: true,
    },
    effective_from: null,
    effective_to: null,
    evidence: [{ excerpt: "deepseek-v5 正式发布", url: SITE_BASE + "/models", source_id: "models" }],
    confidence: 0.88,
    requires_review: false,
  };
}
const llmServer = http.createServer((req, res) => {
  if (req.method !== "POST" || req.url !== "/chat/completions") {
    res.writeHead(404, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ error: "not_found" }));
    return;
  }
  let raw = "";
  req.on("data", (chunk) => { raw += chunk; });
  req.on("end", () => {
    llmState.calls.push({
      url: req.url,
      auth: req.headers.authorization || "",
      body: raw,
    });
    if (llmState.mode === "error") {
      res.writeHead(500, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: "llm_down" }));
      return;
    }
    if (llmState.mode === "invalid") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ choices: [{ message: { content: "not-json" } }] }));
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    const finding = llmState.mode === "model" ? llmModelFinding() : llmFinding();
    res.end(JSON.stringify({
      choices: [{ message: { content: JSON.stringify({ findings: [finding] }) } }],
      usage: { total_tokens: 42 },
    }));
  });
});
await new Promise((resolve) => llmServer.listen(0, "127.0.0.1", resolve));
const LLM_BASE = "http://127.0.0.1:" + llmServer.address().port;

fs.writeFileSync(REGISTRY_DB, "");
const migrated = spawnSync(BIN, ["admin", "migrate", "--registry", REGISTRY_DB], { encoding: "utf8" });
assert(migrated.status === 0, "登记库迁移失败：" + (migrated.stderr || migrated.stdout || "").slice(0, 300));
fs.writeFileSync(USAGE_DB, "");
const migratedUsage = spawnSync(BIN, ["admin", "migrate", "--usage", USAGE_DB], { encoding: "utf8" });
assert(migratedUsage.status === 0, "用量库迁移失败：" + (migratedUsage.stderr || migratedUsage.stdout || "").slice(0, 300));
assert(sql(USAGE_DB, "SELECT name FROM sqlite_master WHERE type='table' AND name='usage_daily';") === "usage_daily", "用量库缺 usage_daily 表");
sql(
  REGISTRY_DB,
  "INSERT INTO providers (id, name, credential_ref, enabled, type) VALUES ('deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'deepseek');" +
    "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('e1','deepseek','deepseek-v4','openai_chat','deepseek-v4','https://api.deepseek.com','chat',100,1);" +
    "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('e2','deepseek','deepseek-v4-disabled','openai_chat','deepseek-v4-disabled','https://api.deepseek.com','chat',90,0);"
);

const adminServer = spawn(path.join(ROOT, ".venv/bin/python"), ["-m", "uvicorn", "server.main:app", "--port", String(PORT)], {
  cwd: ROOT,
  stdio: ["ignore", logFd, logFd],
  env: {
    ...process.env,
    ADMIN_DB,
    GATEWAY_ADMIN_TOKEN: GATEWAY_ADMIN,
    GATEWAY_BASE_URL: GATEWAY_BASE,
    GATEWAY_BIN: BIN,
    GATEWAY_REGISTRY_SQLITE_PATH: REGISTRY_DB,
    GATEWAY_KEYS_SQLITE_PATH: "",
    GATEWAY_USAGE_SQLITE_PATH: USAGE_DB,
    CHAT_LLM_BASE_URL: LLM_BASE,
    CHAT_LLM_MODEL: "fake-tracking-model",
    CHAT_LLM_API_KEY: LLM_KEY,
    CHAT_LLM_STREAM: "",
    TRACKING_ALLOW_LOOPBACK: "1",
    TRACKING_ENABLED: "",
    NO_PROXY: "127.0.0.1,localhost",
    no_proxy: "127.0.0.1,localhost",
  },
});
children.push(adminServer);

async function waitHealth() {
  for (let i = 0; i < 100; i++) {
    try {
      const res = await fetch(BASE + "/api/health");
      if (res.ok) {
        const body = await res.json();
        if (body.admin_db_ready === true) return body;
      }
    } catch {}
    await sleep(200);
  }
  throw new Error("管理面没有起来");
}

const browser = await chromium.launch({ channel: "chrome" });
try {
  await waitHealth();
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await context.newPage();
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  const reqJson = (method, url, body, extraHeaders = {}) =>
    page.evaluate(
      ({ method, url, body, extraHeaders }) => {
        const headers = { Accept: "application/json", ...extraHeaders };
        if (body !== undefined) headers["Content-Type"] = "application/json";
        return fetch(url, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) })
          .then(async (r) => ({ status: r.status, body: await r.json().catch(() => ({})) }));
      },
      { method, url, body, extraHeaders }
    );
  const getJson = (url) => reqJson("GET", url);
  const putJson = (url, body) => reqJson("PUT", url, body);
  const postJson = (url, body, extraHeaders = {}) => reqJson("POST", url, body, extraHeaders);
  const patchJson = (url, body) => reqJson("PATCH", url, body);
  const postTrackingRun = async (body = {}) => {
    const token = await confirmTokenInPage(page, "tracking_run", "all", body);
    return postJson("/api/tracking/run", body, { "X-Confirm-Token": token });
  };

  // 1. 模板来源同步与显式跟踪开关
  const providers1 = await getJson("/api/tracking/providers");
  const deepseek1 = (providers1.body.providers ?? []).find((item) => item.provider_id === "deepseek");
  assert(providers1.status === 200 && deepseek1, "读取跟踪接入方");
  assert(deepseek1.tracking_enabled === true && deepseek1.scope_status === "default_on", "默认进入跟踪");
  assert((deepseek1.sources ?? []).length === 0, "运行前还没有同步模板来源");

  const off = await putJson("/api/tracking/providers/deepseek", { enabled: false });
  assert(off.status === 200 && off.body.provider?.explicit_enabled === false && off.body.provider?.tracking_enabled === false, "显式关闭跟踪");
  const offRun = await postTrackingRun();
  assert(offRun.status === 200 && offRun.body.provider_count === 0 && offRun.body.source_count === 0, "显式关闭后不抓取");
  assert(siteState.hits.length === 0, "关闭跟踪不应访问官网");
  const on = await putJson("/api/tracking/providers/deepseek", { enabled: true });
  assert(on.status === 200 && on.body.provider?.tracking_enabled === true, "显式开启跟踪");
  out.scopeGuard = { offRunProviders: offRun.body.provider_count, hitsBeforeRun: 0, restored: on.body.provider.tracking_enabled };

  // 2. 首次基线：不生成提案、不调用模型
  const baseline = await postTrackingRun();
  assert(baseline.status === 200 && baseline.body.ok === true, "首次运行成功");
  assert(baseline.body.baseline_count === 1 && baseline.body.changed_count === 0 && baseline.body.proposals_created === 0, "首次建立基线且不生成提案");
  assert(siteState.hits.filter((item) => item === "/pricing").length === 1, "基线只抓取启用来源");
  assert(llmState.calls.length === 0, "基线不调用模型");
  const snapshotsAfterBaseline = Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM tracking_snapshots;"));
  const runsAfterBaseline = await getJson("/api/tracking/runs?limit=5");
  const baselineRun = runsAfterBaseline.body.runs[0];
  assert(runsAfterBaseline.status === 200 && baselineRun.items[0].status === "baseline", "运行记录包含基线明细");
  const providersAfterBaseline = await getJson("/api/tracking/providers");
  const deepseekAfterBaseline = providersAfterBaseline.body.providers.find((item) => item.provider_id === "deepseek");
  const sourceById = Object.fromEntries((deepseekAfterBaseline.sources ?? []).map((item) => [item.source_id, item]));
  assert(sourceById.price?.enabled === true && sourceById.models?.enabled === false, "模板来源按默认启用写入");
  assert(sourceById.price?.origin === "template" && sourceById.price?.template_overridden === false, "模板来源初始未覆盖");
  const priceSourceAfterBaseline = sourceById.price;
  assert(priceSourceAfterBaseline.last_http_status === 200 && !priceSourceAfterBaseline.last_error, "基线后来源最近检查状态");
  out.templateSync = {
    providerCount: (providersAfterBaseline.body.providers ?? []).length,
    sourceIds: Object.keys(sourceById),
    priceEnabled: sourceById.price.enabled,
    modelsEnabled: sourceById.models.enabled,
    scopeStatus: deepseekAfterBaseline.scope_status,
  };
  out.baseline = {
    snapshotCount: snapshotsAfterBaseline,
    baseline: baseline.body.baseline_count,
    proposals: baseline.body.proposals_created,
    modelCalls: llmState.calls.length,
    itemStatus: baselineRun.items[0].status,
  };

  // 3. 内容不变：不保存新快照、不调用模型
  const unchanged = await postTrackingRun();
  assert(unchanged.status === 200 && unchanged.body.unchanged_count === 1 && unchanged.body.changed_count === 0, "内容不变跳过分析");
  assert(Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM tracking_snapshots;")) === snapshotsAfterBaseline, "内容不变不保存新快照");
  assert(llmState.calls.length === 0, "内容不变不调用模型");
  out.unchanged = { count: unchanged.body.unchanged_count, snapshots: snapshotsAfterBaseline, modelCalls: 0 };

  // 4. 用户覆盖不被模板同步覆盖；自定义来源建立基线
  const override = await putJson("/api/tracking/providers/deepseek/sources/price", { label: "我的定价源" });
  assert(override.status === 200 && override.body.source?.template_overridden === true && override.body.source?.label === "我的定价源", "覆盖来源成功");
  gatewayState.presets[0].data_sources[0].label = "模板想改的标签";
  const custom = await postJson("/api/tracking/providers/deepseek/sources", {
    source_id: "custom", kind: "product", url: SITE_BASE + "/custom", label: "自定义页面", extract_hint: "产品说明", enabled_by_default: true,
  });
  assert(custom.status === 200 && custom.body.source?.origin === "custom" && custom.body.source?.enabled === true, "新增自定义来源");
  const afterCustom = await postTrackingRun();
  assert(afterCustom.status === 200 && afterCustom.body.baseline_count === 1 && afterCustom.body.unchanged_count === 1, "自定义来源建立基线且原来源不变");
  const providersAfterOverride = await getJson("/api/tracking/providers");
  const priceAfterOverride = providersAfterOverride.body.providers.find((item) => item.provider_id === "deepseek").sources.find((item) => item.source_id === "price");
  assert(priceAfterOverride.label === "我的定价源" && priceAfterOverride.url === SITE_BASE + "/pricing", "模板同步不覆盖用户覆盖项");
  out.overrideAndCustom = {
    label: priceAfterOverride.label,
    overridden: priceAfterOverride.template_overridden,
    customOrigin: custom.body.source.origin,
    baseline: afterCustom.body.baseline_count,
  };

  // 5. 内容变化 -> 保存快照 -> 模型分析 -> 待处理提案
  siteState.pricing = "<html><head><title>DeepSeek 定价</title></head><body><p>deepseek-v4 $0.25</p><p>新模型 deepseek-v5 即将上线</p></body></html>";
  const changed = await postTrackingRun();
  assert(changed.status === 200 && changed.body.changed_count === 1 && changed.body.proposals_created === 1, "内容变化生成提案");
  assert(changed.body.analysis_mode === "llm" && llmState.calls.length === 1, "变化进入模型分析");
  assert(llmState.calls[0].auth === "Bearer " + LLM_KEY, "模型调用使用配置的密钥");
  assert(Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM tracking_snapshots;")) === snapshotsAfterBaseline + 2, "变化保存新快照（基线 + 变化）");
  const proposals1 = await getJson("/api/tracking/proposals?status=pending&change_type=price&provider_id=deepseek");
  assert(proposals1.status === 200 && proposals1.body.total === 1, "提案列表可按状态/类型/接入方过滤");
  const proposal = proposals1.body.proposals[0];
  assert(proposal.target_op === "price.publish" && proposal.payload.proposed_fields.input_price_micros === 250000, "模型输出落库为结构化提案");
  assert(proposal.merge_count === 1, "首次提案合并次数为 1");
  const detail1 = await getJson("/api/tracking/proposals/" + proposal.id);
  assert(detail1.status === 200 && detail1.body.evidence.length === 1 && detail1.body.evidence[0].is_latest === true, "提案详情包含最新证据");
  assert(detail1.body.revisions.length === 1 && detail1.body.revisions[0].reason === "initial", "提案详情包含初始修订");
  assert(detail1.body.events.some((event) => event.event === "discovered"), "提案详情包含发现事件");
  out.changed = {
    runId: changed.body.run_id,
    changed: changed.body.changed_count,
    created: changed.body.proposals_created,
    analysisMode: changed.body.analysis_mode,
    proposalId: proposal.id,
    targetOp: proposal.target_op,
    evidenceCount: detail1.body.evidence.length,
    snapshotCount: Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM tracking_snapshots;")),
  };

  // 6. 再次变化同逻辑键 -> 合并待处理提案
  siteState.pricing = "<html><head><title>DeepSeek 定价</title></head><body><p>deepseek-v4 $0.20</p></body></html>";
  llmState.summary = "第二次变化，继续调价。";
  const merged = await postTrackingRun();
  assert(merged.status === 200 && merged.body.proposals_created === 0 && merged.body.proposals_merged === 1, "同逻辑键合并待处理提案");
  const detail2 = await getJson("/api/tracking/proposals/" + proposal.id);
  assert(detail2.body.proposal.merge_count === 2, "合并次数增加到 2");
  assert(detail2.body.proposal.payload.summary === "第二次变化，继续调价。", "合并后以最新摘要为准");
  assert(detail2.body.evidence.length === 2 && detail2.body.evidence.filter((item) => item.is_latest).length === 1, "旧证据保留且只有一条最新");
  assert(detail2.body.revisions.length === 2 && detail2.body.revisions.some((item) => item.reason === "merge"), "合并追加修订记录");
  assert(detail2.body.events.some((event) => event.event === "merged"), "合并记录生命周期事件");
  out.merged = { merged: merged.body.proposals_merged, mergeCount: detail2.body.proposal.merge_count, evidence: detail2.body.evidence.length };

  // 7. 模型不可用 -> 规则回退（不猜测字段）
  siteState.pricing = "<html><head><title>DeepSeek 定价</title></head><body><p>deepseek-v4 $0.15</p></body></html>";
  llmState.mode = "error";
  const fallback = await postTrackingRun();
  assert(fallback.status === 200 && fallback.body.analysis_mode === "rule" && fallback.body.proposals_created === 1, "模型不可用时规则回退");
  const proposalsRule = await getJson("/api/tracking/proposals?status=pending&change_type=other");
  assert(proposalsRule.status === 200 && proposalsRule.body.total === 1, "规则回退生成 other 类型提案");
  const ruleProposal = proposalsRule.body.proposals[0];
  assert(ruleProposal.target_op === null && ruleProposal.payload.requires_review === true && ruleProposal.payload.proposed_fields && Object.keys(ruleProposal.payload.proposed_fields).length === 0, "规则回退不猜测字段且标记人工核对");
  assert(ruleProposal.confidence === 0, "规则回退置信度为 0");
  out.fallback = {
    analysisMode: fallback.body.analysis_mode,
    type: ruleProposal.change_type,
    targetOp: ruleProposal.target_op,
    requiresReview: ruleProposal.payload.requires_review,
  };

  // 8. 连续三次失败告警 + 结构解析失败告警
  siteState.mode = "error";
  llmState.mode = "valid";
  let lastFailureRun = null;
  for (let i = 0; i < 3; i++) {
    lastFailureRun = await postTrackingRun();
    assert(lastFailureRun.status === 200 && lastFailureRun.body.failed_count === 1, "来源失败计数");
  }
  assert(lastFailureRun.body.error_summary?.includes("http_error"), "失败摘要包含错误码");
  const failureAlertEvents = Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM tracking_events WHERE event = 'source_failure_alert';"));
  assert(failureAlertEvents === 1, "连续三次失败记录一次告警事件");
  const failedRunItems = sql(ADMIN_DB, "SELECT status || '|' || error FROM tracking_run_items WHERE provider_id = 'deepseek' AND source_id = 'price' ORDER BY rowid DESC LIMIT 1;");
  assert(failedRunItems.startsWith("failed|http_error"), "单源失败明细记录原因");
  const providersFailed = await getJson("/api/tracking/providers");
  const failedSource = providersFailed.body.providers.find((item) => item.provider_id === "deepseek").sources.find((item) => item.source_id === "price");
  assert(failedSource.last_error?.includes("http_error"), "来源最近错误显示失败原因");
  siteState.mode = "binary";
  const parseFailed = await postTrackingRun();
  assert(parseFailed.status === 200 && parseFailed.body.failed_count === 1 && parseFailed.body.error_summary?.includes("unsupported_content"), "结构解析失败记录错误");
  const parseAlertEvents = Number(sql(ADMIN_DB, "SELECT COUNT(*) FROM tracking_events WHERE event = 'source_parse_failed';"));
  assert(parseAlertEvents === 1, "结构解析失败记录告警事件");
  const alertLog = fs.readFileSync(LOG_FILE, "utf8");
  assert(alertLog.includes("tracking alert event=source_parse_failed"), "告警写入管理面日志");
  out.alerts = {
    failureAlertEvents,
    parseAlertEvents,
    errorSummary: lastFailureRun.body.error_summary,
    lastRunFailed: lastFailureRun.body.failed_count,
  };

  // 8b. WP5B：编辑待处理提案（记录修订与事件）、提案与变更文档错配被拒
  const edited = await patchJson("/api/tracking/proposals/" + proposal.id, {
    summary: "人工补充：输入单价下调至 0.25 美元",
    requires_review: true,
  });
  assert(
    edited.status === 200 &&
      edited.body.proposal.payload.summary.includes("人工补充") &&
      edited.body.revisions[0].reason === "manual_edit" &&
      edited.body.events[0].event === "edited",
    "编辑待处理提案并记录修订与事件"
  );
  const mismatchedPlan = await postJson("/api/change/plan", {
    ops: [{
      op: "price.publish", id: "deepseek-v4", provider_id: "deepseek", model: "deepseek-v4",
      native_format: "openai_chat", currency: "USD", input_price_micros: 250000,
      output_price_micros: 500000, cache_read_price_micros: 10000,
      effective_from: MISMATCH_AT,
    }],
    reason: "错配",
    proposal_id: proposal.id,
  });
  assert(mismatchedPlan.status === 422 && mismatchedPlan.body.error === "tracking_proposal_mismatch", "提案与变更文档生效期不一致被拒");

  // 9. 页面 /tracking：接入方与数据源、运行记录与失败原因、提案详情
  await page.goto(BASE + "/tracking", { waitUntil: "networkidle" });
  await page.getByText("上游跟踪").first().waitFor({ timeout: 20000 });
  await page.getByText("我的定价源").first().waitFor({ timeout: 20000 });
  const providerTabText = await page.evaluate(() => document.body.innerText);
  assert(providerTabText.includes("接入方与数据源") && providerTabText.includes("我的定价源") && providerTabText.includes("自定义"), "页面展示接入方与数据源覆盖/自定义");
  assert(providerTabText.includes("重试"), "启用来源提供单源重试按钮");
  await page.getByRole("tab", { name: /运行记录/ }).click();
  await page.getByText("失败原因 / 错误").first().waitFor({ timeout: 20000 });
  const runsTabText = await page.evaluate(() => document.body.innerText);
  assert(runsTabText.includes("http_error") && runsTabText.includes("unsupported_content") && runsTabText.includes("失败"), "页面展示运行记录、单源结果与失败原因");
  assert(runsTabText.includes("重试"), "失败运行明细提供重试按钮");
  await page.getByRole("tab", { name: /待处理提案/ }).click();
  await page.getByText("DeepSeek 输入价格变化").first().waitFor({ timeout: 20000 });
  const proposalsTabText = await page.evaluate(() => document.body.innerText);
  assert(proposalsTabText.includes("需人工核对") && proposalsTabText.includes("发布基础价版本"), "页面展示待处理提案、目标操作与人工核对标记");
  await page.locator("tr", { hasText: "DeepSeek 输入价格变化" }).first().getByRole("button", { name: "详情" }).click();
  await page.getByText("跟踪提案详情").first().waitFor({ timeout: 20000 });
  await page.getByText("证据片段", { exact: false }).first().waitFor({ timeout: 20000 });
  await page.getByText("deepseek-v4 $0.30 -> $0.25").first().waitFor({ timeout: 20000 });
  const detailText = await page.evaluate(() => document.body.innerText);
  assert(detailText.includes("修订历史") && detailText.includes("生命周期事件") && detailText.includes("deepseek-v4 $0.30 -> $0.25"), "页面详情展示证据、修订与事件");
  assert(detailText.includes("人工编辑") && detailText.includes("编辑提案") && detailText.includes("按提案预填发布表单") && detailText.includes("忽略") && detailText.includes("驳回"), "提案详情展示人工修订与操作入口");
  out.edit = { revision: edited.body.revisions[0].reason, event: edited.body.events[0].event };

  // 9b. 页面按提案预填价格发布表单 → 预览确认（二次认证）→ 生效并回写提案与价格版本
  await page.getByRole("button", { name: "按提案预填发布表单" }).click();
  await page.locator("#price-id").waitFor({ timeout: 20000 });
  assert((await page.locator("#price-id").inputValue()) === "deepseek-v4", "预填发布表单带出提案字段");
  assert((await page.locator("#price-provider").inputValue()) === "deepseek", "预填发布表单带出接入方");
  assert((await page.locator("#price-effective-from").getAttribute("data-value")) === PROPOSAL_AT, "预填发布表单带出生效开始时间");
  await page.locator("#price-model").fill("deepseek-v4");
  await page.locator("#price-input").fill("250000");
  await page.locator("#price-output").fill("500000");
  await page.locator("#price-cache-read").fill("10000");
  await page.getByRole("button", { name: "预览变更" }).click();
  await page.getByRole("button", { name: "确认并应用" }).waitFor({ timeout: 30000 });
  await page.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await page.getByRole("button", { name: "确认并应用" }).click();
  await page.getByText(/^已落库 · 变更号/).waitFor({ timeout: 30000 });
  await page.getByRole("button", { name: "完成" }).click();
  await page.getByText("已生效", { exact: true }).first().waitFor({ timeout: 20000 });
  await page.waitForTimeout(400);
  const appliedDetailText = await page.evaluate(() => document.body.innerText);
  assert(appliedDetailText.includes("已生效") && appliedDetailText.includes("变更号"), "页面确认生效后详情回写已生效与变更号");
  const priceRowAfter = sql(ADMIN_DB, "SELECT version || '|' || input_price_micros || '|' || effective_from FROM model_prices WHERE id = 'deepseek-v4' ORDER BY version DESC LIMIT 1;");
  assert(priceRowAfter === "1|250000|" + PROPOSAL_AT, "按提案发布的基础价版本已落库: " + priceRowAfter);
  const appliedRow = sql(ADMIN_DB, "SELECT status || '|' || COALESCE(applied_change_id,'') FROM tracking_proposals WHERE id = '" + proposal.id + "';");
  assert(appliedRow.startsWith("applied|c_"), "提案回写已生效与变更号");
  out.confirm = { priceRow: priceRowAfter, proposal: appliedRow };
  await page.getByRole("button", { name: "关闭" }).click();
  await page.waitForTimeout(300);
  // 恢复页面内容并使用页面按钮触发一次未变化运行
  siteState.mode = "html";
  siteState.pricing = "<html><head><title>DeepSeek 定价</title></head><body><p>deepseek-v4 $0.15</p></body></html>";
  await page.getByRole("tab", { name: /运行记录/ }).click();
  await page.getByRole("button", { name: /刷新/ }).click();
  await page.waitForTimeout(400);
  await page.getByRole("button", { name: "手动触发运行" }).first().click();
  // #235 起页面手动运行先弹共享确认卡，确认后才调用跟踪运行接口
  const runDialog = page.locator('[role="dialog"]').filter({ hasText: "确认执行上游跟踪运行" }).last();
  await runDialog.getByText("改了什么：").waitFor({ timeout: 20000 });
  await runDialog.getByRole("button", { name: "确认运行", exact: true }).click();
  await runDialog.getByText("运行完成", { exact: false }).first().waitFor({ timeout: 30000 });
  await runDialog.getByRole("button", { name: "完成", exact: true }).click();
  await page.waitForTimeout(300);
  const afterUiRunText = await page.evaluate(() => document.body.innerText);
  assert(afterUiRunText.includes("运行完成：来源 2"), "页面手动触发运行并显示摘要");
  out.pageUi = {
    providersShown: providerTabText.includes("我的定价源"),
    runsShowErrors: runsTabText.includes("http_error") && runsTabText.includes("unsupported_content"),
    proposalsShown: proposalsTabText.includes("DeepSeek 输入价格变化"),
    detailShown: detailText.includes("证据片段") && detailText.includes("修订历史"),
    uiRunTriggered: afterUiRunText.includes("运行完成：来源 2"),
  };

  // 9c. 页面驳回规则回退提案（理由必填）并记录事件
  await page.getByRole("tab", { name: /待处理提案/ }).click();
  await page.getByText(ruleProposal.title).first().waitFor({ timeout: 20000 });
  await page.locator("tr", { hasText: ruleProposal.title }).first().getByRole("button", { name: "详情" }).click();
  await page.getByText("跟踪提案详情").first().waitFor({ timeout: 20000 });
  await page.getByRole("button", { name: "驳回" }).click();
  await page.getByPlaceholder("理由必填（最长 500 字）").fill("仅提醒，不采纳");
  await page.getByRole("button", { name: "确认驳回" }).click();
  // 理由提交后先弹共享确认卡（确认驳回跟踪提案），在确认卡里再点「确认驳回」才落库
  const rejectDialog = page.locator('[role="dialog"]').filter({ hasText: "确认驳回跟踪提案" }).last();
  await rejectDialog.getByText("改了什么：").waitFor({ timeout: 20000 });
  await rejectDialog.getByRole("button", { name: "确认驳回", exact: true }).click();
  await rejectDialog.getByText("已驳回提案：" + ruleProposal.id).first().waitFor({ timeout: 20000 });
  await rejectDialog.getByRole("button", { name: "完成", exact: true }).click();
  await page.waitForTimeout(300);
  const rejectedDetail = await getJson("/api/tracking/proposals/" + ruleProposal.id);
  assert(
    rejectedDetail.status === 200 &&
      rejectedDetail.body.proposal.status === "rejected" &&
      rejectedDetail.body.proposal.decision_reason === "仅提醒，不采纳" &&
      rejectedDetail.body.events[0].event === "rejected",
    "页面驳回提案并记录理由与事件"
  );
  await page.getByRole("button", { name: "关闭" }).click();
  await page.waitForTimeout(300);

  // 9d. 新变化建立新待处理提案：概览卡片显示待处理与最新提案；忽略后显示空状态
  siteState.mode = "html";
  siteState.pricing = "<html><head><title>DeepSeek 定价</title></head><body><p>deepseek-v4 $0.10</p></body></html>";
  const runForIgnore = await postTrackingRun();
  assert(
    runForIgnore.status === 200 && runForIgnore.body.changed_count === 1 && runForIgnore.body.proposals_created === 1,
    "旧提案已生效后新变化创建新待处理提案"
  );
  const pendingAfter = await getJson("/api/tracking/proposals?status=pending&change_type=price");
  assert(
    pendingAfter.status === 200 && pendingAfter.body.total === 1 && pendingAfter.body.proposals[0].id !== proposal.id,
    "新待处理提案编号不同"
  );
  const ignoreProposal = pendingAfter.body.proposals[0];
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await page.getByText("待处理上游变更").first().waitFor({ timeout: 20000 });
  await page.getByText("待处理 1").first().waitFor({ timeout: 20000 });
  const overviewWithPending = await page.evaluate(() => document.body.innerText);
  assert(overviewWithPending.includes("DeepSeek 输入价格变化") && overviewWithPending.includes("价格 1"), "概览页显示待处理上游变更与最新提案");
  const ignoreBody = { reason: "重复提案，忽略" };
  const ignoreToken = await confirmTokenInPage(page, "tracking_proposal_ignore", ignoreProposal.id, ignoreBody);
  const ignored = await postJson("/api/tracking/proposals/" + ignoreProposal.id + "/ignore", ignoreBody, { "X-Confirm-Token": ignoreToken });
  assert(
    ignored.status === 200 &&
      ignored.body.proposal.status === "ignored" &&
      ignored.body.proposal.decision_reason === "重复提案，忽略" &&
      ignored.body.events[0].event === "ignored",
    "忽略提案并记录理由与事件"
  );
  await page.reload({ waitUntil: "networkidle" });
  await page.getByText("暂无待处理变更").first().waitFor({ timeout: 20000 });
  const overviewEmpty = await page.evaluate(() => document.body.innerText);
  assert(overviewEmpty.includes("暂无待处理变更"), "概览页无待处理时显示空状态");
  out.overview = { withPending: true, emptyState: true, ignored: ignored.body.proposal.status };

  // 9e. 写入失败恢复待处理状态（计划通过后制造价格版本冲突，确认失败回写 pending）
  const failNow = OBSERVED_AT;
  sql(
    ADMIN_DB,
    "INSERT INTO tracking_proposals (id, provider_id, change_type, change_level, logical_key, title, status, target_op, payload_json, effective_from, effective_to, confidence, merge_count, first_seen_at, last_seen_at, created_at, updated_at) VALUES ('tp_fail_restore','deepseek','price','warning','price|deepseek|fail-restore','失败恢复测试','pending','price.publish','{\"summary\":\"测试失败恢复\",\"proposed_fields\":{},\"requires_review\":false}','" + FAIL_AT + "',NULL,0.5,1,'" + failNow + "','" + failNow + "','" + failNow + "','" + failNow + "');"
  );
  const failPlan = await postJson("/api/change/plan", {
    ops: [{
      op: "price.publish", id: "fail-restore", provider_id: "deepseek", model: "fail-restore",
      native_format: "", currency: "USD", input_price_micros: 100000, output_price_micros: 200000,
      cache_read_price_micros: 10000, effective_from: FAIL_AT,
    }],
    reason: "失败恢复测试",
    proposal_id: "tp_fail_restore",
  });
  assert(failPlan.status === 200 && failPlan.body.change_token, "失败恢复测试的计划通过: " + JSON.stringify(failPlan.body));
  sql(
    ADMIN_DB,
    "INSERT INTO model_prices (id, version, provider_id, model, native_format, currency, input_price_micros, output_price_micros, cache_read_price_micros, cache_write_price_micros, effective_from, effective_to, note, created_at, change_id) VALUES ('fail-restore', 1, 'deepseek', 'fail-restore', '', 'USD', 100000, 200000, 10000, NULL, '" + CONFLICT_AT + "', NULL, '占位冲突', '" + FAIL_AT + "', NULL);"
  );
  const failApply = await page.evaluate(async ({ token, password }) => {
    const reauthRes = await fetch("/api/auth/reauth", {
      method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ change_token: token, password }),
    });
    const reauth = await reauthRes.json().catch(() => ({}));
    const res = await fetch("/api/change/apply", {
      method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json", "X-Reauth-Token": reauth.reauth_token ?? "" },
      body: JSON.stringify({ change_token: token }),
    });
    return { reauthStatus: reauthRes.status, status: res.status, body: await res.json().catch(() => ({})) };
  }, { token: failPlan.body.change_token, password: TEST_PASSWORD });
  assert(
    failApply.reauthStatus === 200 && failApply.status === 422 && failApply.body.proposal?.status === "pending",
    "确认失败恢复待处理状态: " + JSON.stringify(failApply)
  );
  const restored = await getJson("/api/tracking/proposals/tp_fail_restore");
  assert(
    restored.status === 200 &&
      restored.body.proposal.status === "pending" &&
      restored.body.events.some((item) => item.event === "apply_failed" && item.detail_json.error),
    "失败恢复写入 apply_failed 事件与错误摘要"
  );
  out.failureRecovery = { status: restored.body.proposal.status, failedEvent: true };
  sql(ADMIN_DB, "DELETE FROM tracking_proposals WHERE id = 'tp_fail_restore'; DELETE FROM tracking_events WHERE proposal_id = 'tp_fail_restore'; DELETE FROM model_prices WHERE id = 'fail-restore';");

  // 9f. 模型类提案：页面预填接入点表单并确认生效（走网关二进制写登记库并重载）
  const enableModels = await putJson("/api/tracking/providers/deepseek/sources/models", { enabled: true });
  assert(enableModels.status === 200 && enableModels.body.source?.enabled === true, "启用模板模型来源");
  siteState.mode = "html";
  siteState.models = "<html><head><title>DeepSeek 模型</title></head><body><h1>DeepSeek 模型列表</h1><p>deepseek-v4</p></body></html>";
  const modelsBaseline = await postTrackingRun();
  assert(modelsBaseline.status === 200 && modelsBaseline.body.baseline_count === 1, "模型来源首次建立基线: " + JSON.stringify(modelsBaseline.body));
  siteState.models = "<html><head><title>DeepSeek 模型</title></head><body><h1>DeepSeek 模型列表</h1><p>deepseek-v4</p><p>deepseek-v5 正式发布</p></body></html>";
  llmState.mode = "model";
  const modelChanged = await postTrackingRun();
  assert(
    modelChanged.status === 200 && modelChanged.body.changed_count === 1 && modelChanged.body.proposals_created === 1,
    "模型变化生成模型类提案: " + JSON.stringify(modelChanged.body)
  );
  const modelProps = await getJson("/api/tracking/proposals?status=pending&change_type=model");
  assert(modelProps.status === 200 && modelProps.body.total === 1, "存在模型类待处理提案");
  const modelProposal = modelProps.body.proposals[0];
  assert(modelProposal.target_op === "endpoint.upsert", "模型提案目标操作为 endpoint.upsert");
  await page.goto(BASE + "/tracking?tab=proposals&proposal=" + encodeURIComponent(modelProposal.id), { waitUntil: "networkidle" });
  await page.getByText("跟踪提案详情").first().waitFor({ timeout: 20000 });
  await page.getByRole("button", { name: "按提案预填接入点表单" }).waitFor({ timeout: 20000 });
  await page.getByRole("button", { name: "按提案预填接入点表单" }).click();
  await page.locator("#ep-id").waitFor({ timeout: 20000 });
  assert((await page.locator("#ep-id").inputValue()) === "deepseek-v5-openai", "接入点表单预填提案编号");
  assert((await page.locator("#ep-model").inputValue()) === "deepseek-v5", "接入点表单预填模型名");
  assert((await page.locator("#ep-upstream").inputValue()) === "deepseek-v5", "接入点表单预填上游模型");
  assert((await page.locator("#ep-base").inputValue()) === "https://api.deepseek.com", "接入点表单预填上游地址");
  await page.getByRole("button", { name: "预览变更" }).click();
  await page.getByRole("button", { name: "确认并应用" }).waitFor({ timeout: 30000 });
  await page.waitForFunction(
    () => {
      const button = [...document.querySelectorAll("button")].find((item) => (item.textContent || "").includes("确认并应用"));
      return Boolean(button) && !button.disabled;
    },
    null,
    { timeout: 30000 }
  );
  await page.getByRole("button", { name: "确认并应用" }).click();
  await page.getByText(/^已落库 · 变更号/).waitFor({ timeout: 30000 });
  await page.getByRole("button", { name: "完成" }).click();
  await page.getByText("已生效", { exact: true }).first().waitFor({ timeout: 20000 });
  const appliedEndpoint = sql(
    REGISTRY_DB,
    "SELECT id || '|' || provider_id || '|' || model_name || '|' || upstream_model || '|' || native_format || '|' || enabled FROM endpoints WHERE id = 'deepseek-v5-openai';"
  );
  assert(appliedEndpoint === "deepseek-v5-openai|deepseek|deepseek-v5|deepseek-v5|openai_chat|1", "按模型提案发布接入点落库: " + appliedEndpoint);
  const modelApplied = await getJson("/api/tracking/proposals/" + modelProposal.id);
  assert(
    modelApplied.status === 200 &&
      modelApplied.body.proposal.status === "applied" &&
      String(modelApplied.body.proposal.applied_change_id || "").startsWith("c_"),
    "模型提案回写已生效与变更号"
  );
  assert(gatewayState.reloads >= 1, "接入配置生效后调用网关重载");
  out.modelProposal = {
    id: modelProposal.id,
    targetOp: modelProposal.target_op,
    endpoint: appliedEndpoint,
    status: modelApplied.body.proposal.status,
    reloads: gatewayState.reloads,
  };

  // 10. 零敏感明文：日志与数据库不含口令、模型密钥、网关管理令牌；默认不启动每日调度
  const adminLog = fs.readFileSync(LOG_FILE, "utf8");
  assert(!adminLog.includes("tracking.scheduler started"), "TRACKING_ENABLED 默认关闭，不启动调度");
  const dbBytes = fs.readFileSync(ADMIN_DB).toString("latin1");
  const leaked = secrets.filter((value) => adminLog.includes(value) || dbBytes.includes(value));
  assert(leaked.length === 0, "日志与数据库零敏感明文");
  out.zeroLeak = { logNoSecret: leaked.length === 0, schedulerOffByDefault: !adminLog.includes("tracking.scheduler started") };
  out.ok = true;
} finally {
  await browser.close();
  for (const child of children) {
    try { child.kill("SIGTERM"); } catch {}
  }
  siteServer.close();
  gatewayServer.close();
  llmServer.close();
  try {
    fs.rmSync(WORK, { recursive: true, force: true });
    out.cleaned = true;
  } catch {
    out.cleaned = false;
  }
}
console.log(JSON.stringify(out, null, 2));
process.exit(out.ok === true && out.cleaned === true ? 0 : 1);
