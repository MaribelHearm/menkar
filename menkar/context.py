"""一次请求的服务商、完整记录和全文保存函数。"""
from dataclasses import dataclass, field
from typing import Callable

from .backends import Backends
from .config import Settings


@dataclass
class Context:
    settings: Settings
    backends: Backends
    sink: Callable | None = None
    details: dict = field(default_factory=dict)

    @classmethod
    def create(cls, settings=None, sink=None, quota_path=None):
        settings = settings or Settings.from_env()
        return cls(settings, Backends(settings, quota_path=quota_path), sink)

    def save(self, url, content, via, *, accepted=True, main=True, grep=None):
        content = str(content or "")
        metadata = dict(url=url, via=via, accepted=accepted, main=main)
        saved = self.sink(metadata, content) if self.sink is not None else {}
        preview = "\n\n".join(p for p in content.split("\n\n") if grep.casefold() in p.casefold()) if grep else content
        return {**saved, **{k: v for k, v in {"chars": len(content), "preview": preview[:1500]}.items() if v}}
