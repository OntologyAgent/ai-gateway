import { useCallback, useEffect, useState } from "react";
import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import { AppShell } from "@/components/app/AppShell";
import { Upstreams } from "@/pages/Upstreams";
import { Providers } from "@/pages/Providers";
import { ProviderDetail } from "@/pages/ProviderDetail";
import { Keys } from "@/pages/Keys";
import { KeyDetail } from "@/pages/KeyDetail";
import { Organizations } from "@/pages/Organizations";
import { OrganizationDetail } from "@/pages/OrganizationDetail";
import { Users } from "@/pages/Users";
import { Agents } from "@/pages/Agents";
import { AgentDetail } from "@/pages/AgentDetail";
import { UserDetail } from "@/pages/UserDetail";
import { Teams } from "@/pages/Teams";
import { TeamDetail } from "@/pages/TeamDetail";
import { Projects } from "@/pages/Projects";
import { ProjectDetail } from "@/pages/ProjectDetail";
import { Dictionary } from "@/pages/Dictionary";
import { Prices } from "@/pages/Prices";
import { PriceRules } from "@/pages/PriceRules";
import { ProviderFees } from "@/pages/ProviderFees";
import { CreditPacks } from "@/pages/CreditPacks";
import { BillingPlans } from "@/pages/BillingPlans";
import { Subscriptions } from "@/pages/Subscriptions";
import { CostAllocation } from "@/pages/CostAllocation";
import { Tracking } from "@/pages/Tracking";
import { Login } from "@/pages/Login";
import { Register } from "@/pages/Register";
import { RegisterVerify } from "@/pages/RegisterVerify";
import { AcceptInvite } from "@/pages/AcceptInvite";
import { ResetPassword } from "@/pages/ResetPassword";
import { SsoEmail } from "@/pages/SsoEmail";
import { Onboarding } from "@/pages/Onboarding";
import { Governance } from "@/pages/Governance";
import { ModelCatalog } from "@/pages/ModelCatalog";
import { Alerts } from "@/pages/Alerts";
import { DeniedRequests } from "@/pages/DeniedRequests";
import { Security } from "@/pages/Security";
import { Changes } from "@/pages/Changes";
import { Pending } from "@/pages/Pending";
import { System } from "@/pages/System";
import { UiGuide } from "@/pages/UiGuide";
import { UsageEvents } from "@/pages/UsageEvents";
import { ChatLogs } from "@/pages/ChatLogs";
import { Playground } from "@/pages/Playground";
import { Overview } from "@/pages/Overview";
import { Health } from "@/pages/Health";
import { getSession, type Session } from "@/lib/auth";
import { publicAuthRoute } from "@/lib/onboarding";
import { Permissions } from "@/pages/Permissions";
import { UsageSummary } from "@/pages/UsageSummary";
import { useCan } from "@/lib/permissions";
import type { ReactNode } from "react";

function RequireAction({ action, children }: { action: string; children: ReactNode }) {
  const can = useCan();
  return can(action) ? <>{children}</> : <Navigate to="/security" replace />;
}

