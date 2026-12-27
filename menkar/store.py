"""运行目录、原子 JSON 写入和默认 30 天保留期。"""
import json
from datetime import datetime, timezone
from pathlib import Path
import shutil
import time
import uuid


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        temp.chmod(0o600)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def prune_state(state, retention_days, cache_ttl=600, now=None):
    if retention_days <= 0:
        return
    root, now = Path(state), time.time() if now is None else now
    marker = root / ".last-prune"
    if marker.exists() and now - marker.stat().st_mtime < 86400:
        return
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker.touch()
    cutoff = datetime.fromtimestamp(now - retention_days * 86400, timezone.utc).strftime("%Y%m%d")
    for date_dir in (root / "runs").glob("*"):
        if date_dir.is_dir() and not date_dir.is_symlink() and len(date_dir.name) == 8 and date_dir.name.isdigit() and date_dir.name < cutoff:
            shutil.rmtree(date_dir)
    for entry in (root / "cache").glob("*.json"):
        if entry.stat().st_mtime < now - cache_ttl:
            entry.unlink(missing_ok=True)
