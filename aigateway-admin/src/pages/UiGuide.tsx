import { useState, type ReactNode } from "react";
import { Check, Copy, Palette, Plus } from "pulsoicon-react";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { DatePicker } from "@/components/ui/date-picker";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Separator } from "@/components/ui/separator";
import { Sheet, SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { FormField } from "@/components/app/FormField";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { MetricCard } from "@/components/app/MetricCard";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TablePagination } from "@/components/app/TablePagination";
import { TableState } from "@/components/app/TableState";
import { cn } from "@/lib/utils";

const NAV = [
  ["principles", "原则"],
  ["colors", "颜色"],
  ["type", "字阶"],
  ["surface", "材质与圆角"],
  ["buttons", "按钮"],
  ["tabs", "页签"],
  ["forms", "表单"],
  ["badges", "状态与徽标"],
  ["cards", "卡片与指标"],
  ["tables", "表格与四态"],
  ["overlays", "弹层与浮层"],
  ["rules", "写法与禁忌"],
] as const;

const COLOR_TOKENS: { token: string; value: string; usage: string }[] = [
  { token: "--background", value: "#eaeef4", usage: "页面底色（叠加径向渐变）" },
  { token: "--foreground", value: "#16202b", usage: "正文、标题" },
  { token: "--card", value: "#ffffff", usage: "卡片、弹层、激活胶囊" },
  { token: "--primary", value: "#1f5fa8", usage: "主操作、焦点环、链接" },
  { token: "--muted", value: "#f1f4f8", usage: "轨道、次级底" },
  { token: "--muted-foreground", value: "#78848f", usage: "说明文字" },
  { token: "--border", value: "rgba(22,32,43,.09)", usage: "分割线、描边" },
  { token: "--destructive", value: "#b91c1c", usage: "错误、危险操作" },
  { token: "--ok", value: "#2c7a5a", usage: "正常、启用、成功" },
  { token: "--warn", value: "#a9762a", usage: "待重载、警告" },
  { token: "--off", value: "#aab3bc", usage: "停用、离线" },
  { token: "--ink-2", value: "#3c4956", usage: "次级正文" },
  { token: "--faint", value: "#98a3ad", usage: "表头、辅助信息" },
  { token: "--sidebar", value: "rgba(255,255,255,.5)", usage: "侧栏磨砂底" },
];

const TYPE_SCALE: { token: string; px: string; usage: string; sample: string; className: string }[] = [
  { token: "--text-page-title", px: "22px", usage: "页面主标题", sample: "UI 视觉手册", className: "text-[length:var(--text-page-title)] font-semibold leading-tight tracking-tight" },
  { token: "--text-sheet-title", px: "14.5px", usage: "抽屉 / 分区标题", sample: "官方计价草案", className: "text-[length:var(--text-sheet-title)] font-semibold" },
  { token: "--text-dialog-title", px: "15px", usage: "对话框标题", sample: "确认发布", className: "text-[length:var(--text-dialog-title)] font-medium" },
  { token: "--text-body", px: "13px", usage: "正文", sample: "用量以事件明细为准。", className: "text-[length:var(--text-body)]" },
  { token: "--text-page-desc", px: "12.5px", usage: "页面说明", sample: "统一视觉与组件基准，避免各页各写一套。", className: "text-[length:var(--text-page-desc)] text-muted-foreground" },
  { token: "--text-control", px: "12.5px", usage: "控件文字（按钮、输入、页签）", sample: "保存渠道", className: "text-[length:var(--text-control)] font-medium" },
  { token: "--text-section-title", px: "12px", usage: "区块 / 卡片标题", sample: "分摊结果", className: "text-[length:var(--text-section-title)] font-medium" },
  { token: "--text-table", px: "11.5px", usage: "表格正文、紧凑说明", sample: "succeeded · 1.26s", className: "text-[length:var(--text-table)] text-ink-2" },
  { token: "--text-table-head", px: "10.5px", usage: "表头（大写 + 0.09em）", sample: "Model Group", className: "text-[length:var(--text-table-head)] font-medium tracking-table-head text-faint uppercase" },
  { token: "--text-caption", px: "10.5px", usage: "辅助、徽标、表头提示", sample: "未纳入本次发布", className: "text-[length:var(--text-caption)] text-faint" },
  { token: "--text-mono", px: "11.5px", usage: "等宽 ID、金额、时间", sample: "req_01HX8K2M9Q", className: "font-mono text-[length:var(--text-mono)] text-ink-2" },
];

const TABLE_ROWS = [
  { id: "ep-deepseek-01", model: "deepseek-v4-pro", calls: 1284, cost: "$4.21", state: "ok" as const, label: "启用" },
  { id: "ep-deepseek-02", model: "deepseek-flash", calls: 642, cost: "$0.87", state: "ok" as const, label: "启用" },
  { id: "ep-openai-03", model: "gpt-5.1", calls: 96, cost: "$2.05", state: "pending" as const, label: "待重载" },
  { id: "ep-legacy-04", model: "deepseek-v3", calls: 0, cost: "—", state: "off" as const, label: "已停用" },
];

