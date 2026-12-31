import { PanelRightClose, PanelRightOpen } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator,
} from "@/components/ui/breadcrumb";

export function Topbar({
  crumb,
  agentOpen,
  onToggleAgent,
  showAgentToggle = true,
}: {
  crumb: string;
  agentOpen: boolean;
  onToggleAgent: () => void;
  showAgentToggle?: boolean;
}) {
  return (
    <header className="sticky top-0 z-10 flex h-15 shrink-0 items-center gap-3 border-b border-border bg-white/45 px-6.5 backdrop-blur-[18px]">
      <Breadcrumb>
        <BreadcrumbList>
          <BreadcrumbItem className="text-[length:var(--text-section-title)] text-muted-foreground">运行</BreadcrumbItem>
          <BreadcrumbSeparator className="text-faint">/</BreadcrumbSeparator>
          <BreadcrumbItem>
            <BreadcrumbPage className="text-[length:var(--text-section-title)] font-medium">{crumb}</BreadcrumbPage>
          </BreadcrumbItem>
        </BreadcrumbList>
      </Breadcrumb>

      {showAgentToggle ? (
        <Button
          variant="ghost"
          aria-label={agentOpen ? "收起右侧面板" : "展开右侧面板"}
          aria-pressed={agentOpen}
          onClick={onToggleAgent}
          className="ml-auto h-8 w-8 rounded-full text-muted-foreground hover:text-foreground"
        >
          {agentOpen ? <PanelRightClose className="size-4" /> : <PanelRightOpen className="size-4" />}
        </Button>
      ) : null}
    </header>
  );
}
