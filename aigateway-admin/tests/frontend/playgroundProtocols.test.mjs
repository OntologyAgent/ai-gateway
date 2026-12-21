import test from "node:test";
import assert from "node:assert/strict";
import {
  PLAYGROUND_PROTOCOLS,
  buildClientSnippets,
  describeFetchError,
  describeHttpError,
  extractServerMessage,
  getPlaygroundProtocol,
  isTokenLimitStopReason,
  parseModelsResponse,
} from "../../src/lib/playgroundProtocols.ts";

const baseInput = {
  gatewayUrl: "http://127.0.0.1:8080/",
  apiKey: "sk-test",
  model: "deepseek-v4",
  prompt: "你好",
  stream: true,
  maxTokens: 512,
  thinking: "default",
};

function collect(parser, chunks) {
  const events = [];
  for (const chunk of chunks) events.push(...parser.push(chunk));
  events.push(...parser.finish());
  return events;
}

test("协议注册表：三种协议各自路径与请求构造", () => {
  assert.deepEqual(
    PLAYGROUND_PROTOCOLS.map((p) => [p.id, p.path]),
    [
      ["anthropic_messages", "/v1/messages"],
      ["openai_chat", "/v1/chat/completions"],
      ["openai_responses", "/v1/responses"],
    ],
  );

  const anthropic = getPlaygroundProtocol("anthropic_messages").buildRequest({
    ...baseInput,
    temperature: 0.2,
  });
  assert.equal(anthropic.url, "http://127.0.0.1:8080/v1/messages");
  assert.equal(anthropic.headers["x-api-key"], "sk-test");
  assert.equal(anthropic.headers["anthropic-version"], "2023-06-01");
  assert.deepEqual(anthropic.body, {
    model: "deepseek-v4",
    max_tokens: 512,
    messages: [{ role: "user", content: "你好" }],
    stream: true,
    temperature: 0.2,
  });

  const chat = getPlaygroundProtocol("openai_chat").buildRequest({ ...baseInput, temperature: null });
  assert.equal(chat.url, "http://127.0.0.1:8080/v1/chat/completions");
  assert.equal(chat.headers.authorization, "Bearer sk-test");
  assert.equal("temperature" in chat.body, false);
  assert.equal(chat.body.max_tokens, 512);
  assert.deepEqual(chat.body.messages, [{ role: "user", content: "你好" }]);

  const responses = getPlaygroundProtocol("openai_responses").buildRequest({ ...baseInput, stream: false });
  assert.equal(responses.url, "http://127.0.0.1:8080/v1/responses");
  assert.equal(responses.headers.authorization, "Bearer sk-test");
  assert.deepEqual(responses.body, {
    model: "deepseek-v4",
    input: "你好",
    max_output_tokens: 512,
    stream: false,
  });
});

test("多轮上下文：三种协议都把历史消息排在本轮提示词之前", () => {
  const history = [
    { role: "user", content: "第一问" },
    { role: "assistant", content: "第一答" },
  ];
  const anthropic = getPlaygroundProtocol("anthropic_messages").buildRequest({ ...baseInput, history });
  assert.deepEqual(anthropic.body.messages, [
    { role: "user", content: "第一问" },
    { role: "assistant", content: "第一答" },
    { role: "user", content: "你好" },
  ]);
  const chat = getPlaygroundProtocol("openai_chat").buildRequest({ ...baseInput, history });
  assert.deepEqual(chat.body.messages, [
    { role: "user", content: "第一问" },
    { role: "assistant", content: "第一答" },
    { role: "user", content: "你好" },
  ]);
  const responses = getPlaygroundProtocol("openai_responses").buildRequest({ ...baseInput, history });
  assert.deepEqual(responses.body.input, [
    { role: "user", content: "第一问" },
    { role: "assistant", content: "第一答" },
    { role: "user", content: "你好" },
  ]);

  const snippets = buildClientSnippets("openai_chat", {
    gatewayUrl: baseInput.gatewayUrl,
    model: baseInput.model,
    prompt: "继续",
    history,
    maxTokens: baseInput.maxTokens,
    thinking: baseInput.thinking,
  });
  assert.ok(snippets.curl.includes("第一问"));
  assert.ok(snippets.curl.includes("继续"));
});

