"""表单提交前统一校验入口（#237）：独立写路由与 /api/forms/* 共用同一套字段规则与 422 形状。"""

from __future__ import annotations

from fastapi.responses import JSONResponse


def form_validation_payload(errors: list[dict]) -> dict:
    return {
        "error": "form_validation_failed",
        "detail": "；".join(str(item.get("message") or "") for item in errors) or "表单校验未通过",
        "errors": errors,
    }


def form_validation_error(kind: str, values: object, *, present_fields: set[str] | None = None) -> JSONResponse | None:
    """按 kind 的完整字段规则校验；失败返回统一的 422 JSONResponse，通过返回 None。"""
    from server.chat import write as chat_write
    from server.chat.validation import validate_detailed

    meta = chat_write.WRITE_KINDS.get(kind)
    if meta is None:
        errors = validate_detailed(kind, values, chat_write.WRITE_KINDS)
        return JSONResponse(form_validation_payload(errors), status_code=422)
    errors = validate_detailed(kind, values, chat_write.WRITE_KINDS, present_fields=present_fields)
    if errors:
        return JSONResponse(form_validation_payload(errors), status_code=422)
    return None
