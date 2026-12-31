// M13.1 的回归：迁移建的库与建库脚本建的库逐表列集合一致；预览一个字节都不写；
// 真跑一次留下版本记录与备份、重复跑是空操作；迁移时间进 /admin/schema。
//
// 用法：node scripts/check-migrations.mjs（不需要常驻环境：全部用临时目录与临时库，端口 18093）
// 敏感信息：临时网关的管理令牌是脚本现生成的，不打印。
import { execFileSync, spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const GW = path.resolve(process.env.AGW_GATEWAY_ROOT ?? path.join(ROOT, ".."), "gateway");
// 二进制位置可覆盖：车道里验的时候指向那条车道编出来的，合入之后用主工作区的。
const BIN = process.env.AGW_GATEWAY_BIN ?? path.join(GW, "target", "debug", "ai-gateway-passthrough");
const REGISTRY_SCHEMA = path.join(GW, "registry-schema.sql");
const WORK = fs.mkdtempSync(path.join(process.env.TMPDIR ?? "/tmp", "m13-migrations-"));
const GW_PORT = 18093;
const ADMIN = "mig-regress-" + crypto.randomBytes(8).toString("hex");

const out = {};
const children = [];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const db = (name) => path.join(WORK, name);
const sql = (file, statement) => execFileSync("sqlite3", [file, statement]).toString();
// 建表脚本直接喂给标准输入：路径里有空格，dot 命令的 .read 会被截断。
const readSchema = (file) => execFileSync("sqlite3", [file], { input: fs.readFileSync(REGISTRY_SCHEMA) }).toString();
const tables = (file) =>
  sql(file, "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name" )
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
const columns = (file, table) =>
  sql(file, `PRAGMA table_info("${table}")`)
    .split("\n")
    .map((line) => line.split("|")[1])
    .filter(Boolean);
const shapeOf = (file, skip) =>
  Object.fromEntries(
    tables(file)
      .filter((name) => !skip.includes(name))
      .map((name) => [name, columns(file, name)])
  );

// 建「建库脚本那份」：登记库读仓库里的建表脚本；身份库照 dev-init-db.sh 的三条语句（改那边要同步这里）。
const buildFromScripts = (registry, keys, usage) => {
  fs.writeFileSync(registry, "");
  readSchema(registry);
  fs.writeFileSync(keys, "");
  sql(
    keys,
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL, name TEXT, cost_center TEXT, contact_name TEXT, contact_email TEXT, models TEXT);" +
      "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT, expires_at TEXT, key_prefix TEXT, created_at TEXT, note TEXT, allowed_models TEXT, user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT, agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0, metadata TEXT, blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT);" +
      "CREATE TABLE dictionary_entries (kind TEXT NOT NULL CHECK(kind IN ('application','tool')), id TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL, PRIMARY KEY (kind, id));" +
      "CREATE TABLE users (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'internal', login_name TEXT, display_name TEXT, password_hash TEXT, enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active', must_change_password INTEGER NOT NULL DEFAULT 0, user_role TEXT, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, last_login_at TEXT, name TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);" +
      "CREATE TABLE organization_memberships (user_id TEXT NOT NULL, organization_id TEXT NOT NULL, user_role TEXT NOT NULL DEFAULT 'org_member', enabled INTEGER NOT NULL DEFAULT 1, spend_micros INTEGER NOT NULL DEFAULT 0, budget_id TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT, PRIMARY KEY (user_id, organization_id));" +
      "CREATE TABLE teams (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, organization_id TEXT, name TEXT, team_alias TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, models TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);" +
      "CREATE TABLE team_memberships (team_id TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', enabled INTEGER NOT NULL DEFAULT 1, spend_micros INTEGER NOT NULL DEFAULT 0, budget_id TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT, PRIMARY KEY (team_id, user_id));" +
      "CREATE TABLE projects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, team_id TEXT, project_alias TEXT, name TEXT, description TEXT, enabled INTEGER NOT NULL DEFAULT 1, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, models TEXT, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);" +
      "CREATE TABLE agents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT, enabled INTEGER NOT NULL DEFAULT 1, kill_switch INTEGER NOT NULL DEFAULT 0, metadata TEXT, prompt TEXT, budget_id TEXT, spend_micros INTEGER NOT NULL DEFAULT 0, created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT);"
  );
  fs.writeFileSync(usage, "");
};

// 建「只有核心列」的老库。
const buildLegacy = (registry, keys, usage) => {
  fs.writeFileSync(registry, "");
  sql(
    registry,
    "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT NOT NULL, credential_ref TEXT NOT NULL, enabled INTEGER NOT NULL);" +
      "CREATE TABLE endpoints (id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, model_name TEXT NOT NULL, native_format TEXT NOT NULL, upstream_model TEXT NOT NULL, base_url TEXT NOT NULL, model_kind TEXT NOT NULL, priority INTEGER NOT NULL, enabled INTEGER NOT NULL, model_version TEXT, context_window INTEGER, max_output_tokens INTEGER);"
  );
  fs.writeFileSync(keys, "");
  sql(
    keys,
    "CREATE TABLE organizations (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL);" +
      "CREATE TABLE subjects (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL, org_id TEXT NOT NULL, enabled INTEGER NOT NULL);" +
      "CREATE TABLE virtual_keys (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL);" +
      "INSERT INTO organizations VALUES ('o1','t1','internal',1);" +
      "INSERT INTO subjects VALUES ('u1','t1','person','o1',1);"
  );
  fs.writeFileSync(usage, "");
};