test("Anthropic 流式：SSE 跨 chunk 分帧、文本/思考/用量/结束", () => {
  const parser = getPlaygroundProtocol("anthropic_messages").createStreamParser();
  const text = [
    "event: message_start\n",
    'data: {"type":"message_start","message":{"usage":{"input_tokens":12,"output_tokens":0}}}\n\n',
    'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"先想"}}\n\n',
    'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"你"}}\n\n',
    'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"好"}}\n\n',
    'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":3}}\n\n',
    'event: message_stop\ndata: {"type":"message_stop"}\n\n',
  ].join("");
  // 故意在每一小段处切 chunk，覆盖一行、事件名、JSON、CRLF 被切开的情况
  const chunks = [];
  for (let i = 0; i < text.length; i += 7) chunks.push(text.slice(i, i + 7));
  const events = collect(parser, chunks);
  assert.deepEqual(events, [
    { type: "usage", inputTokens: 12, outputTokens: 0 },
    { type: "reasoning", delta: "先想" },
    { type: "text", delta: "你" },
    { type: "text", delta: "好" },
    { type: "usage", outputTokens: 3 },
    { type: "done" },
  ]);
});

test("Anthropic 流式：error 事件转成错误消息，终止后忽略后续", () => {
  const parser = getPlaygroundProtocol("anthropic_messages").createStreamParser();
  const events = collect(parser, [
    'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"上游过载"}}\n\n',
    'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"晚到"}}\n\n',
  ]);
  assert.deepEqual(events, [{ type: "error", message: "上游过载" }]);
});

test("OpenAI Chat 流式：content / reasoning_content / usage / [DONE] 与错误帧", () => {
  const parser = getPlaygroundProtocol("openai_chat").createStreamParser();
  const events = collect(parser, [
    'data: {"choices":[{"delta":{"reasoning_content":"思考"}}]}\n\n',
    'data: {"choices":[{"delta":{"content":"你"}}]}\n\n',
    'data: {"choices":[{"delta":{"content":"好"}}]}\n\n',
    'data: {"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":2}}\n\n',
    "data: [DONE]\n\n",
  ]);
  assert.deepEqual(events, [
    { type: "reasoning", delta: "思考" },
    { type: "text", delta: "你" },
    { type: "text", delta: "好" },
    { type: "usage", inputTokens: 8, outputTokens: 2 },
    { type: "done" },
  ]);

  const errorParser = getPlaygroundProtocol("openai_chat").createStreamParser();
  assert.deepEqual(
    collect(errorParser, ['data: {"error":{"message":"配额不足"}}\n\n']),
    [{ type: "error", message: "配额不足" }],
  );
});

test("OpenAI Responses 流式：output_text / reasoning_summary / completed / failed", () => {
  const parser = getPlaygroundProtocol("openai_responses").createStreamParser();
  const events = collect(parser, [
    'event: response.reasoning_summary_text.delta\ndata: {"delta":"概括"}\n\n',
    'event: response.output_text.delta\ndata: {"delta":"答案"}\n\n',
    'event: response.completed\ndata: {"response":{"usage":{"input_tokens":5,"output_tokens":7}}}\n\n',
    "data: [DONE]\n\n",
  ]);
  assert.deepEqual(events, [
    { type: "reasoning", delta: "概括" },
    { type: "text", delta: "答案" },
    { type: "usage", inputTokens: 5, outputTokens: 7 },
    { type: "done" },
  ]);

  const failed = getPlaygroundProtocol("openai_responses").createStreamParser();
  assert.deepEqual(
    collect(failed, [
      'event: response.failed\ndata: {"response":{"error":{"message":"模型不可用"}}}\n\n',
    ]),
    [{ type: "error", message: "模型不可用" }],
  );

  // 网关转换链实际输出的事件名不带 response. 前缀
  const gatewayStyle = getPlaygroundProtocol("openai_responses").createStreamParser();
  assert.deepEqual(
    collect(gatewayStyle, [
      'event: output_text.delta\ndata: {"type":"output_text.delta","delta":"网关"}\n\n',
      'event: response.completed\ndata: {"type":"response.completed","response":{"usage":{"input_tokens":2,"output_tokens":3}}}\n\n',
      "data: [DONE]\n\n",
    ]),
    [
      { type: "text", delta: "网关" },
      { type: "usage", inputTokens: 2, outputTokens: 3 },
      { type: "done" },
    ],
  );
});

