import { Button } from "@/components/ui/button";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { changeLevelLabel, changeTypeLabel, targetOpLabel, type TrackingProposal } from "@/lib/tracking";
import { utcStampOrDash as formatTime } from "@/lib/time";

const PROPOSAL_FILTERS: [string, string][] = [
  ["pending", "待处理"],
  ["applied", "已生效"],
  ["rejected", "已驳回"],
  ["ignored", "已忽略"],
  ["stale", "已过期"],
  ["all", "全部"],
];

/** 上游跟踪页「提案」标签面板：状态筛选与提案列表，详情由页面交给 TrackingProposalDetailSheet。 */
export function TrackingProposalsPanel({
  proposals,
  proposalsError,
  loading,
  proposalFilter,
  onFilterChange,
  onOpenProposal,
}: {
  proposals: TrackingProposal[];
  proposalsError: string | null;
  loading: boolean;
  proposalFilter: string;
  onFilterChange: (value: string) => void;
  onOpenProposal: (proposalId: string) => void;
}) {
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <p className="text-[length:var(--text-table)] text-muted-foreground">
          列出上游变化提案：待处理提案可编辑、忽略、驳回或按提案预填发布表单后确认生效；证据、修订与事件在详情中查看。
        </p>
        <div className="ml-auto flex flex-wrap gap-1.5">
          {PROPOSAL_FILTERS.map(([value, label]) => (
            <button
              key={value}
              type="button"
              onClick={() => onFilterChange(value)}
              className={
                "rounded-full border px-2.5 py-1 text-[length:var(--text-table)] transition-colors " +
                (proposalFilter === value
                  ? "border-primary/40 bg-primary/10 text-primary"
                  : "border-border/70 bg-white/60 text-ink-2 hover:bg-white/90")
              }
            >
              {label}
            </button>
          ))}
        </div>
      </div>
      <div className="glass overflow-hidden rounded-card">
        {proposalsError ? (
          <TableState kind="error" title={`提案读取失败：${proposalsError}`} compact />
        ) : proposals.length === 0 ? (
          loading ? (
            <TableState kind="loading" title="读取提案…" compact />
          ) : (
            <TableState kind="empty" title="暂无待处理提案。" compact />
          )
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">编号</TableHead>
                  <TableHead>接入方</TableHead>
                  <TableHead>类型 / 级别</TableHead>
                  <TableHead>标题</TableHead>
                  <TableHead>目标操作</TableHead>
                  <TableHead>生效期</TableHead>
                  <TableHead>合并 / 置信度</TableHead>
                  <TableHead>更新</TableHead>
                  <TableHead className="w-[80px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {proposals.map((item) => (
                  <TableRow key={item.id} className="border-border/60">
                    <TableCell className="px-4.5 py-2.5 font-mono text-[length:var(--text-mono)]">{item.id}</TableCell>
                    <TableCell className="font-mono text-[length:var(--text-mono)]">{item.provider_id}</TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-ink-2">
                      {changeTypeLabel(item.change_type)} · {changeLevelLabel(item.change_level)}
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-ink-2">
                      {item.title}
                      {item.payload.requires_review ? <span className="ml-1.5 rounded-[7px] bg-warn/10 px-1.5 py-0.5 text-[length:var(--text-caption)] text-warn">需人工核对</span> : null}
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-faint" title={item.target_op || undefined}>{targetOpLabel(item.target_op)}</TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-faint">
                      {item.effective_from ? formatTime(item.effective_from) : "未定"}
                      {item.effective_to ? " ~ " + formatTime(item.effective_to) : ""}
                    </TableCell>
                    <TableCell className="text-[length:var(--text-table)] text-faint">
                      ×{item.merge_count} · {item.confidence === null || item.confidence === undefined ? "—" : Number(item.confidence).toFixed(2)}
                    </TableCell>
                    <TableCell className="text-[length:var(--text-caption)] text-faint">{formatTime(item.updated_at)}</TableCell>
                    <TableCell className="pr-4.5 text-right">
                      <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-table)] text-muted-foreground" onClick={() => onOpenProposal(item.id)}>
                        详情
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </div>
    </div>
  );
}
