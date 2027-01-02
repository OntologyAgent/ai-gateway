"""议题 #549：MiniMax 接入方模板补齐国内版（测试方案 docs/test/549-MiniMax国内版模板.md）。

只提交测试与文档断言，不改实现：

- AC-1 / AC-3 模板目录：`minimax-cn` 字段与官方摘录 5 个模型、`minimax` 仅改名
  `MiniMax 国际版`、`minimax-cn` 紧邻在 `minimax` 之前；其余 13 个模板（含 `minimax-coding`）
  与基线快照（提交 5b912f32）逐项一致；管理面 `gateway_presets` 透传 `GET /admin/presets`；
  网关与管理面 README 说明 15 个模板、不支持 7 个、国内/国际域名与密钥匹配；
  模板与文档不含真实凭据。
- AC-2 获取模型：`POST /api/provider-models` 选 `minimax-cn` 时发
  `GET https://api.minimax.cn/v1/models` + `Authorization: Bearer`，解析 `data[].id`；
  上游 401 返回 `models_http_error` + `status` 且不泄露密钥哨兵；国际版模板仍指向
  `api.minimax.io`（错配对照的静态/接口侧证据）。真实国内有效 Key 实测由人工验收步骤覆盖。

测试只用哨兵与受控 HTTP Mock，不连外网、不落临时文件；不读 `.local/`、`keys/`。
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

import server.main as main
from server.system import gateway_presets, inventory_routes
from tests.backend.test_api_read import ReadRoutesTestBase

REPO_ROOT = Path(__file__).resolve().parents[3]
CATALOG_PATH = REPO_ROOT / "gateway" / "provider-presets.json"
BASELINE_PATH = REPO_ROOT / "gateway" / "tests" / "fixtures" / "presets-549-baseline.json"
GATEWAY_README = REPO_ROOT / "gateway" / "README.md"
ADMIN_README = REPO_ROOT / "aigateway-admin" / "README.md"

# 官方摘录 5 个模型（2027-01-02，设计文档「方案」与「检索证据」）。
OFFICIAL_MODELS = [
    "MiniMax-M4",
    "MiniMax-M4-Highspeed",
    "MiniMax-M3.1-Flash",
    "MiniMax-M3",
    "DeepSeek-Flash",
]
SECRET_SENTINEL = "sk-sentinel-549-minimax-cn-NOT-A-REAL-KEY-0001"
SECRET_PATTERNS = [
    r"sk-[A-Za-z0-9_-]{20,}",
    r"eyJ[A-Za-z0-9_-]{16,}\.",
    r"AKIA[0-9A-Z]{16}",
    r"Bearer\s+[A-Za-z0-9._-]{24,}",
]


def _load_catalog() -> list[dict]:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))["presets"]


def _by_id(presets: list[dict]) -> dict[str, dict]:
    return {item["preset_id"]: item for item in presets}


def _paragraphs(text: str) -> list[str]:
    return [block.strip() for block in re.split(r"\n\s*\n", text) if block.strip()]


class MiniMaxCnCatalogTests(unittest.TestCase):
    """AC-1：模板目录含国内版与国际版，字段逐项对齐设计。"""

    def test_catalog_adds_minimax_cn_adjacent_before_minimax_and_renames_international(self):
        presets = _load_catalog()
        ids = [item["preset_id"] for item in presets]
        by_id = _by_id(presets)

        baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["presets"]
        by_id = _by_id(presets)
        baseline_by_id = _by_id(baseline)

        self.assertIn("minimax-cn", by_id, "内置目录要包含 minimax-cn")
        self.assertIn("minimax", by_id, "内置目录要保留 minimax")
        self.assertEqual(
            set(ids),
            set(baseline_by_id) | {"minimax-cn"},
            "模板集合只新增 minimax-cn，不增删其他模板",
        )
        self.assertEqual(
            ids.index("minimax-cn") + 1,
            ids.index("minimax"),
            f"minimax-cn 必须紧邻在 minimax 之前：{ids}",
        )

        cn = by_id["minimax-cn"]
        self.assertEqual(cn["preset_id"], "minimax-cn")
        self.assertEqual(cn["name"], "MiniMax 国内版")
        self.assertEqual(cn["family"], "MiniMax")
        self.assertEqual(cn["category"], "official")
        self.assertEqual(cn["icon_key"], "minimax")
        self.assertEqual(cn["brand_color"], "#FF4D2A")
        self.assertEqual(cn["website"], "https://platform.minimax.cn")
        self.assertEqual(cn["api_key_url"], "https://platform.minimax.cn")
        self.assertEqual(sorted(cn["protocols"]), ["anthropic_messages", "openai_chat"])
        self.assertEqual(
            cn["base_urls"],
            {
                "openai_chat": "https://api.minimax.cn/v1",
                "anthropic_messages": "https://api.minimax.cn/anthropic",
            },
        )
        self.assertEqual(cn["models_url"], "https://api.minimax.cn/v1/models")
        self.assertEqual(cn["models_auth"], "bearer")
        self.assertEqual(cn["balance"], {"status": "unsupported", "reason": "no_public_api"})

        sources = {item["kind"]: item for item in cn["data_sources"]}
        self.assertIn("price", sources, "国内版要登记价格来源")
        self.assertIn("model", sources, "国内版要登记模型来源")
        self.assertEqual(sources["price"]["url"], "https://platform.minimax.cn/docs/pricing/overview")
        self.assertEqual(
            sources["model"]["url"],
            "https://platform.minimax.cn/docs/api-reference/text-openai-api",
        )
        for source in cn["data_sources"]:
            self.assertTrue(
                source["url"].startswith("https://platform.minimax.cn/"),
                f"国内版 data_sources 必须指向国内官方页：{source['url']}",
            )

        models = cn["default_models"]
        self.assertEqual([m["client"] for m in models], OFFICIAL_MODELS, "国内版推荐模型集合与顺序")
        for model in models:
            self.assertEqual(model["upstream"], model["client"], f"{model['client']} upstream")
        by_model = {m["client"]: m for m in models}

        m4 = by_model["MiniMax-M4"]
        self.assertEqual(m4["context_window"], 1_000_000)
        self.assertEqual(m4["max_output_tokens"], 131_072)
        self.assertEqual(m4["input_modalities"], ["text", "image"])
        self.assertEqual(m4["effort_levels"], ["low", "medium", "high", "xhigh", "max"])
        self.assertEqual(m4["effort_default"], "max")

        flash = by_model["MiniMax-M3.1-Flash"]
        self.assertEqual(flash["context_window"], 1_000_000)
        self.assertEqual(flash["max_output_tokens"], 131_072)
        self.assertEqual(flash["input_modalities"], ["text", "image"])
        self.assertNotIn("effort_levels", flash)
        self.assertNotIn("effort_default", flash)

        for name in ("MiniMax-M4-Highspeed", "MiniMax-M3", "DeepSeek-Flash"):
            self.assertEqual(
                set(by_model[name].keys()),
                {"client", "upstream"},
                f"{name} 只填 client/upstream，元数据留空",
            )

        baseline = _by_id(json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["presets"])
        intl = by_id["minimax"]
        self.assertEqual(intl["name"], "MiniMax 国际版")
        base_intl = dict(baseline["minimax"])
        self.assertEqual(base_intl.pop("name"), "MiniMax", "基线 minimax 原名为 MiniMax")
        now_intl = dict(intl)
        now_intl.pop("name")
        self.assertEqual(now_intl, base_intl, "minimax 除名称外字段必须与基线一致")
        self.assertEqual(
            [m["client"] for m in intl["default_models"]],
            ["MiniMax-M4", "MiniMax-M3.1-Flash"],
        )
        self.assertEqual(intl["models_url"], "https://api.minimax.io/v1/models")
        self.assertEqual(intl["website"], "https://platform.minimax.io")
        self.assertEqual(intl["api_key_url"], "https://platform.minimax.io")

    def test_other_templates_including_minimax_coding_match_baseline_snapshot(self):
        baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["presets"]
        current = _load_catalog()
        current_ids = [item["preset_id"] for item in current]
        baseline_ids = [item["preset_id"] for item in baseline]

        self.assertEqual(
            [pid for pid in current_ids if pid != "minimax-cn"],
            baseline_ids,
            "既有模板相对顺序必须与基线快照一致（仅新增 minimax-cn）",
        )
        self.assertEqual(
            set(current_ids) - {"minimax-cn"},
            set(baseline_ids),
            "既有模板集合不变（不增删或改名其他模板）",
        )
        current_by_id = _by_id(current)
        for base in baseline:
            pid = base["preset_id"]
            if pid == "minimax":
                continue
            self.assertEqual(
                current_by_id[pid],
                base,
                f"{pid} 内容必须与基线 5b912f32 完全一致（#549 只新增 minimax-cn、改 minimax.name）",
            )


class MiniMaxCnDocsAndFixtureTests(unittest.TestCase):
    """AC-1 / AC-3：README 口径同步与零真实凭据。"""

    def test_readmes_document_15_templates_unsupported_7_and_domain_key_matching(self):
        gateway_readme = GATEWAY_README.read_text(encoding="utf-8")
        self.assertIn("15 个内置模板", gateway_readme)
        self.assertIn("不支持 7 个", gateway_readme)
        self.assertNotIn("14 个内置模板", gateway_readme)
        self.assertNotIn("不支持 6 个", gateway_readme)

        paragraphs = _paragraphs(gateway_readme)
        self.assertTrue(
            any(
                "minimax-cn" in block and "MiniMax 国内版" in block and "no_public_api" in block
                for block in paragraphs
            ),
            "网关 README 要写清 minimax-cn（MiniMax 国内版）余额不支持原因 no_public_api",
        )
        self.assertTrue(
            any(
                "api.minimax.cn" in block
                and "api.minimax.io" in block
                and "密钥" in block
                and re.search(r"匹配|对应|一致", block)
                for block in paragraphs
            ),
            "网关 README 要说明国内/国际域名（api.minimax.cn / api.minimax.io）与密钥需匹配",
        )
        self.assertIn("api.minimax.cn", gateway_readme)
        self.assertIn("api.minimax.io", gateway_readme)

        admin_readme = ADMIN_README.read_text(encoding="utf-8")
        self.assertIn("15 个内置接入方模板", admin_readme)
        self.assertNotIn("14 个内置接入方模板", admin_readme)

    def test_templates_and_docs_have_no_real_credentials(self):
        for path in (CATALOG_PATH, GATEWAY_README, ADMIN_README):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(SECRET_SENTINEL, text, f"{path.name} 不得出现测试哨兵")
            for pattern in SECRET_PATTERNS:
                found = re.search(pattern, text)
                self.assertIsNone(found, f"{path.name} 出现疑似真实凭据：{pattern}")


class GatewayPresetsPassthroughTests(unittest.TestCase):
    """AC-1：管理面经 GET /admin/presets 原样读取模板目录，不存副本。"""

    def test_load_gateway_presets_requests_admin_presets_and_passes_minimax_cn(self):
        presets = _load_catalog()
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"presets": presets})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        try:
            loaded = gateway_presets.load_gateway_presets(
                base_url="http://127.0.0.1:9", token="gw-token-549", http_client=client
            )
        finally:
            client.close()

        self.assertEqual([request.url.path for request in requests], ["/admin/presets"])
        self.assertEqual(requests[0].headers["authorization"], "Bearer gw-token-549")
        self.assertEqual(
            [item["preset_id"] for item in loaded],
            [item["preset_id"] for item in presets],
            "管理面透传目录与网关模板 JSON 一致（动态对照，不写死总数）",
        )
        loaded_by_id = _by_id(loaded)
        self.assertIn("minimax-cn", loaded_by_id)
        cn = loaded_by_id["minimax-cn"]
        self.assertEqual(cn["preset_id"], "minimax-cn")
        self.assertEqual(cn["name"], "MiniMax 国内版")
        self.assertEqual(sorted(cn["protocols"]), ["anthropic_messages", "openai_chat"])
        self.assertEqual(cn["base_urls"]["openai_chat"], "https://api.minimax.cn/v1")
        self.assertEqual(cn["models_url"], "https://api.minimax.cn/v1/models")
        self.assertEqual(cn["website"], "https://platform.minimax.cn")
        self.assertEqual(loaded_by_id["minimax"]["name"], "MiniMax 国际版")


class ProviderModelsMiniMaxTests(ReadRoutesTestBase):
    """AC-2：获取模型按国内版模板地址与 Bearer 请求；错误可读且不泄露密钥。"""

    async def _post_provider_models(self, preset_id: str, api_key: str, upstream_handler):
        presets = _load_catalog()
        real_async_client = httpx.AsyncClient

        def gateway_handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/admin/presets")
            return httpx.Response(200, json={"presets": presets})

        def gateway_client(timeout=10.0):
            return real_async_client(transport=httpx.MockTransport(gateway_handler))

        def upstream_client(*args, **kwargs):
            return real_async_client(transport=httpx.MockTransport(upstream_handler))

        fake_httpx = SimpleNamespace(AsyncClient=upstream_client, HTTPError=httpx.HTTPError)
        with mock.patch.object(main, "_gateway_client", side_effect=gateway_client), mock.patch.object(
            inventory_routes, "httpx", fake_httpx
        ):
            return await self.client.post(
                "/api/provider-models",
                json={"preset_id": preset_id, "api_key": api_key},
            )

    async def test_provider_models_minimax_cn_uses_cn_endpoint_bearer_and_parses_data_ids(self):
        captured: list[tuple[str, dict[str, str]]] = []

        def upstream_handler(request: httpx.Request) -> httpx.Response:
            captured.append((str(request.url), dict(request.headers)))
            return httpx.Response(
                200,
                json={"data": [{"id": name} for name in OFFICIAL_MODELS]},
            )

        response = await self._post_provider_models("minimax-cn", SECRET_SENTINEL, upstream_handler)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(captured), 1, "获取模型只发一次上游请求")
        url, headers = captured[0]
        self.assertEqual(url, "https://api.minimax.cn/v1/models")
        self.assertEqual(headers.get("authorization"), f"Bearer {SECRET_SENTINEL}")
        self.assertEqual(headers.get("accept"), "application/json")

        body = response.json()
        self.assertEqual([item["id"] for item in body["models"]], OFFICIAL_MODELS)
        self.assertNotIn(SECRET_SENTINEL, response.text, "响应不得回显密钥")

    async def test_provider_models_international_minimax_still_targets_io_domain(self):
        captured: list[str] = []

        def upstream_handler(request: httpx.Request) -> httpx.Response:
            captured.append(str(request.url))
            return httpx.Response(200, json={"data": [{"id": "MiniMax-M4"}]})

        response = await self._post_provider_models("minimax", SECRET_SENTINEL, upstream_handler)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(captured, ["https://api.minimax.io/v1/models"])
        self.assertEqual([item["id"] for item in response.json()["models"]], ["MiniMax-M4"])

    async def test_provider_models_minimax_cn_upstream_401_returns_readable_error_without_key(self):
        def upstream_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": {"message": "invalid api key"}})

        response = await self._post_provider_models("minimax-cn", SECRET_SENTINEL, upstream_handler)
        self.assertEqual(response.status_code, 502, response.text)
        body = response.json()
        self.assertEqual(body, {"error": "models_http_error", "status": 401})
        self.assertNotIn("models", body, "失败不得返回空模型列表冒充成功")
        self.assertNotIn(SECRET_SENTINEL, response.text, "错误响应不得泄露密钥")
        self.assertNotIn("invalid api key", response.text, "上游原始错误正文不回显")


if __name__ == "__main__":
    unittest.main()
