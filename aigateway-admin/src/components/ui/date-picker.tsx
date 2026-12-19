import { useState } from "react";
import { CalendarDays, ChevronLeft, ChevronRight } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  WEEKDAY_LABELS,
  addMonths,
  buildMonthGrid,
  formatLocalDate,
  monthKey,
  monthLabel,
  parseYmd,
} from "@/lib/dateTimePicker";
import { cn } from "@/lib/utils";

/**
 * 日期选择器（只选日期，输出 YYYY-MM-DD，按浏览器本地时区）：与 DateTimePicker 同一套月历网格，
 * 用于订阅日期、用量汇总的日期范围等只有日粒度的字段。
 */
export function DatePicker({
  id,
  value,
  onChange,
  placeholder = "选择日期",
  disabled = false,
  clearable = false,
  min,
  max,
  className,
  "aria-label": ariaLabel,
  "aria-invalid": ariaInvalid,
  "aria-describedby": ariaDescribedby,
}: {
  id?: string;
  value: string;
  onChange: (next: string) => void;
  placeholder?: string;
  disabled?: boolean;
  clearable?: boolean;
  min?: string;
  max?: string;
  className?: string;
  "aria-label"?: string;
  "aria-invalid"?: boolean;
  "aria-describedby"?: string;
}) {
  const parsed = parseYmd(value);
  const base = parsed ?? new Date();
  const [open, setOpen] = useState(false);
  const [view, setView] = useState(() => ({ year: base.getFullYear(), month: base.getMonth() }));

  const handleOpenChange = (next: boolean) => {
    if (next) {
      const current = parseYmd(value) ?? new Date();
      setView({ year: current.getFullYear(), month: current.getMonth() });
    }
    setOpen(next);
  };

  const todayYmd = formatLocalDate(new Date());
  const selectedYmd = parsed ? formatLocalDate(parsed) : "";
  const grid = buildMonthGrid(view.year, view.month);
  const outOfRange = (ymd: string) => (min ? ymd < min : false) || (max ? ymd > max : false);
  const display = parsed ? selectedYmd : placeholder;

  return (
    <Popover open={open} onOpenChange={handleOpenChange}>
      <PopoverTrigger asChild>
        <button
          type="button"
          id={id}
          disabled={disabled}
          aria-label={ariaLabel}
          data-slot="date-picker"
          data-value={value}
          aria-invalid={ariaInvalid || undefined}
          aria-describedby={ariaDescribedby}
          className={cn(
            "flex h-9 w-full min-w-0 items-center justify-between gap-2 rounded-ctl border border-border bg-white px-2.5 text-left font-mono text-[length:var(--text-control)] transition-colors outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:pointer-events-none disabled:cursor-not-allowed disabled:bg-input/50 disabled:opacity-50 aria-invalid:border-destructive aria-invalid:ring-3 aria-invalid:ring-destructive/20",
            className,
          )}
        >
          <span className={cn("truncate", !parsed && "font-sans text-muted-foreground")}>{display}</span>
          <CalendarDays className="size-3.5 shrink-0 text-faint" />
        </button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-[272px] p-3">
        <div className="flex items-center justify-between gap-2">
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="上个月"
            onClick={() => setView((prev) => addMonths(prev.year, prev.month, -1))}
          >
            <ChevronLeft />
          </Button>
          <div
            data-month={monthKey(view.year, view.month)}
            className="text-[length:var(--text-table)] font-medium text-ink-2"
          >
            {monthLabel(view.year, view.month)}
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="下个月"
            onClick={() => setView((prev) => addMonths(prev.year, prev.month, 1))}
          >
            <ChevronRight />
          </Button>
        </div>
        <div className="mt-2 grid grid-cols-7 gap-0.5 text-center text-[length:var(--text-caption)] text-faint">
          {WEEKDAY_LABELS.map((label) => (
            <div key={label} className="py-1">
              {label}
            </div>
          ))}
        </div>
        <div className="grid grid-cols-7 gap-0.5" role="group" aria-label="日历">
          {grid.map(({ date, inMonth }) => {
            const ymd = formatLocalDate(date);
            const selected = ymd === selectedYmd;
            const today = ymd === todayYmd;
            const disabledDay = outOfRange(ymd);
            return (
              <button
                key={ymd}
                type="button"
                data-date={ymd}
                aria-label={ymd}
                aria-pressed={selected || undefined}
                disabled={disabledDay}
                onClick={() => onChange(ymd)}
                className={cn(
                  "grid h-7 place-items-center rounded-[6px] text-[length:var(--text-table)] tabular-nums transition",
                  disabledDay
                    ? "cursor-not-allowed text-faint/40"
                    : inMonth
                      ? "text-ink-2 hover:bg-primary/10"
                      : "text-faint/60 hover:bg-muted",
                  today && !selected && !disabledDay && "ring-1 ring-primary/40",
                  selected && "bg-primary text-primary-foreground hover:bg-primary/90",
                )}
              >
                {date.getDate()}
              </button>
            );
          })}
        </div>
        <div className="mt-3 flex items-center justify-between gap-2 border-t border-border pt-3">
          <div className="flex items-center gap-1">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 px-2 text-[length:var(--text-table)]"
              disabled={outOfRange(todayYmd)}
              onClick={() => {
                onChange(todayYmd);
                setOpen(false);
              }}
            >
              今天
            </Button>
            {clearable ? (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-[length:var(--text-table)] text-muted-foreground"
                onClick={() => {
                  onChange("");
                  setOpen(false);
                }}
              >
                清除
              </Button>
            ) : null}
          </div>
          <Button type="button" size="sm" className="h-7 bg-primary px-2.5" onClick={() => setOpen(false)}>
            完成
          </Button>
        </div>
      </PopoverContent>
    </Popover>
  );
}