test("非流式解析：三种协议的文本、思考与用量", () => {
  assert.deepEqual(
    getPlaygroundProtocol("anthropic_messages").parseReply({
      content: [
        { type: "thinking", thinking: "想" },
        { type: "text", text: "你好" },
      ],
      usage: { input_tokens: 3, output_tokens: 4 },
    }),
    { text: "你好", reasoning: "想", inputTokens: 3, outputTokens: 4, stopReason: null },
  );
  assert.deepEqual(
    getPlaygroundProtocol("openai_chat").parseReply({
      choices: [{ message: { content: "回答", reasoning_content: "推理" } }],
      usage: { prompt_tokens: 1, completion_tokens: 2 },
    }),
    { text: "回答", reasoning: "推理", inputTokens: 1, outputTokens: 2, stopReason: null },
  );
  assert.deepEqual(
    getPlaygroundProtocol("openai_responses").parseReply({
      output_text: "直接文本",
      usage: { input_tokens: 6, output_tokens: 8 },
    }),
    { text: "直接文本", reasoning: "", inputTokens: 6, outputTokens: 8, stopReason: null },
  );
  assert.deepEqual(
    getPlaygroundProtocol("openai_responses").parseReply({
      output: [
        { type: "reasoning", summary: [{ text: "摘要" }] },
        { type: "message", content: [{ type: "output_text", text: "正文" }] },
      ],
    }),
    { text: "正文", reasoning: "摘要", inputTokens: null, outputTokens: null, stopReason: null },
  );
  assert.throws(
    () => getPlaygroundProtocol("openai_chat").parseReply({ error: { message: "坏了" } }),
    /坏了/,
  );
});

test("思考深度：三种协议各自映射开关与 effort 字段，default 不发控制字段", () => {
  const anthropic = getPlaygroundProtocol("anthropic_messages");
  assert.deepEqual(anthropic.buildRequest({ ...baseInput, thinking: "max" }).body.thinking, { type: "enabled" });
  assert.deepEqual(anthropic.buildRequest({ ...baseInput, thinking: "max" }).body.output_config, { effort: "max" });
  assert.deepEqual(anthropic.buildRequest({ ...baseInput, thinking: "off" }).body.thinking, { type: "disabled" });
  assert.equal("output_config" in anthropic.buildRequest({ ...baseInput, thinking: "off" }).body, false);
  assert.equal("thinking" in anthropic.buildRequest({ ...baseInput, thinking: "default" }).body, false);

  const chat = getPlaygroundProtocol("openai_chat");
  const chatHigh = chat.buildRequest({ ...baseInput, thinking: "high" });
  assert.deepEqual(chatHigh.body.thinking, { type: "enabled" });
  assert.equal(chatHigh.body.reasoning_effort, "high");
  assert.deepEqual(chatHigh.body.stream_options, { include_usage: true });
  assert.deepEqual(chat.buildRequest({ ...baseInput, thinking: "off" }).body.thinking, { type: "disabled" });
  assert.equal("reasoning_effort" in chat.buildRequest({ ...baseInput, thinking: "off" }).body, false);

  const responses = getPlaygroundProtocol("openai_responses");
  assert.deepEqual(responses.buildRequest({ ...baseInput, thinking: "low" }).body.reasoning, { effort: "low" });
  assert.deepEqual(responses.buildRequest({ ...baseInput, thinking: "off" }).body.reasoning, { effort: "none" });
  assert.equal("reasoning" in responses.buildRequest({ ...baseInput, thinking: "default" }).body, false);
});

test("停止原因：截断识别与流式 stop 事件", () => {
  assert.equal(isTokenLimitStopReason("max_tokens"), true);
  assert.equal(isTokenLimitStopReason("length"), true);
  assert.equal(isTokenLimitStopReason("max_output_tokens"), true);
  assert.equal(isTokenLimitStopReason("incomplete"), true);
  assert.equal(isTokenLimitStopReason("end_turn"), false);
  assert.equal(isTokenLimitStopReason("stop"), false);
  assert.equal(isTokenLimitStopReason(null), false);

  const anthropic = collect(getPlaygroundProtocol("anthropic_messages").createStreamParser(), [
    'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"max_tokens"},"usage":{"output_tokens":512}}\n\n',
    'event: message_stop\ndata: {"type":"message_stop"}\n\n',
  ]);
  assert.deepEqual(anthropic, [
    { type: "usage", outputTokens: 512 },
    { type: "stop", reason: "max_tokens" },
    { type: "done" },
  ]);

  const chat = collect(getPlaygroundProtocol("openai_chat").createStreamParser(), [
    'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n',
    "data: [DONE]\n\n",
  ]);
  assert.deepEqual(chat, [{ type: "stop", reason: "length" }, { type: "done" }]);

  const responses = collect(getPlaygroundProtocol("openai_responses").createStreamParser(), [
    'event: response.incomplete\ndata: {"response":{"status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},"usage":{"input_tokens":2,"output_tokens":64}}}\n\n',
    "data: [DONE]\n\n",
  ]);
  assert.deepEqual(responses, [
    { type: "usage", inputTokens: 2, outputTokens: 64 },
    { type: "stop", reason: "max_output_tokens" },
    { type: "done" },
  ]);
  assert.equal(
    getPlaygroundProtocol("openai_chat").parseReply({
      choices: [{ message: { content: "" }, finish_reason: "length" }],
    }).stopReason,
    "length",
  );
});

