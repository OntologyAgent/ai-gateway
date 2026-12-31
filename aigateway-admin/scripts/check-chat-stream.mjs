// 议题 #227：对话流式回答、停止保留部分回答与收尾的浏览器回归。
// 自起假模型、开流式开关的管理面（CHAT_LLM_STREAM=1）与未配置密钥的管理面，全部用临时库与临时目录，跑完清理。
// 覆盖：慢速流式点停止后显示「已停止」、文本不再增长、日志为 cancelled 且含部分回答、刷新后仍可见且可继续；
// 流式分片正常收尾；流式 429/401/5xx 人话收尾无泄漏；未配置密钥时输入可发送、错误提示人话且可继续发送。
import { ensureTestAccount, loginAdmin } from "./login-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { allocatePort, createTempDir, validateBaseEnv } from "./regression-runtime.mjs";
const { gatewayBase: GATEWAY_BASE } = validateBaseEnv();

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const WORK = createTempDir("m227-chat-stream-");
const ADMIN_DB = path.join(WORK, "admin.db");
process.env.ADMIN_DB = ADMIN_DB;
const FAKE_PORT = await allocatePort();
const STREAM_PORT = await allocatePort();
const NO_KEY_PORT = await allocatePort();
const STREAM_KEY = "sk-chat227-stream-secret-0123456789";
const SLOW_QUESTION = "慢速回答，请慢慢输出";
const children = [];
const out = {};
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const waitHttp = async (url, maxStatus = 500) => {
  for (let i = 0; i < 80; i++) {
    if (await fetch(url).then((r) => r.status < maxStatus).catch(() => false)) return true;
    await sleep(250);
  }
  return false;
};

const commonEnv = (extra) => ({
  ...process.env,
  ADMIN_DB,
  ADMIN_MAIL_WORKER_DISABLED: "1",
  ONBOARDING_RETRY_WORKER_DISABLED: "1",
  GATEWAY_BASE_URL: GATEWAY_BASE,
  GATEWAY_ADMIN_TOKEN: "",
  GATEWAY_BIN: "",
  GATEWAY_REGISTRY_SQLITE_PATH: path.join(WORK, "reg.db"),
  GATEWAY_KEYS_SQLITE_PATH: path.join(WORK, "keys.db"),
  GATEWAY_USAGE_SQLITE_PATH: path.join(WORK, "usage.db"),
  GATEWAY_BACKUP_DIRS: path.join(WORK, "backups"),
  CHAT_LLM_BASE_URL: "http://127.0.0.1:" + FAKE_PORT,
  CHAT_LLM_MODEL: "deepseek-flash",
  DEEPSEEK_API_KEY: "",
  NO_PROXY: "127.0.0.1,localhost",
  no_proxy: "127.0.0.1,localhost",
  ...extra,
});

const startAdmin = (port, extra, logName) => {
  const log = fs.openSync(path.join(WORK, logName), "w");
  children.push(
    spawn(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--host", "127.0.0.1", "--port", String(port)], {
      cwd: ROOT,
      stdio: ["ignore", log, log],
      env: commonEnv(extra),
    })
  );
};

const bodyText = (page) => page.evaluate(() => document.body.innerText);
const chatLogs = (page, conversationId = "") =>
  page.evaluate(async (cid) => {
    const url = "/api/chat/logs?limit=200" + (cid ? "&conversation_id=" + encodeURIComponent(cid) : "");
    const res = await fetch(url);
    return res.json();
  }, conversationId);
const waitIdle = async (page) => {
  await page.getByRole("button", { name: "发送" }).waitFor({ timeout: 12000 });
};

ensureTestAccount();
children.push(
  spawn(path.join(ROOT, ".venv", "bin", "python"), [path.join(ROOT, "scripts", "fake-llm.py"), String(FAKE_PORT)], {
    stdio: "ignore",
    env: { ...process.env, NO_PROXY: "127.0.0.1,localhost" },
  })
);
startAdmin(
  STREAM_PORT,
  { CHAT_LLM_API_KEY: STREAM_KEY, CHAT_LLM_STREAM: "1" },
  "admin-stream.log"
);
startAdmin(
  NO_KEY_PORT,
  { CHAT_LLM_API_KEY: "", CHAT_LLM_STREAM: "" },
  "admin-nokey.log"
);

