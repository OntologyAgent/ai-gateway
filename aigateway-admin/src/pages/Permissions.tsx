import { useEffect, useState } from "react";
import { Loader2 } from "pulsoicon-react";
import { fetchPermissionMatrix, type PermissionMatrix } from "@/lib/permissions";

const RULE_TEXT: Record<string, string> = {
  "允许": "允许",
  "禁止": "禁止",
  "仅绑定范围": "仅绑定范围",
  "配置类": "仅配置类",
  "价格与配额类": "价格/配额类",
  "本组织相关": "本组织相关",
  "按令牌授权": "按令牌授权",
  "永不授予": "永不授予",
};

function ruleClass(rule: string): string {
  if (rule === "允许") return "text-ok font-medium";
  if (rule === "禁止" || rule === "永不授予") return "text-faint";
  if (rule === "按令牌授权") return "text-muted-foreground";
  return "text-warn";
}

export function Permissions() {
  const [matrix, setMatrix] = useState<PermissionMatrix | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    fetchPermissionMatrix()
      .then((data) => { if (alive) setMatrix(data); })
      .catch((e) => { if (alive) setError(e instanceof Error ? e.message : "读取权限矩阵失败"); });
    return () => { alive = false; };
  }, []);

  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-[length:var(--text-page-title)] font-semibold">权限对照</h1>
        <p className="mt-1 text-[length:var(--text-section-title)] text-muted-foreground">只读展示角色 × 动作矩阵，数据来自服务端 server/auth/permissions.py；页面不能编辑。</p>
      </div>
      {error ? (
        <div className="glass rounded-card px-4 py-8 text-center text-[length:var(--text-page-desc)] text-destructive">读取失败：{error}</div>
      ) : !matrix ? (
        <div className="glass flex items-center justify-center gap-2 rounded-card py-12 text-[length:var(--text-page-desc)] text-muted-foreground">
          <Loader2 animated={false} className="size-4 animate-spin" /> 读取权限矩阵…
        </div>
      ) : (
        <div className="glass overflow-hidden rounded-card">
          <div className="overflow-x-auto">
            <table className="w-full min-w-[1080px] border-collapse text-left text-[length:var(--text-section-title)]">
              <thead className="bg-white/45 text-[length:var(--text-table)] text-muted-foreground">
                <tr>
                  <th className="px-3 py-2 font-medium">类别</th>
                  <th className="px-3 py-2 font-medium">动作</th>
                  <th className="px-3 py-2 font-medium">说明</th>
                  {matrix.roles.map((role) => (
                    <th key={role.id} className="whitespace-nowrap px-2 py-2 text-center font-medium">{role.label}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {matrix.actions.map((action) => (
                  <tr key={action.id} className="border-t border-border/60 align-top">
                    <td className="whitespace-nowrap px-3 py-2.5 text-muted-foreground">{action.category}</td>
                    <td className="whitespace-nowrap px-3 py-2.5 font-mono text-[length:var(--text-mono)]">{action.id}</td>
                    <td className="max-w-[360px] px-3 py-2.5 text-muted-foreground">{action.label}</td>
                    {matrix.roles.map((role) => {
                      const rule = action.rules[role.id] ?? "";
                      return (
                        <td key={role.id} className={`whitespace-nowrap px-2 py-2.5 text-center text-[length:var(--text-table)] ${ruleClass(rule)}`} title={rule}>
                          {RULE_TEXT[rule] ?? rule}
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
