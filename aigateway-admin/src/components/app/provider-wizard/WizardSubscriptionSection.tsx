import { Link } from "react-router-dom";
import { Label } from "@/components/ui/label";
import type { Preset } from "@/lib/presets";
import type { SubscriptionRow, SubscriptionTemplate } from "@/lib/subscriptions";

/** 新建接入方向导第二步：所属订阅（模板厂商有可用订阅时才展示；没有时引导去订阅管理）。 */
export function WizardSubscriptionSection({
  template,
  subTemplates,
  subs,
  subLoading,
  subscriptionId,
  onSubscriptionChange,
  onCloseSheet,
}: {
  template: Preset | null;
  subTemplates: SubscriptionTemplate[];
  subs: SubscriptionRow[];
  subLoading: boolean;
  subscriptionId: string;
  onSubscriptionChange: (subscriptionId: string) => void;
  onCloseSheet: () => void;
}) {
  if (subTemplates.length === 0) return null;
  return (
    <div data-testid="wizard-subscription" className="space-y-1.5 rounded-ctl border border-primary/25 bg-primary/5 px-3 py-2.5">
      <div className="flex items-center justify-between gap-2">
        <Label className="text-[length:var(--text-table)] text-ink-2">所属订阅</Label>
        <span className="text-[length:var(--text-caption)] text-faint">{subLoading ? "读取中…" : "多把 API key 绑定同一订阅共同分摊"}</span>
      </div>
      {subs.length === 0 ? (
        <p className="text-[length:var(--text-table)] leading-relaxed text-warn">
          还没有可用的 {template?.name} 订阅。请先到{" "}
          <Link to="/subscriptions" className="underline" onClick={onCloseSheet}>
            订阅管理
          </Link>{" "}
          选择档位并填写订阅日期，再回来选择所属订阅。
        </p>
      ) : (
        <select
          aria-label="所属订阅"
          value={subscriptionId}
          onChange={(e) => onSubscriptionChange(e.target.value)}
          className="h-9 w-full rounded-ctl border border-border bg-white px-2 font-mono text-[length:var(--text-control)]"
        >
          <option value="">请选择…</option>
          {subs.map((sub) => (
            <option key={sub.id} value={sub.id}>
              {(sub.plan_name || sub.plan_id) + " · " + (sub.plan_tier || "") + " · " + sub.id + "（" + sub.starts_at.slice(0, 10) + " 起）"}
            </option>
          ))}
        </select>
      )}
      <p className="text-[length:var(--text-caption)] leading-relaxed text-faint">
        档位与金额已在订阅管理中按模板固定；接入只需选择所属订阅，模型限定在该订阅白名单内，绑定后多把上游 key / 虚拟密钥共享同一成本池。
      </p>
    </div>
  );
}
