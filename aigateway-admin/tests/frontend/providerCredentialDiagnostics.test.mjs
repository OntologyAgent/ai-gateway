import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

import {
  credentialDetail,
  credentialStateOf,
  skippedEndpointIds,
} from "../../src/lib/providers.ts";

const sourceRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "src");
const requireSource = (...parts) => readFileSync(join(sourceRoot, ...parts), "utf8");

const storedProvider = {
  id: "p-stored",
  name: "存库接入方",
  credential_ref: "LEGACY_KEY",
  enabled: true,
  credential_mode: "stored",
  credential_fingerprint: "fp-stored",
  credential_hint: "sk-s…ored",
};

const envProvider = {
  id: "p-env",
  name: "环境变量接入方",
  credential_ref: "DEEPSEEK_API_KEY",
  enabled: true,
};

const endpoint = (id, providerId = "p-stored") => ({
  id,
  provider_id: providerId,
  model_name: "m",
  native_format: "anthropic_messages",
  upstream_model: "m",
  base_url: "https://api.example.test",
  model_kind: "chat",
  priority: 10,
  enabled: true,
});

const SKIP_MISSING_CIPHERTEXT =
  "接入点 e-cipher 标成存密文，但库里没有密文（先跑 admin import-credentials 或在界面上录入）：已跳过";
const SKIP_MISSING_KEK =
  "接入点 e-kek 的密钥存在库里，但没配总钥匙（AGW_KEK / AGW_KEK_FILE）：已跳过";
const SKIP_DECRYPT_FAILED =
  "接入点 e-decrypt 的密文解不开（总钥匙不对或密文被改过）：已跳过";
const SKIP_ENV_MISSING =
  "接入点 e-env 的凭证环境变量 DEEPSEEK_API_KEY 没设或为空：已跳过";

test("AC-2 页面凭证状态：网关跳过诊断优先于库内指纹与环境变量配置", () => {
  const storedOwn = [endpoint("e-kek")];
  const skippedStored = skippedEndpointIds([SKIP_MISSING_KEK], storedOwn);
  assert.deepEqual([...skippedStored], ["e-kek"]);
  assert.equal(
    credentialStateOf(storedProvider, skippedStored, storedOwn, new Map()),
    "missing",
    "库里有指纹但网关跳过时，状态必须是缺密钥",
  );

  const noSkipOwn = [endpoint("e-ok")];
  assert.equal(
    credentialStateOf(storedProvider, skippedEndpointIds([], noSkipOwn), noSkipOwn, new Map()),
    "stored",
  );
  assert.equal(
    credentialStateOf(envProvider, new Set(), noSkipOwn, new Map([["DEEPSEEK_API_KEY", true]])),
    "env",
  );
  assert.equal(
    credentialStateOf(envProvider, new Set(), noSkipOwn, new Map([["DEEPSEEK_API_KEY", false]])),
    "missing",
  );
  assert.equal(
    credentialStateOf(envProvider, new Set(), noSkipOwn, new Map()),
    "unknown",
  );

  const envOwn = [endpoint("e-env", "p-env")];
  const skippedEnv = skippedEndpointIds([SKIP_ENV_MISSING], envOwn);
  assert.equal(
    credentialStateOf(
      envProvider,
      skippedEnv,
      envOwn,
      new Map([["DEEPSEEK_API_KEY", true]]),
    ),
    "missing",
    "网关明确跳过时，环境变量清单就算说已配置也按缺密钥",
  );
});

test("AC-2 页面缺钥诊断：credentialDetail 按网关诊断句区分四类跳过原因", () => {
  // 存库行缺总钥匙：不能说成「库里没有密文」。
  const missingKek = credentialDetail(storedProvider, "missing", SKIP_MISSING_KEK);
  assert.match(missingKek, /总钥匙|AGW_KEK/, `应体现缺总钥匙原因：${missingKek}`);
  assert.doesNotMatch(missingKek, /没有密文/, `不得误写没有密文：${missingKek}`);

  // 存库行密文解不开：不能说成「库里没有密文」。
  const decryptFailed = credentialDetail(storedProvider, "missing", SKIP_DECRYPT_FAILED);
  assert.match(decryptFailed, /解不开/, `应体现解不开原因：${decryptFailed}`);
  assert.doesNotMatch(decryptFailed, /没有密文/, `不得误写没有密文：${decryptFailed}`);

  // 缺密文：本来就该说库里没有密文。
  const missingCiphertext = credentialDetail(storedProvider, "missing", SKIP_MISSING_CIPHERTEXT);
  assert.match(missingCiphertext, /没有密文|import-credentials/, missingCiphertext);

  // 环境变量没设：保留变量名与没设原因。
  const envMissing = credentialDetail(envProvider, "missing", SKIP_ENV_MISSING);
  assert.match(envMissing, /DEEPSEEK_API_KEY/, envMissing);
  assert.match(envMissing, /没设/, envMissing);
  assert.doesNotMatch(envMissing, /没有密文/, envMissing);

  // 没有诊断句时保留原来的兜底文案，不凭空猜测原因。
  assert.equal(credentialDetail(storedProvider, "missing"), "标成存库，但库里没有密文");
  assert.equal(credentialDetail(envProvider, "missing"), "环境变量 DEEPSEEK_API_KEY 没设");
  assert.equal(credentialDetail(storedProvider, "stored"), "sk-s…ored");
});

function credentialDetailArgs(source) {
  const needle = "credentialDetail(";
  const calls = [];
  let index = source.indexOf(needle);
  while (index >= 0) {
    let depth = 0;
    let start = index + needle.length;
    let current = start;
    const args = [];
    for (; current < source.length; current += 1) {
      const ch = source[current];
      if (ch === "(") depth += 1;
      else if (ch === ")" && depth === 0) break;
      else if (ch === ")") depth -= 1;
      else if (ch === "," && depth === 0) {
        args.push(source.slice(start, current).trim());
        start = current + 1;
      }
    }
    args.push(source.slice(start, current).trim());
    // 跳过 `export function credentialDetail(...)` 声明本身。
    const before = source.slice(Math.max(0, index - 40), index);
    if (!/function\s+$/.test(before)) calls.push(args);
    index = source.indexOf(needle, index + needle.length);
  }
  return calls;
}

test("AC-2 页面跳过诊断接线：清单、详情与编辑抽屉都把跳过原因传给 credentialDetail", () => {
  for (const [name, file] of [
    ["接入方清单", "pages/Providers.tsx"],
    ["接入方详情", "pages/ProviderDetail.tsx"],
    ["接入方编辑抽屉", "components/app/ProviderEditSheet.tsx"],
  ]) {
    const source = requireSource(...file.split("/"));
    const calls = credentialDetailArgs(source);
    assert.ok(calls.length > 0, `${name} 应调用 credentialDetail`);
    for (const args of calls) {
      assert.ok(
        args.length >= 3 && args[2].length > 0,
        `${name} 的 credentialDetail 调用必须带上第三参（网关给该接入点的跳过诊断句）：${args.join(", ")}`,
      );
    }
  }
});
