"""TwitterAPI.io 单页搜索；翻页由调用方显式传入游标。"""
from . import results
from .util import ToolError, require_str


async def run_twitter(ctx, arguments):
    query = require_str(arguments, "query")
    sort = arguments.get("sort", "latest")
    cursor = arguments.get("cursor", "")
    if len(query) > 512:
        raise ToolError("推特查询最多 512 字符")
    if sort not in ("latest", "top") or not isinstance(cursor, str):
        raise ToolError("sort 只能为 latest/top，cursor 必须是字符串")
    data = await ctx.backends.twitter_search(query, sort, cursor)
    ctx.details["twitter"] = data
    items, seen = [], set()
    for tweet in data["tweets"]:
        identifier = tweet.get("id")
        if not isinstance(identifier, str) or not identifier or not isinstance(tweet.get("text"), str):
            raise ToolError("TwitterAPI.io 推文缺少有效 id 或 text", "UPSTREAM")
        if identifier in seen:
            continue
        seen.add(identifier)
        author = tweet.get("author") if isinstance(tweet.get("author"), dict) else {}
        items.append(dict(id=identifier, url=tweet.get("url") or f"https://x.com/i/web/status/{identifier}",
                          text=tweet["text"], author=author.get("userName", ""), name=author.get("name", ""),
                          time=tweet.get("createdAt", ""), lang=tweet.get("lang", ""),
                          likes=tweet.get("likeCount"), retweets=tweet.get("retweetCount"),
                          replies=tweet.get("replyCount"), views=tweet.get("viewCount")))
    next_cursor = data["next_cursor"]
    has_next_page = data["has_next_page"] and bool(next_cursor) and next_cursor != cursor
    warnings = []
    if data["has_next_page"] and not has_next_page:
        warnings.append("上游未提供新的游标，已停止翻页")
    url = "https://api.twitterapi.io/twitter/tweet/advanced_search"
    ctx.details["body_order"] = [url]
    body = "\n\n".join(f"@{i['author']} · {i['time']}\n{i['url']}\n\n{i['text']}" for i in items)
    ctx.save(url, body or "本页没有推文。", "twitterapi")
    return results.make("twitter.search", items, warnings=warnings,
                        pagination={"has_next_page": has_next_page, "next_cursor": next_cursor if has_next_page else ""},
                        usage={"returned_tweets": len(data["tweets"]), "estimated_credits": max(15, len(data["tweets"]) * 15),
                               "basis": "上游返回条数估算；命中缓存不产生本次上游费用"})
