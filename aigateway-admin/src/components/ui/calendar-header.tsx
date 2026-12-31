import { ChevronLeft, ChevronRight } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { addMonths, monthKey } from "@/lib/dateTimePicker";
import { cn } from "@/lib/utils";

const MONTH_OPTIONS = Array.from({ length: 12 }, (_, index) => index);
const selectTriggerClass =
  "h-7 rounded-ctl border-transparent bg-transparent px-1.5 text-[length:var(--text-table)] font-medium text-ink-2 hover:bg-muted focus-visible:border-border focus-visible:ring-2 focus-visible:ring-ring/30";

/** 月历面板头部：前后翻月 + 年份 / 月份快速选择，DatePicker 与 DateTimePicker 共用。 */
export function CalendarHeader({
  year,
  month,
  onChange,
  minYear,
  maxYear,
}: {
  year: number;
  month: number;
  onChange: (next: { year: number; month: number }) => void;
  minYear?: number;
  maxYear?: number;
}) {
  const lower = Math.min(minYear ?? year - 50, year);
  const upper = Math.max(maxYear ?? year + 50, year);
  const years = Array.from({ length: upper - lower + 1 }, (_, index) => lower + index);

  return (
    <div className="flex items-center justify-between gap-1" data-month={monthKey(year, month)}>
      <Button
        type="button"
        variant="ghost"
        size="icon-sm"
        aria-label="上个月"
        onClick={() => onChange(addMonths(year, month, -1))}
      >
        <ChevronLeft />
      </Button>
      <div className="flex items-center gap-0.5">
        <Select value={String(year)} onValueChange={(value) => onChange({ year: Number(value), month })}>
          <SelectTrigger aria-label="年份" className={cn(selectTriggerClass, "w-[84px]")}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent position="popper" className="z-[80] max-h-64 min-w-[84px]">
            {years.map((item) => (
              <SelectItem key={item} value={String(item)}>
                {item}年
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select value={String(month)} onValueChange={(value) => onChange({ year, month: Number(value) })}>
          <SelectTrigger aria-label="月份" className={cn(selectTriggerClass, "w-[78px]")}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent position="popper" className="z-[80] max-h-64 min-w-[78px]">
            {MONTH_OPTIONS.map((item) => (
              <SelectItem key={item} value={String(item)}>
                {item + 1}月
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <Button
        type="button"
        variant="ghost"
        size="icon-sm"
        aria-label="下个月"
        onClick={() => onChange(addMonths(year, month, 1))}
      >
        <ChevronRight />
      </Button>
    </div>
  );
}
