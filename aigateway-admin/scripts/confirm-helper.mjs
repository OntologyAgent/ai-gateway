// #426：写操作确认门禁（#235）的回归脚本调用辅助。
// 只通过公开 HTTP 接口先预览取一次性 confirm_token，再在原写请求带 X-Confirm-Token；
// 不读写数据库、不预置令牌、不绕过确认门禁或二次验证。
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const confirmHeaders = (token) => ({ "X-Confirm-Token": token });

const assertConfirmPreview = (res, kind, target) => {
  const body = res.json ?? res.body ?? {};
  if (
    res.status !== 200 ||
    body.confirm?.confirmable !== true ||
    typeof body.confirm_token !== "string" ||
    !body.confirm_token
  ) {
    const detail = body.message ?? body.detail ?? body.error ?? res.text ?? "";
    throw new Error(
      "确认预览失败（" + kind + " / " + target + "）：HTTP " + res.status + " " +
        (typeof detail === "string" ? detail : JSON.stringify(detail))
    );
  }
  return body.confirm_token;
};

/** 用脚本内的 Client（需支持 req(method, path, body, extraHeaders)）预览取令牌。 */
export async function confirmTokenForClient(client, kind, target, params = {}) {
  const res = await client.req("POST", "/api/confirm/preview", { kind, target, params });
  return assertConfirmPreview(res, kind, target);
}

/** Client 版「先预览取令牌，再带 X-Confirm-Token 执行 POST」。 */
export async function requestWithConfirm(client, kind, target, params, urlPath, body) {
  const token = await confirmTokenForClient(client, kind, target, params);
  return client.req("POST", urlPath, body, confirmHeaders(token));
}

/** 浏览器页面内同源 fetch 预览取令牌。 */
export async function confirmTokenInPage(page, kind, target, params = {}) {
  const res = await page.evaluate(async ({ kind, target, params }) => {
    const r = await fetch("/api/confirm/preview", {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ kind, target, params }),
    });
    const text = await r.text();
    let json = null;
    try { json = text ? JSON.parse(text) : null; } catch {}
    return { status: r.status, json, text };
  }, { kind, target, params });
  return assertConfirmPreview(res, kind, target);
}

/** 页面内先预览取令牌再执行 POST；返回 { status, body, json, text }。 */
export async function postConfirmInPage(page, kind, target, params, urlPath, body) {
  const token = await confirmTokenInPage(page, kind, target, params);
  return await page.evaluate(async ({ urlPath, body, headers }) => {
    const res = await fetch(urlPath, {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json", ...headers },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await res.text();
    let json = null;
    try { json = text ? JSON.parse(text) : null; } catch {}
    return { status: res.status, body: json, json, text };
  }, { urlPath, body, headers: confirmHeaders(token) });
}

/** 页面点「立即重载」/「重载」后，共享确认卡弹出；点其中的确认按钮。 */
export async function clickConfirmReload(page, timeout = 20000) {
  const button = page.getByRole("button", { name: "确认重载", exact: true });
  await button.waitFor({ state: "visible", timeout });
  await button.click();
}

/** 读取脚本所在仓库根目录下 .local/env.sh 中的指定变量（不打印值）。 */
export function readLocalEnv(name, localDir) {
  const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
  const dir = localDir ?? process.env.AGW_LOCAL_DIR ?? path.join(root, ".local");
  const file = path.join(dir, "env.sh");
  if (!fs.existsSync(file)) return "";
  const text = fs.readFileSync(file, "utf8");
  const match = new RegExp("^export " + name + "=(.*)$", "m").exec(text);
  return match ? match[1].trim().replace(/^['"]|['"]$/g, "") : "";
}
