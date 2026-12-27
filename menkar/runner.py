"""契约请求 → 服务商 → 本地运行目录；不解析命令行参数。"""
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
import uuid

import httpx

from . import results
from .config import Settings
from .context import Context
from .enhanced import run_search
from .fetch import run_fetch
from .github import run_github
from .mapping import run_map
from .store import prune_state, write_json
from .util import ToolError
from .wolfram import run_wolfram
from .twitter import run_twitter

COMMANDS = {"search": run_search, "fetch": run_fetch, "map": run_map, "github": run_github, "wolfram": run_wolfram, "twitter.search": run_twitter}
FORBIDDEN_KEYS = {"cookie", "cookies", "authorization", "headers", "storage_state", "profile", "cdp_url", "set_cookie", "x_api_key", "api_key"}


def public_arguments(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower().replace("-", "_") in FORBIDDEN_KEYS:
                raise ToolError("公开搜索不接受 Cookie、认证头或浏览器身份参数", "BLOCKED")
            public_arguments(item)
    elif isinstance(value, list):
        for item in value:
            public_arguments(item)


async def status(ctx, args):
    quota = await ctx.backends.quota.refresh(ctx.backends, force=True) if args.get("refresh") else ctx.backends.quota.report()
    ctx.details["quota"] = quota
    items = []
    for provider in ("tavily", "firecrawl", "scrapedo"):
        entry = quota[provider]
        keys = entry["keys"]
        checked = min((k.get("checked_at", 0) for k in keys), default=0)
        age = max(0, int((time.time() - checked) / 60)) if checked else None
        remaining = entry["remaining"]
        label = f"{age} 分钟前查的" if checked else "尚未查询"
        items.append({"provider": provider, "remaining": remaining, "checked_at": checked or None,
                      "text": f"{provider}：剩余 {remaining if remaining is not None else '未知'} · {label}"})
        if args.get("verbose"):
            for key in keys:
                stamp = key.get("checked_at")
                age_text = f"{max(0, int((time.time() - stamp) / 60))} 分钟前查的" if stamp else "尚未查询"
                items.append({"provider": provider, **key, "text": f"{provider} key {key['key']}：剩余 {key.get('remaining', '未知')} · {age_text}"})
    return results.make("status", items)


def cached(path, ttl):
    try:
        entry = json.loads(path.read_text())
        if time.time() - entry["created"] > ttl:
            return None
        saved = json.loads(Path(entry["result"]).read_text())
        return saved if all(Path(f["path"]).is_file() for f in saved.get("files", [])) else None
    except (OSError, ValueError, KeyError):
        return None


async def execute(request, *, settings=None, timeout=180):
    command = request.get("command", "") if isinstance(request, dict) else ""
    try:
        if not isinstance(request, dict) or request.get("v") != 1 or command not in (*COMMANDS, "status"):
            raise ToolError("需要版本 1 的搜索后端请求；命令仅支持 search、fetch、map、github、wolfram、twitter.search、status")
        args = request.get("args")
        if not isinstance(args, dict):
            raise ToolError("请求缺少参数对象")
        public_arguments(args)
        root = Path(request["state"])
        if not root.is_absolute():
            raise ToolError("state 必须是绝对路径", "CONFIG")
        os.umask(0o077)
        settings = settings or Settings.from_env()
        prune_state(root, settings.retention_days, settings.cache_ttl_s)
        run_dir = root / "runs" / datetime.now(timezone.utc).strftime("%Y%m%d") / ("s-" + uuid.uuid4().hex[:12])
        run_dir.mkdir(parents=True, mode=0o700)
        files = []

        def save(meta, content):
            kind = meta.get("kind", "body")
            if kind == "body":
                index = ctx.details["body_order"].index(meta["url"]) + 1
                suffix = "" if meta.get("main", True) else f"-rejected-{len(files) + 1}"
                name = f"{index:02d}{suffix}.md"
            else:
                name = "links.txt"
            path = run_dir / name
            path.write_text(content)
            entry = {"path": str(path), "kind": kind, **{k: v for k, v in {"url": meta.get("url"), "chars": len(content)}.items() if v}}
            if not meta.get("accepted", True):
                entry["note"] = "拒绝：正文质量不合格"
            files.append(entry)
            return {"body": str(path)}

        ctx = Context.create(settings=settings, sink=save, quota_path=root / "quota.json")
        fingerprint = hashlib.sha256(json.dumps(vars(settings), sort_keys=True, default=sorted).encode()).hexdigest()
        key = hashlib.sha256(json.dumps([command, args, fingerprint], sort_keys=True).encode()).hexdigest()
        cache_path = root / "cache" / (key + ".json")
        use_cache = command != "status" and settings.cache_ttl_s > 0 and not args.get("no_cache")
        previous = cached(cache_path, settings.cache_ttl_s) if use_cache else None
        if previous:
            old_dir = str(Path(previous["result"]).parent)
            for file in previous.get("files", []):
                if file["kind"] != "result":
                    shutil.copyfile(file["path"], run_dir / Path(file["path"]).name)
            def relocate(value):
                if isinstance(value, str) and value.startswith(old_dir + "/"):
                    return str(run_dir) + value[len(old_dir):]
                if isinstance(value, list):
                    return [relocate(v) for v in value]
                if isinstance(value, dict):
                    return {k: relocate(v) for k, v in value.items()}
                return value
            previous = relocate(previous)
            details = previous.pop("details", {})
            previous.pop("request", None)
            result = previous
            details["cache"] = {"hit": True}
        else:
            try:
                async with asyncio.timeout(timeout):
                    result = await status(ctx, args) if command == "status" else await COMMANDS[command](ctx, args)
            except (httpx.HTTPError, ValueError, TimeoutError) as exc:
                result = results.failure(command, exc)
            details = {**ctx.details, "upstream": ctx.backends.responses, "cache": {"hit": False}}
            if files:
                result["files"] = files
        if command == "twitter.search":
            result["cache_hit"] = previous is not None
            if result.get("usage"):
                result["usage"]["upstream_requests"] = 0 if previous else 1
                if previous:
                    result["usage"]["estimated_credits"] = 0
        result_path = str(run_dir / "result.json")
        result["result"] = result_path
        result["files"] = [f for f in result.get("files", []) if f["kind"] != "result"] + [{"path": result_path, "kind": "result"}]
        write_json(result_path, {**result, "request": request, "details": details})
        if use_cache and result["ok"] and previous is None:
            write_json(cache_path, {"created": time.time(), "result": result_path})
        return result
    except (httpx.HTTPError, ValueError, TimeoutError) as exc:
        return results.failure(command, exc)
