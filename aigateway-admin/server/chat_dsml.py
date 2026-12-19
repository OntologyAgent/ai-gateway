"""对话通道的 DSML 守门：正文闸门 + 宽松解析。

DSML（DeepSeek Markup Language）是 DeepSeek V4 系列原生的工具调用写法——模型把调用写成一段标记文本，
正常由上游解析成结构化的 tool_calls 再回给我们。流式加自动选工具时上游偶尔解析不出来，标记就原样进了
content；服务端只认 content / tool_calls 两个格子，标记会一字不差流到面板上，而模型想发起的调用一次都没执行
（2026-12-14 实测：「测试DeepSeek」一整屏 <|DSML|invoke …>，「查了」那行里没有 probe_endpoint）。

这里做两件事：
- TextGate：正文过闸。扣住末尾几个字（可能正好是标记开头的那一截），见到标记开头就关闸，闸后的文字不进正文、
  单独交出去。真上游实测（2026-12-14，deepseek-flash 的接口）是两根全角竖线加一个空格：<｜｜DSML｜｜ calls>、
<｜｜DSML｜｜ invoke name="…">、</｜｜DSML｜｜ parameter>；开源权重的写法是一根：<｜DSML｜tool_calls>。几种都认。
- parse_dsml_calls：把闸下来的那段解析成 tool_calls（只认 invoke / parameter 两层，别的不碰）。
  参数值原样保留——不做全局的全角转半角，值里的全角竖线是数据不是语法。

解析不出来不在这里处理：chat.py 会要求模型用工具调用重发一次。

自检：python -m server.chat_dsml --selftest（纯函数，不联网、不碰库）。
"""

from __future__ import annotations

import json
import re
import sys

# 竖线半角全角都认，一根两根都认，竖线和 DSML 之间可有空格。
# 真上游（2026-12-14 实测）：<｜｜DSML｜｜ calls> / <｜｜DSML｜｜ invoke name="…"> / </｜｜DSML｜｜ parameter>；
# 开源权重是一根：<｜DSML｜tool_calls>。第一版只认一根，真上游整段漏过。
_BARS = r"[|｜]{1,3}"
_HEAD = r"<\s*/?\s*" + _BARS + r"\s*dsml\s*" + _BARS + r"\s*"
_MARK = re.compile(r"<\s*" + _BARS + r"\s*dsml\s*" + _BARS, re.IGNORECASE)
_INVOKE = re.compile(_HEAD + r'invoke\s+name\s*=\s*"([^"]+)"\s*>', re.IGNORECASE)
_PARAM = re.compile(
    _HEAD + r'parameter\s+name\s*=\s*"([^"]+)"(?:\s+string\s*=\s*"(true|false)")?\s*>\s*(.*?)\s*' + _HEAD + r"parameter\s*>",
    re.IGNORECASE | re.DOTALL,
)
# 闸门要扣住的最长前缀：按真上游的写法，认出标记最少要看到 <｜｜DSML｜（8 个字），真前缀最多 7 个。
_HOLD = len("<｜｜DSML｜") - 1


def looks_like_dsml(text: str) -> bool:
    return _MARK.search(text) is not None


class TextGate:
    """正文闸门：feed 进来一段增量，返回现在可以放行的文字；close 放行扣着的尾巴。

    关闸之后 feed 一律回空串，闸后的文字攒在 leaked 里；shut 为真就说明这一轮有标记漏进正文。
    """

    def __init__(self) -> None:
        self.held = ""
        self.shut = False
        self.leaked = ""

    def feed(self, text: str) -> str:
        if self.shut:
            self.leaked += text
            return ""
        buf = self.held + text
        hit = _MARK.search(buf)
        if hit:
            self.shut = True
            self.leaked = buf[hit.start() :]
            self.held = ""
            return buf[: hit.start()]
        if len(buf) > _HOLD:
            out, self.held = buf[:-_HOLD], buf[-_HOLD:]
            return out
        self.held = buf
        return ""

    def close(self) -> str:
        out, self.held = self.held, ""
        return out


def parse_dsml_calls(text: str) -> list[dict] | None:
    """把一段 DSML 标记解析成 tool_calls（与上游结构化 tool_calls 同形：id / name / arguments）。

    一个 invoke 都认不出来就回 None（交给上层要求重发）。参数值原样保留：string="true" 是字符串照写，
    否则按 JSON 读、读不动也当字符串。参数里有 arguments 就照 OpenAI 的规矩当参数串，没有就把参数平铺成 JSON。
    """
    opens = list(_INVOKE.finditer(text))
    if not opens:
        return None
    calls: list[dict] = []
    for index, opener in enumerate(opens):
        end = opens[index + 1].start() if index + 1 < len(opens) else len(text)
        args: dict = {}
        for param in _PARAM.finditer(text, opener.end(), end):
            name, as_string, raw = param.group(1), param.group(2), param.group(3)
            if as_string == "true":
                value = raw
            else:
                try:
                    value = json.loads(raw)
                except ValueError:
                    value = raw
            args[name] = value
        if "arguments" in args:
            wrapped = args["arguments"]
            arguments = wrapped if isinstance(wrapped, str) else json.dumps(wrapped, ensure_ascii=False)
        else:
            arguments = json.dumps(args, ensure_ascii=False)
        calls.append({"id": "", "name": opener.group(1), "arguments": arguments})
    return calls


