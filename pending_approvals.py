"""Pending approvals: dialogs the driver detected but did NOT
auto-approve, kept on disk for a human to decide on.

When a state pass (gemini_get_state, a send's post-send
observation, or a resident-watcher poll) surfaces a
pending_dialog — a confirmation card the auto-approve mechanism
must not click on its own (payment/consent/credential/destructive
wording, a specific action outside the whitelist, or clicking
disabled) — the driver records it here via observe(). A human
(or a supervising client acting for one) reviews the list with
gemini_get_pending_approvals and approves a specific entry with
gemini_approve, which re-checks the live dialog and clicks it as
a MANUAL approval (see approvals_log.py's actor field).

Entry shape: {id, account, chat_id, dialog_text, button_labels,
reason, first_seen, last_seen, seen_count, status, resolved_at}.
  - id is stable: a truncated sha256 of account + chat_id +
    dialog_text, so re-observing the same dialog on the same
    chat always maps to the same entry (last_seen is refreshed
    instead of duplicating).
  - status is "pending" while the dialog awaits a decision,
    "approved" after gemini_approve clicked it, and "gone" when
    a later state pass on that chat found no pending dialog (it
    was resolved in the UI, dismissed, or the generation moved
    on) or gemini_approve found it no longer present.
  - Only dialogs with text are recorded. Page-level blocks with
    no dialog text (an auth page, a bare credential input) are
    login walls, not approvable dialogs; they surface live as
    pending_dialog in get_state results but never land here.

Storage: one JSON file (env PENDING_FILE, default
/data/pending_approvals.json — under the Altare data folder, so
it survives redeploys), shaped {"version": 1, "entries": [...]}.

Robustness rules (same as the approvals/jobs ledgers):
  - Writes are atomic-ish: temp file in the same directory, then
    os.replace() over the target.
  - Corruption-tolerant: an unreadable / malformed / wrong-shaped
    file loads as an EMPTY store. Loading never raises.
  - Bounded: dialog text truncated to 300 chars, button labels
    to 80 chars / 10 labels, entries to the last 500 overall
    (resolved entries are evicted before pending ones).
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time

STORE_VERSION = 1
MAX_DIALOG_CHARS = 300
MAX_BUTTON_CHARS = 80
MAX_BUTTON_LABELS = 10
MAX_ENTRIES = 500
ID_HEX_CHARS = 16

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_GONE = "gone"


def _trunc(value, limit: int) -> str:
    text = "" if value is None else str(value)
    return text[:limit]


def pending_id_for(account: str | None, chat_id: str | None,
                   dialog_text: str) -> str:
    """The stable entry id for one dialog on one chat: a
    truncated sha256 of the (account, chat_id, dialog_text)
    triple. The same dialog re-observed on the same chat always
    yields the same id; a different dialog, chat, or account
    yields a different one."""
    material = "\x00".join([str(account or ""), str(chat_id or ""),
                            str(dialog_text or "")])
    return hashlib.sha256(material.encode("utf-8")) \
        .hexdigest()[:ID_HEX_CHARS]


class PendingApprovals:
    """Thread-safe JSON-file store of pending approval dialogs."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()

    # -- storage -----------------------------------------------------

    def _empty(self) -> dict:
        return {"version": STORE_VERSION, "entries": []}

    def _load(self) -> dict:
        """Load the store; ANY problem (missing file, bad JSON,
        wrong shape) yields a fresh empty store. Never raises."""
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:  # noqa: BLE001 - corruption-tolerant
            return self._empty()
        if not isinstance(data, dict) \
                or not isinstance(data.get("entries"), list):
            return self._empty()
        entries = [entry for entry in data["entries"]
                   if isinstance(entry, dict)
                   and entry.get("id")]
        return {"version": STORE_VERSION, "entries": entries}

    def _save(self, data: dict) -> None:
        """Atomic-ish write: temp file in the same dir +
        os.replace. A failed save is swallowed (printed) — the
        store is a record, never a reason to fail the operation
        it records."""
        try:
            directory = os.path.dirname(self.path) or "."
            os.makedirs(directory, exist_ok=True)
            tmp = f"{self.path}.tmp-{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception as exc:  # noqa: BLE001 - never crash
            print(f"[pending-approvals] save to {self.path} "
                  f"failed: {exc!r}", flush=True)

    @staticmethod
    def _bounded(entries: list[dict]) -> list[dict]:
        """Cap the store at MAX_ENTRIES, evicting RESOLVED
        (approved/gone) entries first, oldest first; pending
        entries are only evicted (oldest first) when resolved
        ones alone cannot bring the store under the cap."""
        if len(entries) <= MAX_ENTRIES:
            return entries
        excess = len(entries) - MAX_ENTRIES
        resolved_idx = [i for i, entry in enumerate(entries)
                        if entry.get("status") != STATUS_PENDING]
        drop = set(resolved_idx[:excess])
        if len(drop) < excess:
            pending_idx = [i for i, entry in enumerate(entries)
                           if entry.get("status") == STATUS_PENDING]
            drop.update(pending_idx[:excess - len(drop)])
        return [entry for i, entry in enumerate(entries)
                if i not in drop]

    # -- mutation ------------------------------------------------------

    def observe(self, account: str | None, chat_id: str | None,
                dialog_text: str, button_labels=None,
                reason: str | None = None,
                now: float | None = None) -> dict | None:
        """Record one pending-dialog observation. Re-observing
        the same dialog (same stable id) refreshes last_seen /
        seen_count / button_labels / reason on the existing
        entry instead of duplicating it; an entry previously
        resolved (gone/approved) that is observed again reopens
        as a fresh pending entry. Returns the entry, or None for
        a text-less observation (page-level blocks are not
        approvable dialogs — see the module docstring)."""
        text = _trunc(dialog_text, MAX_DIALOG_CHARS)
        if not text:
            return None
        if now is None:
            now = time.time()
        labels = [_trunc(label, MAX_BUTTON_CHARS)
                  for label in (button_labels or [])
                  if str(label or "").strip()]
        labels = labels[:MAX_BUTTON_LABELS]
        entry_id = pending_id_for(account, chat_id, text)
        with self._lock:
            data = self._load()
            for entry in data["entries"]:
                if entry.get("id") != entry_id:
                    continue
                if entry.get("status") == STATUS_PENDING:
                    entry["last_seen"] = now
                    entry["seen_count"] = \
                        int(entry.get("seen_count") or 1) + 1
                    if labels:
                        entry["button_labels"] = labels
                    if reason:
                        entry["reason"] = reason
                else:
                    # The same dialog is back after being
                    # resolved: a new pending episode.
                    entry["status"] = STATUS_PENDING
                    entry["first_seen"] = now
                    entry["last_seen"] = now
                    entry["seen_count"] = 1
                    entry["resolved_at"] = None
                    entry["button_labels"] = labels
                    entry["reason"] = reason
                self._save(data)
                return dict(entry)
            entry = {"id": entry_id, "account": account,
                     "chat_id": chat_id, "dialog_text": text,
                     "button_labels": labels, "reason": reason,
                     "first_seen": now, "last_seen": now,
                     "seen_count": 1, "status": STATUS_PENDING,
                     "resolved_at": None}
            data["entries"].append(entry)
            data["entries"] = self._bounded(data["entries"])
            self._save(data)
            return dict(entry)

    def mark_gone_for_chat(self, account: str | None,
                           chat_id: str | None,
                           now: float | None = None) -> int:
        """Mark every pending entry for one chat "gone": a state
        pass on that chat found no pending dialog, so whatever
        was waiting there was resolved externally or dismissed.
        Returns how many entries changed."""
        if now is None:
            now = time.time()
        changed = 0
        with self._lock:
            data = self._load()
            for entry in data["entries"]:
                if entry.get("status") != STATUS_PENDING:
                    continue
                if entry.get("account") != account \
                        or entry.get("chat_id") != chat_id:
                    continue
                entry["status"] = STATUS_GONE
                entry["resolved_at"] = now
                changed += 1
            if changed:
                self._save(data)
        return changed

    def set_status(self, approval_id: str, status: str,
                   now: float | None = None) -> dict | None:
        """Move one entry to a new status (approved / gone),
        stamping resolved_at. Returns the updated entry, or
        None when the id is unknown."""
        if now is None:
            now = time.time()
        with self._lock:
            data = self._load()
            for entry in data["entries"]:
                if entry.get("id") != approval_id:
                    continue
                entry["status"] = status
                entry["resolved_at"] = now
                entry["last_seen"] = now
                self._save(data)
                return dict(entry)
        return None

    # -- reads ---------------------------------------------------------

    def get(self, approval_id: str) -> dict | None:
        """One entry by id (any status), or None."""
        data = self._load()
        for entry in data["entries"]:
            if entry.get("id") == approval_id:
                return dict(entry)
        return None

    def list_pending(self, account: str | None = None,
                     chat_id: str | None = None,
                     now: float | None = None) -> list[dict]:
        """Current pending entries (status "pending" only),
        longest-waiting first (by first_seen), each carrying
        "age_seconds" (now - first_seen). Filters: one account
        label, and/or one chat id."""
        if now is None:
            now = time.time()
        data = self._load()
        out = []
        for entry in data["entries"]:
            if entry.get("status") != STATUS_PENDING:
                continue
            if account is not None \
                    and entry.get("account") != account:
                continue
            if chat_id is not None \
                    and entry.get("chat_id") != chat_id:
                continue
            item = dict(entry)
            item["age_seconds"] = max(
                0.0, now - float(entry.get("first_seen") or now))
            out.append(item)
        out.sort(key=lambda entry: entry.get("first_seen") or 0)
        return out

    def list_all(self, account: str | None = None,
                 chat_id: str | None = None) -> list[dict]:
        """Every entry regardless of status (newest activity
        first) — diagnostics/tests; the tools use list_pending."""
        data = self._load()
        out = [dict(entry) for entry in data["entries"]
               if (account is None
                   or entry.get("account") == account)
               and (chat_id is None
                    or entry.get("chat_id") == chat_id)]
        out.sort(key=lambda entry: entry.get("last_seen") or 0,
                 reverse=True)
        return out