const browser = await chromium.launch({ channel: "chrome" });
try {
  out.fakeUp = await waitHttp("http://127.0.0.1:" + FAKE_PORT + "/", 600);
  out.streamUp = await waitHttp("http://127.0.0.1:" + STREAM_PORT + "/api/health");
  out.noKeyUp = await waitHttp("http://127.0.0.1:" + NO_KEY_PORT + "/api/health");

  // ── 流式管理面 ────────────────────────────────────────────────────────────
  const streamContext = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const page = await streamContext.newPage();
  await page.goto("http://127.0.0.1:" + STREAM_PORT + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  const composer = page.getByPlaceholder(/描述要改什么|对话通道未配置/);
  await composer.waitFor({ timeout: 12000 });

  // 1) 慢速流式点停止：显示已停止、不再追加、日志 cancelled 且保留部分回答
  await composer.fill(SLOW_QUESTION);
  await page.getByRole("button", { name: "发送" }).click();
  await page.getByText("慢速第一段", { exact: false }).first().waitFor({ timeout: 15000 });
  const beforeStop = await bodyText(page);
  await page.getByRole("button", { name: "停止" }).click();
  await page.getByText("已停止").waitFor({ timeout: 6000 });
  const afterStop = await bodyText(page);
  await page.waitForTimeout(900);
  const afterWait = await bodyText(page);
  const slowCount = (text) => (text.match(/慢速第[一二三四五六七八九十]+段/g) ?? []).length;
  out.stop = {
    partialBeforeStop: beforeStop.includes("慢速第一段"),
    shownStopped: afterStop.includes("已停止"),
    partialKept: afterStop.includes("慢速第一段"),
    noMoreText: slowCount(afterWait) === slowCount(afterStop),
    keptAfterWait: afterWait.includes("慢速第一段"),
  };

  let cid = "";
  try {
    await page.waitForFunction(() => Boolean(window.localStorage.getItem("agw.chat.conversation")), null, { timeout: 4000 });
  } catch {
    // 停在前端保存会话编号之前：下面记录失败
  }
  cid = await page.evaluate(() => window.localStorage.getItem("agw.chat.conversation") ?? "");
  const logsAfterStop = await chatLogs(page, cid);
  const cancelled = [...(logsAfterStop.turns ?? [])].reverse().find((turn) => turn.status === "cancelled") ?? null;
  out.cancelLog = {
    cidSaved: cid.startsWith("conv_"),
    conversationId: cid,
    status: cancelled?.status ?? null,
    error: cancelled?.error ?? null,
    answer: cancelled?.answer ?? "",
    userMessage: cancelled?.user_message ?? "",
  };

  // 2) 刷新后部分回答与用户消息仍在，并可继续发送下一条
  await page.reload({ waitUntil: "networkidle" });
  await page.waitForTimeout(1200);
  const refreshed = await bodyText(page);
  const partialPrefix = out.cancelLog.answer.slice(0, 6);
  out.refresh = {
    userShown: refreshed.includes(SLOW_QUESTION),
    partialShown: partialPrefix.length > 0 && refreshed.includes(partialPrefix),
    restoredCid: (await page.evaluate(() => window.localStorage.getItem("agw.chat.conversation") ?? "")) === cid && cid !== "",
  };
  const composer2 = page.getByPlaceholder(/描述要改什么|对话通道未配置/);
  await composer2.fill("继续问一句");
  await page.getByRole("button", { name: "发送" }).click();
  await page.getByText("已经查到。", { exact: false }).last().waitFor({ timeout: 12000 });
  await waitIdle(page);
  out.continueAfterCancel = { replied: (await bodyText(page)).includes("已经查到。") };

  // 3) 流式分片正常收尾
  await composer2.fill("分片回答一个问题");
  await page.getByRole("button", { name: "发送" }).click();
  await page.getByText("分片回答第三段收尾。", { exact: false }).last().waitFor({ timeout: 12000 });
  await waitIdle(page);
  const afterFragment = await bodyText(page);
  out.streamNormal = {
    first: afterFragment.includes("分片回答第一段内容显示，"),
    last: afterFragment.includes("分片回答第三段收尾。"),
  };

  // 4) 流式 429 / 401 / 5xx 人话收尾、不泄漏、日志状态正确
  const sendAndWaitError = async (question, expectedText) => {
    await composer2.fill(question);
    await page.getByRole("button", { name: "发送" }).click();
    await page.getByText(expectedText, { exact: false }).last().waitFor({ timeout: 12000 });
    await waitIdle(page);
  };
  await sendAndWaitError("这次会限流", "模型那边限流了");
  await sendAndWaitError("这次会未授权", "模型拒绝了访问（检查模型密钥配置），请稍后再试");
  await sendAndWaitError("这次会失败", "模型服务出错了（HTTP 500），稍后再试");
  await composer2.fill("再问一句正常问题");
  await page.getByRole("button", { name: "发送" }).click();
  await page.getByText("已经查到。", { exact: false }).last().waitFor({ timeout: 12000 });
  await waitIdle(page);
  const errorPageText = await bodyText(page);
  const logsAfterErrors = await chatLogs(page);
  const turnsAfterErrors = logsAfterErrors.turns ?? [];
  const byUser = (message) => turnsAfterErrors.find((turn) => turn.user_message === message) ?? null;
  const rateTurn = byUser("这次会限流");
  const authTurn = byUser("这次会未授权");
  const failTurn = byUser("这次会失败");
  const logsBlob = JSON.stringify(turnsAfterErrors);
  out.streamErrors = {
    rateLimited: (errorPageText.match(/模型那边限流了/g) ?? []).length >= 1,
    unauthorized: errorPageText.includes("模型拒绝了访问（检查模型密钥配置），请稍后再试"),
    failed: errorPageText.includes("模型服务出错了（HTTP 500），稍后再试"),
    noLeak:
      !errorPageText.includes("UPSTREAM-RAW-227-SECRET-BODY") &&
      !errorPageText.includes("sk-upstream-227-secret") &&
      !errorPageText.includes(STREAM_KEY) &&
      !errorPageText.includes("Traceback"),
    logged:
      rateTurn?.status === "error" &&
      String(rateTurn?.error ?? "").startsWith("model_rate_limited") &&
      authTurn?.status === "error" &&
      String(authTurn?.error ?? "").startsWith("model_unauthorized") &&
      failTurn?.status === "error" &&
      String(failTurn?.error ?? "").startsWith("model_failed") &&
      !logsBlob.includes(STREAM_KEY) &&
      !logsBlob.includes("UPSTREAM-RAW-227-SECRET-BODY"),
  };
  await streamContext.close();

  // ── 未配置密钥管理面 ──────────────────────────────────────────────────────
  const noKeyContext = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const noKeyPage = await noKeyContext.newPage();
  await noKeyPage.goto("http://127.0.0.1:" + NO_KEY_PORT + "/", { waitUntil: "networkidle" });
  await loginAdmin(noKeyPage, { waitMs: 1200 });
  const noKeyComposer = noKeyPage.getByPlaceholder(/描述要改什么|对话通道未配置/);
  await noKeyComposer.waitFor({ timeout: 12000 });
  const noKeyText = await bodyText(noKeyPage);
  const placeholder = await noKeyComposer.getAttribute("placeholder");
  const inputDisabled = await noKeyComposer.isDisabled();
  out.noKey = {
    placeholder,
    inputDisabled,
    badge: noKeyText.includes("未配置"),
    banner: noKeyText.includes("对话通道未配置"),
  };
  if (!inputDisabled) {
    await noKeyComposer.fill("未配置时发一句");
    const sendButton = noKeyPage.getByRole("button", { name: "发送" });
    out.noKey.sendDisabled = await sendButton.isDisabled();
    await sendButton.click();
    await noKeyPage.getByText(/对话通道未配置模型密钥（请管理员配置后重启）/).last().waitFor({ timeout: 10000 });
    await waitIdle(noKeyPage);
    const logs1 = await chatLogs(noKeyPage);
    const firstTurn = [...(logs1.turns ?? [])].reverse().find((turn) => turn.user_message === "未配置时发一句") ?? null;
    out.noKey.firstTurn = {
      status: firstTurn?.status ?? null,
      error: firstTurn?.error ?? null,
      answer: firstTurn?.answer ?? null,
    };
    await noKeyComposer.fill("未配置再发一句");
    await noKeyPage.getByRole("button", { name: "发送" }).click();
    await noKeyPage.waitForTimeout(800);
    await waitIdle(noKeyPage);
    const logs2 = await chatLogs(noKeyPage);
    out.noKey.secondTurnRecorded = (logs2.turns ?? []).some((turn) => turn.user_message === "未配置再发一句");
    out.noKey.noLeak = !JSON.stringify(logs2.turns ?? []).includes(STREAM_KEY);
  }
  await noKeyContext.close();
} catch (err) {
  out.crash = String(err?.stack ?? err).slice(0, 2000);
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  try {
    fs.rmSync(WORK, { recursive: true, force: true });
  } catch {
    // 临时目录清理失败不影响结果
  }
}

const checks = {
  noUncaughtCrash: !out.crash,
  servicesUp: out.fakeUp === true && out.streamUp === true && out.noKeyUp === true,
  stopShown: out.stop?.shownStopped === true && out.stop?.partialKept === true && out.stop?.keptAfterWait === true,
  stopFreezesText: out.stop?.noMoreText === true,
  cancelLogKeepsPartial:
    out.cancelLog?.cidSaved === true &&
    out.cancelLog?.status === "cancelled" &&
    out.cancelLog?.error === "client_disconnected" &&
    out.cancelLog?.userMessage === SLOW_QUESTION &&
    out.cancelLog?.answer?.includes("慢速第一段"),
  refreshRestoresPartial: out.refresh?.userShown === true && out.refresh?.partialShown === true && out.refresh?.restoredCid === true,
  continueAfterCancel: out.continueAfterCancel?.replied === true,
  streamNormal: out.streamNormal?.first === true && out.streamNormal?.last === true,
  streamErrorsReadable: out.streamErrors?.rateLimited === true && out.streamErrors?.unauthorized === true && out.streamErrors?.failed === true,
  streamErrorsNoLeak: out.streamErrors?.noLeak === true && out.streamErrors?.logged === true,
  noKeyInputUsable:
    out.noKey?.inputDisabled === false &&
    String(out.noKey?.placeholder ?? "").startsWith("描述要改什么") &&
    out.noKey?.badge === true &&
    out.noKey?.banner === true,
  noKeySendAndLog:
    out.noKey?.sendDisabled === false &&
    out.noKey?.firstTurn?.status === "error" &&
    String(out.noKey?.firstTurn?.error ?? "").startsWith("model_not_configured") &&
    out.noKey?.secondTurnRecorded === true &&
    out.noKey?.noLeak === true,
};
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
out.ok = failed.length === 0;
console.log(JSON.stringify({ ok: out.ok, failed, out }, null, 2));
process.exit(out.ok ? 0 : 1);
