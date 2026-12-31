/** 对话确认动作的统一执行入口（#235）：描述符 → 既有管理面写接口，带一次性确认令牌。 */
import {
  ackAlert,
  createAlertSilence,
  endAlertSilence,
  evaluateAlerts,
  saveAlertChannel,
  saveAlertRule,
} from "@/lib/v12";
import {
  createAccount,
  disableAccount,
  enableAccount,
  inviteAccount,
  resetAccountPassword,
  setAccountRole,
} from "@/lib/accounts";
import { createSystemBackup } from "@/lib/backups";
import { reauthSubscriptionLifecycle } from "@/lib/auth";
import type { ConfirmActionResult } from "@/lib/confirm";
import { reloadGatewayState } from "@/lib/gateway-store";
import { runCostAllocation, runSubscriptionLifecycle } from "@/lib/subscriptions";
import {
  ignoreTrackingProposal,
  rejectTrackingProposal,
  retryTrackingSource,
  triggerTrackingRun,
} from "@/lib/tracking";
import { formatTrackingRunNotice } from "@/lib/trackingChat";
import type { ConfirmActionDescriptor } from "@/lib/chatFormOps";

export type ExecuteConfirmContext = {
  token: string;
  password: string;
  newPassword?: string;
  confirmPassword?: string;
};

function inviteData(res: { account: { login_name: string }; invite?: { link: string } }): Record<string, unknown> | undefined {
  if (!res.invite) return undefined;
  return {
    invite: {
      loginName: res.account.login_name,
      url: window.location.origin + res.invite.link,
    },
  };
}

