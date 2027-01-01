import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #144：按归属类型管理密钥、查看详情并签发服务账号密钥（前端纯函数与源码接线）。
// 测试方案：docs/test/144-按归属类型管理密钥.md；设计：docs/design/144-按归属类型管理密钥.md。
// 契约（由设计语义确定，开发按此实现）：
// - keysQueryString 透传 type/service_account/user/team/org/project/agent，空值不带参数；
// - fetchKeys / fetchKeyDetail 解析响应 error 与 detail，抛出的 Error 带 `code`（错误码）与可读 `message`：
//   invalid_parameters 的 message 为服务端中文 detail；key_not_found 的 code 为 "key_not_found"；
// - Keys.tsx 增 Agent 筛选输入、错误态显示中文原因不渲染空列表；KeyDetail.tsx 显示服务账号（无持有人）并把
//   key_not_found 显示为「未找到该密钥，或当前账号无权查看」。
const keys = await import("../../src/lib/keys.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function responseLike(status, body) {
  return {
    status,
    ok: status >= 200 && status < 300,
    json: async () => body,
  };
}

function withFetch(handler, fn) {
  const original = globalThis.fetch;
  globalThis.fetch = handler;
  return Promise.resolve()
    .then(fn)
    .finally(() => {
      globalThis.fetch = original;
    });
}

test("AC-1 归属筛选查询串：四类归属与全部归属对象组合、清空恢复全量、非法枚举透传不给空列表", () => {
  assert.equal(keys.keysQueryString({}), "");
  assert.equal(
    keys.keysQueryString({
      user: "",
      team: "",
      org: "",
      project: "",
      agent: "",
      type: undefined,
      service_account: undefined,
    }),
    "",
    "清空全部条件不得带任何参数"
  );
  assert.equal(keys.keysQueryString({ type: "agent" }), "?type=agent");
  assert.equal(keys.keysQueryString({ agent: "ag-a" }), "?agent=ag-a");
  assert.equal(keys.keysQueryString({ service_account: true }), "?service_account=true");
  assert.equal(keys.keysQueryString({ service_account: false }), "?service_account=false");

  const combined = new URLSearchParams(
    keys.keysQueryString({
      type: "team_member",
      user: "sub-a",
      team: "tm-a",
      org: "org-a",
      project: "p-a",
      agent: "ag-a",
      service_account: true,
    }).slice(1)
  );
  assert.equal(combined.get("type"), "team_member");
  assert.equal(combined.get("user"), "sub-a");
  assert.equal(combined.get("team"), "tm-a");
  assert.equal(combined.get("org"), "org-a");
  assert.equal(combined.get("project"), "p-a");
  assert.equal(combined.get("agent"), "ag-a");
  assert.equal(combined.get("service_account"), "true");

  // 非法枚举由服务端 422 可读拒绝，前端不得悄悄丢掉参数变成空列表
  assert.equal(keys.keysQueryString({ type: "bogus" }), "?type=bogus");

  // 归属分类单一函数：服务账号 → Agent → 纯团队 → 团队成员 → 个人
  assert.equal(
    keys.keyTypeOf({ is_service_account: true, agent_id: "a", team_id: "t", user_id: null }),
    "service_account"
  );
  assert.equal(keys.keyTypeOf({ is_service_account: false, agent_id: "a", team_id: null, user_id: null }), "agent");
  assert.equal(keys.keyTypeOf({ is_service_account: false, agent_id: null, team_id: "t", user_id: null }), "team");
  assert.equal(keys.keyTypeOf({ is_service_account: false, agent_id: null, team_id: "t", user_id: "u" }), "team_member");
  assert.equal(keys.keyTypeOf({ is_service_account: false, agent_id: null, team_id: null, user_id: "u" }), "personal");
});

