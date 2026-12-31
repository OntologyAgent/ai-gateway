import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const { probeEndpoint, probeVerdict, probeTimingText } = await import("../../src/lib/endpoints.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const readSource = (...parts) => readFileSync(join(sourceRoot, ...parts), "utf8");

function between(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, "找不到片段起点：" + startMarker);
  const end = source.indexOf(endMarker, start);
  assert.ok(end > start, "找不到片段终点：" + endMarker);
  return source.slice(start, end);
}

function probeResult(overrides = {}) {
  return {
    endpoint_id: "e1",
    reachable: true,
    status: 200,
    elapsed_ms: 12,
    error: null,
    probed_at: "2026-12-31T00:00:00Z",
    ...overrides,
  };
}

const originalFetch = globalThis.fetch;
const originalWindow = globalThis.window;

async function withFetch(handler, run) {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    calls.push({ url: String(url), options });
    return handler(String(url), options);
  };
  try {
    await run(calls);
  } finally {
    globalThis.fetch = originalFetch;
  }
}

test("AC-1 probeVerdict 2xx 可达并给出状态与耗时（流式带速度项）", () => {
  const plain = probeVerdict(probeResult({ status: 200, elapsed_ms: 120 }));
  assert.equal(plain.tone, "ok");
  assert.equal(plain.text, "可达 · HTTP 200 · 120 ms");

  const streaming = probeVerdict(
    probeResult({ status: 200, elapsed_ms: 900, ttft_ms: 200, total_ms: 900, output_tokens: 120, tps: 171.4 })
  );
  assert.equal(streaming.tone, "ok");
  assert.match(streaming.text, /^可达 · HTTP 200 · /);
  assert.match(streaming.text, /首字 200 ms/);
  assert.match(streaming.text, /总 900 ms/);
  assert.match(streaming.text, /120 token/);
  assert.match(streaming.text, /171\.4 tok\/s/);
  assert.equal(probeTimingText(probeResult({ elapsed_ms: 1500 })), "1500 ms");
  assert.equal(probeTimingText(probeResult({ elapsed_ms: 1500, total_ms: 2500 })), "总 2.5 s");
});

test("AC-1 探测不可达按错误类别给出可读结论，不显示为正常", () => {
  const labels = {
    connect: "连不上（地址不可达或被拒绝）",
    timeout: "超时",
    request: "请求发不出去",
    body: "响应读不回来",
    decode: "响应解析失败",
    redirect: "被重定向（网关不跟随）",
  };
  for (const [error, label] of Object.entries(labels)) {
    const verdict = probeVerdict(probeResult({ reachable: false, status: null, error, elapsed_ms: 5000 }));
    assert.equal(verdict.tone, "bad", error);
    assert.equal(verdict.text, `不可达 · ${label} · 5000 ms`);
    assert.doesNotMatch(verdict.text, /^可达/);
  }
  const unknown = probeVerdict(probeResult({ reachable: false, status: null, error: "other" }));
  assert.equal(unknown.tone, "bad");
  assert.match(unknown.text, /^不可达 · 未知错误 · /);
});

test("AC-1 非 2xx 探测明确提示不一定可用，不得显示为正常", () => {
  const credential = [401, 403];
  for (const status of credential) {
    const verdict = probeVerdict(probeResult({ status }));
    assert.equal(verdict.tone, "warn", String(status));
    assert.equal(verdict.text, `可达，但凭证被拒 · HTTP ${status} · 12 ms`);
    assert.notEqual(verdict.tone, "ok");
  }
  for (const status of [400, 422]) {
    const verdict = probeVerdict(probeResult({ status }));
    assert.equal(verdict.tone, "warn", String(status));
    assert.equal(verdict.text, `可达，但请求被拒（模型名或参数可能不对）· HTTP ${status} · 12 ms`);
  }
  const notFound = probeVerdict(probeResult({ status: 404 }));
  assert.equal(notFound.tone, "warn");
  assert.equal(notFound.text, "可达，但地址可能不对 · HTTP 404 · 12 ms");
  for (const status of [500, 502, 503]) {
    const verdict = probeVerdict(probeResult({ status }));
    assert.equal(verdict.tone, "bad", String(status));
    assert.equal(verdict.text, `可达，但上游报错 · HTTP ${status} · 12 ms`);
  }
  // 3xx 同样不是 2xx：必须提示不一定可用，不能标成正常（网关不跟随重定向）。
  for (const status of [301, 302, 303, 307, 308]) {
    const verdict = probeVerdict(probeResult({ status }));
    assert.notEqual(verdict.tone, "ok", `HTTP ${status} 不是 2xx，不能标为正常`);
    assert.match(verdict.text, /可达，但|不一定可用|非 2xx/, `HTTP ${status} 必须明确提示不一定可用`);
    assert.doesNotMatch(verdict.text, /^可达 · HTTP /, `HTTP ${status} 不能显示成直接可达`);
  }
});

test("AC-1 页面探测结论以 2xx 为可用边界，不得把 3xx 当成正常", () => {
  const endpoints = readSource("lib", "endpoints.ts");
  const upstreams = readSource("pages", "Upstreams.tsx");
  assert.doesNotMatch(endpoints, /status\s*<\s*400/, "probeVerdict 不能按 status < 400 判可用，必须 2xx 才算能用");
  assert.doesNotMatch(upstreams, /status\s*<\s*400/, "模型与路由页探测结论也不能按 status < 400 判可用");
});

