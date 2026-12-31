import { Link, useLocation } from "react-router-dom";
import {
  Activity,
  Ban,
  BarChart3,
  Bell,
  Bot,
  Gauge,
  BookOpen,
  CircleDollarSign,
  Cloud,
  Coins,
  CreditCard,
  FlaskConical,
  IdCard,
  KeyRound,
  LayoutDashboard,
  LockKeyhole,
  Palette,
  Percent,
  Radar,
  Scale,
  ScrollText,
  Server,
  Settings,
  Settings2,
  ShieldCheck,
  UserPlus,
  Users,
} from "pulsoicon-react";
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuBadge,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarRail,
} from "@/components/ui/sidebar";
import { useEndpointCounts } from "@/hooks/use-endpoint-count";
import type { Account } from "@/lib/auth";
import { useCan } from "@/lib/permissions";
import { GatewayStatusDot, GatewayStatusPanel } from "./GatewayStatusPanel";

type State = "done" | "partial" | "todo";

type NavItem = { to: string; label: string; icon: typeof Server; state: State; count?: string; action?: string };

const groups: { label: string; items: NavItem[] }[] = [
  {
    label: "运行",
    items: [
      { to: "/", label: "概览", icon: LayoutDashboard, state: "done", action: "system.read" },
      { to: "/catalog", label: "模型目录", icon: BookOpen, state: "done", action: "catalog.read" },
      { to: "/providers", label: "接入方", icon: Cloud, state: "done", action: "config.read" },
      { to: "/upstreams", label: "模型与路由", icon: Server, state: "done", action: "config.read" },
      { to: "/governance", label: "配额与模型", icon: Gauge, state: "done", action: "config.read" },
      { to: "/alerts", label: "告警与通知", icon: Bell, state: "done", action: "config.read" },
      { to: "/denied-requests", label: "被拒请求", icon: Ban, state: "done", action: "audit.read" },
      { to: "/health", label: "熔断与失败", icon: Activity, state: "done", action: "system.read" },
      { to: "/tracking", label: "上游跟踪", icon: Radar, state: "done", action: "config.read" },
    ],
  },
  {
    label: "凭据",
    items: [
      { to: "/playground", label: "Playground", icon: FlaskConical, state: "done", action: "key.read" },
      { to: "/keys", label: "虚拟 Key", icon: KeyRound, state: "done", action: "key.read" },
      { to: "/organizations", label: "组织管理", icon: Users, state: "done", action: "identity.read" },
      { to: "/users", label: "用户管理", icon: IdCard, state: "done", action: "user.read" },
      { to: "/agents", label: "Agent 管理", icon: Bot, state: "done", action: "identity.read" },
      { to: "/teams", label: "团队管理", icon: Users, state: "done", action: "team.read" },
      { to: "/projects", label: "项目管理", icon: BookOpen, state: "done", action: "project.read" },
      { to: "/dictionary", label: "归属字典", icon: BookOpen, state: "done", action: "identity.read" },
    ],
  },
  {
    label: "成本",
    items: [
      { to: "/prices", label: "价格表", icon: CircleDollarSign, state: "done", action: "config.read" },
      { to: "/price-rules", label: "计价规则", icon: Scale, state: "done", action: "config.read" },
      { to: "/provider-fees", label: "平台费", icon: Percent, state: "done", action: "config.read" },
      { to: "/credit-packs", label: "积分包", icon: Coins, state: "done", action: "config.read" },
      { to: "/billing-plans", label: "订阅套餐", icon: CreditCard, state: "done", action: "config.read" },
      { to: "/subscriptions", label: "订阅管理", icon: CreditCard, state: "done", action: "config.read" },
      { to: "/cost-allocation", label: "订阅分摊", icon: CircleDollarSign, state: "done", action: "usage.summary.read" },
    ],
  },
  {
    label: "变更",
    items: [
      { to: "/changes", label: "变更记录", icon: ScrollText, state: "done", action: "audit.read" },
      { to: "/pending", label: "待重载", icon: Settings2, state: "done", action: "system.read" },
    ],
  },
  {
    label: "账号与安全",
    items: [
      { to: "/permissions", label: "权限对照", icon: LockKeyhole, state: "done", action: "account.read" },
      { to: "/onboarding", label: "账号入驻", icon: UserPlus, state: "done", action: "onboarding.read" },
      { to: "/security", label: "安全设置", icon: ShieldCheck, state: "done" },
    ],
  },
  {
    label: "观测与系统",
    items: [
      { to: "/usage-summary", label: "用量汇总", icon: BarChart3, state: "done", action: "usage.summary.read" },
      { to: "/usage", label: "用量事件", icon: BarChart3, state: "done", action: "usage.events.read" },
      { to: "/chat-logs", label: "对话日志", icon: ScrollText, state: "done", action: "chat.use" },
      { to: "/system", label: "系统信息", icon: Settings, state: "done", action: "system.read" },
      { to: "/ui", label: "UI 手册", icon: Palette, state: "done" },
    ],
  },
];

