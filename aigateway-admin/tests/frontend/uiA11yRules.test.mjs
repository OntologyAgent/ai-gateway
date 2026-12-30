import test from "node:test";
import assert from "node:assert/strict";
import {
  backgroundCandidates,
  compositeOver,
  contrastRatio,
  evaluateNonTextContrast,
  evaluateTextContrast,
  isLargeText,
  parseColor,
  requiredTextContrast,
} from "../../scripts/ui-a11y-rules.mjs";

// AC-3 运行时状态表达检查的规则单测：WCAG 2.2 AA 对比度算法与阈值、透明/渐变背景合成。
test("对比度公式：黑白 21:1，常见令牌在白色背景上的判定", () => {
  const white = parseColor("#ffffff");
  const black = parseColor("#000000");
  assert.equal(Math.round(contrastRatio(white, black)), 21);
  assert.equal(evaluateTextContrast({ foreground: "#78848f", backgrounds: ["#ffffff"], fontSizePx: 12, fontWeight: 400 }).ratio, 3.82);
  assert.equal(evaluateTextContrast({ foreground: "#78848f", backgrounds: ["#ffffff"], fontSizePx: 12, fontWeight: 400 }).pass, false);
  assert.equal(evaluateTextContrast({ foreground: "#1f5fa8", backgrounds: ["#ffffff"], fontSizePx: 12, fontWeight: 400 }).pass, true);
  assert.equal(evaluateTextContrast({ foreground: "#b91c1c", backgrounds: ["#ffffff"], fontSizePx: 12, fontWeight: 400 }).pass, true);
});

test("WCAG 2.2 大字号阈值：24px 或 18.66px 且 >=700；普通文本需 4.5:1", () => {
  assert.equal(isLargeText({ fontSizePx: 24, fontWeight: 400 }), true);
  assert.equal(isLargeText({ fontSizePx: 18.66, fontWeight: 700 }), true);
  assert.equal(isLargeText({ fontSizePx: 18.66, fontWeight: 600 }), false);
  assert.equal(isLargeText({ fontSizePx: 16, fontWeight: 700 }), false);
  assert.equal(requiredTextContrast({ fontSizePx: 12, fontWeight: 400 }), 4.5);
  assert.equal(requiredTextContrast({ fontSizePx: 24, fontWeight: 400 }), 3);
  assert.equal(evaluateTextContrast({ foreground: "#a9762a", backgrounds: ["#ffffff"], fontSizePx: 24, fontWeight: 400 }).pass, true);
  assert.equal(evaluateTextContrast({ foreground: "#a9762a", backgrounds: ["#ffffff"], fontSizePx: 18.66, fontWeight: 700 }).pass, true);
  assert.equal(evaluateTextContrast({ foreground: "#a9762a", backgrounds: ["#ffffff"], fontSizePx: 18.66, fontWeight: 600 }).pass, false);
});

test("透明前景与元素透明度按实际合成色计算对比度", () => {
  const composited = compositeOver({ r: 22, g: 32, b: 43, a: 0.4 }, { r: 255, g: 255, b: 255, a: 1 });
  assert.equal(Math.round(composited.r), 162);
  assert.equal(Math.round(composited.g), 166);
  assert.equal(Math.round(composited.b), 170);
  const nonText = evaluateNonTextContrast({ foreground: "rgba(22, 32, 43, 0.4)", backgrounds: ["rgb(255, 255, 255)"] });
  assert.equal(nonText.ratio, 2.45);
  assert.equal(nonText.required, 3);
  assert.equal(nonText.pass, false);
  const faded = evaluateTextContrast({ foreground: "#16202b", backgrounds: ["#ffffff"], fontSizePx: 12, fontWeight: 400, opacity: 0.5 });
  assert.equal(faded.ratio, 3.24);
  assert.equal(faded.pass, false);
});

test("渐变与玻璃背景逐层合成，取最差候选背景", () => {
  const candidates = backgroundCandidates([
    { color: "rgb(234, 238, 244)", image: "none" },
    {
      color: "rgba(0, 0, 0, 0)",
      image: "linear-gradient(180deg, rgba(255, 255, 255, 0.72), rgba(255, 255, 255, 0.5))",
    },
  ]);
  assert.deepEqual(candidates, ["rgb(249, 250, 252)", "rgb(245, 247, 250)"]);
  const judged = evaluateTextContrast({
    foreground: "#98a3ad",
    backgrounds: candidates,
    fontSizePx: 10.5,
    fontWeight: 400,
  });
  assert.equal(judged.pass, false);
  assert.ok(judged.ratio < 2.6);
});

test("颜色解析：rgb/rgba/#hex/transparent/color(srgb)/oklab/oklch 与非法值", () => {
  assert.deepEqual(parseColor("transparent"), { r: 255, g: 255, b: 255, a: 0 });
  assert.deepEqual(parseColor("#abc"), { r: 170, g: 187, b: 204, a: 1 });
  const srgb = parseColor("color(srgb 0.5 0.2 0.1 / 0.5)");
  assert.equal(srgb.a, 0.5);
  assert.equal(Math.round(srgb.r), 128);
  const oklab = parseColor("oklab(0.485161 -0.0354298 -0.1285 / 0.5)");
  assert.equal(Math.round(oklab.r), 31);
  assert.equal(Math.round(oklab.g), 95);
  assert.equal(Math.round(oklab.b), 168);
  assert.equal(oklab.a, 0.5);
  const oklch = parseColor("oklch(0.6 0.1 240)");
  assert.ok(oklch && oklch.a === 1 && oklch.b > oklch.r);
  assert.equal(parseColor("not-a-color"), null);
  assert.equal(parseColor("rgb(1, 2)"), null);
  // color-mix 计算值里的焦点环 50% primary：#1f5fa8 over white ≈ 2.27:1，低于 3:1
  const ring = evaluateNonTextContrast({
    foreground: "oklab(0.485161 -0.0354298 -0.1285 / 0.5)",
    backgrounds: ["rgb(255, 255, 255)"],
  });
  assert.equal(ring.ratio, 2.27);
  assert.equal(ring.pass, false);
});
