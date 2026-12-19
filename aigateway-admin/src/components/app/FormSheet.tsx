import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Sheet } from "@/components/ui/sheet";
import { ConfirmDiscardDialog } from "@/components/app/ConfirmDiscardDialog";

const FormSheetCloseContext = createContext<(() => void) | null>(null);

/**
 * 带未保存修改确认的表单 Sheet 外壳：
 * - 用户主动关闭（Esc / 点遮罩 / 右上角 × / 底部「取消」）在 dirty 时先弹确认，点「继续编辑」留在表单；
 * - 提交成功等程序化关闭仍直接调 onOpenChange(false)，不弹确认；
 * - 表单底部的「取消 / 关闭」按钮用 FormSheetCancel（走同一条受控关闭路径）。
 */
export function FormSheet({
  open,
  onOpenChange,
  dirty = false,
  children,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  dirty?: boolean;
  children: ReactNode;
}) {
  const [confirmOpen, setConfirmOpen] = useState(false);

  useEffect(() => {
    if (!open) setConfirmOpen(false);
  }, [open]);

  const requestClose = useCallback(() => {
    if (dirty) setConfirmOpen(true);
    else onOpenChange(false);
  }, [dirty, onOpenChange]);

  const handleOpenChange = useCallback(
    (next: boolean) => {
      // 确认框开着时，下层 Sheet 收到的关闭请求（Esc / 点遮罩）一律忽略：由确认框自己决定留下还是丢弃
      if (confirmOpen) return;
      if (next) onOpenChange(true);
      else requestClose();
    },
    [confirmOpen, onOpenChange, requestClose],
  );

  return (
    <FormSheetCloseContext.Provider value={requestClose}>
      <Sheet open={open} onOpenChange={handleOpenChange}>
        {children}
      </Sheet>
      <ConfirmDiscardDialog
        open={confirmOpen}
        onKeepEditing={() => setConfirmOpen(false)}
        onDiscard={() => {
          setConfirmOpen(false);
          onOpenChange(false);
        }}
      />
    </FormSheetCloseContext.Provider>
  );
}

/** 表单 Footer 里的「取消 / 关闭」按钮：经 FormSheet 的关闭请求走，有未保存修改时先确认。 */
export function FormSheetCancel({
  children = "取消",
  className = "h-8.5",
  disabled,
}: {
  children?: ReactNode;
  className?: string;
  disabled?: boolean;
}) {
  const requestClose = useContext(FormSheetCloseContext);
  return (
    <Button variant="outline" className={className} disabled={disabled} onClick={() => requestClose?.()}>
      {children}
    </Button>
  );
}