test("AC-1 probeEndpoint 只发一次最小探测请求并按测法带 stream 字段", async () => {
  await withFetch(
    () => new Response(JSON.stringify(probeResult()), { status: 200, headers: { "Content-Type": "application/json" } }),
    async (calls) => {
      const plain = await probeEndpoint("e-1");
      assert.equal(plain.reachable, true);
      assert.equal(plain.status, 200);
      assert.equal(calls.length, 1, "只发一次探测请求，不触发配置/熔断/用量/路由请求");
      assert.equal(calls[0].url, "/api/endpoints/e-1/probe");
      assert.equal(calls[0].options.method, "POST");
      assert.equal(calls[0].options.headers.Accept, "application/json");
      assert.equal(calls[0].options.headers["Content-Type"], "application/json");
      assert.deepEqual(JSON.parse(calls[0].options.body), { stream: false });
    }
  );

  await withFetch(
    () => new Response(JSON.stringify(probeResult()), { status: 200, headers: { "Content-Type": "application/json" } }),
    async (calls) => {
      await probeEndpoint("e-2", true);
      assert.equal(calls.length, 1);
      assert.equal(calls[0].url, "/api/endpoints/e-2/probe");
      assert.deepEqual(JSON.parse(calls[0].options.body), { stream: true });
    }
  );
});

test("AC-2 probeEndpoint 把 403/404/401/5xx 转成可读错误且不重试", async () => {
  const cases = [
    {
      status: 403,
      body: { error: "forbidden", action: "probe.run", message: "当前账号没有该操作权限。" },
      expected: "forbidden",
    },
    {
      status: 404,
      body: { error: "endpoint_not_found" },
      expected: "测不了：接入点不在网关已加载的快照里（停用，或改了还没重载）",
    },
    {
      status: 502,
      body: { error: "gateway_unreachable", detail: "ReadTimeout" },
      expected: "gateway_unreachable",
    },
    {
      status: 503,
      body: null,
      expected: "HTTP 503",
    },
  ];
  for (const item of cases) {
    await withFetch(
      () =>
        new Response(item.body === null ? "not json" : JSON.stringify(item.body), {
          status: item.status,
          headers: { "Content-Type": "application/json" },
        }),
      async (calls) => {
        await assert.rejects(() => probeEndpoint("e-1"), new RegExp(item.expected.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
        assert.equal(calls.length, 1, `HTTP ${item.status} 不应重试`);
      }
    );
  }

  const dispatched = [];
  globalThis.window = {
    dispatchEvent(event) {
      dispatched.push(event.type);
      return true;
    },
  };
  try {
    await withFetch(
      () => new Response(JSON.stringify({ error: "unauthenticated" }), { status: 401 }),
      async (calls) => {
        await assert.rejects(() => probeEndpoint("e-1"), /会话已失效/);
        assert.equal(calls.length, 1);
        assert.deepEqual(dispatched, ["agw:unauthorized"]);
      }
    );
  } finally {
    globalThis.window = originalWindow;
  }
});

test("AC-1/AC-2 页面探测接线：双入口走同一接口，失败提示可读，接入方清单/模型与路由按 canProbe 裁剪", () => {
  const providerDetail = readSource("pages", "ProviderDetail.tsx");
  const dialog = readSource("components", "app", "ProviderProbeDialog.tsx");
  const upstreams = readSource("pages", "Upstreams.tsx");
  const providers = readSource("pages", "Providers.tsx");

  // 接入方详情：单条「测试」与「测试全部线路」两个入口都走 probeEndpoint，结果用 probeVerdict 展示。
  const runProbe = between(providerDetail, "const runProbe = async", "if (loading && !provider)");
  assert.match(runProbe, /probeEndpoint\(endpoint\.id\)/, "详情页单条测试调用探测接口");
  assert.match(runProbe, /state: "failed", detail: e instanceof Error \? e\.message : "测试失败"/, "失败时展示接口错误码/原因");
  assert.doesNotMatch(runProbe, /canProbe/, "详情页按钮未按 canProbe 隐藏，点击由接口 403 拒绝，runProbe 不做前置权限短路");
  assert.match(providerDetail, /onClick=\{\(\) => void runProbe\(endpoint\)\}/, "线路行「测试」按钮接到 runProbe");
  assert.match(providerDetail, /probeVerdict\(probe\.result\)/, "详情页结论用 probeVerdict 统一口径");
  assert.match(providerDetail, /测试全部线路/, "详情页提供「测试全部线路」入口");
  assert.match(providerDetail, /ProviderProbeDialog/, "「测试全部线路」使用探测对话框");

  // 全部线路对话框：支持流式/非流式切换，逐条串行调用同一探测接口。
  assert.match(dialog, /probeEndpoint\(endpoint\.id, stream\)/, "全部线路对话框按测法调用探测接口");
  assert.match(dialog, /流式 · 200 字自我介绍/, "对话框提供流式测法");
  assert.match(dialog, /非流式 · 只看耗时/, "对话框提供非流式测法");
  assert.match(dialog, /useState\(false\)/, "默认非流式");
  assert.match(dialog, /for \(const endpoint of endpoints\)/, "逐条串行探测");
  assert.match(dialog, /probeVerdict\(row\.result\)/, "对话框结论与单条探测同口径");

  // 模型与路由页行内测试按 canProbe 隐藏；接入方清单菜单按写/探测权限显示。
  assert.match(upstreams, /\{canProbe \? \(/, "模型与路由页「测试」按钮按 canProbe 显示");
  assert.match(upstreams, /probeEndpoint\(endpoint\.id\)/, "模型与路由页单条测试调用探测接口");
  assert.match(providers, /\(canWrite \|\| canProbe\) \? <DropdownMenu>/, "接入方清单操作菜单按写/探测权限显示");
  assert.match(providers, /测试全部线路/, "接入方清单菜单提供「测试全部线路」");
});
