"""Jobs ledger: a small JSON file recording Gemini operations.

Every gemini_send_prompt (single or batch) records a job:
{account, chat_id, prompt, task_mode, model, state, latest_reply,
error, created_at, updated_at, events[]}. gemini_get_state updates
the job's state/reply. The ledger powers gemini_get_jobs /
gemini_get_history (which read from DISK, so they work while every
browser is down) and gemini_retry (which finds the last failed send
for an account/chat).

Storage: one JSON file (env JOBS_FILE, default /data/jobs.json —
under the Altare data folder, so it survives redeploys), shaped
{"version": 1, "accounts": {"<label>": {"<chat_id>": {job}}}}.

The same file also carries two supervision side-tables (kept in
the ledger file so they inherit its persistence + atomic-write
rules):
  - "cursors": gemini_get_delta read cursors, per account/chat
    (see supervision.DeltaTracker / snapshot_to_cursor) — a
    server restart resumes delta reads where they left off.
  - "fingerprints": recent send fingerprints (account, chat,
    sha256 of the prompt, timestamp) powering the send_prompt
    double-post guard — a repeat send inside the window is
    verified against the chat before anything is reposted.
    Bounded to the last MAX_FINGERPRINTS_PER_ACCOUNT per account.

Robustness rules:
  - Writes are atomic-ish: serialise to a temp file in the same
    directory, then os.replace() over the target.
  - Corruption-tolerant: an unreadable / malformed / wrong-shaped
    file loads as an EMPTY ledger (the corrupt file is left in
    place; the next save overwrites it). Loading never raises, so
    a bad ledger can never crash a tool call.
  - Bounded: prompts truncated to 500 chars, replies to 2000,
    events to the last 50 per job, jobs to the last 200 per
    account (oldest by updated_at dropped).
"""

from __future__ import annotations

import json
import os
import threading
import time

LEDGER_VERSION = 1
MAX_PROMPT_CHARS = 500
MAX_REPLY_CHARS = 2000
MAX_EVENTS_PER_JOB = 50
MAX_JOBS_PER_ACCOUNT = 200
MAX_FINGERPRINTS_PER_ACCOUNT = 100

# States gemini_retry treats as "the send failed — worth retrying".
# "send_unconfirmed" is a send that returned without a chat id ever
# appearing in the URL (the prompt may or may not have landed — the
# retry path verifies against the chat before resending anything).
FAILED_STATES = ("error", "send_unconfirmed")


def _trunc(value, limit: int) -> str:
    text = "" if value is None else str(value)
    return text[:limit]


