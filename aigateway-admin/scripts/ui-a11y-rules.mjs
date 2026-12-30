// 运行时状态表达检查的纯函数规则：颜色解析、透明合成、WCAG 2.2 相对亮度与对比度阈值。
// 浏览器脚本只采集计算样式与背景层，判定统一在 Node 侧用本模块完成，便于单测。

const WHITE = { r: 255, g: 255, b: 255, a: 1 };

export function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

function linearToSrgb(channel) {
  const value = clamp(channel, 0, 1);
  return (value <= 0.0031308 ? 12.92 * value : 1.055 * Math.pow(value, 1 / 2.4) - 0.055) * 255;
}

/** Oklab 转到 sRGB（Chrome 对 color-mix 的 computed 值输出 oklab()/oklch()）。 */
function oklabToRgb(L, a, b, alpha = 1) {
  const l_ = L + 0.3963377774 * a + 0.2158037573 * b;
  const m_ = L - 0.1055613458 * a - 0.0638541728 * b;
  const s_ = L - 0.0894841775 * a - 1.291485548 * b;
  const l = l_ ** 3;
  const m = m_ ** 3;
  const s = s_ ** 3;
  const r = 4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s;
  const g = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s;
  const bl = -0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s;
  return { r: linearToSrgb(r), g: linearToSrgb(g), b: linearToSrgb(bl), a: clamp(alpha, 0, 1) };
}

/** 解析计算样式里出现的颜色字符串：rgb()/rgba()/#hex/transparent/color(srgb ...)/oklab()/oklch()。 */
export function parseColor(raw) {
  if (typeof raw !== "string") return null;
  const text = raw.trim().toLowerCase();
  if (!text || text === "none") return null;
  if (text === "transparent") return { ...WHITE, a: 0 };
  const hex = /^#([0-9a-f]{3,8})$/.exec(text);
  if (hex) {
    const value = hex[1];
    const expand = (ch) => ch + ch;
    let r;
    let g;
    let b;
    let a = 1;
    if (value.length === 3 || value.length === 4) {
      r = parseInt(expand(value[0]), 16);
      g = parseInt(expand(value[1]), 16);
      b = parseInt(expand(value[2]), 16);
      if (value.length === 4) a = parseInt(expand(value[3]), 16) / 255;
    } else if (value.length === 6 || value.length === 8) {
      r = parseInt(value.slice(0, 2), 16);
      g = parseInt(value.slice(2, 4), 16);
      b = parseInt(value.slice(4, 6), 16);
      if (value.length === 8) a = parseInt(value.slice(6, 8), 16) / 255;
    } else {
      return null;
    }
    return { r, g, b, a };
  }
  const fn = /^(rgba?|color|oklab|oklch)\(([^)]+)\)$/.exec(text);
  if (!fn) return null;
  const body = fn[2].trim();
  if (fn[1] === "oklab" || fn[1] === "oklch") {
    const split = body.split("/");
    const channels = split[0].trim().split(/\s+/).filter(Boolean).map(parseFloat);
    if (channels.length < 3 || channels.some(Number.isNaN)) return null;
    const alpha = split[1] !== undefined ? clamp(parseFloat(split[1].replace("%", "")) / (split[1].includes("%") ? 100 : 1), 0, 1) : 1;
    if (fn[1] === "oklch") {
      const hue = (channels[2] * Math.PI) / 180;
      return oklabToRgb(channels[0], channels[1] * Math.cos(hue), channels[1] * Math.sin(hue), alpha);
    }
    return oklabToRgb(channels[0], channels[1], channels[2], alpha);
  }
  if (fn[1] === "color") {
    const parts = body.split(/[\s/]+/).filter(Boolean);
    if (parts.length < 4 || !parts[0].startsWith("srgb")) return null;
    const nums = parts.slice(1);
    const parse = (value) => (value.endsWith("%") ? parseFloat(value) / 100 : parseFloat(value));
    const r = clamp(parse(nums[0]), 0, 1) * 255;
    const g = clamp(parse(nums[1]), 0, 1) * 255;
    const b = clamp(parse(nums[2]), 0, 1) * 255;
    const a = nums[3] !== undefined ? clamp(parse(nums[3].replace("%", "")) / (nums[3].includes("%") ? 100 : 1), 0, 1) : 1;
    return { r, g, b, a };
  }
  const bodyNoSlash = body.replace(/\//g, " / ");
  let alpha = 1;
  let parts = bodyNoSlash.split(",").map((part) => part.trim());
  if (parts.length === 1) {
    const slash = bodyNoSlash.split(/\s*\/\s*/);
    const channels = slash[0].split(/\s+/).filter(Boolean);
    if (slash[1] !== undefined) alpha = clamp(parseFloat(slash[1]), 0, 1);
    parts = [...channels, String(alpha)];
  } else if (parts.length === 3) {
    parts.push("1");
  }
  if (parts.length < 4) return null;
  const channel = (value) => {
    const trimmed = value.trim();
    if (trimmed.endsWith("%")) return clamp(parseFloat(trimmed) / 100, 0, 1) * 255;
    return clamp(parseFloat(trimmed), 0, 255);
  };
  const r = channel(parts[0]);
  const g = channel(parts[1]);
  const b = channel(parts[2]);
  let a = alpha;
  const alphaText = parts[3].replace("%", "");
  const alphaValue = parseFloat(alphaText);
  if (!Number.isNaN(alphaValue)) a = clamp(parts[3].includes("%") ? alphaValue / 100 : alphaValue, 0, 1);
  if ([r, g, b, a].some((value) => Number.isNaN(value))) return null;
  return { r, g, b, a };
}

