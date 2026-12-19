"""CEL 受限表达式的静态编译与纯函数求值（V1.2 WP0）。

边界：
- 使用 cel-python 默认环境，只提供 CEL 标准函数与宏；不启用 c7nlib，不注入任何 IO、时钟、
  环境变量或反射函数。
- 表达式只读取调用方传入的只读变量；输入变量限定为 meters / context / base_price /
  subtotal_micros / total_micros。
- 编译与求值失败一律抛出异常，由定价引擎失败关闭；错误信息长度受限，不回显敏感值。
- 许可与供应链审查记录：design/ai-gateway-管理面计价规则-CEL依赖许可审查.md。
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import lru_cache
from typing import Any

MAX_EXPRESSION_LENGTH = 2000
MAX_EXPRESSION_MESSAGE = 400

try:
    import celpy
    from celpy import celtypes
except Exception as exc:  # pragma: no cover - 依赖缺失时启动即失败关闭
    raise ImportError("缺少 cel-python 依赖，无法启用计价表达式引擎") from exc


class CelCompileError(Exception):
    """表达式静态编译不通过（语法错误、超长或类型不合法）。"""


class CelEvalError(Exception):
    """表达式求值不通过（未声明变量、类型错误、除零或结果不是数值）。"""


def _short(text: str) -> str:
    cleaned = " ".join(str(text).split())
    return cleaned[:MAX_EXPRESSION_MESSAGE]


def validate_expression_text(expression: Any) -> str:
    if not isinstance(expression, str):
        raise CelCompileError("CEL 表达式必须是字符串")
    text = expression.strip()
    if not text:
        raise CelCompileError("CEL 表达式不能为空")
    if len(text) > MAX_EXPRESSION_LENGTH:
        raise CelCompileError(f"CEL 表达式最长 {MAX_EXPRESSION_LENGTH} 个字符：{len(text)}")
    if "\x00" in text:
        raise CelCompileError("CEL 表达式不能包含控制字符")
    return text


@lru_cache(maxsize=256)
def compile_expression(expression: str) -> Any:
    """静态编译并缓存程序；语法错误抛出 CelCompileError。"""
    text = validate_expression_text(expression)
    env = celpy.Environment()
    try:
        ast = env.compile(text)
        program = env.program(ast)
    except Exception as exc:  # celpy 的解析与编译异常类型较多，统一收口
        raise CelCompileError(f"CEL 表达式编译失败：{_short(exc)}") from exc
    return program


def _to_fraction(value: Any) -> Fraction:
    """把 CEL 数值结果转成精确有理数；布尔、文本、列表与空值一律拒绝。"""
    if isinstance(value, bool):
        raise CelEvalError("CEL 表达式结果必须是数值，不能是布尔值")
    if isinstance(value, celtypes.BoolType) or type(value).__name__ == "BoolType":
        raise CelEvalError("CEL 表达式结果必须是数值，不能是布尔值")
    if isinstance(value, (celtypes.IntType, celtypes.UintType)):
        return Fraction(int(value), 1)
    if isinstance(value, celtypes.DoubleType):
        raw = float(value)
        try:
            return Fraction(Decimal(str(raw)))
        except (InvalidOperation, ValueError) as exc:
            raise CelEvalError("CEL 表达式结果是非法浮点数") from exc
    raise CelEvalError(f"CEL 表达式结果必须是数值：{type(value).__name__}")


def evaluate_program(program: Any, variables: dict[str, Any]) -> Fraction:
    """在只读变量上求值；任何异常都收敛为 CelEvalError。"""
    try:
        activation = {
            key: celpy.json_to_cel(value) for key, value in variables.items()
        }
        result = program.evaluate(activation)
    except CelEvalError:
        raise
    except RecursionError as exc:
        raise CelEvalError("CEL 表达式求值超过递归上限") from exc
    except Exception as exc:
        raise CelEvalError(f"CEL 表达式求值失败：{_short(exc)}") from exc
    return _to_fraction(result)


def evaluate_expression(expression: str, variables: dict[str, Any]) -> Fraction:
    """编译并求值一个表达式；供单元测试与引擎复用。"""
    program = compile_expression(expression)
    return evaluate_program(program, variables)
