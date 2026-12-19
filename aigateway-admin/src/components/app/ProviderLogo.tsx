import { Box, Bot, Brain, Cloud, Cpu, Feather, Globe, Hexagon, Orbit, Sparkles, Zap, type LucideIcon } from "lucide-react";
import { cn } from "@/lib/utils";

type Glyph = { name: string; label: string; Icon: LucideIcon };

/** 内置图标集。库里只存图标名，页面按名字来这张表里找图形；都是中性图形，不放任何厂家的标志。
 *  要加一枚就在这里加一行，不用动网关。 */
export const LOGO_GLYPHS: readonly Glyph[] = [
  { name: "sparkles", label: "星光", Icon: Sparkles },
  { name: "zap", label: "闪电", Icon: Zap },
  { name: "bot", label: "机器人", Icon: Bot },
  { name: "brain", label: "大脑", Icon: Brain },
  { name: "cloud", label: "云朵", Icon: Cloud },
  { name: "cpu", label: "芯片", Icon: Cpu },
  { name: "globe", label: "地球", Icon: Globe },
  { name: "hexagon", label: "六边形", Icon: Hexagon },
  { name: "orbit", label: "星轨", Icon: Orbit },
  { name: "box", label: "方块", Icon: Box },
  { name: "feather", label: "羽毛", Icon: Feather },
];

/** 八个预设品牌色：前四个沿用项目自己的语义色，后面的偏冷，压白字都看得清。 */
export const LOGO_COLORS = ["#1f5fa8", "#2c7a5a", "#a9762a", "#b91c1c", "#6d5fc2", "#0f8a9e", "#c2567a", "#5b6b7a"] as const;

/** 品牌色只有长成 #RRGGBB 才拿去当样式。它来自登记库、会原样进 style，形状必须卡死。 */
export const LOGO_COLOR_RE = /^#[0-9a-fA-F]{6}$/;

/** 图标名写成中文；查不到的名字原样返回（库里存的可能是别的版本起的名）。 */
export function logoGlyphLabel(logo: string): string {
  return LOGO_GLYPHS.find((glyph) => glyph.name === logo)?.label ?? logo;
}

/** 接入方的图标：有图标名就按品牌色画图形；名字查不到或没设，退回显示名称首字的圆角方块。
 *  只存名字，不放品牌标志，不存图片地址，也不往外发请求。 */
export function ProviderLogo({
  logo,
  name,
  logoColor,
  className,
}: {
  logo?: string | null;
  name?: string | null;
  logoColor?: string | null;
  className?: string;
}) {
  const Icon = logo ? LOGO_GLYPHS.find((glyph) => glyph.name === logo)?.Icon : undefined;
  const color = logoColor && LOGO_COLOR_RE.test(logoColor) ? logoColor : undefined;
  // 按字符取首字：中文名、带音标的名字都不会被截成半个
  const initial = Array.from((name ?? "").trim())[0] ?? "·";
  return (
    <span
      title={logo && Icon ? logoGlyphLabel(logo) : undefined}
      className={cn(
        "inline-grid size-5 shrink-0 place-items-center overflow-hidden rounded-[6px] text-[length:var(--text-caption)] leading-none font-semibold text-white",
        !color && (Icon ? "bg-primary/85" : "bg-foreground/10 text-foreground"),
        className,
      )}
      style={color ? { backgroundColor: color } : undefined}
    >
      {Icon ? <Icon className="size-3" strokeWidth={2} /> : initial}
    </span>
  );
}