const TABS_SNIPPET = `import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

<Tabs value={tab} onValueChange={(value) => setTab(value as Tab)} className="gap-0">
  <TabsList aria-label="告警与通知" className="mb-4">
    <TabsTrigger value="events">告警事件与投递</TabsTrigger>
    <TabsTrigger value="rules">告警规则</TabsTrigger>
  </TabsList>
  <TabsContent value="events">…</TabsContent>
  <TabsContent value="rules">…</TabsContent>
</Tabs>`;

const INLINE_TABS_SNIPPET = `<Tabs value={dim} onValueChange={setDim} className="contents">
  <TabsList aria-label="分摊维度">
    <TabsTrigger value="org">按组织</TabsTrigger>
    <TabsTrigger value="project">按项目</TabsTrigger>
  </TabsList>
</Tabs>`;

const TOKEN_SNIPPET = `<h1 className="text-[length:var(--text-page-title)] font-semibold tracking-tight">页面标题</h1>
<p className="text-[length:var(--text-page-desc)] text-muted-foreground">页面说明</p>
<span className="text-[length:var(--text-table)] tabular-nums">{count}</span>`;

const FORM_SNIPPET = `<FormField id="key-name" label="密钥名称" required help="仅用于列表展示，可随时修改。">
  <Input id="key-name" value={name} onChange={(event) => setName(event.target.value)} />
</FormField>

<FormField id="key-id" label="编号" error="编号格式不正确，示例：key-01">
  <Input id="key-id" value={id} onChange={(event) => setId(event.target.value)} />
</FormField>`;

function Section({
  id,
  index,
  title,
  description,
  children,
}: {
  id: string;
  index: string;
  title: string;
  description: string;
  children: ReactNode;
}) {
  return (
    <section id={id} className="glass scroll-mt-4 rounded-card p-5">
      <div className="mb-4 flex items-start gap-3 border-b border-border/70 pb-3.5">
        <span className="mt-0.5 inline-flex size-7 shrink-0 items-center justify-center rounded-lg bg-primary/10 font-mono text-[length:var(--text-caption)] font-semibold text-primary">
          {index}
        </span>
        <div className="min-w-0">
          <h2 className="text-[length:var(--text-sheet-title)] font-semibold tracking-tight">{title}</h2>
          <p className="mt-0.5 text-[length:var(--text-table)] text-muted-foreground">{description}</p>
        </div>
      </div>
      {children}
    </section>
  );
}

function Demo({ title, children, className }: { title?: string; children: ReactNode; className?: string }) {
  return (
    <div className={cn("rounded-ctl border border-border bg-white/55 p-4", className)}>
      {title ? (
        <div className="mb-3 text-[length:var(--text-caption)] font-medium tracking-table-head text-faint">{title}</div>
      ) : null}
      {children}
    </div>
  );
}

function CodeBlock({ code, label = "tsx" }: { code: string; label?: string }) {
  const [copied, setCopied] = useState(false);
  const copy = () => {
    navigator.clipboard?.writeText(code).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    }).catch(() => {});
  };
  return (
    <div className="overflow-hidden rounded-ctl border border-border bg-foreground/[0.03]">
      <div className="flex items-center justify-between border-b border-border/70 px-3 py-1.5">
        <span className="font-mono text-[length:var(--text-caption)] text-faint">{label}</span>
        <Button type="button" variant="ghost" size="xs" className="h-6 text-muted-foreground" onClick={copy}>
          {copied ? <Check className="size-3" /> : <Copy className="size-3" />}
          {copied ? "已复制" : "复制"}
        </Button>
      </div>
      <pre className="overflow-x-auto p-3 font-mono text-[length:var(--text-caption)] leading-relaxed text-ink-2">
        <code>{code}</code>
      </pre>
    </div>
  );
}

function Bullet({ tone, children }: { tone: "ok" | "bad"; children: ReactNode }) {
  return (
    <li className="flex items-start gap-2 text-[length:var(--text-table)] leading-relaxed text-ink-2">
      <span
        className={cn(
          "mt-1.25 inline-flex size-3.5 shrink-0 items-center justify-center rounded-full text-[length:var(--text-caption)]",
          tone === "ok" ? "bg-ok/12 text-ok" : "bg-destructive/10 text-destructive",
        )}
        aria-hidden="true"
      >
        {tone === "ok" ? "✓" : "×"}
      </span>
      <span>{children}</span>
    </li>
  );
}

