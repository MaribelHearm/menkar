"""Provider quota snapshots and key eligibility, shared by every paid backend.

Only opaque key IDs are persisted. Unknown/stale data never invents a balance. A 402
(or Tavily's 432) marks a key exhausted until the next usage query. Usage snapshots
live outside the result cache: known values expire after ten minutes, failed probes
after one minute. Last known values are informational, never key eligibility inputs.
"""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import logging
import fcntl
import hashlib
import json
from pathlib import Path
import time
import uuid

import httpx

from .util import ToolError


_sensitive_request = ContextVar('quota_sensitive_request', default=False)


class _RequestLogFilter(logging.Filter):
    def filter(self, record):
        return not _sensitive_request.get()


logging.getLogger('httpx').addFilter(_RequestLogFilter())


@contextmanager
def private_request_log():
    """Suppress httpx URL logs only in this task while sending a query credential."""
    token = _sensitive_request.set(True)
    try:
        yield
    finally:
        _sensitive_request.reset(token)


TTL = 600
FAILURE_TTL = 60
PROVIDERS = ("tavily", "firecrawl", "scrapedo")


class QuotaExhausted(ToolError):
    def __init__(self, provider):
        super().__init__(f"{provider}: quota_exhausted", "QUOTA")


def key_id(key):
    return hashlib.sha256(key.encode()).hexdigest()[:20]


def quota_error(provider, response):
    if response.status_code == 402 or (provider == "tavily" and response.status_code == 432):
        return True
    # 429 can also be a transient rate limit. Only explicit quota wording exhausts a key.
    text = response.text.lower()[:4000]
    return response.status_code in (400, 403, 429) and any(
        phrase in text for phrase in ("insufficient credits", "credits exhausted", "quota exceeded",
                                      "monthly limit exceeded", "credit balance is too low", "not enough credits"))


def usage_fields(payload):
    """Keep reported usage; never infer an actual charge from a pricing table."""
    out = {}
    if not isinstance(payload, dict):
        return out
    for section in (payload, payload.get("data"), (payload.get("data") or {}).get("metadata")
                    if isinstance(payload.get("data"), dict) else None):
        if isinstance(section, dict):
            for key in ("usage", "credits_used", "creditsUsed", "credits", "cost"):
                if key in section:
                    out[key] = section[key]
    return out


def _number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _with_last_known(entry, previous):
    if entry.get("status") != "unknown":
        return entry
    last_known = ({"remaining": previous["remaining"], "checked_at": previous["checked_at"]}
                  if previous.get("status") == "known" else previous.get("last_known"))
    return {**entry, "last_known": last_known} if last_known is not None else entry


def parse_usage(provider, payload):
    """Strict, documented usage fields. Unknown formats stay unknown, never zero."""
    if provider == "tavily":
        key = payload.get("key") or {}
        key_used, key_limit = _number(key.get("usage")), _number(key.get("limit"))
        account = payload.get("account") or {}
        plan_used, plan_limit = _number(account.get("plan_usage")), _number(account.get("plan_limit"))
        paygo_used, paygo_limit = _number(account.get("paygo_usage")), _number(account.get("paygo_limit"))
        if key_limit is None:
            used, limit = plan_used, plan_limit
        else:
            used, limit = key_used, key_limit
        remaining = max(0, limit - used) if used is not None and limit is not None else None
        if key_limit is None and plan_used is not None and plan_limit is not None and paygo_limit is not None and paygo_used is not None:
            account_remaining = max(0, plan_limit - plan_used) + max(0, paygo_limit - paygo_used)
            remaining = account_remaining
        if remaining is not None:
            return {"status": "known", "used": used, "limit": limit, "remaining": remaining,
                    "account_plan_used": plan_used, "account_plan_limit": plan_limit}
    elif provider == "firecrawl":
        data = payload.get("data") or {}
        remaining = _number(data.get("remainingCredits"))
        if remaining is not None:
            return {"status": "known", "remaining": remaining, "reset_at": data.get("billingPeriodEnd")}
    elif provider == "scrapedo":
        remaining = _number(payload.get("RemainingMonthlyRequest"))
        if remaining is not None:
            return {"status": "known", "remaining": remaining}
    return {"status": "unknown", "reason": "unrecognized_usage_response"}


