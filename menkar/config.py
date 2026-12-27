"""服务商密钥池、读取护栏和缓存配置。"""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from threading import Lock
import tomllib
from typing import Callable, Mapping

from .util import ToolError, safe_bool, safe_float, safe_int

DEFAULT_FIRECRAWL_URL = "https://api.firecrawl.dev"

RETRIEVERS = ("tavily", "firecrawl", "ddgs")


def split_keys(*raw_values: str) -> list[str]:
    keys: list[str] = []
    for raw in raw_values:
        for key in (raw or "").split(","):
            key = key.strip()
            if key and key not in keys:
                keys.append(key)
    return keys


class KeyPool:
    """Round-robin over API keys; `start` spreads load across short-lived processes."""

    def __init__(self, keys: list[str], start: int = 0, exhausted: Callable[[str], bool] | None = None) -> None:
        self._keys = list(keys)
        self._index = start % len(self._keys) if self._keys else 0
        self._lock = Lock()
        self._exhausted = exhausted or (lambda key: False)

    def next(self) -> str | None:
        with self._lock:
            if not self._keys:
                return None
            for _ in self._keys:
                key = self._keys[self._index % len(self._keys)]
                self._index += 1
                if not self._exhausted(key):
                    return key
            return None

    @property
    def configured(self) -> bool:
        return bool(self._keys)

    @property
    def size(self) -> int:
        return len(self._keys)


@dataclass
class Settings:
    tavily_keys: list[str] = field(default_factory=list)
    firecrawl_keys: list[str] = field(default_factory=list)
    firecrawl_url: str = DEFAULT_FIRECRAWL_URL
    scrapedo_keys: list[str] = field(default_factory=list)
    wolfram_appid: str = ""
    github_token: str = ""
    twitterapi_key: str = ""
    ddgs_timeout_s: float = 20.0
    allow_private_fetch: bool = False
    allow_fetch_hosts: frozenset[str] = frozenset()
    fake_ip_networks: tuple[str, ...] = ("198.18.0.0/15",)
    retention_days: int = 30
    cache_ttl_s: int = 600

    @classmethod
    def load(cls, config: str | None = None) -> "Settings":
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        path = Path(config).expanduser() if config else base / "menkar/config.toml"
        if not config and not path.exists():
            return cls.from_env()
        try:
            with path.open("rb") as stream:
                values = tomllib.load(stream)
        except tomllib.TOMLDecodeError as exc:
            raise ToolError(f"配置文件 {path} 格式错误：{exc}", "CONFIG") from exc
        for name, value in values.items():
            if isinstance(value, str):
                continue
            if name in ("TAVILY_API_KEYS", "FIRECRAWL_API_KEYS", "SCRAPEDO_API_KEYS"):
                if not isinstance(value, list) or not all(isinstance(key, str) for key in value):
                    raise ToolError(f"{name} 必须是字符串或字符串数组", "CONFIG")
                values[name] = ",".join(value)
            else:
                raise ToolError(f"{name} 必须是字符串", "CONFIG")
        return cls.from_env({**values, **os.environ})

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if environ is None else environ

        def get(name: str) -> str:
            return env.get(name, "").strip()

        twitterapi_key = get("TWITTERAPI_API_KEY")
        if not twitterapi_key and get("TWITTERAPI_KEY_FILE"):
            try:
                twitterapi_key = json.loads(Path(get("TWITTERAPI_KEY_FILE")).expanduser().read_text())["api_key"]
                if not isinstance(twitterapi_key, str) or not twitterapi_key.strip():
                    raise ValueError
                twitterapi_key = twitterapi_key.strip()
            except (OSError, ValueError, KeyError, TypeError):
                raise ToolError("TWITTERAPI_KEY_FILE 必须指向含 api_key 的凭据 JSON", "CONFIG") from None

        return cls(
            tavily_keys=split_keys(get("TAVILY_API_KEYS"), get("TAVILY_API_KEY")),
            firecrawl_keys=split_keys(get("FIRECRAWL_API_KEYS"), get("FIRECRAWL_API_KEY")),
            firecrawl_url=(get("FIRECRAWL_API_URL") or DEFAULT_FIRECRAWL_URL).rstrip("/"),
            scrapedo_keys=split_keys(get("SCRAPEDO_API_KEYS"), get("SCRAPEDO_API_KEY")),
            wolfram_appid=get("WOLFRAM_ALPHA_APPID"),
            github_token=get("GITHUB_TOKEN"),
            twitterapi_key=twitterapi_key,
            ddgs_timeout_s=min(30.0, max(1.0, safe_float(get("MENKAR_SEARCH_DDGS_TIMEOUT_S") or 20.0, 20.0))),
            allow_private_fetch=safe_bool(get("MENKAR_FETCH_ALLOW_PRIVATE"), False),
            allow_fetch_hosts=frozenset(h.lower() for h in split_keys(get("MENKAR_FETCH_ALLOW_HOSTS"))),
            fake_ip_networks=tuple(split_keys(get("MENKAR_FETCH_FAKE_IP_CIDRS"))) or ("198.18.0.0/15",),
            retention_days=safe_int(get("MENKAR_SEARCH_RETENTION_DAYS") or 30, 30, 0),
            cache_ttl_s=safe_int(get("MENKAR_SEARCH_CACHE_TTL_S") or 600, 600, 0),
        )