export function UiGuide() {
  const [guideTab, setGuideTab] = useState<"overview" | "rules" | "history">("overview");
  const [dim, setDim] = useState<"org" | "project" | "model" | "key">("org");
  const [name, setName] = useState("对话应用密钥");
  const [keyId, setKeyId] = useState("key-01x");
  const [kind, setKind] = useState("openai_chat");
  const [date, setDate] = useState("2026-12-21");
  const [note, setNote] = useState("按官方价目表核对后发布。");
  const [dialogOpen, setDialogOpen] = useState(false);
  const [sheetOpen, setSheetOpen] = useState(false);
  const [pageOffset, setPageOffset] = useState(0);
  const [menuValue, setMenuValue] = useState("占位");

  const dimLabel = { org: "按组织", project: "按项目", model: "按模型", key: "按密钥" }[dim];

  return (
    <div className="mx-auto max-w-[1180px] space-y-5">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div className="min-w-0">
          <div className="mb-1.5 inline-flex items-center gap-1.5 rounded-full border border-border bg-white/60 px-2.5 py-0.5 text-[length:var(--text-caption)] text-faint">
            <Palette className="size-3" /> 设计系统 · v1
          </div>
          <h1 className="text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">UI 视觉手册</h1>
          <p className="mt-1 max-w-[720px] text-[length:var(--text-page-desc)] text-muted-foreground">
            AiGateway 管理面唯一的视觉与组件基准：颜色、字阶、材质、按钮、页签、表单、状态、表格与弹层都从这里取写法；页面不再各写一套。
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-[length:var(--text-table)] text-muted-foreground">
          <span className="rounded-ctl border border-border bg-white/60 px-2.5 py-1">P2 雾蓝藏青 · 磨砂</span>
          <span className="rounded-ctl border border-border bg-white/60 px-2.5 py-1">11 级字阶</span>
          <span className="rounded-ctl border border-border bg-white/60 px-2.5 py-1">1280px 验收基线</span>
        </div>
      </header>

      <nav aria-label="手册目录" className="glass-soft flex flex-wrap items-center gap-1.5 rounded-card px-3 py-2">
        {NAV.map(([anchor, label]) => (
          <a
            key={anchor}
            href={"#" + anchor}
            className="rounded-full border border-transparent px-2.5 py-1 text-[length:var(--text-table)] text-ink-2 transition-colors hover:border-border hover:bg-white/80 hover:text-primary"
          >
            {label}
          </a>
        ))}
        <span className="ml-auto font-mono text-[length:var(--text-caption)] text-faint">src/index.css · src/components/ui/*</span>
      </nav>

      <Section
        id="principles"
        index="01"
        title="设计原则"
        description="冲突时按此裁决；默认样式由组件与 token 承载，页面只组合，不覆写排版。"
      >
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {[
            ["颜色只承担三件事", "动作、状态、层级。不用紫色、纯黑纯白、高饱和渐变。"],
            ["1280px 是验收基线", "表格一屏放下，不横向滚动、不截断表头；1440px 时右侧对话面板可展开 / 收起。"],
            ["一致性高于局部好看", "同一含义全站同色、同字号、同组件；需要新形态先改公共组件并更新规范。"],
            ["密度固定", "页面内边距 26–28，卡片内 14–18，表格行高 44，表头 40。"],
            ["写操作固定三段", "计划卡 → 确认 → 结果卡；危险操作用文字按钮 + 原地二次确认，敏感操作走二次验证。"],
            ["Token 是唯一来源", "颜色、字号、圆角只消费 src/index.css 与组件默认值，页面不写字面量。"],
          ].map(([title, body]) => (
            <div key={title} className="rounded-ctl border border-border bg-white/55 p-4">
              <div className="text-[length:var(--text-section-title)] font-semibold text-ink-2">{title}</div>
              <p className="mt-1.5 text-[length:var(--text-table)] leading-relaxed text-muted-foreground">{body}</p>
            </div>
          ))}
        </div>
      </Section>

      <Section id="colors" index="02" title="颜色 Tokens" description="语义色定义在 src/index.css；状态色必须同时有文字，不单靠颜色传达含义。">
        <div className="grid gap-2.5 sm:grid-cols-2 xl:grid-cols-4">
          {COLOR_TOKENS.map((item) => (
            <div key={item.token} className="rounded-ctl border border-border bg-white/55 p-2.5">
              <div
                className="h-12 w-full rounded-lg border border-border"
                style={{ background: "var(" + item.token + ")" }}
                aria-hidden="true"
              />
              <div className="mt-2 flex items-baseline justify-between gap-2">
                <code className="font-mono text-[length:var(--text-caption)] text-ink-2">{item.token}</code>
                <span className="font-mono text-[length:var(--text-caption)] text-faint">{item.value}</span>
              </div>
              <div className="mt-0.5 text-[length:var(--text-caption)] text-muted-foreground">{item.usage}</div>
            </div>
          ))}
        </div>
      </Section>

      <Section id="type" index="03" title="字阶与字体" description="正文 Geist Variable + 苹方；ID / 金额 / 时间用等宽。统一写 text-[length:var(--text-…)]，不写 text-[12px]。">
        <div className="grid gap-2.5 md:grid-cols-2">
          {TYPE_SCALE.map((item) => (
            <div key={item.token} className="flex items-end justify-between gap-4 rounded-ctl border border-border bg-white/55 px-3.5 py-3">
              <div className="min-w-0">
                <div className={cn("truncate", item.className)}>{item.sample}</div>
                <div className="mt-1.5 font-mono text-[length:var(--text-caption)] text-faint">{item.token}</div>
              </div>
              <div className="shrink-0 text-right text-[length:var(--text-caption)] text-muted-foreground">
                <div className="font-mono">{item.px}</div>
                <div className="mt-0.5">{item.usage}</div>
              </div>
            </div>
          ))}
        </div>
        <div className="mt-3 flex flex-wrap items-center gap-3 rounded-ctl border border-border bg-white/55 px-3.5 py-3 text-[length:var(--text-table)] text-muted-foreground">
          <span className="text-ink-2">示例字体</span>
          <span className="font-sans">Geist Variable · 中文回退 PingFang SC</span>
          <span className="h-3 w-px bg-border" aria-hidden="true" />
          <span className="font-mono text-[length:var(--text-mono)]">ui-monospace · SFMono-Regular · Menlo</span>
        </div>
      </Section>

      <Section id="surface" index="04" title="材质与圆角" description="页面面板优先磨砂玻璃；同一页面不混用 glass 与 shadcn Card 两种卡片外观。">
        <div className="grid gap-3 lg:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)]">
          <Demo title="表面材质（放在着色底上才能看出磨砂）">
            <div className="rounded-ctl bg-primary/10 p-4">
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="glass rounded-card p-4">
                  <div className="text-[length:var(--text-section-title)] font-semibold">glass · rounded-card</div>
                  <p className="mt-1 text-[length:var(--text-table)] text-muted-foreground">页面主面板默认材质，带内高光与深投影。</p>
                </div>
                <div className="glass-soft rounded-card p-4">
                  <div className="text-[length:var(--text-section-title)] font-semibold">glass-soft · rounded-card</div>
                  <p className="mt-1 text-[length:var(--text-table)] text-muted-foreground">轻量容器：侧栏、目录条、次级面板。</p>
                </div>
              </div>
            </div>
          </Demo>
          <Demo title="圆角标尺">
            <div className="grid grid-cols-2 gap-3">
              {[
                ["rounded-card", "20px", "页面卡片 / 面板"],
                ["rounded-ctl", "11px", "按钮 / 输入 / 内嵌容器"],
                ["rounded-lg", "11px", "shadcn 组件默认"],
                ["rounded-tag", "7px", "标签"],
                ["rounded-chip", "5px", "行内 chip / 代码片"],
                ["rounded-mark", "4px", "复选框等小标记"],
                ["rounded-4xl", "28.6px", "Badge / 筛选胶囊"],
              ].map(([cls, px, usage]) => (
                <div key={cls} className="flex items-center gap-3">
                  <div className={cn("size-11 shrink-0 border border-primary/30 bg-primary/10", cls)} aria-hidden="true" />
                  <div className="min-w-0 text-[length:var(--text-caption)]">
                    <div className="font-mono text-ink-2">{cls} · {px}</div>
                    <div className="text-muted-foreground">{usage}</div>
                  </div>
                </div>
              ))}
            </div>
          </Demo>
        </div>
        <div className="mt-3 grid gap-3 md:grid-cols-2">
          <div className="glass rounded-card p-4">
            <div className="text-[length:var(--text-section-title)] font-semibold">推荐：glass 卡片</div>
            <p className="mt-1 text-[length:var(--text-table)] text-muted-foreground">页面主面板用 glass / glass-soft，卡片内边距 14–18。</p>
          </div>
          <Card className="shadow-none">
            <CardHeader>
              <CardTitle className="text-[length:var(--text-section-title)]">shadcn Card（另一种外观）</CardTitle>
              <CardDescription className="text-[length:var(--text-table)]">仅当整页统一使用 Card 时才用；不要与 glass 混排。</CardDescription>
            </CardHeader>
            <CardContent className="text-[length:var(--text-table)] text-muted-foreground">
              rounded-xl · bg-card · ring-1 ring-foreground/10
            </CardContent>
          </Card>
        </div>
      </Section>

      <Section id="buttons" index="05" title="按钮 Button" description="主操作每屏最多一个，用实心主色；次要动作用描边；表格行内用 ghost 文字按钮。">
        <div className="grid gap-3 lg:grid-cols-2">
          <Demo title="变体 Variant">
            <div className="flex flex-wrap items-center gap-2">
              <Button>主要操作</Button>
              <Button variant="outline" className="h-8.5">次要操作</Button>
              <Button variant="secondary">次按钮</Button>
              <Button variant="ghost">文字操作</Button>
              <Button variant="destructive">危险操作</Button>
              <Button variant="link">链接按钮</Button>
            </div>
          </Demo>
          <Demo title="尺寸与状态 Size / State">
            <div className="flex flex-wrap items-center gap-2">
              <Button size="sm">小号 sm</Button>
              <Button size="default">默认 default</Button>
              <Button size="lg" className="h-8.5">大号 lg</Button>
              <Button size="icon" aria-label="新增"><Plus animated={false} /></Button>
              <Button variant="outline" className="h-8.5"><Plus animated={false} className="mr-1 size-3.5" /> 带图标</Button>
              <Button disabled>禁用</Button>
            </div>
          </Demo>
        </div>
        <div className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-[length:var(--text-table)] text-muted-foreground">
          <span>页面主操作：<code className="font-mono text-ink-2">{'<Button className="h-8.5 bg-primary">'}</code></span>
          <span>工具栏按钮：<code className="font-mono text-ink-2">{'<Button variant="outline" className="h-8.5">'}</code></span>
          <span>行内操作：<code className="font-mono text-ink-2">{'variant="ghost" · h-7 px-2'}</code></span>
        </div>
      </Section>

      <Section id="tabs" index="06" title="页签 Tabs" description="全站唯一实现是 src/components/ui/tabs.tsx；只用 default 变体，手写 role=tab 或激活态按钮组会被测试拦截。">
        <div className="grid gap-4 xl:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)]">
          <div className="space-y-3">
            <Demo title="页面级页签（内容随页签切换）">
              <Tabs value={guideTab} onValueChange={(value) => setGuideTab(value as "overview" | "rules" | "history")} className="gap-0">
                <TabsList aria-label="手册页签示例" className="mb-3">
                  <TabsTrigger value="overview">概览</TabsTrigger>
                  <TabsTrigger value="rules">
                    规则 <span className="font-mono text-[length:var(--text-caption)] tabular-nums">3</span>
                  </TabsTrigger>
                  <TabsTrigger value="history">历史</TabsTrigger>
                </TabsList>
                <TabsContent value="overview">
                  <div className="rounded-ctl border border-border bg-white/60 px-3.5 py-3 text-[length:var(--text-table)] text-muted-foreground">
                    当前页签：概览。切换由 Radix 处理方向键、aria-selected 与焦点环。
                  </div>
                </TabsContent>
                <TabsContent value="rules">
                  <div className="rounded-ctl border border-border bg-white/60 px-3.5 py-3 text-[length:var(--text-table)] text-muted-foreground">
                    当前页签：规则。计数直接放在 TabsTrigger 内，数字用等宽字体。
                  </div>
                </TabsContent>
                <TabsContent value="history">
                  <div className="rounded-ctl border border-border bg-white/60 px-3.5 py-3 text-[length:var(--text-table)] text-muted-foreground">
                    当前页签：历史。非激活面板卸载，表单状态保存在父级 state 里。
                  </div>
                </TabsContent>
              </Tabs>
            </Demo>
            <Demo title="行内维度切换（根节点 className=contents）">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-[length:var(--text-table)] text-muted-foreground">分摊结果 · {dimLabel}</span>
                <Tabs value={dim} onValueChange={(value) => setDim(value as "org" | "project" | "model" | "key")} className="contents">
                  <TabsList aria-label="分摊维度示例">
                    <TabsTrigger value="org">按组织</TabsTrigger>
                    <TabsTrigger value="project">按项目</TabsTrigger>
                    <TabsTrigger value="model">按模型</TabsTrigger>
                    <TabsTrigger value="key">按密钥</TabsTrigger>
                  </TabsList>
                </Tabs>
              </div>
            </Demo>
            <Demo title="页签很多时：换行，不横向滚动">
              <Tabs defaultValue="deepseek-flash">
                <TabsList aria-label="模型页签示例" className="max-w-full flex-wrap justify-start">
                  {["deepseek-flash", "deepseek-v4-pro", "gpt-5.1", "gpt-5.1-mini", "claude-sonnet", "gemini-pro"].map((item) => (
                    <TabsTrigger key={item} value={item} className="font-mono">{item}</TabsTrigger>
                  ))}
                </TabsList>
              </Tabs>
            </Demo>
          </div>
          <div className="space-y-3">
            <CodeBlock code={TABS_SNIPPET} label="页面级页签参考写法" />
            <CodeBlock code={INLINE_TABS_SNIPPET} label="行内切换参考写法" />
            <div className="rounded-ctl border border-destructive/20 bg-destructive/[0.04] p-3.5">
              <div className="mb-2 text-[length:var(--text-caption)] font-medium tracking-table-head text-destructive uppercase">禁止手写</div>
              <ul className="space-y-1.5">
                <Bullet tone="bad"><code className="font-mono">role</code> 写成 <code className="font-mono">tablist</code> / <code className="font-mono">tab</code>，再手写 <code className="font-mono">aria-selected</code> 的按钮组</Bullet>
                <Bullet tone="bad"><code className="font-mono">{'<Button variant={active ? "default" : "outline"}>'}</code> 做页签</Bullet>
                <Bullet tone="bad">在页面里覆写 TabsTrigger 的字号、高度、激活底色</Bullet>
              </ul>
            </div>
          </div>
        </div>
      </Section>

      <Section id="forms" index="07" title="表单控件" description="字段统一用 FormField 包壳：标签、必填、帮助文案与字段级错误一次配齐；控件高度默认 32–36px。">
        <div className="grid gap-3 lg:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)]">
          <Demo title="可交互示例">
            <div className="grid gap-3.5 sm:grid-cols-2">
              <FormField id="guide-key-name" label="密钥名称" required help="仅用于列表展示，可随时修改。">
                <Input id="guide-key-name" value={name} onChange={(event) => setName(event.target.value)} className="h-9 rounded-ctl" />
              </FormField>
              <FormField id="guide-kind" label="协议类型" help="决定调用片段与思考参数映射。">
                <Select value={kind} onValueChange={setKind}>
                  <SelectTrigger id="guide-kind" className="h-9 w-full rounded-ctl">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="openai_chat">OpenAI Chat</SelectItem>
                    <SelectItem value="anthropic_messages">Anthropic Messages</SelectItem>
                    <SelectItem value="openai_responses">OpenAI Responses</SelectItem>
                  </SelectContent>
                </Select>
              </FormField>
              <FormField id="guide-date" label="生效日期">
                <DatePicker id="guide-date" value={date} onChange={setDate} />
              </FormField>
              <FormField id="guide-key-id" label="编号" required error="编号格式不正确，示例：key-01">
                <Input id="guide-key-id" value={keyId} onChange={(event) => setKeyId(event.target.value)} className="h-9 rounded-ctl font-mono" />
              </FormField>
              <FormField id="guide-note" label="备注" className="sm:col-span-2">
                <Textarea id="guide-note" value={note} onChange={(event) => setNote(event.target.value)} className="min-h-[76px] rounded-ctl text-[length:var(--text-control)]" />
              </FormField>
              <FormField id="guide-disabled" label="只读 / 禁用态" className="sm:col-span-2">
                <Input id="guide-disabled" value="由系统生成，不可编辑" disabled className="h-9 rounded-ctl" />
              </FormField>
            </div>
          </Demo>
          <div className="space-y-3">
            <CodeBlock code={FORM_SNIPPET} label="表单字段参考写法" />
            <div className="rounded-ctl border border-border bg-white/55 p-3.5 text-[length:var(--text-table)] leading-relaxed text-muted-foreground">
              <div className="mb-1.5 text-[length:var(--text-caption)] font-medium tracking-table-head text-faint uppercase">规则</div>
              <ul className="space-y-1.5">
                <Bullet tone="ok">必填加 <code className="font-mono">*</code> 与 sr-only「必填」，错误用 <code className="font-mono">role="alert"</code>。</Bullet>
                <Bullet tone="ok">表单单选用 Select；多选用选择卡片或原生复选框，不用 Tabs 冒充。</Bullet>
                <Bullet tone="ok">输入框默认 <code className="font-mono">h-8</code>，表单内统一 <code className="font-mono">h-9 rounded-ctl</code>。</Bullet>
              </ul>
            </div>
          </div>
        </div>
      </Section>

      <Section id="badges" index="08" title="状态与徽标" description="同一含义全站同色，且必须同时有文字；状态点只做辅助，不单独承担语义。">
        <div className="grid gap-3 lg:grid-cols-2">
          <Demo title="StatusBadge（启用 / 待重载 / 已停用）">
            <div className="flex flex-wrap items-center gap-6">
              <StatusBadge tone="ok" />
              <StatusBadge tone="pending" />
              <StatusBadge tone="off" />
            </div>
            <Separator className="my-3.5" />
            <div className="flex flex-wrap items-center gap-5 text-[length:var(--text-table)]">
              <span className="inline-flex items-center gap-2 text-ok"><span className="size-1.5 rounded-full bg-ok" />正常</span>
              <span className="inline-flex items-center gap-2 text-warn"><span className="size-1.5 rounded-full bg-warn" />待重载</span>
              <span className="inline-flex items-center gap-2 text-destructive"><span className="size-1.5 rounded-full bg-destructive" />熔断 / 失败</span>
              <span className="inline-flex items-center gap-2 text-faint"><span className="size-1.5 rounded-full bg-off" />停用 / 离线</span>
            </div>
          </Demo>
          <Demo title="Badge 变体">
            <div className="flex flex-wrap items-center gap-2">
              <Badge>默认</Badge>
              <Badge variant="secondary">次级</Badge>
              <Badge variant="outline">描边</Badge>
              <Badge variant="destructive">失败</Badge>
              <Badge variant="ghost">弱化</Badge>
              <Badge variant="link">链接</Badge>
            </div>
            <p className="mt-3 text-[length:var(--text-table)] text-muted-foreground">
              状态词用 <code className="font-mono text-ink-2">text-ok / text-warn / text-destructive / text-faint</code>；徽标本身只做标签，不替代状态文字。
            </p>
          </Demo>
        </div>
      </Section>

      <Section id="cards" index="09" title="卡片与指标" description="指标卡走 MetricCard（glass + rounded-card）；数值用等宽数字，说明放 hint。">
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
          <MetricCard label="活跃虚拟 Key" value="128" hint="较上周 +12 · 含服务账号 4 个" />
          <MetricCard label="待重载接入点" value="3" hint="保存后需在待重载页确认生效" tone="warn" />
          <MetricCard label="今日估算花费" value="$12.48" hint="按最新价格估算，用量以事件明细为准" />
        </div>
      </Section>

      <Section id="tables" index="10" title="表格与四态" description="表头由 TableHead 统一承载，正文由 Table 默认消费 --text-table（11.5px），页面不覆写字号；数字右对齐 tabular-nums，ID 用 font-mono，空值写「—」。">
        <div className="space-y-3">
          <div className="overflow-hidden rounded-card border border-border bg-white/70">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">接入点编号</TableHead>
                  <TableHead>模型</TableHead>
                  <TableHead className="text-right">请求数</TableHead>
                  <TableHead className="text-right">估算花费（USD）</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead className="text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {TABLE_ROWS.map((row) => (
                  <TableRow key={row.id} className="border-border/60 hover:bg-white/60">
                    <TableCell className="px-4.5 py-2.5 font-mono text-[length:var(--text-mono)] text-ink-2">{row.id}</TableCell>
                    <TableCell>{row.model}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">{row.calls.toLocaleString()}</TableCell>
                    <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">{row.cost}</TableCell>
                    <TableCell><StatusBadge tone={row.state}>{row.label}</StatusBadge></TableCell>
                    <TableCell className="pr-4.5 text-right">
                      <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary">
                        查看
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
          <TablePagination total={24} offset={pageOffset} limit={6} onChange={setPageOffset} />
        </div>
        <div className="mt-4">
          <div className="mb-2 text-[length:var(--text-caption)] font-medium tracking-table-head text-faint uppercase">TableState · 四态</div>
          <div className="grid gap-2.5 md:grid-cols-2 xl:grid-cols-4">
            <div className="rounded-ctl border border-border bg-white/55"><TableState kind="loading" compact title="读取接入点…" /></div>
            <div className="rounded-ctl border border-border bg-white/55"><TableState kind="empty" compact title="还没有接入点" description="新建后在这里出现。" /></div>
            <div className="rounded-ctl border border-border bg-white/55"><TableState kind="error" compact title="读取失败" description="网关暂时不可达。" onRetry={() => {}} /></div>
            <div className="rounded-ctl border border-border bg-white/55"><TableState kind="forbidden" compact title="无权限查看" description="需要 config.read。" /></div>
          </div>
        </div>
      </Section>

      <Section id="overlays" index="11" title="弹层与浮层" description="短表单 / 确认用 Dialog；表单与详情用右侧 Sheet（单列 460px，复杂 640px），Esc 关闭后焦点归还触发元素。">
        <div className="grid gap-3 lg:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)]">
          <Demo title="打开示例">
            <div className="flex flex-wrap items-center gap-2">
              <Button variant="outline" className="h-8.5" onClick={() => setDialogOpen(true)}>打开确认对话框</Button>
              <Button variant="outline" className="h-8.5" onClick={() => setSheetOpen(true)}>打开表单抽屉</Button>
              <TooltipProvider>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button variant="outline" className="h-8.5">悬停看 Tooltip</Button>
                  </TooltipTrigger>
                  <TooltipContent>Tooltip 只补充说明，不承载关键结果。</TooltipContent>
                </Tooltip>
              </TooltipProvider>
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button variant="outline" className="h-8.5">操作菜单 <span className="ml-1 font-mono text-[length:var(--text-caption)] text-faint">{menuValue}</span></Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start">
                  <DropdownMenuLabel>行内操作</DropdownMenuLabel>
                  <DropdownMenuItem onSelect={() => setMenuValue("查看")}>查看详情</DropdownMenuItem>
                  <DropdownMenuItem onSelect={() => setMenuValue("编辑")}>编辑</DropdownMenuItem>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem variant="destructive" onSelect={() => setMenuValue("吊销")}>吊销</DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            </div>
          </Demo>
          <Demo title="辅助组件">
            <div className="flex flex-wrap items-center gap-5">
              <div className="flex items-center gap-2">
                <Avatar><AvatarFallback className="text-[length:var(--text-caption)]">管</AvatarFallback></Avatar>
                <Avatar size="sm"><AvatarFallback className="text-[length:var(--text-caption)]">AG</AvatarFallback></Avatar>
                <span className="text-[length:var(--text-table)] text-muted-foreground">Avatar</span>
              </div>
              <div className="min-w-[150px] flex-1 space-y-1.5">
                <Skeleton className="h-3 w-2/3" />
                <Skeleton className="h-3 w-1/2" />
                <span className="block text-[length:var(--text-caption)] text-faint">Skeleton · 加载占位</span>
              </div>
            </div>
          </Demo>
        </div>
      </Section>

      <Section id="rules" index="12" title="写法与禁忌" description="新页面照此勾检；规范源文件：design/ai-gateway-管理面UI交互与视觉规范.md。">
        <div className="grid gap-3 lg:grid-cols-2">
          <div className="rounded-ctl border border-ok/25 bg-ok/[0.04] p-4">
            <div className="mb-2 text-[length:var(--text-caption)] font-medium tracking-table-head text-ok uppercase">推荐</div>
            <ul className="space-y-2">
              <Bullet tone="ok">颜色 / 字号 / 圆角只用 token 与 <code className="font-mono">components/ui/*</code> 默认值。</Bullet>
              <Bullet tone="ok">页签一律用 <code className="font-mono">@/components/ui/tabs</code> 的 default 变体，行内切换加 <code className="font-mono">className="contents"</code>。</Bullet>
              <Bullet tone="ok">表格用 TableState 覆盖 loading / empty / error / forbidden 四态。</Bullet>
              <Bullet tone="ok">写操作走「计划卡 → 确认 → 结果卡」，敏感操作走二次验证。</Bullet>
              <Bullet tone="ok">交互元素保留 focus-visible 焦点环；状态同时有文字。</Bullet>
              <Bullet tone="ok">同一页面卡片外观只选一种：glass 或 shadcn Card。</Bullet>
            </ul>
          </div>
          <div className="rounded-ctl border border-destructive/20 bg-destructive/[0.04] p-4">
            <div className="mb-2 text-[length:var(--text-caption)] font-medium tracking-table-head text-destructive uppercase">禁止</div>
            <ul className="space-y-2">
              <Bullet tone="bad">新增 <code className="font-mono">text-[12px]</code>、任意颜色值、任意圆角值。</Bullet>
              <Bullet tone="bad">手写页签语义属性（<code className="font-mono">role</code> + <code className="font-mono">aria-selected</code>）或激活态按钮组，<code className="font-mono">tests/frontend/tabsUsage.test.mjs</code> 会拦截。</Bullet>
              <Bullet tone="bad">页面级覆写 TableHead 的字号 / 字距 / 大小写 / 颜色。</Bullet>
              <Bullet tone="bad">同一类弹层混用 Dialog 与 Sheet；关键结果只靠 toast 承载。</Bullet>
              <Bullet tone="bad">用紫色、纯黑纯白、高饱和渐变；用颜色单独表达状态。</Bullet>
              <Bullet tone="bad">为简洁丢 loading / empty / error / 无权限态。</Bullet>
            </ul>
          </div>
        </div>
        <div className="mt-3 grid gap-3 lg:grid-cols-2">
          <CodeBlock code={TOKEN_SNIPPET} label="Token 用法参考" />
          <div className="rounded-ctl border border-border bg-white/55 p-4 text-[length:var(--text-table)] text-muted-foreground">
            <div className="mb-2 text-[length:var(--text-caption)] font-medium tracking-table-head text-faint uppercase">键盘与可达性</div>
            <div className="flex flex-wrap gap-2">
              {[["C", "聚焦对话输入框"], ["Esc", "关闭抽屉 / 弹窗"], ["Enter", "进入表格行详情"], ["↑ ↓ ← →", "切换页签"]].map(([key, label]) => (
                <span key={key} className="inline-flex items-center gap-1.5 rounded-full border border-border bg-white px-2.5 py-1">
                  <kbd className="font-mono text-[length:var(--text-caption)] text-ink-2">{key}</kbd>
                  {label}
                </span>
              ))}
            </div>
            <p className="mt-3">对比度按 WCAG AA；语义元素优先（<code className="font-mono text-ink-2">table / th / td</code>、<code className="font-mono text-ink-2">label for</code>、<code className="font-mono text-ink-2">aria-label</code>）。</p>
          </div>
        </div>
      </Section>

      <footer className="pb-4 text-center text-[length:var(--text-caption)] text-faint">
        UI 视觉手册 · 样式来自 src/index.css 与 src/components/ui · 改规范请同步更新 design/ai-gateway-管理面UI交互与视觉规范.md
      </footer>

      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle className="text-[length:var(--text-dialog-title)]">确认发布</DialogTitle>
            <DialogDescription className="text-[length:var(--text-table)] text-muted-foreground">
              确认后立即生效；短确认和短表单用 Dialog。
            </DialogDescription>
          </DialogHeader>
          <div className="rounded-ctl border border-border bg-white/60 p-3 text-[length:var(--text-table)] leading-relaxed text-ink-2">
            <div className="font-medium">改了什么：</div>
            <div>· 更新 1 个接入点的路由优先级</div>
            <div>· 影响范围：所有调用该模型的虚拟 Key</div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDialogOpen(false)}>取消</Button>
            <Button className="bg-primary" onClick={() => setDialogOpen(false)}>确认并应用</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Sheet open={sheetOpen} onOpenChange={setSheetOpen}>
        <FormSheetContent side="right" size="single">
          <SheetHeader className="border-b border-border px-5 py-4">
            <SheetTitle className="text-[length:var(--text-sheet-title)]">表单抽屉示例</SheetTitle>
            <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
              单列表单 460px，复杂表单 640px；Esc 关闭后焦点归还触发按钮。
            </SheetDescription>
          </SheetHeader>
          <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
            <FormField id="sheet-name" label="名称" required help="仅用于列表展示。">
              <Input id="sheet-name" value={name} onChange={(event) => setName(event.target.value)} className="h-9 rounded-ctl" />
            </FormField>
            <FormField id="sheet-note" label="备注">
              <Textarea id="sheet-note" value={note} onChange={(event) => setNote(event.target.value)} className="min-h-[84px] rounded-ctl" />
            </FormField>
          </div>
          <SheetFooter className="flex-row items-center justify-end gap-2 border-t border-border px-5 py-3.5">
            <Button variant="outline" className="h-8.5" onClick={() => setSheetOpen(false)}>取消</Button>
            <Button className="h-8.5 bg-primary" onClick={() => setSheetOpen(false)}>保存</Button>
          </SheetFooter>
        </FormSheetContent>
      </Sheet>
    </div>
  );
}