test("Responses 流式：上游只在 completed 给完整 output 时兜底补文本", () => {
  const parser = getPlaygroundProtocol("openai_responses").createStreamParser();
  assert.deepEqual(
    collect(parser, [
      'event: response.completed\ndata: {"response":{"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"兜底正文"}]}],"usage":{"input_tokens":4,"output_tokens":6}}}\n\n',
      "data: [DONE]\n\n",
    ]),
    [
      { type: "text", delta: "兜底正文" },
      { type: "usage", inputTokens: 4, outputTokens: 6 },
      { type: "done" },
    ],
  );
});

test("错误文案：HTTP 状态 + 服务端消息，网络失败提示排查 CORS", () => {
  assert.equal(
    extractServerMessage('{"error":{"message":"invalid api key"}}'),
    "invalid api key",
  );
  assert.equal(extractServerMessage('{"detail":"参数缺失"}'), "参数缺失");
  assert.equal(extractServerMessage("<html>502</html>"), null);
  assert.equal(extractServerMessage(""), null);
  assert.equal(describeHttpError(401, '{"error":{"message":"invalid key"}}'), "HTTP 401：invalid key");
  assert.equal(describeHttpError(401, ""), "HTTP 401：密钥无效、已禁用或已过期");
  assert.equal(describeHttpError(502, ""), "HTTP 502：网关或上游出错");
  assert.equal(describeHttpError(429, '{"error":"rate limit"}'), "HTTP 429：rate limit");
  assert.match(describeFetchError(new TypeError("Failed to fetch"), "http://gw:8080/"), /CORS/);
  assert.match(describeFetchError(new TypeError("Failed to fetch"), "http://gw:8080/"), /http:\/\/gw:8080/);
  const aborted = new Error("aborted");
  aborted.name = "AbortError";
  assert.equal(describeFetchError(aborted, "http://gw:8080"), "已取消");
});

test("模型列表解析：去重、过滤、label 拼接", () => {
  assert.deepEqual(
    parseModelsResponse({
      data: [
        { id: "m2", display_name: "模型二" },
        { id: "m1" },
        { id: "m2", display_name: "重复" },
        { id: "" },
        "junk",
      ],
    }),
    [
      { id: "m2", label: "m2 · 模型二" },
      { id: "m1", label: "m1" },
    ],
  );
  assert.deepEqual(parseModelsResponse(null), []);
  assert.deepEqual(parseModelsResponse({ data: "nope" }), []);
});

test("客户端片段：curl 与 env 用密钥占位符，不嵌入真实密钥", () => {
  const { curl, env } = buildClientSnippets("anthropic_messages", {
    gatewayUrl: "http://127.0.0.1:8080/",
    model: "deepseek-v4",
    prompt: "你好",
    maxTokens: 256,
    thinking: "default",
  });
  assert.match(curl, /curl -sS -N -X POST 'http:\/\/127\.0\.0\.1:8080\/v1\/messages'/);
  assert.match(curl, /-H "x-api-key: \$GATEWAY_KEY"/);
  assert.match(curl, /-H 'anthropic-version: 2023-06-01'/);
  assert.match(curl, /"stream":true/);
  assert.doesNotMatch(curl, /sk-你的虚拟密钥/);
  assert.match(env, /export GATEWAY_URL='http:\/\/127\.0\.0\.1:8080'/);
  assert.match(env, /export GATEWAY_KEY=/);
  assert.match(env, /export MODEL='deepseek-v4'/);

  const chat = buildClientSnippets("openai_chat", {
    gatewayUrl: "http://127.0.0.1:8080",
    model: "m",
    prompt: "p",
    maxTokens: 64,
    thinking: "high",
  });
  assert.match(chat.curl, /-H "authorization: Bearer \$GATEWAY_KEY"/);
  assert.match(chat.curl, /'http:\/\/127\.0\.0\.1:8080\/v1\/chat\/completions'/);
});
