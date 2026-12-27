"""Argument coercion and small text helpers shared by every Search tool."""
import html
import re
from typing import Any

import httpx


class ToolError(ValueError):
    def __init__(self, message, code="USAGE"):
        super().__init__(message)
        self.code = code


def error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def http_status(exc: BaseException) -> int | None:
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        return exc.response.status_code
    return None


def safe_int(value: Any, default: int, low: int | None = None, high: int | None = None) -> int:
    if isinstance(value, bool):
        number = default
    else:
        try:
            number = int(value)
        except (ValueError, TypeError):
            number = default
    if low is not None:
        number = max(low, number)
    if high is not None:
        number = min(high, number)
    return number


def safe_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (ValueError, TypeError):
        return default


_TRUE = {"1", "true", "yes", "y", "on"}
_FALSE = {"0", "false", "no", "n", "off"}


def safe_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
    return default


def require_str(arguments: dict[str, Any], key: str) -> str:
    value = arguments.get(key, "")
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"参数 {key} 必须是非空字符串")
    return value.strip()


def clean_plaintext(value: Any) -> str:
    text = html.unescape(str(value or ""))
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
