import { useMemo, useState } from "react";
import { Loader2, RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { InvitationLinkBox } from "@/components/app/InvitationDialog";
import { StatusBadge } from "@/components/app/StatusBadge";
import { TableState } from "@/components/app/TableState";
import { useCan } from "@/lib/permissions";
import {
  canResendInvitation,
  canRevokeInvitation,
  deliveryErrorText,
  deliveryStatusText,
  deliveryStatusTone,
  deliverySummaryText,
  formatIsoTime,
  formatUnixUtc,
  invitationErrorTextFrom,
  invitationLinkDisplay,
  invitationPermissionAction,
  invitationScopeText,
  invitationStatusText,
  invitationStatusTone,
  sortInvitations,
  toInvitationDisplay,
  type DeliverySummary,
  type InvitationDisplayRow,
  type InvitationMode,
  type InvitationRow,
  type InviteLink,
} from "@/lib/invitations";

export type InvitationListResendResult = {
  invite?: InviteLink | null;
  delivery?: DeliverySummary | null;
  invitation?: InvitationRow | null;
};

export type InvitationListProps = {
  mode: InvitationMode;
  invitations: InvitationRow[];
  loading?: boolean;
  error?: string | null;
  onRefresh?: () => void;
  onResend?: (invitation: InvitationDisplayRow) => Promise<InvitationListResendResult | void>;
  onRevoke?: (invitation: InvitationDisplayRow) => Promise<unknown>;
  onRetry?: (invitation: InvitationDisplayRow) => Promise<unknown>;
  resendDisabledReason?: string | null;
  teamNames?: Record<string, string>;
  emptyHint?: string;
};

const actionButtonClass = "h-6 px-1.5 text-[length:var(--text-caption)]";

/** 邀请记录列表：展示状态/投递/过期/邀请人，提供重发、撤销与一次性链接复制；与成员列表分开呈现。 */
export function InvitationList({
  mode,
  invitations,
  loading = false,
  error = null,
  onRefresh,
  onResend,
  onRevoke,
  onRetry,
  resendDisabledReason = null,
  teamNames = {},
  emptyHint,
}: InvitationListProps) {
  const can = useCan();
  const canWrite = can(invitationPermissionAction(mode));

  const rows = useMemo(() => sortInvitations(invitations).map(toInvitationDisplay), [invitations]);

  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [issued, setIssued] = useState<{
    id: string;
    email: string;
    link: string;
    delivery: DeliverySummary | null;
  } | null>(null);

  const handleResend = async (row: InvitationDisplayRow) => {
    if (!onResend || busyKey) return;
    setBusyKey(`resend:${row.id}`);
    setActionError(null);
    try {
      const result = await onResend(row);
      if (result) {
        setIssued({
          id: row.id,
          email: row.email ?? "—",
          link: invitationLinkDisplay(result.invite),
          delivery: result.delivery ?? result.invitation?.delivery ?? null,
        });
      }
      onRefresh?.();
    } catch (e) {
      setActionError(invitationErrorTextFrom(e));
    } finally {
      setBusyKey(null);
    }
  };

  const handleRevoke = async (row: InvitationDisplayRow) => {
    if (!onRevoke || busyKey) return;
    setBusyKey(`revoke:${row.id}`);
    setActionError(null);
    try {
      await onRevoke(row);
      if (issued?.id === row.id) setIssued(null);
      onRefresh?.();
    } catch (e) {
      setActionError(invitationErrorTextFrom(e));
    } finally {
      setBusyKey(null);
    }
  };

  const handleRetry = async (row: InvitationDisplayRow) => {
    if (!onRetry || busyKey) return;
    setBusyKey(`retry:${row.id}`);
    setActionError(null);
    try {
      await onRetry(row);
      onRefresh?.();
    } catch (e) {
      setActionError(invitationErrorTextFrom(e));
    } finally {
      setBusyKey(null);
    }
  };

  if (loading && rows.length === 0) {
    return <TableState kind="loading" title="读取邀请记录…" compact />;
  }
  if (error && rows.length === 0) {
    return (
      <TableState
        kind="error"
        title="读取邀请记录失败"
        description={error}
        onRetry={onRefresh}
        retryLabel="重试"
        compact
      />
    );
  }

  return (
    <div>
      {error ? (
        <div
          role="alert"
          className="mx-4.5 mb-2 rounded-ctl border border-destructive/30 bg-destructive/5 px-3 py-2 text-[length:var(--text-table)] text-destructive"
        >
          {error}
        </div>
      ) : null}
      <div className="flex flex-wrap items-center justify-between gap-2 px-4.5 py-2.5 text-[length:var(--text-table)]">
        <span className="text-muted-foreground">共 {rows.length} 条邀请记录</span>
        {onRefresh ? (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 gap-1 px-2 text-[length:var(--text-table)]"
            onClick={onRefresh}
            disabled={loading}
          >
            <RefreshCw className={loading ? "size-3 animate-spin" : "size-3"} /> 刷新
          </Button>
        ) : null}
      </div>
      {canWrite && resendDisabledReason ? (
        <p className="px-4.5 pb-2 text-[length:var(--text-table)] text-muted-foreground">{resendDisabledReason}</p>
      ) : null}
      {actionError ? (
        <div
          role="alert"
          className="mx-4.5 mb-2 rounded-ctl border border-destructive/30 bg-destructive/5 px-3 py-2 text-[length:var(--text-table)] text-destructive"
        >
          {actionError}
        </div>
      ) : null}
      {issued ? (
        <div className="mx-4.5 mb-3 space-y-2 text-[length:var(--text-table)]">
          <div className="flex items-center justify-between gap-2">
            <b>{issued.email} 的新一次性邀请链接</b>
            <Button type="button" size="sm" variant="ghost" className="h-7" onClick={() => setIssued(null)}>
              关闭
            </Button>
          </div>
          <InvitationLinkBox
            link={issued.link}
            delivery={issued.delivery}
            note="重发后旧链接立即失效；新链接只显示这一次，请立即复制。"
          />
        </div>
      ) : null}

      {rows.length === 0 ? (
        <TableState
          kind="empty"
          title="暂无邀请记录"
          description={emptyHint ?? "邀请创建后会显示在这里；邀请记录与成员列表分开，不会混在一起。"}
          compact
        />
      ) : (
        <div className="overflow-x-auto">
          <Table className="min-w-[920px]">
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="h-9 px-4.5">邮箱</TableHead>
                <TableHead>范围</TableHead>
                <TableHead className="w-[110px]">状态</TableHead>
                <TableHead>投递</TableHead>
                <TableHead>创建 / 过期</TableHead>
                <TableHead>邀请人</TableHead>
                <TableHead className="w-[120px] text-right">操作</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => {
                const resendAvailable = canResendInvitation(row) && Boolean(onResend);
                const revokeAvailable = canRevokeInvitation(row) && Boolean(onRevoke);
                const retryAvailable = row.status === "failed" && Boolean(onRetry);
                const resendBusy = busyKey === `resend:${row.id}`;
                const revokeBusy = busyKey === `revoke:${row.id}`;
                const retryBusy = busyKey === `retry:${row.id}`;
                return (
                  <TableRow key={row.id} className="border-border/60" data-invitation-id={row.id}>
                    <TableCell className="px-4.5 py-2 align-top">
                      <span className="break-all font-mono text-[length:var(--text-table)]">{row.email ?? "—"}</span>
                    </TableCell>
                    <TableCell className="py-2 align-top text-[length:var(--text-table)]">
                      <span className="break-words">{invitationScopeText(row, teamNames)}</span>
                    </TableCell>
                    <TableCell className="py-2 align-top text-[length:var(--text-table)]">
                      <StatusBadge tone={invitationStatusTone(row.status)}>
                        {invitationStatusText(row.status)}
                      </StatusBadge>
                      {row.status === "failed" && row.error ? (
                        <div className="mt-0.5 break-words text-[length:var(--text-caption)] text-destructive">
                          失败原因：{deliveryErrorText(row.error)}
                        </div>
                      ) : null}
                    </TableCell>
                    <TableCell className="py-2 align-top text-[length:var(--text-table)]">
                      {row.delivery?.status ? (
                        <StatusBadge tone={deliveryStatusTone(row.delivery.status)}>
                          {deliveryStatusText(row.delivery.status)}
                        </StatusBadge>
                      ) : (
                        <span className="text-faint">未投递</span>
                      )}
                      <div className="mt-0.5 break-words text-[length:var(--text-caption)] text-muted-foreground">
                        {deliverySummaryText(row.delivery, { resendHint: true })}
                      </div>
                      {row.delivery?.status === "failed" ? (
                        <div className="mt-0.5 text-[length:var(--text-caption)] text-warn">
                          可点击“重发”获取新链接后人工复制。
                        </div>
                      ) : null}
                    </TableCell>
                    <TableCell className="py-2 align-top text-[length:var(--text-table)]">
                      <div>{formatIsoTime(row.created_at)}</div>
                      <div className="text-muted-foreground">过期：{formatUnixUtc(row.expires_at)}</div>
                    </TableCell>
                    <TableCell className="py-2 align-top text-[length:var(--text-table)]">
                      <span className="break-all font-mono text-muted-foreground">{row.created_by ?? "—"}</span>
                    </TableCell>
                    <TableCell className="py-2 align-top text-right">
                      {canWrite ? (
                        <div className="flex flex-wrap items-center justify-end gap-1">
                          {resendAvailable ? (
                            <Button
                              type="button"
                              variant="ghost"
                              className={actionButtonClass}
                              onClick={() => void handleResend(row)}
                              disabled={busyKey !== null || Boolean(resendDisabledReason)}
                              title={resendDisabledReason ?? undefined}
                            >
                              {resendBusy ? <Loader2 animated={false} className="mr-1 size-3 animate-spin" /> : null}重发
                            </Button>
                          ) : null}
                          {revokeAvailable ? (
                            <Button
                              type="button"
                              variant="ghost"
                              className={actionButtonClass + " text-warn"}
                              onClick={() => void handleRevoke(row)}
                              disabled={busyKey !== null}
                            >
                              {revokeBusy ? <Loader2 animated={false} className="mr-1 size-3 animate-spin" /> : null}撤销
                            </Button>
                          ) : null}
                          {row.status === "failed" && onRetry ? (
                            <Button
                              type="button"
                              variant="ghost"
                              className={actionButtonClass}
                              onClick={() => void handleRetry(row)}
                              disabled={busyKey !== null}
                            >
                              {retryBusy ? <Loader2 animated={false} className="mr-1 size-3 animate-spin" /> : null}重试开通
                            </Button>
                          ) : null}
                          {!resendAvailable && !revokeAvailable && !retryAvailable ? <span className="text-faint">—</span> : null}
                        </div>
                      ) : (
                        <span className="text-faint">—</span>
                      )}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
      )}
    </div>
  );
}