const migrate = (...args) => {
  try {
    const stdout = execFileSync(BIN, ["admin", "migrate", ...args], { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] });
    return { code: 0, report: JSON.parse(stdout), stderr: "" };
  } catch (error) {
    return {
      code: error.status ?? -1,
      report: JSON.parse(error.stdout?.toString() || "null"),
      stderr: error.stderr?.toString() ?? String(error),
    };
  }
};

const waitHealthy = async (port) => {
  for (let i = 0; i < 40; i++) {
    if (await fetch(`http://127.0.0.1:${port}/healthz`).then((r) => r.ok).catch(() => false)) return true;
    await sleep(300);
  }
  return false;
};

try {
  const scripted = { registry: db("scripted-reg.db"), keys: db("scripted-keys.db"), usage: db("scripted-usage.db") };
  buildFromScripts(scripted.registry, scripted.keys, scripted.usage);
  const legacy = { registry: db("legacy-reg.db"), keys: db("legacy-keys.db"), usage: db("legacy-usage.db") };
  buildLegacy(legacy.registry, legacy.keys, legacy.usage);
  const backups = db("backups");

  // ── 1. 预览：一个字节都不写、不建迁移记录表 ──
  const beforePreview = fs.readFileSync(legacy.keys);
  const preview = migrate(
    "--registry", legacy.registry,
    "--keys", legacy.keys,
    "--usage", legacy.usage,
    "--backup-dir", backups,
    "--plan"
  );
  const previewStore = (name) => preview.report?.stores?.find((store) => store.store === name);
  const previewPending = {
    registry: previewStore("registry")?.pending?.length,
    keys: previewStore("keys")?.pending?.length,
    usage: previewStore("usage")?.pending?.length,
  };
  out.preview = {
    code: preview.code,
    mode: preview.report?.mode,
    ok: preview.report?.ok,
    pending: previewPending,
    pendingKeys: previewStore("keys")?.pending?.length,
    appliedKeys: previewStore("keys")?.applied?.length,
    hasBackup: previewStore("keys")?.backup !== undefined,
    bytesUnchanged: fs.readFileSync(legacy.keys).equals(beforePreview),
    noMigrationTable: !tables(legacy.keys).includes("schema_migrations"),
    noBackupDir: !fs.existsSync(backups),
  };

  // ── 2. 真跑：三个库各自补齐、各有备份 ──
  const applied = migrate(
    "--registry", legacy.registry,
    "--keys", legacy.keys,
    "--usage", legacy.usage,
    "--backup-dir", backups
  );
  const storeOf = (name) => applied.report?.stores?.find((store) => store.store === name);
  // apply 失败时备份目录可能根本没建出来：下面统计备份数之前要先判断，别让脚本自己崩掉
  const backupCount = () => (fs.existsSync(backups) ? fs.readdirSync(backups).length : 0);
  out.apply = {
    code: applied.code,
    stderr: (applied.stderr ?? "").slice(0, 400),
    ok: applied.report?.ok,
    registry: { before: storeOf("registry")?.before_version, after: storeOf("registry")?.after_version, applied: storeOf("registry")?.applied?.length },
    keys: { before: storeOf("keys")?.before_version, after: storeOf("keys")?.after_version, applied: storeOf("keys")?.applied?.length },
    usage: { before: storeOf("usage")?.before_version, after: storeOf("usage")?.after_version, applied: storeOf("usage")?.applied?.length },
    backupsExist: ["registry", "keys", "usage"].every((name) => {
      const file = storeOf(name)?.backup;
      return file && fs.existsSync(file) && fs.statSync(file).size > 0;
    }),
  };

  // ── 3. 两条路形状一致：逐表列集合完全相同（迁移记录表与审计表不在比对范围）──
  const skip = ["schema_migrations", "admin_changes"];
  const scriptedShape = shapeOf(scripted.keys, skip);
  const migratedShape = shapeOf(legacy.keys, skip);
  const registryScripted = shapeOf(scripted.registry, skip);
  const registryMigrated = shapeOf(legacy.registry, skip);
  out.shapes = {
    keysEqual: JSON.stringify(scriptedShape) === JSON.stringify(migratedShape),
    registryEqual: JSON.stringify(registryScripted) === JSON.stringify(registryMigrated),
    // 用量库：建库脚本那份是空文件（表由网关自建），迁移那份应当有 usage_events 与 usage_daily
    usageHasEvents: tables(legacy.usage).includes("usage_events"),
    usageHasDaily: tables(legacy.usage).includes("usage_daily"),
    usageHasMeta: tables(legacy.usage).includes("usage_meta"),
    keysDiff: JSON.stringify({ scripted: scriptedShape, migrated: migratedShape }).slice(0, 600),
  };

  // ── 4. 重复跑：空操作、不产生新备份 ──
  const backupsBefore = backupCount();
  const again = migrate(
    "--registry", legacy.registry,
    "--keys", legacy.keys,
    "--usage", legacy.usage,
    "--backup-dir", backups
  );
  out.rerun = {
    code: again.code,
    ok: again.report?.ok,
    allNoop: (again.report?.stores ?? []).every((store) => (store.pending ?? []).length === 0 && (store.applied ?? []).length === 0 && store.backup === undefined),
    noNewBackups: backupCount() === backupsBefore,
  };

  // ── 5. 迁移时间进结构报告：起一个指着迁移后身份库的临时网关 ──
  const child = spawn(BIN, [], {
    cwd: ROOT,
    stdio: "ignore",
    env: {
      ...process.env,
      GATEWAY_LISTEN_ADDR: `127.0.0.1:${GW_PORT}`,
      GATEWAY_TOKEN: "mig-client-placeholder",
      GATEWAY_ADMIN_TOKEN: ADMIN,
      GATEWAY_REGISTRY_SQLITE_PATH: legacy.registry,
      GATEWAY_KEYS_STORE: "sqlite",
      GATEWAY_KEYS_SQLITE_PATH: legacy.keys,
      GATEWAY_UPSTREAM_BASE_URL: "https://api.deepseek.com",
      GATEWAY_UPSTREAM_ALLOW_HTTP: "1",
      DEEPSEEK_API_KEY: "mig-upstream-placeholder",
      NO_PROXY: "127.0.0.1,localhost",
      no_proxy: "127.0.0.1,localhost",
    },
  });
  children.push(child);
  out.gatewayUp = await waitHealthy(GW_PORT);
  if (out.gatewayUp) {
    const resp = await fetch(`http://127.0.0.1:${GW_PORT}/admin/schema`, { headers: { authorization: `Bearer ${ADMIN}` } });
    const body = await resp.json();
    out.schema = {
      status: resp.status,
      registryMigrationAt: body.registry?.last_migration_at ?? null,
      registryMigrationVersion: body.registry?.migration_version ?? null,
      keysMigrationAt: body.keys?.last_migration_at ?? null,
      keysMigrationVersion: body.keys?.migration_version ?? null,
      keysCompatible: body.keys?.compatible,
      keysSeesExpiry: body.keys?.gateway_sees?.expires_at ?? null,
      writeAllowed: body.write_allowed,
    };
  }
} finally {
  for (const child of children) child.kill("SIGTERM");
  try {
    execFileSync("rm", ["-rf", WORK]);
    out.cleaned = true;
  } catch {
    out.cleaned = false;
  }
}

