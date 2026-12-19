import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

/** 关闭未保存表单前的确认框：默认焦点在「继续编辑」，避免误触丢弃。 */
export function ConfirmDiscardDialog({
  open,
  onKeepEditing,
  onDiscard,
}: {
  open: boolean;
  onKeepEditing: () => void;
  onDiscard: () => void;
}) {
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) onKeepEditing();
      }}
    >
      <DialogContent data-testid="discard-changes-dialog" className="glass max-w-[420px] rounded-card border-border sm:max-w-[420px]">
        <DialogHeader>
          <DialogTitle>放弃未保存的修改？</DialogTitle>
          <DialogDescription>关闭后，本次填写但还没提交的内容不会保留。</DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button className="h-8.5 bg-primary" onClick={onKeepEditing}>
            继续编辑
          </Button>
          <Button variant="destructive" className="h-8.5" onClick={onDiscard}>
            放弃修改
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
