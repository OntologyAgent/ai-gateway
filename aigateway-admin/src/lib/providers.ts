import type { Provider } from "@/lib/changes";
import type { Endpoint } from "@/lib/endpoints";

/** 凭证的四种状态，界面上各对应一个点。stored = 库里存了密文；env = 老行读环境变量。 */
export type CredentialState = "stored" | "env" | "missing" | "unknown";

export const CREDENTIAL_TEXT: Record<CredentialState, string> = {
  stored: "密钥已存库",
  env: "环境变量里有",
  missing: "缺密钥",
  unknown: "凭证状态未知",
};

/** 密钥存库后 credential_ref 只是「迁移来源备注」（历史环境变量名），但网关仍按环境变量名校验形状，所以照规矩生成一个。 */
export function deriveCredentialRef(providerId: string): string {
  const base = providerId.toUpperCase().replace(/[^A-Z0-9]+/g, "_");
  return (/^[A-Z]/.test(base) ? base : "KEY_" + base) + "_API_KEY";
}

/** 按 sort_order（没填的排后面）再按名称排。数量少，不按类型分组。 */
export function sortProviders(list: Provider[]): Provider[] {
  return [...list].sort((a, b) => {
    const left = a.sort_order ?? Number.MAX_SAFE_INTEGER;
    const right = b.sort_order ?? Number.MAX_SAFE_INTEGER;
    if (left !== right) return left - right;
    return a.name.localeCompare(b.name, "zh");
  });
}

/** 网关启动时跳过的接入点：诊断是给人看的句子，形如「接入点 ds-cn-2 的凭证环境变量 … 没设：已跳过」。
 *  只在「接入点 编号 」这一段上匹配，不拿整句做前缀判断（句子会随版本改）。 */
export function skippedEndpointIds(diagnostics: string[] | undefined, endpoints: Endpoint[]): Set<string> {
  const skipped = new Set<string>();
  if (!diagnostics?.length) return skipped;
  for (const endpoint of endpoints) {
    const marker = "接入点 " + endpoint.id + " ";
    if (diagnostics.some((line) => line.includes(marker))) skipped.add(endpoint.id);
  }
  return skipped;
}

/** 这台接入方名下被跳过的接入点里，网关给的第一条诊断句；没被跳过返回 undefined。 */
export function skippedDiagnostic(diagnostics: string[] | undefined, endpoints: Endpoint[]): string | undefined {
  if (!diagnostics?.length) return undefined;
  for (const endpoint of endpoints) {
    const marker = "接入点 " + endpoint.id + " ";
    const line = diagnostics.find((item) => item.includes(marker));
    if (line) return line;
  }
  return undefined;
}

/** 一台接入方现在有没有可用的密钥。三处依据：库里的模式与指纹、网关自己的跳过诊断、环境变量清单。 */
export function credentialStateOf(
  provider: Provider,
  skipped: Set<string>,
  ownEndpoints: Endpoint[],
  refConfigured: Map<string, boolean>,
): CredentialState {
  // 网关自己说这条线路因为没密钥被跳过了，就是缺——比库里的列更权威：
  // 总钥匙缺了或不对时，库里的指纹看起来好好的，线路却一条都加载不了。
  if (ownEndpoints.some((endpoint) => skipped.has(endpoint.id))) return "missing";
  if (provider.credential_mode === "stored") {
    return provider.credential_fingerprint ? "stored" : "missing";
  }
  const configured = refConfigured.get(provider.credential_ref);
  if (configured !== undefined) return configured ? "env" : "missing";
  // 没有线路的接入方不会出现在网关按已加载线路生成的凭证清单里；没存库就是缺密钥，不能判成未知
  if (ownEndpoints.length === 0) return "missing";
  // 老行、又读不到环境变量清单（网关没开 / 没重载）：只能说不知道
  return "unknown";
}

/** 凭证那句人话：带掩码就附上，方便对「是不是换了那把」。
 *  被网关跳过时优先用网关的诊断句（缺密文、缺总钥匙、解不开、环境变量没设四类原因不混写），没有才退回按库内字段推断。 */
export function credentialDetail(provider: Provider, state: CredentialState, diagnostic?: string): string {
  if (state === "stored") return provider.credential_hint ?? "已存库";
  if (state === "env") return provider.credential_ref;
  if (state === "missing") {
    if (diagnostic) return diagnostic;
    return provider.credential_mode === "stored" ? "标成存库，但库里没有密文" : "环境变量 " + provider.credential_ref + " 没设";
  }
  return "读不到网关的环境变量清单";
}
