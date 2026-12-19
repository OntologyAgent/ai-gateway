import { useMemo } from "react";

/**
 * 轻量 Markdown 渲染：只认模型实际会用的那几类（标题、列表、代码块、表格、引用、分隔线、
 * 粗体 / 斜体 / 行内代码 / 链接）。不引新依赖，也不走 innerHTML——全部渲染成 React 元素。
 * 流式输出会把半截语法当普通文本，下一帧补齐后自然重解析。
 */
type Block =
  | { kind: "p"; text: string }
  | { kind: "h"; level: number; text: string }
  | { kind: "ul"; items: string[] }
  | { kind: "ol"; items: string[] }
  | { kind: "code"; lang: string; text: string }
  | { kind: "quote"; text: string }
  | { kind: "hr" }
  | { kind: "table"; header: string[]; rows: string[][] };

const TICK = "`";
const FENCE = TICK + TICK + TICK;

const LIST_ITEM = /^\s*[-*+]\s+(.*)$/;
const ORDERED_ITEM = /^\s*\d+[.)]\s+(.*)$/;
const HEADING = /^(#{1,4})\s+(.*)$/;
const RULE = /^\s*([-*_])\1{2,}\s*$/;

function splitRow(line: string): string[] {
  return line
    .trim()
    .replace(/^\|/, "")
    .replace(/\|$/, "")
    .split("|")
    .map((cell) => cell.trim());
}

function isDivider(line: string): boolean {
  return /^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$/.test(line) && line.includes("|");
}

function parseMarkdown(text: string): Block[] {
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  const blocks: Block[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }
    if (line.trimStart().startsWith(FENCE)) {
      const lang = line.trim().slice(FENCE.length).trim();
      const body: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trimStart().startsWith(FENCE)) {
        body.push(lines[i]);
        i += 1;
      }
      i += 1;
      blocks.push({ kind: "code", lang, text: body.join("\n") });
      continue;
    }
    const heading = HEADING.exec(line);
    if (heading) {
      blocks.push({ kind: "h", level: heading[1].length, text: heading[2].trim() });
      i += 1;
      continue;
    }
    if (RULE.test(line) && !line.includes("|")) {
      blocks.push({ kind: "hr" });
      i += 1;
      continue;
    }
    if (line.includes("|") && i + 1 < lines.length && isDivider(lines[i + 1])) {
      const header = splitRow(line);
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        rows.push(splitRow(lines[i]));
        i += 1;
      }
      blocks.push({ kind: "table", header, rows });
      continue;
    }
    if (LIST_ITEM.test(line)) {
      const items: string[] = [];
      while (i < lines.length) {
        const match = LIST_ITEM.exec(lines[i]);
        if (!match) break;
        items.push(match[1]);
        i += 1;
      }
      blocks.push({ kind: "ul", items });
      continue;
    }
    if (ORDERED_ITEM.test(line)) {
      const items: string[] = [];
      while (i < lines.length) {
        const match = ORDERED_ITEM.exec(lines[i]);
        if (!match) break;
        items.push(match[1]);
        i += 1;
      }
      blocks.push({ kind: "ol", items });
      continue;
    }
    if (line.trimStart().startsWith(">")) {
      const body: string[] = [];
      while (i < lines.length && lines[i].trimStart().startsWith(">")) {
        body.push(lines[i].trimStart().replace(/^>\s?/, ""));
        i += 1;
      }
      blocks.push({ kind: "quote", text: body.join("\n") });
      continue;
    }
    const body: string[] = [];
    while (i < lines.length) {
      const current = lines[i];
      if (!current.trim()) break;
      if (current.trimStart().startsWith(FENCE) || HEADING.test(current) || LIST_ITEM.test(current)) break;
      if (ORDERED_ITEM.test(current) || RULE.test(current)) break;
      if (current.includes("|") && i + 1 < lines.length && isDivider(lines[i + 1])) break;
      if (current.trimStart().startsWith(">")) break;
      body.push(current);
      i += 1;
    }
    if (body.length === 0) {
      body.push(line);
      i += 1;
    }
    blocks.push({ kind: "p", text: body.join("\n") });
  }
  return blocks;
}

const INLINE = new RegExp(
  "(" +
    "\\*\\*[^*\\n]+\\*\\*" +
    "|" + TICK + "[^" + TICK + "\\n]+" + TICK +
    "|\\[[^\\]\\n]+\\]\\([^)\\s]+\\)" +
    ")",
  "g"
);

