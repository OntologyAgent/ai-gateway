import { useState } from "react";
import { CalendarDays, ChevronLeft, ChevronRight } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  WEEKDAY_LABELS,
  addMonths,
  buildMonthGrid,
  combineLocalDateTime,
  formatLocalDate,
  formatLocalDateTime,
  formatRfc3339Utc,
  formatTimeZoneLabel,
  monthKey,
  monthLabel,
  parseRfc3339,
} from "@/lib/dateTimePicker";
import { cn } from "@/lib/utils";

const HOURS = Array.from({ length: 24 }, (_, i) => String(i).padStart(2, "0"));
const MINUTES = Array.from({ length: 60 }, (_, i) => String(i).padStart(2, "0"));

/**
 * 日期时间选择器（shadcn 风格，不新增依赖）：按钮触发 Radix Popover，里面是月历网格
 * 与小时/分钟下拉；输出秒级 RFC 3339（UTC Z），展示按浏览器本地时区。
 * 用于生效起/止、到期时间、提案生效期等所有日期时间字段，不再让人手写 RFC 3339 文本。
 */
export function DateTimePicker({
  id,
  value,
  onChange,
  placeholder = "选择日期时间",
  disabled = false,
  clearable = false,
  "aria-invalid": ariaInvalid,
  "aria-describedby": ariaDescribedby,
}: {
  id?: string;
  value: string;
  onChange: (next: string) => void;
  placeholder?: string;
  disabled?: boolean;
  clearable?: boolean;
  "aria-invalid"?: boolean;
  "aria-describedby"?: string;
}) {
  const parsed = parseRfc3339(value);
  const base = parsed ?? new Date();
  const [open, setOpen] = useState(false);
  const [view, setView] = useState(() => ({ year: base.getFullYear(), month: base.getMonth() }));

  const handleOpenChange = (next: boolean) => {
    if (next) {
      const current = parseRfc3339(value) ?? new Date();
      setView({ year: current.getFullYear(), month: current.getMonth() });
    }
    setOpen(next);
  };

  const selectDay = (day: Date) => {
    const current = parseRfc3339(value);
    const hours = current ? current.getHours() : new Date().getHours();
    const minutes = current ? current.getMinutes() : new Date().getMinutes();
    onChange(formatRfc3339Utc(combineLocalDateTime(day, hours, minutes)));
    setView({ year: day.getFullYear(), month: day.getMonth() });
  };

  const changeTime = (hours: number, minutes: number) => {
    const current = parseRfc3339(value) ?? new Date();
    onChange(formatRfc3339Utc(combineLocalDateTime(current, hours, minutes)));
  };

  const display = parsed ? formatLocalDateTime(parsed) : value || placeholder;
  const grid = buildMonthGrid(view.year, view.month);
  const selectedYmd = parsed ? formatLocalDate(parsed) : "";
  const todayYmd = formatLocalDate(new Date());

  return (
    <Popover open={open} onOpenChange={handleOpenChange}>
      <PopoverTrigger asChild>
        <button
          type="button"
          id={id}
          disabled={disabled}
          data-slot="date-time-picker"
          data-value={value}
          aria-invalid={ariaInvalid || undefined}
          aria-describedby={ariaDescribedby}
          className={cn(
            "flex h-9 w-full min-w-0 items-center justify-between gap-2 rounded-ctl border border-border bg-white px-2.5 text-left font-mono text-[length:var(--text-control)] transition-colors outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:pointer-events-none disabled:cursor-not-allowed disabled:bg-input/50 disabled:opacity-50 aria-invalid:border-destructive aria-invalid:ring-3 aria-invalid:ring-destructive/20",
          )}
        >
          <span className={cn("truncate", !parsed && "font-sans text-muted-foreground")}>{display}</span>
          <span className="flex shrink-0 items-center gap-1.5 text-faint">
            {parsed ? <span className="text-[length:var(--text-caption)]">{formatTimeZoneLabel(parsed)}</span> : null}
            <CalendarDays className="size-3.5" />
          </span>
        </button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-[292px] p-3">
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
            return (
              <button
                key={ymd}
                type="button"
                data-date={ymd}
                aria-label={ymd}
                aria-pressed={selected || undefined}
                onClick={() => selectDay(date)}
                className={cn(
                  "grid h-7 place-items-center rounded-[6px] text-[length:var(--text-table)] tabular-nums transition",
                  inMonth ? "text-ink-2 hover:bg-primary/10" : "text-faint/60 hover:bg-muted",
                  today && !selected && "ring-1 ring-primary/40",
                  selected && "bg-primary text-primary-foreground hover:bg-primary/90",
                )}
              >
                {date.getDate()}
              </button>
            );
          })}
        </div>
        <div className="mt-3 flex items-center gap-2 border-t border-border pt-3">
          <span className="text-[length:var(--text-caption)] text-muted-foreground">时间</span>
          <select
            aria-label="小时"
            value={String(base.getHours()).padStart(2, "0")}
            onChange={(event) => changeTime(Number(event.target.value), base.getMinutes())}
            className="h-8 rounded-ctl border border-border bg-white px-1.5 font-mono text-[length:var(--text-table)]"
          >
            {HOURS.map((hour) => (
              <option key={hour} value={hour}>
                {hour}
              </option>
            ))}
          </select>
          <span className="text-muted-foreground">:</span>
          <select
            aria-label="分钟"
            value={String(base.getMinutes()).padStart(2, "0")}
            onChange={(event) => changeTime(base.getHours(), Number(event.target.value))}
            className="h-8 rounded-ctl border border-border bg-white px-1.5 font-mono text-[length:var(--text-table)]"
          >
            {MINUTES.map((minute) => (
              <option key={minute} value={minute}>
                {minute}
              </option>
            ))}
          </select>
          <span className="ml-auto text-[length:var(--text-caption)] text-faint">{formatTimeZoneLabel(base)}</span>
        </div>
        <div className="mt-3 flex items-center justify-between gap-2">
          <div className="flex items-center gap-1">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 px-2 text-[length:var(--text-table)]"
              onClick={() => {
                onChange(formatRfc3339Utc(new Date()));
                setOpen(false);
              }}
            >
              现在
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