/** 把半透明前景叠在不透明背景上，返回不透明合成色。 */
export function compositeOver(fg, bg) {
  const base = bg ?? WHITE;
  const alpha = clamp(fg.a ?? 1, 0, 1);
  return {
    r: fg.r * alpha + base.r * (1 - alpha),
    g: fg.g * alpha + base.g * (1 - alpha),
    b: fg.b * alpha + base.b * (1 - alpha),
    a: 1,
  };
}

function linearChannel(value) {
  const channel = clamp(value / 255, 0, 1);
  return channel <= 0.03928 ? channel / 12.92 : Math.pow((channel + 0.055) / 1.055, 2.4);
}

export function relativeLuminance(color) {
  const opaque = compositeOver(color, WHITE);
  return 0.2126 * linearChannel(opaque.r) + 0.7152 * linearChannel(opaque.g) + 0.0722 * linearChannel(opaque.b);
}

export function contrastRatio(a, b) {
  const la = relativeLuminance(a);
  const lb = relativeLuminance(b);
  const lighter = Math.max(la, lb);
  const darker = Math.min(la, lb);
  return (lighter + 0.05) / (darker + 0.05);
}

/** WCAG 2.2：大字号文本 = 至少 24px（18pt），或至少 18.66px（14pt）且粗体（>=700）。 */
export function isLargeText({ fontSizePx, fontWeight = 400 }) {
  return fontSizePx >= 24 || (fontSizePx >= 18.66 && fontWeight >= 700);
}

export function requiredTextContrast(textMetrics) {
  return isLargeText(textMetrics) ? 3 : 4.5;
}

export function round2(value) {
  return Math.round(value * 100) / 100;
}

/** 文本对比度判定：取所有候选背景里最差的一个。 */
export function evaluateTextContrast({ foreground, backgrounds, fontSizePx, fontWeight, opacity = 1 }) {
  const required = requiredTextContrast({ fontSizePx, fontWeight });
  const fg = parseColor(foreground);
  if (!fg) return { ratio: null, required, pass: true };
  const alpha = clamp((fg.a ?? 1) * clamp(opacity, 0, 1), 0, 1);
  const candidates = backgrounds.length > 0 ? backgrounds : ["rgb(255, 255, 255)"];
  let worst = Infinity;
  for (const background of candidates) {
    const bg = parseColor(background);
    if (!bg) continue;
    const opaqueBg = compositeOver(bg, WHITE);
    const effectiveFg = alpha >= 1 ? { ...fg, a: 1 } : compositeOver({ ...fg, a: alpha }, opaqueBg);
    const ratio = contrastRatio(effectiveFg, opaqueBg);
    if (ratio < worst) worst = ratio;
  }
  if (!Number.isFinite(worst)) return { ratio: null, required, pass: true };
  return { ratio: round2(worst), required, pass: worst + 1e-9 >= required };
}

/** 非文本图形对比度判定（状态指示、控件边界、焦点环）：至少 3:1。 */
export function evaluateNonTextContrast({ foreground, backgrounds }) {
  const required = 3;
  const fg = parseColor(foreground);
  if (!fg) return { ratio: null, required, pass: true };
  const candidates = backgrounds.length > 0 ? backgrounds : ["rgb(255, 255, 255)"];
  let worst = Infinity;
  for (const background of candidates) {
    const bg = parseColor(background);
    if (!bg) continue;
    const opaqueBg = compositeOver(bg, WHITE);
    const effectiveFg = (fg.a ?? 1) >= 1 ? { ...fg, a: 1 } : compositeOver(fg, opaqueBg);
    const ratio = contrastRatio(effectiveFg, opaqueBg);
    if (ratio < worst) worst = ratio;
  }
  if (!Number.isFinite(worst)) return { ratio: null, required, pass: true };
  return { ratio: round2(worst), required, pass: worst + 1e-9 >= required };
}

/** 把 aria-hidden / 隐藏元素之外的可见文本、背景层归一成可判定的结构（浏览器侧采集时用同样字段）。 */
export function backgroundCandidates(layers) {
  // layers 从最外层（html）到元素自身：{ color: "rgba(...)", image: "linear-gradient(...)" }
  let candidates = [{ ...WHITE }];
  for (const layer of layers ?? []) {
    if (!layer) continue;
    const color = parseColor(layer.color);
    if (color && color.a > 0) {
      candidates = candidates.map((base) => compositeOver(color, base));
    }
    if (layer.image && layer.image !== "none") {
      const stops = [...String(layer.image).matchAll(/(?:rgba?|color)\([^)]*\)|#[0-9a-fA-F]{3,8}|transparent/gi)].map((match) =>
        parseColor(match[0]),
      ).filter(Boolean);
      if (stops.length > 0) {
        const next = [];
        for (const base of candidates) {
          for (const stop of stops) next.push(compositeOver(stop, base));
        }
        candidates = next;
      }
    }
  }
  const seen = new Set();
  const result = [];
  for (const color of candidates) {
    const key = [Math.round(color.r), Math.round(color.g), Math.round(color.b)].join(",");
    if (seen.has(key)) continue;
    seen.add(key);
    result.push(`rgb(${Math.round(color.r)}, ${Math.round(color.g)}, ${Math.round(color.b)})`);
  }
  return result;
}