test("AC-1/AC-2 页面错误解析：fetchKeys/fetchKeyDetail 带错误码与可读详情，不把原始码当结果展示", async () => {
  const invalidDetail = "type 只能是 personal / team_member / team / service_account / agent";
  await withFetch(
    async () => responseLike(422, { error: "invalid_parameters", detail: invalidDetail }),
    async () => {
      await assert.rejects(
        keys.fetchKeys({ type: "bogus" }),
        (error) => {
          assert.equal(error.code, "invalid_parameters", "错误必须携带服务端错误码");
          assert.equal(error.message, invalidDetail, "invalid_parameters 必须给出服务端可读中文 detail");
          return true;
        }
      );
    }
  );

  await withFetch(
    async () => responseLike(503, { error: "keys_store_not_configured" }),
    async () => {
      await assert.rejects(
        keys.fetchKeys({}),
        (error) => {
          assert.equal(error.code, "keys_store_not_configured");
          assert.ok(error.message && error.message.length > 0, "错误要带可读原因");
          return true;
        }
      );
    }
  );

  await withFetch(
    async () => responseLike(404, { error: "key_not_found" }),
    async () => {
      await assert.rejects(
        keys.fetchKeyDetail("no-such-key"),
        (error) => {
          assert.equal(error.code, "key_not_found", "详情不存在/跨范围错误码保持 key_not_found");
          assert.ok(typeof error.message === "string" && error.message.length > 0);
          return true;
        }
      );
    }
  );

  // 页面接线：Keys.tsx 读可读错误（invalid_parameters 用服务端 detail，身份库错误沿用 STORE_ERRORS），
  // 错误态不落入空列表分支；Agent 筛选输入框接入既有 filter.agent。
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /const \[filterAgent, setFilterAgent\] = useState\(""\)/, "列表页缺少 Agent 编号筛选状态");
  assert.match(
    keysPage,
    /agent:\s*filterAgent\.trim\(\)\s*\|\|\s*undefined/,
    "筛选项必须把 Agent 输入接入 KeyFilter.agent"
  );
  assert.match(keysPage, /placeholder="Agent id"/, "列表筛选缺少 Agent id 输入框");
  assert.match(
    keysPage,
    /\[filterType,[^\]]*filterAgent[^\]]*\]/,
    "filter useMemo 依赖项必须包含 filterAgent（输入即按新条件请求）"
  );
  assert.match(
    keysPage,
    /filterType\s*\|\|\s*filterUser\s*\|\|\s*filterTeam\s*\|\|\s*filterOrg\s*\|\|\s*filterProject\s*\|\|\s*filterAgent\s*\|\|\s*filterServiceAccount/,
    "空态判断必须包含 Agent 条件，清空任一条件恢复可见范围全量"
  );
  assert.match(keysPage, /STORE_ERRORS/, "身份库配置/不可读沿用 STORE_ERRORS 可读映射");
  assert.match(
    keysPage,
    /(invalid_parameters|\.detail|error\.code|e\.code)/,
    "筛选非法错误必须解析可读 detail 或错误码映射，不能只显示原始码"
  );
  assert.match(
    keysPage,
    /\) : error \? \(?\s*<TableState\s+kind="error"[\s\S]{0,600}?\) : rows\.length === 0 \?/,
    "错误态必须在空列表之前渲染 TableState kind=error，不渲染空列表"
  );
  assert.doesNotMatch(
    keysPage,
    /description=\{storeError \? storeError\[1\] : error\}/,
    "错误态不得直接把原始错误码当描述文本展示"
  );
});

