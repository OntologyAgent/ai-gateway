import { createServer } from "node:http";

// 与 gateway/src/admin.rs 的真实响应形状一致
let loadedHash = "sha256:9f2c";
let dbHash = "sha256:9f2c";
let endpointCount = 7;
let dbEndpointCount = 7;
let loadedAt = new Date(Date.now() - 3600e3).toISOString();
let changedCategories = [];

const snapshot = () => ({
  registry_loaded: true,
  endpoint_count: endpointCount,
  content_hash: loadedHash,
  loaded_at: loadedAt,
  db_sampled_at: new Date().toISOString(),
  db_endpoint_count: dbEndpointCount,
  db_content_hash: dbHash,
  in_sync: loadedHash === dbHash,
  changed_categories: loadedHash === dbHash ? [] : changedCategories,
  db_error: null,
});

const send = (res, code, body) => {
  res.writeHead(code, { "Content-Type": "application/json", "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET,POST,OPTIONS" });
  res.end(JSON.stringify(body));
};

const TOKEN = process.env.MOCK_ADMIN_TOKEN ?? "dev-token";

createServer((req, res) => {
  if (req.method === "OPTIONS") return send(res, 204, {});
  if (req.url.startsWith("/admin") && req.headers.authorization !== `Bearer ${TOKEN}`) {
    return send(res, 401, { type: "error", error: { type: "authentication_error", message: "invalid admin token" } });
  }
  if (req.url === "/admin/snapshot" && req.method === "GET") return send(res, 200, snapshot());
  if (req.url === "/admin/reload" && req.method === "POST") {
    loadedHash = dbHash;
    endpointCount = dbEndpointCount;
    changedCategories = [];
    loadedAt = new Date().toISOString();
    return send(res, 200, snapshot());
  }
  // 模拟「库里改了但网关没加载」：加一个端点的演示接口
  if (req.url === "/mock/add-endpoint" && req.method === "POST") {
    dbEndpointCount += 1;
    dbHash = "sha256:" + Math.random().toString(16).slice(2, 6);
    changedCategories = ["endpoints"];
    return send(res, 200, snapshot());
  }
  return send(res, 404, { error: "not_found" });
}).listen(8787, () => console.log("mock gateway on http://127.0.0.1:8787"));
