"""Wolfram|Alpha: Short Answers, then the LLM API, then Full Results (mode=auto)."""
from typing import Any
import json

import httpx

from . import results
from .context import Context
from .quota import private_request_log
from .util import clean_plaintext, http_status, require_str

MODES = ("short", "llm", "full")


def _hint_from_error_body(body: str) -> str:
    text = clean_plaintext(body).strip('"')
    for marker in ("Things to try instead:", "You could instead try:"):
        if marker in text:
            return clean_plaintext(text.split(marker, 1)[1])[:500]
    return text[:500]


async def run_wolfram(ctx: Context, arguments: dict[str, Any]) -> dict[str, Any]:
    query = require_str(arguments, "query")
    requested = str(arguments.get("mode") or "auto").strip().lower()
    backends = ctx.backends
    backends.wolfram_appid()  # fail fast on missing configuration
    attempts: list[dict[str, Any]] = []
    warnings: list[str] = []

    def done(data: dict[str, Any]) -> dict[str, Any]:
        ctx.details["wolfram"] = {"attempts": attempts, **data}
        item = {"text": data.get("result", "")}
        if requested == "full" and data.get("pods"):
            item["pods"] = data["pods"]
            ctx.details["body_order"] = [None]
            item.update(ctx.save(None, "```json\n" + json.dumps(data["pods"], ensure_ascii=False, indent=2) + "\n```\n", "wolfram"))
        if not data.get("success", True):
            return results.problem("wolfram", "UPSTREAM", "Wolfram 未返回可解释的结果")
        return results.make("wolfram", [item], partial=bool(warnings), warnings=warnings)

    async with backends.client(follow_redirects=True, timeout=45.0) as client:
        calls = {
            "short": lambda: backends.wolfram_short(client, query),
            "llm": lambda: backends.wolfram_llm(client, query, maxchars=6800),
            "full": lambda: backends.wolfram_full(client, query, max_pods=8),
        }
        for mode in MODES if requested == "auto" else (requested,):
            try:
                with private_request_log():
                    data = await calls[mode]()
            except (httpx.HTTPError, ValueError) as exc:
                item: dict[str, Any] = {"mode": mode, "status": "error", "error": type(exc).__name__}
                status = http_status(exc)
                if status is not None:
                    item["http_status"] = status
                    body = exc.response.text.replace(ctx.settings.wolfram_appid, "[密钥已隐藏]")[:2000] if isinstance(exc, httpx.HTTPStatusError) else ""
                    if body:
                        item["body"] = body[:500]
                        hint = _hint_from_error_body(body)
                        if hint:
                            item["hint"] = hint
                            if status == 501 and f"{mode} API hint: {hint}" not in warnings:
                                warnings.append(f"{mode} API hint: {hint}")
                attempts.append(item)
                if status in {401, 403}:
                    return results.problem("wolfram", "AUTH", f"Wolfram 认证失败（HTTP {status}），请检查 WOLFRAM_ALPHA_APPID")
                continue
            if mode == "full" and not data.get("success", True):
                attempts.append({"mode": mode, "status": "no_result", "result": data.get("result", "")})
                if requested == "full":
                    warnings.append("Wolfram 完整接口未识别问题，详见结果文件")
                    return done(data)
                continue
            attempts.append({"mode": mode, "status": "ok"})
            if requested == "auto" and mode != "short":
                warnings.append(f"Wolfram 简短答案失败，已回退到 {mode}")
            return done(data)

    ctx.details["wolfram"] = {"attempts": attempts}
    return results.problem("wolfram", "UPSTREAM", "Wolfram 未返回可解释的结果")