# ─── 自检 ────────────────────────────────────────────────────────────────────

# 照真上游 2026-12-14 抓到的原文抄（两根全角竖线加空格），只把接入点编号换短
SAMPLE = (
    "我来看看相关接入点。\n\n"
    "<｜｜DSML｜｜ calls>\n"
    "<｜｜DSML｜｜ invoke name=\"probe_endpoint\">\n"
    "<｜｜DSML｜｜ parameter name=\"arguments\" string=\"true\">{\"endpoint_id\": \"deepseek-flash\"}</｜｜DSML｜｜ parameter>\n"
    "</｜｜DSML｜｜ invoke>\n"
    "<｜｜DSML｜｜ invoke name=\"list_keys\">\n"
    "</｜｜DSML｜｜ invoke>\n"
    "</｜｜DSML｜｜ calls>"
)


def _selftest() -> int:
    failures: list[str] = []

    def check(label: str, condition: bool) -> None:
        if not condition:
            failures.append(label)

    calls = parse_dsml_calls(SAMPLE)
    check(
        "真上游写法（两根全角竖线加空格）解析成两个调用、开场白不进调用",
        calls is not None
        and [item["name"] for item in calls] == ["probe_endpoint", "list_keys"]
        and json.loads(calls[0]["arguments"]) == {"endpoint_id": "deepseek-flash"}
        and json.loads(calls[1]["arguments"]) == {},
    )
    check("解析结果与结构化 tool_calls 同形", calls is not None and set(calls[0]) == {"id", "name", "arguments"})

    ascii_calls = parse_dsml_calls('<|DSML|invoke name="usage_summary"><|DSML|parameter name="window_hours" string="false">24</|DSML|parameter></|DSML|invoke>')
    check("半角写法也认", ascii_calls is not None and json.loads(ascii_calls[0]["arguments"]) == {"window_hours": 24})

    single = parse_dsml_calls('<｜DSML｜tool_calls><｜DSML｜invoke name="list_keys"><｜DSML｜parameter name="status" string="true">revoked</｜DSML｜parameter></｜DSML｜invoke></｜DSML｜tool_calls>')
    check("开源权重的一根竖线写法也认", single is not None and json.loads(single[0]["arguments"]) == {"status": "revoked"})
    check("正文里只提到 DSML 这个词不算标记", not looks_like_dsml("模型回复里提到 DSML 这个词"))

    flat = parse_dsml_calls('<｜DSML｜invoke name="probe_endpoint"><｜DSML｜parameter name="endpoint_id" string="true">a｜b</｜DSML｜parameter></｜DSML｜invoke>')
    check("平铺参数拼成 JSON、值里的全角竖线原样保留", flat is not None and json.loads(flat[0]["arguments"]) == {"endpoint_id": "a｜b"})

    check("没有 invoke 就回 None", parse_dsml_calls("<｜DSML｜calls>乱写</｜DSML｜calls>") is None)
    check("普通文本不像标记", not looks_like_dsml("模型的尝试顺序 | 优先级"))

    gate = TextGate()
    plain = "这是一段普通回复，没有任何标记。"
    out = "".join(gate.feed(piece) for piece in (plain[:5], plain[5:14], plain[14:])) + gate.close()
    check("普通文字全部放行", out == plain and not gate.shut and gate.leaked == "")

    gate = TextGate()
    pieces = ["我先看", "一下。<｜｜D", "SML｜｜ invoke name=\"list_keys\">", "</｜｜DSML｜｜ invoke>"]
    out = "".join(gate.feed(piece) for piece in pieces) + gate.close()
    check(
        "跨块的真上游写法标记被拦下、标记前的文字放行",
        out == "我先看一下。" and gate.shut and gate.leaked.startswith("<｜｜DSML｜｜ invoke") and gate.leaked.endswith("</｜｜DSML｜｜ invoke>"),
    )

    gate = TextGate()
    out = gate.feed("好<|DSML|calls>") + gate.feed("后面全是标记") + gate.close()
    check("关闸后后面的文字只进 leaked", out == "好" and gate.leaked == "<|DSML|calls>后面全是标记")

    if failures:
        print("DSML 守门自检未通过：" + "；".join(failures))
        return 1
    print("DSML 守门自检通过")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print("用法：python -m server.chat_dsml --selftest")
