"""Approvals log: a small JSON file recording approved dialogs.

Every time an approval button in the Gemini UI is clicked through
this server — by the auto-approve mechanism (see gemini_driver's
_auto_approve_pass) or by a human via gemini_approve (see
pending_approvals.py) — one entry is appended here: {account,
chat_id, button_text, dialog_text, matched_actions, actor, at}.
The "actor" field says who approved: "auto" or "manual" (manual
entries also carry the pending entry's approval_id).
gemini_get_approvals reads this file, so the record of what was
approved on the user's behalf is always auditable — and readable
while every browser is down.

Storage: one JSON file (env APPROVALS_FILE, default
/data/approvals.json — under the Altare data folder, so it
survives redeploys), shaped {"version": 1, "entries": [...]} in
chronological order.

Robustness rules (same as the jobs ledger):
  - Writes are atomic-ish: serialise to a temp file in the same
    directory, then os.replace() over the target.
  - Corruption-tolerant: an unreadable / malformed / wrong-shaped
    file loads as an EMPTY log (the corrupt file is left in
    place; the next save overwrites it). Loading never raises, so
    a bad log can never crash a tool call.
  - Bounded: dialog text truncated to 300 chars, entries to the
    last 500 overall (oldest dropped).
"""

from __future__ import annotations

import json
import os
import threading
import time

LOG_VERSION = 1
MAX_DIALOG_CHARS = 300
MAX_BUTTON_CHARS = 80
MAX_ENTRIES = 500
DEFAULT_LIST_LIMIT = 100


def _trunc(value, limit: int) -> str:
    text = "" if value is None else str(value)
    return text[:limit]


class ApprovalsLog:
    """Thread-safe JSON-file log of auto-approved dialogs."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()

    # -- storage -----------------------------------------------------

    def _empty(self) -> dict:
        return {"version": LOG_VERSION, "entries": []}

    def _load(self) -> dict:
        """Load the log; ANY problem (missing file, bad JSON,
        wrong shape) yields a fresh empty log. Never raises."""
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:  # noqa: BLE001 - corruption-tolerant by design
            return self._empty()
        if not isinstance(data, dict) \
                or not isinstance(data.get("entries"), list):
            return self._empty()
        entries = [entry for entry in data["entries"]
                   if isinstance(entry, dict)]
        return {"version": LOG_VERSION, "entries": entries}

    def _save(self, data: dict) -> None:
        """Atomic-ish write: temp file in the same dir + os.replace.
        A failed save is swallowed (printed) — the log is a record,
        never a reason to fail the operation it records."""
        try:
            directory = os.path.dirname(self.path) or "."
            os.makedirs(directory, exist_ok=True)
            tmp = f"{self.path}.tmp-{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception as exc:  # noqa: BLE001 - never crash a caller
            print(f"[approvals-log] save to {self.path} failed: "
                  f"{exc!r}", flush=True)

    # -- mutation ------------------------------------------------------

    def record(self, account: str | None, chat_id: str | None,
               button_text: str, dialog_text: str,
               matched_actions=None, actor: str = "auto",
               approval_id: str | None = None) -> dict:
        """Append one approval entry and return it (the entry
        carries its own "at" timestamp). matched_actions is the
        whitelist layer's record of which action words the dialog
        named (e.g. ["push", "実行"] or ["送信+プロンプト"]) —
        empty for a generic ask that named none.

        actor distinguishes WHO approved: "auto" (the driver's
        auto-approve mechanism — the default, and what entries
        recorded before this field existed mean) or "manual" (a
        human approved a pending dialog through gemini_approve;
        approval_id then carries the pending-approvals entry id
        the approval came from)."""
        entry = {"account": account, "chat_id": chat_id,
                 "button_text": _trunc(button_text, MAX_BUTTON_CHARS),
                 "dialog_text": _trunc(dialog_text, MAX_DIALOG_CHARS),
                 "matched_actions": [str(word) for word
                                     in (matched_actions or [])][:10],
                 "actor": str(actor or "auto"),
                 "at": time.time()}
        if approval_id is not None:
            entry["approval_id"] = str(approval_id)
        with self._lock:
            data = self._load()
            data["entries"].append(entry)
            data["entries"] = data["entries"][-MAX_ENTRIES:]
            self._save(data)
        return dict(entry)

    # -- reads ---------------------------------------------------------

    def list_entries(self, account: str | None = None,
                     chat_id: str | None = None,
                     limit: int = DEFAULT_LIST_LIMIT) -> list[dict]:
        """Recorded auto-approvals, newest first. Filters: one
        account label, and/or one chat id. `limit` caps the count
        (<=0 means no cap beyond the stored maximum)."""
        data = self._load()
        out = [entry for entry in data["entries"]
               if (account is None
                   or entry.get("account") == account)
               and (chat_id is None
                    or entry.get("chat_id") == chat_id)]
        out.reverse()
        if limit and limit > 0:
            out = out[:limit]
        return [dict(entry) for entry in out]
