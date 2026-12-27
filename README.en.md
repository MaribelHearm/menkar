# menkar

[中文](https://github.com/MaribelHearm/menkar/blob/main/README.md) · [Agent skill](https://github.com/MaribelHearm/menkar/blob/main/skills/menkar/SKILL.md) · [MIT](https://github.com/MaribelHearm/menkar/blob/main/LICENSE) · [PyPI](https://pypi.org/project/menkar/)

Run `web` locally to search several queries at once, merge duplicate URLs and save full pages. The terminal shows short previews, sources and file paths. Menkar takes its name from a star in Cetus. CLI help and errors are in Chinese.

## Quick start

Use Linux or macOS with Python 3.11+ and [pipx](https://pipx.pypa.io/stable/installation/) on your PATH. No Docker or API keys required.

```sh
pipx install menkar
web --help
web search "Python asyncio" -n 3
web fetch https://example.com -o example.md
cat example.md
```

For the latest version from GitHub: `pipx install git+https://github.com/MaribelHearm/menkar`.

Each subcommand's `--help` starts with examples and lists all options. Try `web search --help`.

| Task | Example |
| --- | --- |
| Search and read the top two pages | `web search "asyncio TaskGroup" "asyncio gather" --read 2` |
| Choose engines, site and time range | `web search "release" --engine tavily,firecrawl --site python.org --fresh month` |
| Read a page or a PDF with text | `web fetch https://example.com --grep domain` |
| Find pages on a site | `web map https://docs.python.org --limit 5` |
| Find GitHub issues | `web github "timeout" --repo python/cpython --issues -n 3` |
| Calculate or convert | `web wolfram "100 USD to CNY" --short` |
| Search X (provider discontinued) | `web twitter search "from:OpenAI -filter:replies" --sort top` |
| Check quota per key | `web status --refresh --verbose` |

**Search** runs up to six verbatim queries concurrently, merges results by URL and uses reciprocal rank fusion. The default includes DDGS plus Tavily and Firecrawl when configured. Limit providers with `--engine`. DDGS (`ddg`, `duckduckgo`) selects sources automatically and may send your query to public engines besides DuckDuckGo. Check provider status for throttling, challenges and timeouts.

**Fetch** tries direct local extraction, then Tavily, Firecrawl, Scrape.do and the Wayback Machine. With multiple URLs, direct requests run concurrently before batch extraction. Direct 404/410 responses go straight to the archive. Check snapshot dates. Use `--via` to try a provider first. `--grep` filters only the preview. Private network targets are blocked by default.

**Output** includes paths to full files. Use `--json` for one line of JSON. Review `result.json` before sharing as it contains queries, attempts and upstream responses. Use `-o` to copy bodies or links, a directory for multiple files and `--force` to overwrite. Partial success is marked 部分降级. Failure or a failed copy exits with code 2.

Results live under `~/.local/state/menkar/` for 30 days and respect `XDG_STATE_HOME`. Successful requests are cached for ten minutes. Web and X searches accept `--no-cache`.

## Optional credentials

Set environment variables or create a private `~/.config/menkar/config.toml` (respects `XDG_CONFIG_HOME`). Environment variables override fields of the same name. Select another file with `web --config path search "query"`.

```toml
TAVILY_API_KEY = "replace-with-your-key"
```

| Get credentials | Environment or TOML field | Without it |
| --- | --- | --- |
| [Tavily](https://app.tavily.com/) | `TAVILY_API_KEY` | No Tavily search, extraction or mapping |
| [Firecrawl](https://www.firecrawl.dev/app/api-keys) | `FIRECRAWL_API_KEY` | No Firecrawl search, rendering or mapping. Site sitemaps still work without either provider |
| [Scrape.do](https://dashboard.scrape.do/) | `SCRAPEDO_API_KEY` | No Scrape.do fallback or `--network` |
| [GitHub](https://github.com/settings/tokens) | `GITHUB_TOKEN` | Lower anonymous limits for public issues, PRs and repos. Code search requires a token |
| [Wolfram Alpha](https://developer.wolframalpha.com/portal/myapps/) | `WOLFRAM_ALPHA_APPID` | No Wolfram queries |
| [TwitterAPI.io closure notice](https://twitterapi.io/) | `TWITTERAPI_API_KEY` | No new keys available. The client also accepts `TWITTERAPI_KEY_FILE` pointing to JSON with an `api_key` field |

For multiple keys use a comma-separated string in `TAVILY_API_KEYS`, `FIRECRAWL_API_KEYS` or `SCRAPEDO_API_KEYS`. In TOML these three fields also accept arrays of strings, e.g. `TAVILY_API_KEYS = ["key1", "key2"]`. Use strings for all other fields. Singular and plural values are merged and deduplicated. Keys rotate from a random starting point, skipping exhausted keys. Run `web status --refresh` after topping up. Plain `web status` reads local records and reports unknown balances as unknown.

Configured services can incur charges, including automatic fallbacks and `--read`.

**X search is unavailable.** TwitterAPI.io permanently discontinued its service on December 19, 2026. The CLI retains the original arguments and response format. Existing keys cannot retrieve new posts.

## Agents

Ensure the agent can find `web` on PATH. Copy [skills/menkar](https://github.com/MaribelHearm/menkar/blob/main/skills/menkar/SKILL.md) into its skills directory, for example from a checkout:

```sh
mkdir -p ~/.agents/skills
cp -R skills/menkar ~/.agents/skills/
```

You can also paste the skill body into agent instructions. The shared browser is not included in this repository. If you need logged-in sessions, human handoff and page interaction, build your own by following the [design guide (Chinese)](https://github.com/MaribelHearm/menkar/blob/main/docs/%E5%85%B1%E4%BA%AB%E6%B5%8F%E8%A7%88%E5%99%A8.md).

## Offline tests

Run from a checkout in a virtual environment. Dependency installation needs network access. Tests use fixtures and mock responses.

```sh
python -m pip install .
python -m unittest discover -s tests
```

## Releasing

For maintainers: bump the version in `pyproject.toml`, commit, then push a `v<version>` tag (for example `git tag -a v0.1.1 -m v0.1.1 && git push origin v0.1.1`). GitHub Actions runs the offline tests and package checks, then publishes to [PyPI](https://pypi.org/project/menkar/).
