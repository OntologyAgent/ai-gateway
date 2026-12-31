import { useCallback, useRef, useState } from "react";
import {
  previewConfirm,
  type ConfirmActionResult,
  type ConfirmInfo,
  type ConfirmRequest,
} from "@/lib/confirm";

export type WriteConfirmSpec = ConfirmRequest & {
  title: string;
  description?: string;
  /** 敏感操作需在确认卡里输入当前密码（或管理员密码）。 */
  reauth?: boolean;
  reauthHint?: string;
  confirmLabel?: string;
  extraDisabled?: boolean;
  execute: (ctx: { token: string; password: string }) => Promise<ConfirmActionResult>;
  onDone?: (result: ConfirmActionResult) => void;
  onRetryReload?: () => Promise<ConfirmActionResult>;
};

type PreviewState = {
  confirm: ConfirmInfo | null;
  token: string | null;
  loading: boolean;
  error: string | null;
};

const EMPTY_PREVIEW: PreviewState = { confirm: null, token: null, loading: false, error: null };

/**
 * 写操作确认状态机：打开时先调共享预览拿三项与一次性令牌，确认后把令牌交给调用方的执行回调。
 * 失败后重新预览，保证一次性令牌被消费或过期后仍可重试；取消只关闭，不执行任何写接口。
 */
export function useWriteConfirm() {
  const [spec, setSpec] = useState<WriteConfirmSpec | null>(null);
  const [preview, setPreview] = useState<PreviewState>(EMPTY_PREVIEW);
  const [password, setPassword] = useState("");
  const requestId = useRef(0);

  const loadPreview = useCallback((next: WriteConfirmSpec, seq: number) => {
    setPreview({ confirm: null, token: null, loading: true, error: null });
    previewConfirm(next.kind, next.target, next.params ?? {})
      .then((res) => {
        if (seq !== requestId.current) return;
        setPreview({ confirm: res.confirm, token: res.confirm_token, loading: false, error: null });
      })
      .catch((e: unknown) => {
        if (seq !== requestId.current) return;
        setPreview({
          confirm: null,
          token: null,
          loading: false,
          error: e instanceof Error ? e.message : "确认预览失败",
        });
      });
  }, []);

  const open = useCallback((next: WriteConfirmSpec) => {
    const seq = ++requestId.current;
    setSpec(next);
    setPassword("");
    loadPreview(next, seq);
  }, [loadPreview]);

  const close = useCallback(() => {
    requestId.current += 1;
    setSpec(null);
    setPreview(EMPTY_PREVIEW);
    setPassword("");
  }, []);

  const refresh = useCallback(() => {
    if (!spec) return;
    loadPreview(spec, ++requestId.current);
  }, [loadPreview, spec]);

  const handleConfirm = useCallback(async (pwd: string): Promise<ConfirmActionResult> => {
    if (!spec || !preview.confirm?.confirmable || !preview.token) {
      return { ok: false, failure: "确认信息不完整或尚未取得确认令牌。" };
    }
    if (spec.reauth && !pwd) {
      return { ok: false, failure: "敏感操作需要输入当前密码再次验证。" };
    }
    try {
      const result = await spec.execute({ token: preview.token, password: pwd });
      if (result.ok) spec.onDone?.(result);
      else refresh();
      return result;
    } catch (e) {
      refresh();
      throw e;
    }
  }, [preview.confirm, preview.token, refresh, spec]);

  const handleRetryReload = useCallback(async (): Promise<ConfirmActionResult> => {
    if (!spec?.onRetryReload) {
      return { ok: false, failure: "没有可用的重试重载入口。" };
    }
    return spec.onRetryReload();
  }, [spec]);

  return {
    spec,
    open,
    close,
    refresh,
    dialogProps: {
      open: spec !== null,
      onOpenChange: (isOpen: boolean) => {
        if (!isOpen) close();
      },
      title: spec?.title ?? "",
      description: spec?.description,
      confirm: preview.confirm,
      loading: preview.loading,
      previewError: preview.error,
      reauth: Boolean(spec?.reauth),
      reauthHint: spec?.reauthHint,
      password,
      onPasswordChange: setPassword,
      confirmLabel: spec?.confirmLabel,
      extraDisabled: spec?.extraDisabled,
      onConfirm: handleConfirm,
      onRetryReload: spec?.onRetryReload ? handleRetryReload : undefined,
    },
  };
}
