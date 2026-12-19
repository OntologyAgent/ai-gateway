export function Placeholder({ title }: { title: string }) {
  return (
    <div className="glass rounded-card px-6 py-16 text-center">
      <div className="mb-3 inline-flex items-center gap-1.5 rounded-full border border-border bg-white/70 px-2.5 py-0.5 text-[length:var(--text-caption)] text-faint">
        <span className="size-1.5 rounded-full bg-off" />
        未实现
      </div>
      <h1 className="text-[length:var(--text-page-title)] font-semibold">{title}</h1>
      <p className="mt-2 text-[length:var(--text-page-desc)] text-muted-foreground">这一页还没做，先在导航里占位。</p>
    </div>
  );
}