export async function executeConfirmAction(
  action: ConfirmActionDescriptor,
  ctx: ExecuteConfirmContext,
): Promise<ConfirmActionResult> {
  const target = action.target;
  const params = action.params ?? {};
  const token = ctx.token;

  switch (action.kind) {
    case "reload": {
      const result = await reloadGatewayState({ confirmToken: token });
      if (!result.ok) return { ok: false, failure: result.detail || "重载失败" };
      return {
        ok: true,
        message:
          "网关已重载" +
          (typeof result.loadedEndpointCount === "number" ? "，当前加载 " + result.loadedEndpointCount + " 个接入点" : ""),
        reload: { called: true, ok: true, endpoint_count: result.loadedEndpointCount },
      };
    }
    case "backup": {
      const res = await createSystemBackup(token);
      const bundle = res.report?.bundle;
      return { ok: true, message: bundle ? "已生成备份 " + bundle : "备份完成" };
    }
    case "account_create": {
      const { invite: _invite, ...input } = params;
      const res = await createAccount(
        {
          login_name: String(input.login_name ?? ""),
          kind: String(input.kind ?? "internal"),
          display_name: String(input.display_name ?? ""),
          role: input.role === undefined ? undefined : String(input.role),
        },
        token,
      );
      return {
        ok: true,
        message: "已创建账号 " + res.account.login_name,
        data: inviteData(res),
      };
    }
    case "account_disable": {
      await disableAccount(target, token);
      return { ok: true, message: "已停用账号 " + target + "，其全部会话已撤销" };
    }
    case "account_enable": {
      const account = await enableAccount(target, token);
      return {
        ok: true,
        message: "已启用账号 " + target + "（当前状态：" + (account.status === "active" ? "已激活" : "待激活") + "）",
      };
    }
    case "account_role": {
      const res = await setAccountRole(target, String(params.role ?? ""), token);
      return {
        ok: true,
        message: "已把 " + target + " 的角色改为 " + String(res.account.role ?? params.role ?? "") + "，撤销会话 " + (res.revoked_sessions ?? 0) + " 个",
      };
    }
    case "account_invite": {
      const res = await inviteAccount(target, token);
      return {
        ok: true,
        message: "已重发邀请：" + res.account.login_name,
        data: inviteData(res),
      };
    }
    case "account_reset_password": {
      const newPassword = ctx.newPassword ?? "";
      if (!newPassword) return { ok: false, failure: "要填新临时密码" };
      if (newPassword !== (ctx.confirmPassword ?? "")) {
        return { ok: false, failure: "两次输入的新临时密码不一致" };
      }
      await resetAccountPassword(target, newPassword, ctx.password, token);
      return { ok: true, message: "已重置 " + target + " 的密码并撤销其全部会话；对方下次登录必须改密" };
    }
    case "tracking_run": {
      if (target.includes("/")) {
        const [providerId, sourceId] = target.split("/");
        const result = await retryTrackingSource(providerId, sourceId, token);
        return { ok: true, message: formatTrackingRunNotice(result, { providerId, sourceId }) };
      }
      const body: { provider_id?: string; source_id?: string } = {};
      if (typeof params.provider_id === "string" && params.provider_id) body.provider_id = params.provider_id;
      if (typeof params.source_id === "string" && params.source_id) body.source_id = params.source_id;
      const result = await triggerTrackingRun(body, token);
      return {
        ok: true,
        message: formatTrackingRunNotice(result, body.provider_id ? { providerId: body.provider_id } : {}),
      };
    }
    case "tracking_proposal_ignore": {
      const updated = await ignoreTrackingProposal(target, String(params.reason ?? ""), token);
      return { ok: true, message: "已忽略跟踪提案（当前状态：" + updated.proposal.status + "）" };
    }
    case "tracking_proposal_reject": {
      const updated = await rejectTrackingProposal(target, String(params.reason ?? ""), token);
      return { ok: true, message: "已驳回跟踪提案（当前状态：" + updated.proposal.status + "）" };
    }
    case "alert_channel_upsert": {
      await saveAlertChannel(params, token);
      return { ok: true, message: "通知渠道已保存：" + target };
    }
    case "alert_rule_upsert": {
      await saveAlertRule(params, token);
      return { ok: true, message: "告警规则已保存：" + target };
    }
    case "alert_silence_add": {
      await createAlertSilence(params, token);
      return {
        ok: true,
        message: "静默窗口已创建" + (typeof params.hours === "number" ? "，持续 " + params.hours + " 小时" : ""),
      };
    }
    case "alert_silence_end": {
      await endAlertSilence(target, token);
      return { ok: true, message: "已结束静默窗口：" + target };
    }
    case "alert_event_ack": {
      await ackAlert(Number(target), token);
      return { ok: true, message: "已确认告警事件：" + target };
    }
    case "alert_evaluate": {
      const result = await evaluateAlerts(token);
      return { ok: true, message: "评估完成，新建 " + result.created.length + " 条告警事件" };
    }
    case "cost_allocation_run": {
      const period = String(params.period ?? target);
      const result = await runCostAllocation(period, token);
      return {
        ok: true,
        message: "分摊草稿已重算：" + period + " · 状态 " + result.status + " · 行 " + (result.lines?.length ?? 0),
      };
    }
    case "subscription_lifecycle_run": {
      const auth = await reauthSubscriptionLifecycle(ctx.password);
      if (!auth.ok) return { ok: false, failure: auth.error };
      const report = await runSubscriptionLifecycle(auth.token, token);
      if (report.status === "busy") return { ok: true, message: "已有一轮订阅检查正在执行，请稍后再试。" };
      if (!report.ok) return { ok: false, failure: "订阅检查失败：" + (report.detail || report.status || "未知错误") };
      return {
        ok: true,
        message:
          "检查完成：检查 " + (report.checked ?? 0) + " 个订阅，续期 " + (report.renewed ?? 0) +
          " 个，失效 " + (report.invalidated ?? 0) + " 个，跳过 " + (report.skipped ?? 0) +
          " 个，失败 " + (report.failed ?? 0) + " 个。",
      };
    }
    default:
      return { ok: false, failure: "未登记的确认动作：" + action.kind };
  }
}