function safeHref(url: string): string | null {
  return /^https?:\/\//i.test(url) ? url : null;
}

function Inline({ text }: { text: string }) {
  const parts: React.ReactNode[] = [];
  let last = 0;
  let match: RegExpExecArray | null;
  const pattern = new RegExp(INLINE.source, "g");
  while ((match = pattern.exec(text)) !== null) {
    if (match.index > last) parts.push(text.slice(last, match.index));
    const token = match[0];
    if (token.startsWith("**") && token.endsWith("**")) {
      parts.push(
        <strong key={match.index} className="font-semibold text-foreground">
          {token.slice(2, -2)}
        </strong>
      );
    } else if (token.startsWith(TICK) && token.endsWith(TICK)) {
      parts.push(
        <code key={match.index} className="rounded bg-foreground/6 px-1 py-0.5 font-mono text-[length:var(--text-mono)]">
          {token.slice(1, -1)}
        </code>
      );
    } else {
      const link = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(token);
      const href = link ? safeHref(link[2]) : null;
      if (link && href) {
        parts.push(
          <a key={match.index} href={href} target="_blank" rel="noreferrer noopener" className="text-primary underline underline-offset-2">
            {link[1]}
          </a>
        );
      } else {
        parts.push(token);
      }
    }
    last = match.index + token.length;
  }
  if (last < text.length) parts.push(text.slice(last));
  return <>{parts}</>;
}

function Code({ lang, text }: { lang: string; text: string }) {
  return (
    <div className="overflow-hidden rounded-ctl border border-border bg-foreground/3">
      {lang ? <div className="border-b border-border/70 px-2.5 py-1 text-[length:var(--text-caption)] text-faint">{lang}</div> : null}
      <pre className="overflow-x-auto px-2.5 py-2 text-[length:var(--text-table)] leading-relaxed">
        <code className="font-mono">{text}</code>
      </pre>
    </div>
  );
}

export function MarkdownText({ text }: { text: string }) {
  const blocks = useMemo(() => parseMarkdown(text), [text]);
  return (
    <div className="space-y-2 leading-relaxed">
      {blocks.map((block, index) => {
        if (block.kind === "h") {
          const size = block.level <= 2 ? "text-[length:var(--text-sheet-title)]" : "text-[length:var(--text-body)]";
          return (
            <div key={index} className={"font-semibold text-foreground " + size}>
              <Inline text={block.text} />
            </div>
          );
        }
        if (block.kind === "ul") {
          return (
            <ul key={index} className="ml-4 list-disc space-y-1">
              {block.items.map((item, itemIndex) => (
                <li key={itemIndex}>
                  <Inline text={item} />
                </li>
              ))}
            </ul>
          );
        }
        if (block.kind === "ol") {
          return (
            <ol key={index} className="ml-4 list-decimal space-y-1">
              {block.items.map((item, itemIndex) => (
                <li key={itemIndex}>
                  <Inline text={item} />
                </li>
              ))}
            </ol>
          );
        }
        if (block.kind === "code") {
          return <Code key={index} lang={block.lang} text={block.text} />;
        }
        if (block.kind === "quote") {
          return (
            <blockquote key={index} className="border-l-2 border-border pl-3 text-muted-foreground">
              <Inline text={block.text} />
            </blockquote>
          );
        }
        if (block.kind === "hr") {
          return <hr key={index} className="border-border" />;
        }
        if (block.kind === "table") {
          return (
            <div key={index} className="overflow-x-auto rounded-ctl border border-border">
              <table className="w-full border-collapse text-[length:var(--text-table)]">
                <thead className="bg-foreground/4">
                  <tr>
                    {block.header.map((cell, cellIndex) => (
                      <th key={cellIndex} className="whitespace-nowrap px-2.5 py-1.5 text-left font-medium text-ink-2">
                        <Inline text={cell} />
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {block.rows.map((row, rowIndex) => (
                    <tr key={rowIndex} className="border-t border-border/70">
                      {block.header.map((_, cellIndex) => (
                        <td key={cellIndex} className="px-2.5 py-1.5 align-top">
                          <Inline text={row[cellIndex] ?? ""} />
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        }
        return (
          <p key={index} className="whitespace-pre-wrap">
            <Inline text={block.text} />
          </p>
        );
      })}
    </div>
  );
}
