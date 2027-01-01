import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { Textarea } from "@/components/ui/textarea";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";
import { FormField } from "@/components/app/FormField";
import { fmtTimeShort, keyCreateOp, type VirtualKey } from "@/lib/keys";
import { GRACE_PRESETS, MAX_GRACE_HOURS, computeGraceDeadline, parseGraceHours } from "@/lib/keyRotation";

const MAX_NOTE_CHARS = 256;

function graceHoursOf(choice: string, customHours: string): number | null {
  if (choice === "custom") {
    const parsed = parseGraceHours(customHours);
    return parsed.ok ? parsed.hours : null;
  }
  return GRACE_PRESETS.find((item) => item.value === choice)?.hours ?? null;
}

/** 轮换密钥：新签一把（同主体、继承默认归属：默认项目、默认应用与默认工具），旧 key 在宽限期结束（min(原到期, 现在+宽限期)）后自动失效。
 *  只产出变更文档的 ops，预览、确认、落库与明文卡沿用既有链路。 */
export function KeyRotateSheet({
  open,
  keyRow,
  onOpenChange,
  onSubmit,
}: {
  open: boolean;
  keyRow: VirtualKey | null;
  onOpenChange: (open: boolean) => void;
  onSubmit: (ops: Record<string, unknown>[], graceUntil: string) => void;
}) {
  const [graceChoice, setGraceChoice] = useState("3d");
  const [customHours, setCustomHours] = useState("");
  const [note, setNote] = useState("");
  const [expiresAt, setExpiresAt] = useState("");
  const [fieldErrors, setFieldErrors] = useState<{ grace?: string; note?: string; expires?: string }>({});

  const initialValues = useMemo(
    () =>
      keyRow
        ? { graceChoice: "3d", customHours: "", note: "轮换自 " + keyRow.id, expiresAt: "" }
        : null,
    [keyRow],
  );

  useEffect(() => {
    if (!open || !initialValues) return;
    setGraceChoice(initialValues.graceChoice);
    setCustomHours(initialValues.customHours);
    setNote(initialValues.note);
    setExpiresAt(initialValues.expiresAt);
    setFieldErrors({});
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { graceChoice, customHours, note, expiresAt });

  const graceHours = graceHoursOf(graceChoice, customHours);
  const deadline =
    keyRow && graceHours !== null
      ? computeGraceDeadline({ oldExpiresAt: keyRow.expires_at ?? "", graceHours, nowMs: Date.now() })
      : null;
  const graceUntil = deadline && deadline.ok ? deadline.until : null;
  const oldExpiresEarlier = Boolean(deadline && deadline.ok && deadline.oldExpiresEarlier);

  const submit = () => {
    if (!keyRow) return;
    const next: { grace?: string; note?: string; expires?: string } = {};
    let deadline = null;
    if (graceChoice === "custom") {
      const parsed = parseGraceHours(customHours);
      if (!parsed.ok) next.grace = parsed.error;
      else deadline = computeGraceDeadline({ oldExpiresAt: keyRow.expires_at ?? "", graceHours: parsed.hours, nowMs: Date.now() });
    } else {
      const preset = GRACE_PRESETS.find((item) => item.value === graceChoice);
      if (!preset) next.grace = "选一个宽限期";
      else deadline = computeGraceDeadline({ oldExpiresAt: keyRow.expires_at ?? "", graceHours: preset.hours, nowMs: Date.now() });
    }
    if (deadline && !deadline.ok) next.grace = deadline.error;
    const until = deadline && deadline.ok ? deadline.until : null;
    const trimmedNote = note.trim();
    if (Array.from(trimmedNote).length > MAX_NOTE_CHARS) {
      next.note = "备注最长 " + MAX_NOTE_CHARS + " 个字，现在 " + Array.from(trimmedNote).length + " 个";
    }
    let newExpiresIso: string | undefined;
    if (expiresAt) {
      if (!Number.isFinite(Date.parse(expiresAt))) next.expires = "新密钥的到期时间读不出来，换一个时间";
      else if (Date.parse(expiresAt) <= Date.now()) next.expires = "新密钥的到期时间已经过去：要选一个将来的时间，或者留空表示永不过期";
      else newExpiresIso = expiresAt;
    }
    setFieldErrors(next);
    if (Object.keys(next).length > 0 || !until) return;
    const ops: Record<string, unknown>[] = [
      keyCreateOp({
        user_id: keyRow.user_id ?? undefined,
        team_id: keyRow.team_id ?? undefined,
        organization_id: keyRow.organization_id ?? undefined,
        agent_id: keyRow.agent_id ?? undefined,
        service_account: keyRow.is_service_account === true,
        project_id: keyRow.project_id ?? keyRow.default_project_id ?? undefined,
        application_id: keyRow.default_application_id ?? undefined,
        tool_id: keyRow.default_tool_id ?? undefined,
        expires_at: newExpiresIso,
        note: trimmedNote || undefined,
      }),
      { op: "key.set_expiry", id: keyRow.id, expires_at: until },
    ];
    onSubmit(ops, until);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">轮换密钥</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            签发一把同归属的新密钥，继承旧密钥默认归属（默认项目 / 默认应用 / 默认工具），旧密钥在宽限期结束后自动失效。要更换默认归属需重新签发，不支持原地修改。提交后先预览，确认才生效；新明文只在成功时显示一次。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          {keyRow ? (
            <div className="rounded-ctl border border-border bg-white/70 px-3 py-2.5 text-[length:var(--text-table)] leading-relaxed text-ink-2">
              <div>
                <span className="text-faint">旧密钥 </span>
                <b className="font-mono font-medium">
                  {keyRow.key_prefix ? keyRow.key_prefix + "…" : keyRow.id}
                </b>
                <span className="text-faint">（归属 </span>
                <b className="font-mono font-medium">
                  {keyRow.is_service_account
                    ? "服务账号 · " + (keyRow.team_id ?? "—")
                    : keyRow.user_id
                      ? "用户 " + keyRow.user_id
                      : keyRow.agent_id
                        ? "Agent " + keyRow.agent_id
                        : "团队 " + (keyRow.team_id ?? "—")}
                </b>
                <span className="text-faint">）</span>
              </div>
              <div className="mt-0.5 text-faint">
                {keyRow.expires_at === undefined
                  ? "库里没有到期列，不能轮换"
                  : keyRow.expires_at === null
                    ? "现在永不过期；轮换后旧密钥会按下面的宽限期失效"
                    : "现在到期：" + fmtTimeShort(keyRow.expires_at)}
              </div>
            </div>
          ) : null}

          <FormField
            id="rotate-grace"
            label="旧密钥宽限期"
            required
            error={fieldErrors.grace}
            help={
              graceUntil
                ? "旧密钥将在 " + fmtTimeShort(graceUntil) + " 到期" + (oldExpiresEarlier ? "（原到期更早，保持原到期，不延长）" : "") + "；到点自动认证失败，不用重载。"
                : deadline && !deadline.ok
                  ? deadline.error
                  : "宽限期要是一个正数。"
            }
          >
            <div className="space-y-2">
              <Select value={graceChoice} onValueChange={setGraceChoice}>
                <SelectTrigger id="rotate-grace" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {GRACE_PRESETS.map((item) => (
                    <SelectItem key={item.value} value={item.value} className="text-[length:var(--text-control)]">
                      {item.label}
                    </SelectItem>
                  ))}
                  <SelectItem value="custom" className="text-[length:var(--text-control)]">
                    自定义
                  </SelectItem>
                </SelectContent>
              </Select>
              {graceChoice === "custom" ? (
                <Input
                  type="number"
                  min={0.01}
                  max={MAX_GRACE_HOURS}
                  step={0.5}
                  value={customHours}
                  onChange={(e) => setCustomHours(e.target.value)}
                  placeholder="自定义小时数（例如 12）"
                  className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                />
              ) : null}
            </div>
          </FormField>

          <FormField id="rotate-note" label="新密钥备注（可选）" error={fieldErrors.note}>
            <Textarea
              id="rotate-note"
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder={"给谁用的、干什么用，最长 " + MAX_NOTE_CHARS + " 个字"}
              className="min-h-[64px] rounded-ctl text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField id="rotate-expires" label="新密钥到期时间（可选）" error={fieldErrors.expires} help="留空就是永不过期。到期时刻按本地时区选择；创建后可在密钥详情或对话独立修改或清空到期。">
            <DateTimePicker
              id="rotate-expires"
              value={expiresAt}
              onChange={setExpiresAt}
              clearable
              placeholder="留空 = 永不过期"
            />
          </FormField>
        </div>

        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={submit}>
            预览变更
          </Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
