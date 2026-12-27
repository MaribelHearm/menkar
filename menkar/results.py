"""搜索后端只返回契约对象；完整尝试记录由 runner 写入 result.json。"""
import httpx


def problem(command, code, message, hint="", **fields):
    error = {"code": code, "message": message, "usage": f"web {command.replace('.', ' ')} --help"}
    if hint:
        error["hint"] = hint
    return dict(ok=False, status="failed", command=command, error=error, **fields)


def make(command, items=(), *, partial=False, **fields):
    items = [{k: v for k, v in item.items() if v not in ("", [], {})} for item in items]
    return {"ok": True, "status": "partial" if partial else "ok", "command": command,
            **({"items": list(items)} if items else {}), **{k: v for k, v in fields.items() if v}}


def failure(command, exc):
    code = getattr(exc, "code", "INTERNAL")
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        code = "TIMEOUT"
    elif isinstance(exc, httpx.HTTPError):
        code = "UPSTREAM"
    return problem(command, code, f"执行失败：{exc}")


def coverage(attempts, providers):
    out = {}
    for provider in providers:
        records = [a for a in attempts if {"tavily_extract": "tavily", "wayback": "archive"}.get(a.get("method"), a.get("method")) == provider]
        successes = [r for r in records if r.get("status") == "ok"]
        errors = [str(r.get("error") or r.get("reason") or r["status"]) for r in records if r.get("status") not in ("ok", "skipped", "empty")]
        out[provider] = {"status": "ok" if successes else "failed" if errors else "empty" if any(r.get("status") == "empty" for r in records) else "skipped",
                         "count": sum(r.get("count", 1) for r in successes)}
        if errors:
            out[provider]["reason"] = "；".join(dict.fromkeys(errors))[:300]
    return out