const looksLikeTime = (value) => typeof value === "string" && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(value);
const checks = {
  previewWritesNothing:
    out.preview?.code === 0 &&
    out.preview?.mode === "plan" &&
    out.preview?.pendingKeys === 14 &&
    out.preview?.appliedKeys === 0 &&
    out.preview?.hasBackup === false &&
    out.preview?.bytesUnchanged === true &&
    out.preview?.noMigrationTable === true &&
    out.preview?.noBackupDir === true,
  threeStoresCompletedInOneRun:
    out.apply?.code === 0 &&
    out.apply?.ok === true &&
    // 期望步数取预览报告的 pending（当前登记库 13 / 身份库 14 / 用量库 9，含 #279 的用量事件尝试与熔断探测列），
    // 避免迁移数量前进时硬编码漂移；仍逐库核对从 0 开始、实际应用数等于预览待执行数且三库各有备份。
    [["registry"], ["keys"], ["usage"]].every(([name]) => {
      const expected = out.preview?.pending?.[name];
      const applied = out.apply?.[name];
      return Number.isInteger(expected) && expected > 0 &&
        applied?.before === 0 && applied?.after === expected && applied?.applied === expected;
    }) &&
    out.apply?.backupsExist === true,
  bothPathsProduceTheSameShape: out.shapes?.keysEqual === true && out.shapes?.registryEqual === true && out.shapes?.usageHasEvents === true && out.shapes?.usageHasDaily === true && out.shapes?.usageHasMeta === true,
  rerunIsANoop: out.rerun?.code === 0 && out.rerun?.ok === true && out.rerun?.allNoop === true && out.rerun?.noNewBackups === true,
  migrationTimeReachesSchemaReport:
    out.gatewayUp === true &&
    out.schema?.status === 200 &&
    looksLikeTime(out.schema?.keysMigrationAt) &&
    out.schema?.registryMigrationVersion === out.preview?.pending?.registry &&
    out.schema?.keysMigrationVersion === out.preview?.pending?.keys &&
    out.schema?.keysCompatible === true &&
    out.schema?.writeAllowed === true,
};
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
out.ok = failed.length === 0;
console.log(JSON.stringify({ ok: out.ok, failed, out }, null, 2));
process.exit(out.ok ? 0 : 1);
