// 日期时间选择器（DateTimePicker）回归辅助：通过日历与时分下拉把 RFC 3339 值选进控件。
// 控件触发元素是 button[data-slot="date-time-picker"]（带 id 与 data-value），不再是可手填的 input。

const POPOVER = '[data-slot="popover-content"]:visible';

function asLocator(page, target) {
  return typeof target === "string" ? page.locator(target) : target;
}

/** 读出控件当前的 RFC 3339 值（data-value）。 */
export async function getDateTime(page, target) {
  const trigger = asLocator(page, target);
  await trigger.waitFor({ timeout: 20000 });
  return (await trigger.getAttribute("data-value")) ?? "";
}

/** 打开选择面板并把值设为 iso（按浏览器本地时区换算），返回控件写回的 UTC Z 值。 */
export async function setDateTime(page, target, iso) {
  const trigger = asLocator(page, target);
  await trigger.waitFor({ timeout: 20000 });
  await trigger.click();
  const popover = page.locator(POPOVER).last();
  await popover.locator("[data-month]").first().waitFor({ timeout: 10000 });
  const parts = await page.evaluate((value) => {
    const date = new Date(value);
    const pad = (n) => String(n).padStart(2, "0");
    return {
      date: date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate()),
      month: date.getFullYear() + "-" + pad(date.getMonth() + 1),
      hour: pad(date.getHours()),
      minute: pad(date.getMinutes()),
    };
  }, iso);
  for (let step = 0; step < 600; step += 1) {
    const current = await popover.locator("[data-month]").first().getAttribute("data-month");
    if (current === parts.month) break;
    if (current < parts.month) {
      await popover.getByRole("button", { name: "下个月" }).click();
    } else {
      await popover.getByRole("button", { name: "上个月" }).click();
    }
  }
  const monthNow = await popover.locator("[data-month]").first().getAttribute("data-month");
  if (monthNow !== parts.month) throw new Error("日期选择器翻月未到目标月份：" + parts.month + "（当前 " + monthNow + "）");
  await popover.locator('button[data-date="' + parts.date + '"]').click();
  await popover.locator('select[aria-label="小时"]').selectOption(parts.hour);
  await popover.locator('select[aria-label="分钟"]').selectOption(parts.minute);
  await popover.getByRole("button", { name: "完成" }).click();
  await page.locator(POPOVER).waitFor({ state: "detached", timeout: 10000 }).catch(() => undefined);
  const actual = (await trigger.getAttribute("data-value")) ?? "";
  if (Date.parse(actual) !== Date.parse(iso)) {
    throw new Error("日期选择器写回值不符：期望 " + iso + "（" + Date.parse(iso) + "），实际 " + actual);
  }
  return actual;
}

/** 打开选择面板点「清除」，把可空日期字段清空。 */
export async function clearDateTime(page, target) {
  const trigger = asLocator(page, target);
  await trigger.waitFor({ timeout: 20000 });
  await trigger.click();
  const popover = page.locator(POPOVER).last();
  await popover.locator("[data-month]").first().waitFor({ timeout: 10000 });
  await popover.getByRole("button", { name: "清除" }).click();
  await page.locator(POPOVER).waitFor({ state: "detached", timeout: 10000 }).catch(() => undefined);
  return (await trigger.getAttribute("data-value")) ?? "";
}

/** 打开面板检查控件结构（42 个日格、小时/分钟下拉、月份标签、可选「现在」/「清除」按钮），然后点「完成」收起。 */
export async function inspectDateTimePicker(page, target) {
  const trigger = asLocator(page, target);
  await trigger.waitFor({ timeout: 20000 });
  await trigger.click();
  const popover = page.locator(POPOVER).last();
  await popover.locator("[data-month]").first().waitFor({ timeout: 10000 });
  const result = {
    dayButtons: await popover.locator("button[data-date]").count(),
    hourSelect: await popover.locator('select[aria-label="小时"]').count(),
    minuteSelect: await popover.locator('select[aria-label="分钟"]').count(),
    month: (await popover.locator("[data-month]").first().getAttribute("data-month")) ?? "",
    hasNow: (await popover.getByRole("button", { name: "现在" }).count()) === 1,
    hasClear: (await popover.getByRole("button", { name: "清除" }).count()) === 1,
  };
  await popover.getByRole("button", { name: "完成" }).click();
  await page.locator(POPOVER).waitFor({ state: "detached", timeout: 10000 }).catch(() => undefined);
  return result;
}

const pickerLocator = (page) => page.locator(POPOVER).last();

async function walkToMonth(page, popover, month) {
  for (let step = 0; step < 600; step += 1) {
    const current = await popover.locator("[data-month]").first().getAttribute("data-month");
    if (current === month) break;
    if (current < month) {
      await popover.getByRole("button", { name: "下个月" }).click();
    } else {
      await popover.getByRole("button", { name: "上个月" }).click();
    }
  }
  const now = await popover.locator("[data-month]").first().getAttribute("data-month");
  if (now !== month) throw new Error("日期选择器翻月未到目标月份：" + month + "（当前 " + now + "）");
}

/** 读出日期选择器当前的 YYYY-MM-DD 值（data-value）。 */
export async function getDate(page, target) {
  const trigger = asLocator(page, target);
  await trigger.waitFor({ timeout: 20000 });
  return (await trigger.getAttribute("data-value")) ?? "";
}

/** 打开日期选择器面板并点选 ymd（YYYY-MM-DD）。 */
export async function setDate(page, target, ymd) {
  const trigger = asLocator(page, target);
  await trigger.waitFor({ timeout: 20000 });
  await trigger.click();
  const popover = pickerLocator(page);
  await popover.locator("[data-month]").first().waitFor({ timeout: 10000 });
  await walkToMonth(page, popover, ymd.slice(0, 7));
  await popover.locator('button[data-date="' + ymd + '"]').click();
  await popover.getByRole("button", { name: "完成" }).click();
  await page.locator(POPOVER).waitFor({ state: "detached", timeout: 10000 }).catch(() => undefined);
  const actual = (await trigger.getAttribute("data-value")) ?? "";
  if (actual !== ymd) throw new Error("日期选择器写回值不符：期望 " + ymd + "，实际 " + actual);
  return actual;
}

/** 打开日期选择器面板检查结构（42 个日格、月份标签、「今天」/「清除」按钮），然后点「完成」收起。 */
export async function inspectDatePicker(page, target) {
  const trigger = asLocator(page, target);
  await trigger.waitFor({ timeout: 20000 });
  await trigger.click();
  const popover = pickerLocator(page);
  await popover.locator("[data-month]").first().waitFor({ timeout: 10000 });
  const result = {
    dayButtons: await popover.locator("button[data-date]").count(),
    month: (await popover.locator("[data-month]").first().getAttribute("data-month")) ?? "",
    hasToday: (await popover.getByRole("button", { name: "今天" }).count()) === 1,
    hasClear: (await popover.getByRole("button", { name: "清除" }).count()) === 1,
    timeSelects: await popover.locator("select").count(),
  };
  await popover.getByRole("button", { name: "完成" }).click();
  await page.locator(POPOVER).waitFor({ state: "detached", timeout: 10000 }).catch(() => undefined);
  return result;
}
