import { useEffect, useState } from "react";
import { Outlet, useLocation } from "react-router-dom";
import type { Session } from "@/lib/auth";
import { SidebarInset, SidebarProvider } from "@/components/ui/sidebar";
import { Sheet, SheetContent } from "@/components/ui/sheet";
import { AppSidebar } from "./AppSidebar";
import { Topbar } from "./Topbar";
import { AgentPanelContent } from "./AgentPanel";
import { useMediaQuery } from "@/hooks/use-media";
import { PermissionsProvider, loadWriteScope, type WriteScope } from "@/lib/permissions";
import type { Permissions as SessionPermissions } from "@/lib/auth";

const titles: Record<string, string> = {
  "/": "概览",
  "/providers": "接入方",
  "/upstreams": "模型与路由",
  "/keys": "虚拟 Key",
  "/health": "熔断与失败",
  "/organizations": "组织管理",
  "/dictionary": "归属字典",
  "/changes": "变更记录",
  "/pending": "待重载",
  "/usage": "用量事件",
  "/chat-logs": "对话日志",
  "/usage-summary": "用量汇总",
  "/subscriptions": "订阅管理",
  "/cost-allocation": "订阅分摊",
  "/permissions": "权限对照",
  "/security": "安全设置",
  "/playground": "Playground",
  "/system": "系统信息",
  "/ui": "UI 手册",
};

export function AppShell({ session }: { session: Session }) {
  const { pathname } = useLocation();
  const isWide = useMediaQuery("(min-width: 1440px)");
  // 子页面（/providers/:id）也要有面包屑：按最长前缀匹配，取不到才退回「控制台」
  const crumb =
    Object.entries(titles)
      .filter(([path]) => (path === "/" ? pathname === "/" : pathname.startsWith(path)))
      .sort((a, b) => b[0].length - a[0].length)[0]?.[1] ?? "控制台";
  const [agentOpen, setAgentOpen] = useState(true);
  const basePermissions: SessionPermissions = session.permissions ?? { role: null, actions: [], scope: null };
  const [writeScope, setWriteScope] = useState<WriteScope>({ adminOrgIds: [], managedTeamIds: [] });
  useEffect(() => {
    let alive = true;
    const base = session.permissions ?? { role: null, actions: [], scope: null };
    loadWriteScope({ ...base, accountId: session.account?.id ?? null })
      .then((scope) => {
        if (alive) setWriteScope(scope);
      })
      .catch(() => {
        if (alive) setWriteScope({ adminOrgIds: [], managedTeamIds: [] });
      });
    return () => {
      alive = false;
    };
  }, [session]);
  const permissions: SessionPermissions = {
    ...basePermissions,
    adminOrgIds: writeScope.adminOrgIds,
    managedTeamIds: writeScope.managedTeamIds,
  };
  const chatAllowed = permissions.actions.includes("chat.use");

  return (
    <PermissionsProvider permissions={permissions} accountId={session.account?.id ?? null}>
      <SidebarProvider
        defaultOpen
        style={{ ["--sidebar-width" as string]: "250px" }}
        className="relative z-1 h-dvh overflow-hidden"
      >
        <AppSidebar account={session.account ?? null} />
        <SidebarInset className="flex min-w-0 flex-col overflow-hidden bg-transparent">
          <Topbar
            crumb={crumb}
            agentOpen={chatAllowed && agentOpen}
            onToggleAgent={() => setAgentOpen((v) => !v)}
            showAgentToggle={chatAllowed}
          />
          <div className="min-h-0 flex-1 overflow-auto px-4 pt-6 pb-12 md:px-7 md:pt-6.5">
            <Outlet />
          </div>
        </SidebarInset>

        {chatAllowed ? (
          isWide ? (
            agentOpen ? (
              <aside className="flex w-[440px] shrink-0 border-l border-border">
                <AgentPanelContent />
              </aside>
            ) : null
          ) : (
            <Sheet open={agentOpen} onOpenChange={setAgentOpen}>
              <SheetContent side="right" className="w-[440px] gap-0 border-l p-0 sm:max-w-[440px] data-[side=right]:sm:max-w-[440px]">
                <AgentPanelContent insetForClose />
              </SheetContent>
            </Sheet>
          )
        ) : null}
      </SidebarProvider>
    </PermissionsProvider>
  );
}
