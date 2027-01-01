/**
 * 用户详情登录账号与认证动作的纯函数辅助（#138）。
 *
 * 不依赖 React/DOM，可被 `node --test` 直接导入；
 * 组件只消费这里的可见性矩阵与重置链接结果分类，不自行拼判断。
 */

export const INTERNAL_RESET_LINK_HINT = "内部账号不提供自助找回，请由管理员重置密码或走单点登录。";
export const RESET_LINK_HINT = "链接 10 分钟内有效且只能使用一次；重新生成后旧链接立即失效。";

export type UserAuthActionAccount = {
  kind?: string | null;
  status?: string | null;
} | null | undefined;

export type UserAuthActionVisibility = {
  renderBlock: boolean;
  createAccount: boolean;
  changeRole: boolean;
  resendInvite: boolean;
  resetPassword: boolean;
  resetLink: boolean;
  resetLinkDisabled: boolean;
  resetLinkHint: string | null;
  toggleAccount: boolean;
  revokeSessions: boolean;
};

/** 按 account.read/account.write 与账号类型、状态收敛写入口；无 account.read 时整块不渲染。 */
export function userAuthActionVisibility(input: {
  canRead: boolean;
  canWrite: boolean;
  account: UserAuthActionAccount;
}): UserAuthActionVisibility {
  const canRead = input.canRead === true;
  const canWrite = canRead && input.canWrite === true;
  const account = input.account ?? null;
  if (!canRead) {
    return {
      renderBlock: false,
      createAccount: false,
      changeRole: false,
      resendInvite: false,
      resetPassword: false,
      resetLink: false,
      resetLinkDisabled: false,
      resetLinkHint: null,
      toggleAccount: false,
      revokeSessions: false,
    };
  }
  if (!account) {
    return {
      renderBlock: true,
      createAccount: canWrite,
      changeRole: false,
      resendInvite: false,
      resetPassword: false,
      resetLink: false,
      resetLinkDisabled: false,
      resetLinkHint: null,
      toggleAccount: false,
      revokeSessions: false,
    };
  }
  const internal = account.kind === "internal";
  const active = account.status === "active";
  return {
    renderBlock: true,
    createAccount: false,
    changeRole: canWrite && internal,
    resendInvite: canWrite && !active,
    resetPassword: canWrite && active,
    resetLink: canWrite && !internal && active,
    resetLinkDisabled: canWrite && !internal && !active,
    resetLinkHint: canWrite && internal ? INTERNAL_RESET_LINK_HINT : null,
    toggleAccount: canWrite,
    revokeSessions: canWrite,
  };
}

export type ResetLinkResultKind = "pending" | "sent" | "undelivered" | "error";

export type ResetLinkResult = {
  kind: ResetLinkResultKind;
  statusText: string;
  showLink: boolean;
  link: string | null;
  expiresAt: string | null;
  hint: string | null;
  detail: string | null;
};

function asRecord(body: unknown): Record<string, unknown> {
  return body && typeof body === "object" && !Array.isArray(body) ? (body as Record<string, unknown>) : {};
}

function text(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function errorText(status: number, body: Record<string, unknown>): string {
  const message = text(body.message);
  if (message) return message;
  const detail = text(body.detail);
  if (detail) return detail;
  if (status === 400) return "请求无效，请检查后重试。";
  if (status === 401) return "登录会话已失效，请重新登录。";
  if (status === 403) return "当前账号无权执行该操作。";
  if (status === 404) return "目标不存在或已被删除。";
  if (status === 409) return "当前状态冲突，请刷新后重试。";
  if (status >= 500) return "服务暂时不可用，请稍后重试。";
  return "操作失败。";
}

function deliveryStatusOf(body: Record<string, unknown>): string {
  const delivery =
    body.delivery && typeof body.delivery === "object" && !Array.isArray(body.delivery)
      ? (body.delivery as Record<string, unknown>)
      : null;
  return delivery ? text(delivery.status) : "";
}

/**
 * 把既有重置链接响应分类为四类展示结果：投递处理中、已发送、未投递、错误。
 * 仅未投递时回显一次性链接；旧邮件渠道发送失败的 502 响应体仍带链接，按未投递处理。
 */
export function classifyResetLinkResult(status: number, body: unknown): ResetLinkResult {
  const data = asRecord(body);
  const link = text(data.link);
  const expiresAt = text(data.expires_at) || null;

  if (status >= 200 && status < 300) {
    if (data.delivered === true) {
      const deliveryStatus = deliveryStatusOf(data);
      if (deliveryStatus === "pending" || deliveryStatus === "sending") {
        return {
          kind: "pending",
          statusText: "投递处理中（系统邮件已入队）",
          showLink: false,
          link: null,
          expiresAt,
          hint: null,
          detail: null,
        };
      }
      if (deliveryStatus === "failed") {
        return {
          kind: "undelivered",
          statusText: "未投递（系统邮件投递失败），请人工转发一次性链接。",
          showLink: Boolean(link),
          link: link || null,
          expiresAt,
          hint: RESET_LINK_HINT,
          detail: null,
        };
      }
      return {
        kind: "sent",
        statusText: "已发送到账号邮箱。",
        showLink: false,
        link: null,
        expiresAt,
        hint: null,
        detail: null,
      };
    }
    if (data.delivered === false || link) {
      const statusText =
        data.email_channel_configured === false
          ? "未投递（未配置可用邮件渠道），请人工转发一次性链接。"
          : "未投递，请人工转发一次性链接。";
      return {
        kind: "undelivered",
        statusText,
        showLink: Boolean(link),
        link: link || null,
        expiresAt,
        hint: RESET_LINK_HINT,
        detail: null,
      };
    }
    return {
      kind: "error",
      statusText: errorText(status, data),
      showLink: false,
      link: null,
      expiresAt: null,
      hint: null,
      detail: null,
    };
  }

  if (status === 502 && link) {
    return {
      kind: "undelivered",
      statusText: "未投递（旧邮件渠道发送失败），请人工转发一次性链接。",
      showLink: true,
      link,
      expiresAt,
      hint: RESET_LINK_HINT,
      detail: text(data.detail) || null,
    };
  }

  return {
    kind: "error",
    statusText: errorText(status, data),
    showLink: false,
    link: null,
    expiresAt: null,
    hint: null,
    detail: text(data.detail) || null,
  };
}
