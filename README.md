# menkar

[English](https://github.com/MaribelHearm/menkar/blob/main/README.en.md) · [Agent skill](https://github.com/MaribelHearm/menkar/blob/main/skills/menkar/SKILL.md) · [MIT](https://github.com/MaribelHearm/menkar/blob/main/LICENSE) · [PyPI](https://pypi.org/project/menkar/)

一个给人和 agent 用的本地搜索命令 `web`。可以一次搜几个问题，合并重复网址，顺手把前几篇正文存成文件。终端只显示摘要、来源和文件路径。Menkar 是鲸鱼座的天囷一。

## 30 秒上手

需要 Linux 或 macOS、Python 3.11+ 和 [pipx](https://pipx.pypa.io/stable/installation/)。确保 pipx 的命令目录已加入 PATH。无需 Docker 或 API key。

```sh
pipx install menkar
web --help
web search "Python asyncio" -n 3
web fetch https://example.com -o example.md
cat example.md
```

想用 GitHub 上最新的版本：`pipx install git+https://github.com/MaribelHearm/menkar`。

每个子命令的 `--help` 先给例子，再列全部参数。比如 `web search --help`。

## 按任务选命令

| 想做什么 | 例子 |
| --- | --- |
| 并发检索并读前两篇 | `web search "asyncio TaskGroup" "asyncio gather" --read 2` |
| 限定引擎、站点和时间 | `web search "release" --engine tavily,firecrawl --site python.org --fresh month` |
| 读网页或带文字层的 PDF | `web fetch https://example.com --grep domain` |
| 找站内页面 | `web map https://docs.python.org --limit 5` |
| 查 GitHub 问题单 | `web github "timeout" --repo python/cpython --issues -n 3` |
| 计算和换算 | `web wolfram "100 USD to CNY" --short` |
| X 搜索（上游已停服） | `web twitter search "from:OpenAI -filter:replies" --sort top` |
| 现查额度 | `web status --refresh --verbose` |

- **搜索**最多并发 6 条原始查询。默认用 DDGS，加上配置了 key 的 Tavily、Firecrawl。各家结果按网址合并，按各榜单排名的倒数加权排序。用 `--engine` 限定引擎，例如 `--engine ddgs`。DDGS（也写作 `ddg` 或 `duckduckgo`）使用自动选源，可能把查询发给 DuckDuckGo 以外的公开引擎。遇到限流、验证或超时，请看“各家状态”。
- **读取**先直连并在本地提取正文，质量不合格再依次尝试 Tavily、Firecrawl、Scrape.do、互联网档案馆的时光机。多个网址先并发直连，再批量提取。直连返回 404/410 时只查存档。存档会标日期。`--via` 调整优先顺序，`--grep` 只过滤预览。默认阻止内网目标。
- **结果**加 `--json` 输出一行 JSON。完整记录在输出指向的 `result.json`，含查询、尝试过程和上游响应，分享前请检查敏感内容。`-o` 另存正文或链接，多文件用目录，覆盖须加 `--force`。部分成功会标“部分降级”，失败或另存失败退出码为 2。
- **存储**默认在 `~/.local/state/menkar/`，遵循 `XDG_STATE_HOME`。结果保留 30 天，相同成功请求缓存 10 分钟。网页搜索和 X 搜索可用 `--no-cache` 重查。

## 可选的 key

只配要用的服务。设置环境变量，或创建仅自己可读的 `~/.config/menkar/config.toml`（遵循 `XDG_CONFIG_HOME`）。同名环境变量优先。`web --config 文件 search "关键词"` 可指定其他配置文件。

```toml
TAVILY_API_KEY = "换成你的密钥"
```

| 申请入口 | 环境变量或 TOML 字段 | 不配置时 |
| --- | --- | --- |
| [Tavily](https://app.tavily.com/) | `TAVILY_API_KEY` | 不用这家的搜索、正文提取和 map |
| [Firecrawl](https://www.firecrawl.dev/app/api-keys) | `FIRECRAWL_API_KEY` | 不用这家的搜索、渲染和 map。两家都没配时 map 仍可读取网站的 sitemap |
| [Scrape.do](https://dashboard.scrape.do/) | `SCRAPEDO_API_KEY` | 无该读取渠道，不能用 `--network` |
| [GitHub](https://github.com/settings/tokens) | `GITHUB_TOKEN` | 公开 issue、PR、仓库可匿名查，限额较低。代码搜索需 token |
| [Wolfram\|Alpha](https://developer.wolframalpha.com/portal/myapps/) | `WOLFRAM_ALPHA_APPID` | 无法用 `wolfram` |
| [TwitterAPI.io 停服公告](https://twitterapi.io/) | `TWITTERAPI_API_KEY` | 已停服，无法申请新 key。原配置也接受 `TWITTERAPI_KEY_FILE` 指向含 `api_key` 的 JSON 文件 |

前三家可改用 `TAVILY_API_KEYS`、`FIRECRAWL_API_KEYS`、`SCRAPEDO_API_KEYS`，多个值用英文逗号分隔。TOML 中这三个字段也接受字符串数组，例如 `TAVILY_API_KEYS = ["key1", "key2"]`。其他字段请用字符串。单数和复数会合并去重。随机选起点后轮换，跳过已知耗尽的 key。充值后用 `web status --refresh` 更新。普通 `web status` 只读本地记录，未知余额不作估算。

配置后，请求可能消耗额度，包括 `--read` 和自动回退。

**X 搜索暂不可用。** TwitterAPI.io 已于 2026-12-19 永久停服。保留 `web twitter search` 的参数和结果格式，现有 key 也无法取到新结果。

## 给 agent 用

让 agent 能在 PATH 中找到 `web`，把 [skills/menkar](https://github.com/MaribelHearm/menkar/blob/main/skills/menkar/SKILL.md) 整个目录复制到它的技能目录。比如在仓库根目录运行：

```sh
mkdir -p ~/.agents/skills
cp -R skills/menkar ~/.agents/skills/
```

也可以直接把技能文件的正文放进 agent 指令。共享浏览器不在本仓库。需要保留登录、人工接管和页面交互时，可按[共享浏览器设计](https://github.com/MaribelHearm/menkar/blob/main/docs/%E5%85%B1%E4%BA%AB%E6%B5%8F%E8%A7%88%E5%99%A8.md)自行搭建。

## 离线测试

在仓库根目录的虚拟环境运行。安装依赖需要联网，测试使用本地样本和模拟响应。

```sh
python -m pip install .
python -m unittest discover -s tests
```

## 发布新版本

给维护者：改 `pyproject.toml` 里的版本号，提交后打 `v<版本号>` 标签并推送（比如 `git tag -a v0.1.1 -m v0.1.1 && git push origin v0.1.1`）。GitHub Actions 会先跑离线测试、打包检查，通过后自动发到 [PyPI](https://pypi.org/project/menkar/)。
