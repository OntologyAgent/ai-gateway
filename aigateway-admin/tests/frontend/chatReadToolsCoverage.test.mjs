import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const sourceRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "src");
const readSource = (...parts) => readFileSync(join(sourceRoot, ...parts), "utf8");

const appSource = readSource("App.tsx");
const sidebarSource = readSource("components", "app", "AppSidebar.tsx");
const onboardingSource = readSource("pages", "Onboarding.tsx");

function between(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, "找不到片段起点：" + startMarker);
  const end = source.indexOf(endMarker, start);
  assert.ok(end > start, "找不到片段终点：" + endMarker);
  return source.slice(start, end);
}

test("AC-3 页面线：入驻页路由与侧栏入口改挂 onboarding.read 只读动作", () => {
  assert.match(
    appSource,
    /<Route path="onboarding" element=\{<RequireAction action="onboarding\.read"><Onboarding \/><\/RequireAction>\} \/>/,
    "入驻页路由必须由 onboarding.read 放行",
  );
  assert.doesNotMatch(
    appSource,
    /<Route path="onboarding" element=\{<RequireAction action="onboarding\.write">/,
    "入驻页路由不能继续只挂 onboarding.write",
  );
  const sidebarItem = sidebarSource
    .split("\n")
    .find((line) => line.includes('to: "/onboarding"'));
  assert.ok(sidebarItem, "侧栏缺少账号入驻入口");
  assert.match(sidebarItem, /action:\s*"onboarding\.read"/, "账号入驻侧栏入口必须按 onboarding.read 显示");
  assert.doesNotMatch(sidebarItem, /onboarding\.write/, "账号入驻侧栏入口不能继续按 onboarding.write 显示");
});

test("AC-3 页面线：入驻页按 onboarding.read 放行，写控件按 onboarding.write 控制", () => {
  const pageGate = between(onboardingSource, "export function Onboarding()", "function OnboardingContent()");
  assert.match(pageGate, /can\("onboarding\.read"\)/, "Onboarding 页面门禁必须检查 onboarding.read");
  assert.doesNotMatch(pageGate, /can\("onboarding\.write"\)/, "Onboarding 页面门禁不能仍只检查 onboarding.write");
  assert.match(pageGate, /TableState kind="forbidden"/, "无 onboarding.read 时展示无权限态");

  assert.match(
    onboardingSource,
    /canWrite\s*=\s*can\("onboarding\.write"\)|can\("onboarding\.write"\)/,
    "页面必须按 onboarding.write 判断写能力",
  );

  // 保存、测试发送、重试等写控件必须放在写权限判断内；无写权限时仍可只读展示页面数据。
  const writeLabels = [
    "保存邮件配置",
    "发送测试邮件",
    "预览模板",
    "保存模板",
    "恢复默认",
    "测试发送",
    "保存策略",
    "重试投递",
  ];
  for (const label of writeLabels) {
    const needle = `"${label}"`;
    let cursor = 0;
    let gated = false;
    let found = false;
    while (true) {
      const index = onboardingSource.indexOf(needle, cursor);
      if (index < 0) break;
      found = true;
      const window = onboardingSource.slice(Math.max(0, index - 900), index);
      if (window.includes("canWrite") || window.includes('can("onboarding.write")')) {
        gated = true;
        break;
      }
      cursor = index + needle.length;
    }
    assert.ok(found, `写控件文案丢失：${label}`);
    assert.ok(gated, `写控件未按 onboarding.write 隐藏：${label}`);
  }
});