class JobsLedger:
    """Thread-safe JSON-file ledger of Gemini send/state jobs."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._counter = 0

    # -- storage -----------------------------------------------------

    def _empty(self) -> dict:
        return {"version": LEDGER_VERSION, "accounts": {},
                "cursors": {}, "fingerprints": {}}

    @staticmethod
    def _dict_of_dicts(value) -> dict:
        """A {label: {key: dict}} side-table, shape-checked:
        anything else reads as empty."""
        if not isinstance(value, dict):
            return {}
        out = {}
        for label, bucket in value.items():
            if isinstance(bucket, dict):
                out[label] = {key: item for key, item
                              in bucket.items()
                              if isinstance(item, dict)}
        return out

    def _load(self) -> dict:
        """Load the ledger; ANY problem (missing file, bad JSON,
        wrong shape) yields a fresh empty ledger. Never raises."""
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:  # noqa: BLE001 - corruption-tolerant by design
            return self._empty()
        if not isinstance(data, dict) \
                or not isinstance(data.get("accounts"), dict):
            return self._empty()
        # Drop account buckets that are not dicts of dicts.
        accounts = {}
        for label, jobs in data["accounts"].items():
            if isinstance(jobs, dict):
                accounts[label] = {
                    cid: job for cid, job in jobs.items()
                    if isinstance(job, dict)}
        return {"version": LEDGER_VERSION, "accounts": accounts,
                "cursors": self._dict_of_dicts(data.get("cursors")),
                "fingerprints": self._dict_of_dicts(
                    data.get("fingerprints"))}

    def _save(self, data: dict) -> None:
        """Atomic-ish write: temp file in the same dir + os.replace.
        A failed save is swallowed (printed) — the ledger is a
        record, never a reason to fail the operation it records."""
        try:
            directory = os.path.dirname(self.path) or "."
            os.makedirs(directory, exist_ok=True)
            tmp = f"{self.path}.tmp-{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception as exc:  # noqa: BLE001 - never crash a caller
            print(f"[jobs-ledger] save to {self.path} failed: {exc!r}",
                  flush=True)

    # -- mutation ------------------------------------------------------

    def _key_for(self, chat_id: str | None) -> str:
        if chat_id:
            return chat_id
        self._counter += 1
        return f"unresolved-{int(time.time())}-{self._counter}"

    def _upsert(self, data: dict, account: str, chat_id: str | None,
                fields: dict, event_state: str,
                event_note: str | None = None) -> dict:
        jobs = data["accounts"].setdefault(account, {})
        key = self._key_for(chat_id)
        now = time.time()
        job = jobs.get(key)
        if job is None:
            job = {"account": account, "chat_id": chat_id,
                   "op": "send", "prompt": "", "task_mode": False,
                   "model": None, "state": "unknown",
                   "latest_reply": "", "error": None,
                   "created_at": now, "updated_at": now, "events": []}
            jobs[key] = job
        job.update(fields)
        job["updated_at"] = now
        event = {"ts": now, "state": event_state}
        if event_note:
            event["note"] = _trunc(event_note, 300)
        job.setdefault("events", []).append(event)
        job["events"] = job["events"][-MAX_EVENTS_PER_JOB:]
        # Bound the account's job count (oldest updated dropped).
        if len(jobs) > MAX_JOBS_PER_ACCOUNT:
            by_age = sorted(jobs.items(),
                            key=lambda kv: kv[1].get("updated_at", 0))
            for old_key, _ in by_age[:len(jobs) - MAX_JOBS_PER_ACCOUNT]:
                del jobs[old_key]
        return job

    def record_send(self, account: str, chat_id: str | None,
                    prompt: str, task_mode: bool, model: str | None,
                    state: str, error: str | None = None) -> dict:
        """Record (or update) the job for a send attempt."""
        with self._lock:
            data = self._load()
            job = self._upsert(
                data, account, chat_id,
                {"op": "send",
                 "prompt": _trunc(prompt, MAX_PROMPT_CHARS),
                 "task_mode": bool(task_mode), "model": model,
                 "state": state,
                 "error": _trunc(error, 300) if error else None},
                event_state=state,
                event_note=error)
            self._save(data)
            return dict(job)

    def update_state(self, account: str, chat_id: str, state: str,
                     latest_reply: str | None = None,
                     error: str | None = None) -> dict:
        """Update a job from a get_state observation. Creates a
        minimal "observed" job when the chat was never sent through
        this server, so get_history still has something honest to
        show."""
        with self._lock:
            data = self._load()
            fields: dict = {"state": state}
            if latest_reply is not None:
                fields["latest_reply"] = _trunc(latest_reply,
                                                MAX_REPLY_CHARS)
            if error is not None:
                fields["error"] = _trunc(error, 300)
            jobs = data["accounts"].setdefault(account, {})
            if chat_id not in jobs:
                fields["op"] = "observed"
            job = self._upsert(data, account, chat_id, fields,
                                event_state=state)
            self._save(data)
            return dict(job)

    # -- reads ---------------------------------------------------------

    def list_jobs(self, account: str | None = None) -> list[dict]:
        """All recorded jobs (newest activity first). With `account`,
        only that account's; without, every account's."""
        data = self._load()
        out: list[dict] = []
        labels = [account] if account else sorted(data["accounts"])
        for label in labels:
            out.extend(data["accounts"].get(label, {}).values())
        out.sort(key=lambda j: j.get("updated_at", 0), reverse=True)
        return [dict(job) for job in out]

    def get_job(self, account: str, chat_id: str) -> dict | None:
        data = self._load()
        job = data["accounts"].get(account, {}).get(chat_id)
        return dict(job) if job else None

    def get_history(self, account: str, chat_id: str) -> dict | None:
        """The recorded job (incl. its event history) for one chat,
        or None when this server never recorded anything for it."""
        return self.get_job(account, chat_id)

    def latest_failed(self, account: str,
                      chat_id: str | None = None) -> dict | None:
        """The most recently updated FAILED job (state in
        FAILED_STATES) for an account — optionally restricted to one
        chat — or None when there is nothing to retry."""
        jobs = [job for job in self.list_jobs(account)
                if job.get("state") in FAILED_STATES
                and (chat_id is None or job.get("chat_id") == chat_id)]
        return jobs[0] if jobs else None

    # -- delta cursors (supervision side-table) ---------------------

    def get_cursor(self, account: str,
                   chat_id: str) -> dict | None:
        """The persisted gemini_get_delta cursor for one chat, or
        None. Shape is supervision.snapshot_to_cursor's; the
        ledger stores it opaquely."""
        data = self._load()
        cursor = data["cursors"].get(account, {}).get(chat_id)
        return dict(cursor) if cursor else None

    def set_cursor(self, account: str, chat_id: str,
                   cursor: dict) -> None:
        """Persist one chat's delta cursor. Best-effort like every
        ledger write — a failed save never fails the read it
        belongs to."""
        with self._lock:
            data = self._load()
            data["cursors"].setdefault(account, {})[chat_id] = \
                dict(cursor)
            self._save(data)

    # -- send fingerprints (double-post guard side-table) -----------

    def record_fingerprint(self, account: str, chat_key: str,
                           fingerprint: str,
                           ts: float | None = None) -> None:
        """Remember one successful send's fingerprint (see
        supervision.send_fingerprint) under its account, keyed by
        the fingerprint itself: {chat, ts}. Bounded per account
        (oldest by ts dropped)."""
        with self._lock:
            data = self._load()
            bucket = data["fingerprints"].setdefault(account, {})
            bucket[fingerprint] = {
                "chat": chat_key,
                "ts": float(ts if ts is not None else time.time())}
            if len(bucket) > MAX_FINGERPRINTS_PER_ACCOUNT:
                by_age = sorted(
                    bucket.items(),
                    key=lambda kv: kv[1].get("ts", 0))
                for old_key, _ in by_age[
                        :len(bucket) - MAX_FINGERPRINTS_PER_ACCOUNT]:
                    del bucket[old_key]
            self._save(data)

    def find_fingerprint(self, account: str, chat_key: str,
                         fingerprint: str, within_seconds: float,
                         now: float | None = None) -> dict | None:
        """The stored fingerprint entry when THIS account sent
        THIS prompt to THIS chat within the window — the trigger
        for send_prompt's verify-before-repost guard — else
        None."""
        data = self._load()
        entry = data["fingerprints"].get(account, {}).get(
            fingerprint)
        if not entry or entry.get("chat") != chat_key:
            return None
        current = float(now if now is not None else time.time())
        if current - float(entry.get("ts") or 0) > within_seconds:
            return None
        return dict(entry)
