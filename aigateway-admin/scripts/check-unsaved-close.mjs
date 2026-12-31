// 未保存修改关闭确认的回归（缺口 8）：表单改过字段后，Esc / 右上角 × / 底部「取消」都先弹确认；
// 点「继续编辑」留在表单且内容还在，点「放弃修改」才关；没改过时 Esc 直接关、不弹确认。
import { chromium } from "./browser-runtime.mjs";
import { loginAdmin } from "./login-helper.mjs";
import { validateBaseEnv } from "./regression-runtime.mjs";
validateBaseEnv();

const BASE = process.env.AGW_WEB_BASE ?? "http://localhost:5177";
const browser = await chromium.launch({ channel: "chrome" });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
const out = {};

const sheet = () => page.locator('[data-slot="sheet-content"]');
const confirm = () => page.locator('[data-testid="discard-changes-dialog"]');
const waitConfirmOpen = async () => {
  await page.waitForFunction(() => !!document.querySelector('[data-testid="discard-changes-dialog"][data-state="open"]'), null, { timeout: 4000 });
  // 等入场动画与焦点陷阱稳定，避免紧接着的按键落在注册完成之前
  await page.waitForTimeout(150);
};
const waitConfirmGone = () =>
  page.waitForFunction(() => !document.querySelector('[data-testid="discard-changes-dialog"]'), null, { timeout: 4000 });
const waitSheetGone = () =>
  page.waitForFunction(() => !document.querySelector('[data-slot="sheet-content"]'), null, { timeout: 4000 });

await page.goto(BASE + "/keys", { waitUntil: "networkidle" });
await loginAdmin(page, { waitMs: 1200 });
await page.getByRole("button", { name: "签发 Key" }).waitFor({ timeout: 15000 });
await page.waitForTimeout(300);

// 1) 未改内容：Esc 直接关闭，不弹确认
await page.getByRole("button", { name: "签发 Key" }).click();
await page.getByText("签发密钥").first().waitFor({ timeout: 10000 });
await page.keyboard.press("Escape");
await waitSheetGone();
out.cleanEsc = { sheetOpen: (await sheet().count()) > 0, confirmOpen: (await confirm().count()) > 0 };

// 2) 改过字段：Esc 弹确认；再按 Esc 只关确认框、留在表单；再按 Esc 又弹确认；点「继续编辑」内容还在
await page.getByRole("button", { name: "签发 Key" }).click();
await page.getByText("签发密钥").first().waitFor({ timeout: 10000 });
await page.locator("#key-note").fill("draft-note");
await page.keyboard.press("Escape");
await waitConfirmOpen();
out.dirtyEsc = {
  sheetOpen: (await sheet().count()) > 0,
  confirmOpen: (await confirm().count()) > 0,
  title: await confirm().locator('[data-slot="dialog-title"]').innerText(),
};
await page.keyboard.press("Escape");
await waitConfirmGone();
out.confirmEsc = {
  sheetOpen: (await sheet().count()) > 0,
  confirmOpen: (await confirm().count()) > 0,
};
await page.keyboard.press("Escape");
await waitConfirmOpen();
await confirm().getByRole("button", { name: "继续编辑" }).click();
await waitConfirmGone();
out.keepEditing = {
  sheetOpen: (await sheet().count()) > 0,
  confirmOpen: (await confirm().count()) > 0,
  value: await page.locator("#key-note").inputValue(),
};

// 3) 点表单底部「取消」也先确认，点「放弃修改」才关；重新打开时表单是干净的
await sheet().getByRole("button", { name: "取消", exact: true }).click();
await waitConfirmOpen();
out.cancelAsk = { sheetOpen: (await sheet().count()) > 0, confirmOpen: (await confirm().count()) > 0 };
await confirm().getByRole("button", { name: "放弃修改" }).click();
await waitSheetGone();
await waitConfirmGone();
out.discardCloses = { sheetOpen: (await sheet().count()) > 0, confirmOpen: (await confirm().count()) > 0 };
await page.getByRole("button", { name: "签发 Key" }).click();
await page.getByText("签发密钥").first().waitFor({ timeout: 10000 });
await page.waitForTimeout(250);
out.reopenClean = await page.locator("#key-note").inputValue();
await page.keyboard.press("Escape");
await waitSheetGone();
out.reopenEscCloses = { sheetOpen: (await sheet().count()) > 0, confirmOpen: (await confirm().count()) > 0 };

// 4) 右上角 × 也要确认
await page.getByRole("button", { name: "签发 Key" }).click();
await page.getByText("签发密钥").first().waitFor({ timeout: 10000 });
await page.locator("#key-note").fill("改了内容");
await sheet().locator('[data-slot="sheet-close"]').click();
await waitConfirmOpen();
out.xButtonAsk = { sheetOpen: (await sheet().count()) > 0, confirmOpen: (await confirm().count()) > 0 };
await confirm().getByRole("button", { name: "放弃修改" }).click();
await waitSheetGone();
await waitConfirmGone();
out.xDiscardCloses = (await sheet().count()) === 0;

// 5) 另一张表单（新建组织）同样生效；放弃后重开是空表单
await page.goto(BASE + "/organizations", { waitUntil: "networkidle" });
await page.waitForTimeout(600);
await page.getByRole("button", { name: "新建组织" }).click();
await page.getByText("新建组织").first().waitFor({ timeout: 10000 });
await page.locator("#org-id").fill("tmp-unsaved-org");
await page.keyboard.press("Escape");
await waitConfirmOpen();
out.orgAsk = { sheetOpen: (await sheet().count()) > 0, confirmOpen: (await confirm().count()) > 0 };
await confirm().getByRole("button", { name: "放弃修改" }).click();
await waitSheetGone();
await waitConfirmGone();
await page.getByRole("button", { name: "新建组织" }).click();
await page.getByText("新建组织").first().waitFor({ timeout: 10000 });
await page.waitForTimeout(250);
out.orgReopenClean = await page.locator("#org-id").inputValue();
await page.keyboard.press("Escape");
await waitSheetGone();
out.orgCleanEscCloses = (await sheet().count()) === 0;

const checks = {
  cleanEscClosesDirectly: out.cleanEsc?.sheetOpen === false && out.cleanEsc?.confirmOpen === false,
  dirtyEscAsks: out.dirtyEsc?.sheetOpen === true && out.dirtyEsc?.confirmOpen === true && out.dirtyEsc?.title === "放弃未保存的修改？",
  confirmEscKeepsSheet: out.confirmEsc?.sheetOpen === true && out.confirmEsc?.confirmOpen === false,
  keepEditingPreservesValue:
    out.keepEditing?.sheetOpen === true && out.keepEditing?.confirmOpen === false && out.keepEditing?.value === "draft-note",
  cancelAsksAndDiscardCloses:
    out.cancelAsk?.confirmOpen === true && out.discardCloses?.sheetOpen === false && out.discardCloses?.confirmOpen === false,
  reopenIsClean: out.reopenClean === "" && out.reopenEscCloses?.sheetOpen === false && out.reopenEscCloses?.confirmOpen === false,
  xButtonAsksAndDiscardCloses: out.xButtonAsk?.confirmOpen === true && out.xDiscardCloses === true,
  orgFormGuardedAndReopensClean:
    out.orgAsk?.confirmOpen === true && out.orgReopenClean === "" && out.orgCleanEscCloses === true,
};
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
console.log(JSON.stringify({ ok: failed.length === 0, failed, checks, out }, null, 2));
await browser.close();
process.exit(failed.length === 0 ? 0 : 1);
