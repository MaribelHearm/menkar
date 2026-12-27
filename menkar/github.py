"""github_search: GitHub's own search for issues/PRs, repositories and code.

Accepts GitHub query syntax (repo:, is:open, label:, language:, in:title ...). Technical
problems usually have their exact error text in an issue; this finds it directly.
"""
import re
from typing import Any

from . import results
from .context import Context
from .util import ToolError, require_str

async def run_github(ctx: Context, arguments: dict[str, Any]) -> dict[str, Any]:
    query = require_str(arguments, "query")
    kind = {"issues": "issues", "prs": "pulls", "repos": "repositories", "code": "code"}[arguments.get("kind", "issues")]
    sort = arguments.get("sort")
    max_results = arguments.get("limit", 10)
    repos = arguments.get("repo")
    repos = [repos] if repos else []
    for repo in repos:
        if not isinstance(repo, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo.strip()):
            raise ToolError("--repo 需要 所有者/仓库")
        if f"repo:{repo.strip().lower()}" not in query.lower():
            query = f"{query} repo:{repo.strip()}"
    endpoint = kind
    if kind in ("issues", "pulls"):
        # GitHub's issue search now requires the query to say which one (enforced for authenticated calls).
        endpoint = "issues"
        if not re.search(r"(?<![\w-])(is:(issue|pr|pull-request)|type:(issue|pr))(?![\w-])", query, re.I):
            query = f"{query} {'is:issue' if kind == 'issues' else 'is:pr'}"
    total, items = await ctx.backends.github_search(endpoint, query, max_results, sort)
    ctx.details["github"] = {"query": query, "total_count": total, "items": items}
    visible = [{k: v for k, v in item.items() if k in ("title", "url", "state", "updated", "repo", "stars") and v not in (None, "")} for item in items]
    for output, original in zip(visible, items):
        if kind == "repositories":
            output["repo"] = original.get("repo") or original["title"]
        updated = original.get("updated_at") or original.get("pushed_at")
        if updated:
            output["updated"] = updated
    return results.make("github", visible)