class QuotaState:
    def __init__(self, settings, path=None):
        self.settings = settings
        self.path = Path(path) if path is not None else None
        self.keys = {p: getattr(settings, p + "_keys") for p in PROVIDERS}
        self._memory_updates = {}
        self.entries = self._read()
        self._refresh_lock = asyncio.Lock()

    def _read(self):
        current = getattr(self, "entries", {})
        if self.path is not None:
            try:
                value = json.loads(self.path.read_text())
                current = value if isinstance(value, dict) else {}
            except (OSError, ValueError):
                pass
        # A readable old snapshot must not undo updates that could not be written.
        # Newer persisted observations (including a later usage query) still win.
        for provider, entries in self._memory_updates.items():
            saved = current.setdefault(provider, {})
            for key, entry in entries.items():
                if entry.get("observed_at", 0) >= saved.get(key, {}).get("observed_at", 0):
                    saved[key] = entry
        return current

    @contextmanager
    def _locked(self):
        if self.path is None:
            yield
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _update(self, provider, key, entry):
        try:
            self._persist(provider, key, entry)
        except OSError:
            # Quota reporting is best effort; a read-only/full state filesystem must
            # not turn an otherwise valid provider operation into a failure.
            previous = self._read().get(provider, {}).get(key_id(key), {})
            entry = _with_last_known(entry, previous)
            pending = self._memory_updates.setdefault(provider, {})
            if entry.get("observed_at", 0) >= pending.get(key_id(key), {}).get("observed_at", 0):
                pending[key_id(key)] = entry
            self.entries = self._read()
            self.storage_warning = "quota_state_write_failed"

    def _persist(self, provider, key, entry):
        with self._locked():
            current = self._read()
            entries = current.setdefault(provider, {})
            previous = entries.get(key_id(key), {})
            # A usage request started before a concurrent 402 must not undo that mark.
            if previous.get("observed_at", 0) > entry.get("observed_at", 0):
                self.entries = current
                return
            entries[key_id(key)] = _with_last_known(entry, previous)
            if self.path is not None:
                temp = self.path.with_name(self.path.name + "." + uuid.uuid4().hex + ".tmp")
                try:
                    temp.write_text(json.dumps(current))
                    temp.chmod(0o600)
                    temp.replace(self.path)
                finally:
                    temp.unlink(missing_ok=True)
            self.entries = current

    def exhausted(self, provider, key):
        # Reload so other CLI processes' 402 marks also take effect before choosing a key.
        self.entries = self._read()
        item = self.entries.get(provider, {}).get(key_id(key), {})
        return item.get("status") == "known" and item.get("remaining") == 0

    def provider_exhausted(self, provider):
        keys = self.keys.get(provider, [])
        return bool(keys) and all(self.exhausted(provider, key) for key in keys)

    def mark_exhausted(self, provider, key):
        now = time.time()
        self._update(provider, key, {"status": "known", "remaining": 0, "reason": "upstream_quota_error",
                                     "checked_at": now, "observed_at": now})

    async def refresh(self, backends, *, force=False):
        async with self._refresh_lock:
            self.entries = self._read()
            now = time.time()
            jobs = []
            for provider, keys in self.keys.items():
                for key in keys:
                    entry = self.entries.get(provider, {}).get(key_id(key), {})
                    ttl = TTL if entry.get("status") == "known" else FAILURE_TTL
                    if force or not entry or now - entry.get("checked_at", 0) >= ttl:
                        jobs.append((provider, key))

            async def query(provider, key):
                began = time.time()
                try:
                    async with backends.client(timeout=15.0) as client:
                        if provider == "tavily":
                            response = await client.get("https://api.tavily.com/usage", headers={"Authorization": f"Bearer {key}"})
                        elif provider == "firecrawl":
                            response = await client.get(f"{self.settings.firecrawl_url}/v2/team/credit-usage",
                                                        headers={"Authorization": f"Bearer {key}"})
                        else:
                            with private_request_log():
                                response = await client.get("https://api.scrape.do/info", params={"token": key})
                        response.raise_for_status()
                        entry = parse_usage(provider, response.json())
                except (httpx.HTTPError, ValueError) as exc:
                    entry = {"status": "unknown", "reason": type(exc).__name__}
                self._update(provider, key, {**entry, "checked_at": time.time(), "observed_at": began})

            await asyncio.gather(*(query(p, key) for p, key in jobs))
        return self.report()

    def report(self):
        self.entries = self._read()
        report = {}
        for provider, keys in self.keys.items():
            entries = [{"key": i + 1, **self.entries.get(provider, {}).get(key_id(key), {"status": "unknown"})}
                       for i, key in enumerate(keys)]
            known = bool(entries) and all(e.get("status") == "known" for e in entries)
            report[provider] = {"status": "known" if known else "unknown", "keys": entries,
                                "remaining": sum(e["remaining"] for e in entries) if known else None}
            if not keys:
                report[provider]["reason"] = "missing_credentials"
        return {"ttl_seconds": TTL, "failure_ttl_seconds": FAILURE_TTL, **report,
                **({"warning": self.storage_warning} if hasattr(self, "storage_warning") else {})}