test("AC-2 密钥详情：服务账号（无持有人）标识与不存在/跨范围可读未找到提示", () => {
  const detail = readSource("pages/KeyDetail.tsx");
  assert.match(
    detail,
    /key\.is_service_account[\s\S]{0,500}?服务账号（无持有人）|服务账号（无持有人）[\s\S]{0,500}?key\.is_service_account/,
    "详情页必须对服务账号密钥显示「服务账号（无持有人）」"
  );
  assert.match(
    detail,
    /key_not_found[\s\S]{0,400}?未找到该密钥，或当前账号无权查看|未找到该密钥，或当前账号无权查看[\s\S]{0,400}?key_not_found/,
    "详情 404 key_not_found 必须映射为未找到/无权查看的可读提示"
  );
  assert.match(detail, /<TableState\s+kind="error"/, "详情读取失败必须用错误态，不泄露存在性");
  assert.match(detail, /const canWrite = can\("key\.write"\)/, "详情页写入口按 key.write 判定");
  assert.match(
    detail,
    /canWrite \? \([\s\S]{0,500}?编辑密钥[\s\S]{0,500}?封禁[\s\S]{0,500}?吊销[\s\S]{0,500}?删除/,
    "编辑/封禁/吊销/删除写入口必须整体按 key.write 显示，无写权限不显示"
  );
});

test("AC-3 归属不可原地修改：页面说明、编辑表单不含归属字段、对话无归属修改表单", () => {
  const editSheet = readSource("components/app/KeyEditSheet.tsx");
  assert.match(editSheet, /归属不可原地修改，要换归属或组织只能轮换重签/, "编辑抽屉必须给出归属不可原地修改说明");
  assert.doesNotMatch(editSheet, /op:\s*"key\.(set_owner|update_ownership|set_team|move)"/, "编辑抽屉不得产出修改归属的操作");
  assert.doesNotMatch(editSheet, /id="key-edit-(user|team|org|project|agent)"/, "编辑抽屉不得提供归属字段输入");

  const formSheet = readSource("components/app/KeyFormSheet.tsx");
  assert.match(formSheet, /归属签发后不可原地修改，要换归属需轮换重签/, "签发表单必须说明签发后不可原地修改归属");

  const chatFormOps = readSource("lib/chatFormOps.ts");
  assert.doesNotMatch(
    chatFormOps,
    /key_set_(owner|team|organization|org|project|agent)|key_update_owner|key\.set_owner|key\.update_ownership|key\.move/,
    "对话表单不得提供修改已签发密钥归属的操作"
  );

  // A2UI 归属类型与对象列由服务端下发，前端按 columns 动态渲染且不写死旧「主体/组织」两列
  const a2uiSurface = readSource("components/app/a2ui/A2uiSurface.tsx");
  assert.match(a2uiSurface, /item\.columns/, "A2UI 表格列必须来自服务端下发的 columns");
  assert.doesNotMatch(a2uiSurface, /\["密钥",\s*"主体",\s*"组织"/, "前端不得写死旧列表列头");
});

test("AC-4 服务账号专用入口、无用户字段、独立团队补选组织、无持有人说明与无写权限无入口", () => {
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /const canWrite = can\("key\.write"\)/);
  assert.match(
    keysPage,
    /canWrite \? \([\s\S]{0,600}?签发服务账号[\s\S]{0,400}?签发 Key/,
    "「签发服务账号」与「签发 Key」入口必须整体按 key.write 显示"
  );
  assert.match(keysPage, /setFormGrant\("service_account"\)/, "「签发服务账号」入口必须预选服务账号归属");

  const formSheet = readSource("components/app/KeyFormSheet.tsx");
  assert.match(
    formSheet,
    /\{grantType === "personal" \|\| grantType === "team_member" \?[\s\S]{0,200}?id="key-user"/,
    "用户字段只在个人/团队成员形态渲染，服务账号不渲染用户字段"
  );
  assert.match(formSheet, /服务账号必须选一个团队/, "服务账号缺团队必须校验拒绝");
  assert.match(formSheet, /独立团队要先给密钥选一个所属组织/, "独立团队服务账号必须补选组织");
  assert.match(formSheet, /服务账号（无持有人）/, "服务账号形态必须显示无持有人说明");
  assert.match(formSheet, /不继承任何人的角色与预算/, "服务账号说明必须写清不继承人事角色与预算");
  assert.match(
    formSheet,
    /grantType === "service_account" \?[\s\S]{0,400}?服务账号（无持有人）/,
    "无持有人说明必须绑定在服务账号形态"
  );

  const projectDetail = readSource("pages/ProjectDetail.tsx");
  assert.match(projectDetail, /canKeyWrite && project\.team_id/, "项目详情项目密钥入口按 key.write 与团队条件显示");
  assert.match(projectDetail, /initialGrantType="service_account"/, "项目密钥入口预选服务账号");
  assert.match(projectDetail, /fixedTeamId=\{project\.team_id \?\? undefined\}/, "项目密钥入口固定团队");
  assert.match(projectDetail, /fixedProjectId=\{project\.id\}/, "项目密钥入口固定项目");
});