export default function App() {
  const location = useLocation();
  const [session, setSession] = useState<Session | null | undefined>(undefined);

  const refresh = useCallback(async () => {
    try {
      setSession(await getSession());
    } catch {
      setSession(null);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const onUnauthorized = () => setSession(null);
    window.addEventListener("agw:unauthorized", onUnauthorized);
    return () => {
      window.removeEventListener("agw:unauthorized", onUnauthorized);
    };
  }, [refresh]);

  const publicPage = publicAuthRoute(location.pathname);
  if (publicPage === "accept-invite") {
    return <AcceptInvite />;
  }

  if (publicPage === "reset-password") {
    return <ResetPassword />;
  }

  if (publicPage === "register-verify") {
    return <RegisterVerify />;
  }

  if (publicPage === "sso-email") {
    return <SsoEmail />;
  }

  if (publicPage === "register") {
    return <Register />;
  }

  if (session === undefined) {
    return <div className="grid min-h-dvh place-items-center text-[length:var(--text-section-title)] text-faint">正在校验会话…</div>;
  }

  if (session === null) {
    return <Login onSuccess={() => void refresh()} />;
  }

  if (session.account?.must_change_password) {
    return <Security forceOnly onPasswordChanged={() => void refresh()} />;
  }

  return (
    <Routes>
      <Route element={<AppShell session={session} />}>
        <Route index element={<RequireAction action="system.read"><Overview /></RequireAction>} />
        <Route path="providers" element={<RequireAction action="config.read"><Providers /></RequireAction>} />
        <Route path="providers/:id" element={<RequireAction action="config.read"><ProviderDetail /></RequireAction>} />
        <Route path="upstreams" element={<RequireAction action="config.read"><Upstreams /></RequireAction>} />
        <Route path="governance" element={<RequireAction action="config.read"><Governance /></RequireAction>} />
        <Route path="catalog" element={<RequireAction action="catalog.read"><ModelCatalog /></RequireAction>} />
        <Route path="alerts" element={<RequireAction action="config.read"><Alerts /></RequireAction>} />
        <Route path="denied-requests" element={<RequireAction action="audit.read"><DeniedRequests /></RequireAction>} />
        <Route path="playground" element={<RequireAction action="key.read"><Playground /></RequireAction>} />
        <Route path="keys" element={<RequireAction action="key.read"><Keys /></RequireAction>} />
        <Route path="keys/:id" element={<RequireAction action="key.read"><KeyDetail /></RequireAction>} />
        <Route path="health" element={<RequireAction action="system.read"><Health /></RequireAction>} />
        <Route path="organizations" element={<RequireAction action="identity.read"><Organizations /></RequireAction>} />
        <Route path="organizations/:id" element={<RequireAction action="identity.read"><OrganizationDetail /></RequireAction>} />
        <Route path="users" element={<RequireAction action="user.read"><Users /></RequireAction>} />
        <Route path="users/:id" element={<RequireAction action="user.read"><UserDetail /></RequireAction>} />
        <Route path="agents" element={<RequireAction action="identity.read"><Agents /></RequireAction>} />
        <Route path="agents/:id" element={<RequireAction action="identity.read"><AgentDetail /></RequireAction>} />
        <Route path="teams" element={<RequireAction action="team.read"><Teams /></RequireAction>} />
        <Route path="teams/:id" element={<RequireAction action="team.read"><TeamDetail /></RequireAction>} />
        <Route path="projects" element={<RequireAction action="project.read"><Projects /></RequireAction>} />
        <Route path="projects/:id" element={<RequireAction action="project.read"><ProjectDetail /></RequireAction>} />
        <Route path="dictionary" element={<RequireAction action="identity.read"><Dictionary /></RequireAction>} />
        <Route path="prices" element={<RequireAction action="config.read"><Prices /></RequireAction>} />
        <Route path="price-rules" element={<RequireAction action="config.read"><PriceRules /></RequireAction>} />
        <Route path="provider-fees" element={<RequireAction action="config.read"><ProviderFees /></RequireAction>} />
        <Route path="credit-packs" element={<RequireAction action="config.read"><CreditPacks /></RequireAction>} />
        <Route path="billing-plans" element={<RequireAction action="config.read"><BillingPlans /></RequireAction>} />
        <Route path="subscriptions" element={<RequireAction action="config.read"><Subscriptions /></RequireAction>} />
        <Route path="cost-allocation" element={<RequireAction action="usage.summary.read"><CostAllocation /></RequireAction>} />
        <Route path="tracking" element={<RequireAction action="config.read"><Tracking /></RequireAction>} />
        <Route path="changes" element={<RequireAction action="audit.read"><Changes /></RequireAction>} />
        <Route path="pending" element={<RequireAction action="system.read"><Pending /></RequireAction>} />
        <Route path="usage" element={<RequireAction action="usage.events.read"><UsageEvents /></RequireAction>} />
        <Route path="chat-logs" element={<RequireAction action="chat.use"><ChatLogs /></RequireAction>} />
        <Route path="usage-summary" element={<RequireAction action="usage.summary.read"><UsageSummary /></RequireAction>} />
        <Route path="permissions" element={<RequireAction action="account.read"><Permissions /></RequireAction>} />
        <Route path="onboarding" element={<RequireAction action="onboarding.write"><Onboarding /></RequireAction>} />
        <Route path="security" element={<Security />} />
        <Route path="system" element={<RequireAction action="system.read"><System /></RequireAction>} />
        <Route path="ui" element={<UiGuide />} />
      </Route>
    </Routes>
  );
}
