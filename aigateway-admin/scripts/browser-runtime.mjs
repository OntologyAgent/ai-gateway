// 浏览器启动统一入口（议题 #302）：同机回归脚本与 verify-app 共用浏览器启动互斥锁、
// 启动超时有限重试与退出释放。用法：`import { chromium } from "./browser-runtime.mjs";`
// 只包装 `chromium.launch`，其余 API 原样透传。
import { chromium as playwrightChromium } from "playwright";
import path from "node:path";
import { acquireBrowserLock, launchBrowserWithRetry, onExit } from "./regression-runtime.mjs";

function scriptName(override) {
  if (override) return override;
  if (!process.argv[1]) return "unknown";
  const base = path.basename(process.argv[1]);
  return base.replace(/\.[^.]+$/, "") || "unknown";
}

let heldLock = null;
let activeBrowsers = 0;
let exitHookRegistered = false;

function releaseHeldLock() {
  if (!heldLock) return;
  const lock = heldLock;
  heldLock = null;
  try {
    lock.release();
  } catch {
    // 释放失败不掩盖原本错误；残留锁由 PID 存活检查与超龄接管兜底
  }
}

function registerExitRelease() {
  if (exitHookRegistered) return;
  exitHookRegistered = true;
  onExit(() => {
    // 进程退出前主动关掉仍开着的浏览器句柄，避免留下孤儿 Chrome
    for (const browser of [...openBrowsers]) {
      try {
        const close = browser.__agwOriginalClose;
        if (close) close().catch(() => {});
      } catch {
        // 忽略
      }
    }
    openBrowsers.clear();
    activeBrowsers = 0;
    releaseHeldLock();
  });
}

const openBrowsers = new Set();

/**
 * 带互斥锁与启动超时重试的浏览器启动。
 * 锁在第一个浏览器启动前获取，持有到进程内最后一个浏览器关闭或进程退出。
 */
export async function launchBrowser(options = {}, { script } = {}) {
  registerExitRelease();
  if (!heldLock) {
    heldLock = await acquireBrowserLock({ script: scriptName(script) });
  }
  activeBrowsers += 1;
  let browser;
  try {
    browser = await launchBrowserWithRetry({
      launch: () => playwrightChromium.launch(options),
    });
  } catch (error) {
    activeBrowsers -= 1;
    if (activeBrowsers <= 0) {
      activeBrowsers = 0;
      releaseHeldLock();
    }
    throw error;
  }
  openBrowsers.add(browser);
  const originalClose = browser.close.bind(browser);
  browser.__agwOriginalClose = originalClose;
  let closed = false;
  browser.close = async (...args) => {
    try {
      return await originalClose(...args);
    } finally {
      if (!closed) {
        closed = true;
        openBrowsers.delete(browser);
        activeBrowsers = Math.max(0, activeBrowsers - 1);
        if (activeBrowsers === 0) releaseHeldLock();
      }
    }
  };
  return browser;
}

export const chromium = new Proxy(playwrightChromium, {
  get(target, property, receiver) {
    if (property === "launch") return launchBrowser;
    const value = Reflect.get(target, property, receiver);
    return typeof value === "function" ? value.bind(target) : value;
  },
});

export { playwrightChromium };
