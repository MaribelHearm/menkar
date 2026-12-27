"""按 UTC 日期清理过期运行目录，每天最多一次。"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from menkar.store import prune_state


class RetentionTests(unittest.TestCase):
    def test_prune_removes_only_expired_and_runs_daily(self):
        with tempfile.TemporaryDirectory() as state:
            root = Path(state)
            now = datetime.now(timezone.utc)
            old = root / 'runs' / (now - timedelta(days=40)).strftime('%Y%m%d') / 's-old'
            current = root / 'runs' / now.strftime('%Y%m%d') / 's-current'
            for directory in (old, current):
                directory.mkdir(parents=True)
                (directory / 'result.json').write_text('{}')
            prune_state(root, 30, now=now.timestamp())
            self.assertFalse(old.exists())
            self.assertTrue(current.exists())
            old.mkdir(parents=True)
            prune_state(root, 30, now=now.timestamp() + 60)
            self.assertTrue(old.exists())
            prune_state(root, 0, now=now.timestamp() + 90000)
            self.assertTrue(old.exists())