export function AppSidebar({ account }: { account: Account | null }) {
  const { pathname } = useLocation();
  const can = useCan();
  const visibleGroups = groups
    .map((group) => ({ ...group, items: group.items.filter((item) => !item.action || can(item.action)) }))
    .filter((group) => group.items.length > 0);
  const { total, enabled, loaded } = useEndpointCounts();
  // 启停不会删行，所以「总数」看不出变化；徽标按「启用/总数」显示，启停立刻可见。
  const endpointBadge = !loaded ? undefined : enabled === total ? String(total) : enabled + "/" + total;
  const endpointBadgeTitle = loaded ? "启用 " + enabled + " 个 / 共 " + total + " 个接入点" : undefined;

  return (
    <Sidebar collapsible="icon" className="glass-soft border-r border-border">
      <SidebarHeader className="px-3 pt-4 pb-2">
        <div className="flex items-center gap-2.5 px-1">
          <div className="grid size-8 shrink-0 place-items-center rounded-xl bg-primary text-[length:var(--text-table)] font-extrabold text-primary-foreground shadow-[0_10px_22px_-14px_rgba(31,95,168,.9)]">
            AG
          </div>
          <div className="grid group-data-[collapsible=icon]:hidden">
            <b className="text-[length:var(--text-body)] leading-tight">AiGateway</b>
            <small className="text-[length:var(--text-caption)] tracking-[0.14em] text-faint uppercase">控制台</small>
          </div>
        </div>
      </SidebarHeader>

      <SidebarContent className="px-2">
        {visibleGroups.map((group) => (
          <SidebarGroup key={group.label} className="py-1">
            <SidebarGroupLabel className="px-2 text-[length:var(--text-caption)] tracking-[0.16em] text-faint uppercase">
              {group.label}
            </SidebarGroupLabel>
            <SidebarGroupContent>
              <SidebarMenu>
                {group.items.map((item) => {
                  const active = item.to === "/" ? pathname === "/" : pathname === item.to || pathname.startsWith(item.to + "/");
                  return (
                    <SidebarMenuItem key={item.to}>
                      <SidebarMenuButton asChild isActive={active} tooltip={item.label} className="h-[39px] rounded-lg">
                        <Link to={item.to} className="flex items-center gap-2">
                          {active ? <span className="h-3 w-0.5 shrink-0 rounded-full bg-primary" /> : null}
                          <item.icon className="size-3.5 opacity-70" strokeWidth={1.75} />
                          <span className="text-[length:var(--text-page-desc)]">{item.label}</span>
                          {item.state === "todo" ? (
                            <span className="ml-1 rounded-chip border border-border/70 px-1 text-[length:var(--text-caption)] leading-4 text-faint">未实现</span>
                          ) : null}
                        </Link>
                      </SidebarMenuButton>
                      {item.state === "partial" ? (
                        <SidebarMenuBadge className="text-[length:var(--text-caption)] text-warn">部分</SidebarMenuBadge>
                      ) : item.to === "/upstreams" && endpointBadge ? (
                        <SidebarMenuBadge className="text-faint" title={endpointBadgeTitle}>
                          {endpointBadge}
                        </SidebarMenuBadge>
                      ) : item.count ? (
                        <SidebarMenuBadge className="text-faint">{item.count}</SidebarMenuBadge>
                      ) : null}
                    </SidebarMenuItem>
                  );
                })}
              </SidebarMenu>
            </SidebarGroupContent>
          </SidebarGroup>
        ))}
      </SidebarContent>

      <SidebarFooter className="border-t border-border p-2">
        <GatewayStatusPanel account={account} />
        {can("system.read") ? (
          <div className="hidden items-center justify-center group-data-[collapsible=icon]:flex">
            <GatewayStatusDot />
          </div>
        ) : null}
      </SidebarFooter>
      <SidebarRail />
    </Sidebar>
  );
}
