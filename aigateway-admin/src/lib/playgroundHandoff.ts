/** 一次性内存交接：签发卡的明文密钥带到 Playground 输入框，不落存储、不进 URL。 */
let pendingPlaygroundKey: string | null = null;

export function setPlaygroundHandoffKey(secret: string): void {
  pendingPlaygroundKey = secret;
}

export function takePlaygroundHandoffKey(): string | null {
  const value = pendingPlaygroundKey;
  pendingPlaygroundKey = null;
  return value;
}
