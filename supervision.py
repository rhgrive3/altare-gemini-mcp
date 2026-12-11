"""Supervision logic: task/agent state separation, snapshots,
event diffing, delta cursors, the error-kind taxonomy, and send
fingerprints.

Everything here is pure (no browser, no Playwright) so the rules
that ChatGPT supervision depends on are fixture-testable:

  - compute_task_state(): the P0 rule — a chat's task_state is
    "generating" while the PARENT is generating OR ANY Task-mode
    agent is still running. A finished parent with three running
    children reads as generating (observed in production: the
    parent row said finished while Agent 1-3 were still working).
  - build_snapshot() / diff_snapshots(): normalised per-chat
    snapshots and the transition diff between two of them. The
    diff is what gemini_wait_event fires on and what
    gemini_get_delta returns.
  - DeltaTracker: the per-(account, chat_id) read cursor behind
    gemini_get_delta — an in-memory last-seen snapshot, persisted
    through the jobs ledger (injected load/save callables) so a
    server restart resumes cursors instead of re-reporting whole
    chats.
  - ERROR_KINDS + the two classifiers: ONE error vocabulary for
    every tool result (P1-6). error_kind_for_health() maps the
    driver's health classes onto it; error_kind_for_exception()
    maps a raised exception onto it (duck-typed on the exception's
    type NAME and message, so this module never imports the
    driver).
  - send_fingerprint(): the idempotency key for the send
    double-post guard (P1-8).

Agent identity: the Task UI gives agents no stable ids, so an
agent is keyed by its label (the entry's first line). Two agents
with identical labels share a key — acceptable for transition
detection (a completion still registers), and noted in README.
"""

from __future__ import annotations

import hashlib
import threading
import time

# ---------------------------------------------------------------------------
# Error taxonomy (P1-6): the only error_kind values a tool result
# may carry. "ok" means the operation/read succeeded; the rest
# name the failure class a supervisor can act on.
# ---------------------------------------------------------------------------

ERROR_KINDS = (
    "ok",
    "usage_limit",
    "logged_out",
    "browser_down",
    "browser_crash",
    "browser_capacity_reached",
    "region_restricted",
    "chat_unverified",
    "disk_full",
    "network",
    "model_unverified",
    "task_mode_unverified",
    "login_required",
    "unknown",
)

# Health classes (GeminiDriver._classify_health) that are states,
# not errors: a generating account is healthy.
_HEALTH_TO_ERROR_KIND = {
    "ok": "ok",
    "generating": "ok",
    "usage_limit": "usage_limit",
    "logged_out": "logged_out",
    "region_restricted": "region_restricted",
    "browser_down": "browser_down",
    "browser_crash": "browser_crash",
    "disk_full": "disk_full",
    "unknown": "unknown",
}


def error_kind_for_health(health_class: str | None,
                          disk_full: bool = False) -> str:
    """Map a driver health class (+ the server-level disk-full
    fact) onto the error taxonomy. Disk-full overrides only the
    soft classes (ok / generating / unknown): a more specific
    account-level class (browser_down, usage_limit, ...) stays
    the headline, with disk_full reported alongside by the
    caller."""
    kind = _HEALTH_TO_ERROR_KIND.get(health_class or "", "unknown")
    if disk_full and kind in ("ok", "unknown"):
        return "disk_full"
    return kind


# Exception type names (duck-typed — this module imports nothing
# from the driver) with a fixed meaning in the taxonomy.
_EXCEPTION_NAME_KINDS = {
    "LoginRequired": "login_required",
    "RegionRestricted": "region_restricted",
    "ModelUnverified": "model_unverified",
    "TaskModeUnverified": "task_mode_unverified",
    "BrowserCapacityReached": "browser_capacity_reached",
    "ChatUnverified": "chat_unverified",
}

# Message markers, checked in order, for exceptions whose type
# name alone does not classify them.
_EXCEPTION_MESSAGE_KINDS = (
    ("browser_crash", ("target page, context or browser has been "
                       "closed", "browser has been closed",
                       "targetclosederror", "page crashed",
                       "browser crashed")),
    ("disk_full", ("enospc", "no space left on device")),
    ("network", ("net::", "econnrefused", "econnreset",
                 "connection refused", "connection reset",
                 "name or service not known", "network is "
                 "unreachable")),
    ("usage_limit", ("usage limit", "rate limit",
                     "quota exceeded", "too many requests")),
)

_TIMEOUT_TYPE_NAMES = frozenset({
    "TimeoutError", "asyncio.TimeoutError",
    "PlaywrightTimeoutError", "GeminiTimeout",
})


def error_kind_for_exception(exc: BaseException | None) -> str:
    """Classify a raised exception into the error taxonomy.

    Order: known type names first (LoginRequired /
    ModelUnverified), then timeout type names (a page/network
    stall reads as "network"), then message markers (a closed
    target is a browser crash; ENOSPC is disk_full; net::
    failures are network). Anything else is "unknown" — the
    taxonomy never guesses beyond its markers."""
    if exc is None:
        return "ok"
    name = type(exc).__name__
    if name in _EXCEPTION_NAME_KINDS:
        return _EXCEPTION_NAME_KINDS[name]
    if name in _TIMEOUT_TYPE_NAMES:
        return "network"
    message = str(exc).lower()
    for kind, markers in _EXCEPTION_MESSAGE_KINDS:
        if any(marker in message for marker in markers):
            return kind
    return "unknown"


# ---------------------------------------------------------------------------
# Task / agent state separation (P0-1)
# ---------------------------------------------------------------------------

# Agent statuses that mean "this agent has finished its work"
# (the driver's _agent_status_from_text vocabulary).
AGENT_DONE_STATUSES = ("done",)
AGENT_RUNNING_STATUSES = ("running",)


def compute_task_state(parent_state: str | None,
                       agents: list | None,
                       subagents_running: int = 0) -> str:
    """The chat's overall task state from the parent's state and
    the per-agent states:

      - "generating" when the parent is generating OR any agent
        is still running — a finished parent with running
        children is NOT finished (the production case this rule
        exists for). The page's own "N subagent(s) running"
        indicator counts too: panel rows can extract empty
        while subagents run (live 2026-12-11).
      - "finished" when the parent finished and no agent is
        running (agents all done/stopped/error, or none seen).
      - otherwise the parent's state itself ("unknown" stays
        "unknown" unless an agent is running)."""
    if subagents_running:
        return "generating"
    agents = agents or []
    if any((a or {}).get("status") in AGENT_RUNNING_STATUSES
           for a in agents):
        return "generating"
    if parent_state == "generating":
        return "generating"
    if parent_state == "finished":
        return "finished"
    return parent_state or "unknown"


def agent_summary(agents: list | None) -> dict:
    """{total, running, completed, list} for one chat's agents.
    "completed" counts status "done" only — stopped/error agents
    are visible in the list, never silently counted as done."""
    agents = list(agents or [])
    return {
        "total": len(agents),
        "running": sum(1 for a in agents
                       if (a or {}).get("status") == "running"),
        "completed": sum(1 for a in agents
                         if (a or {}).get("status") == "done"),
        "list": agents,
    }


# ---------------------------------------------------------------------------
# Snapshots + diffing (P0-3 wait_event, P1-5 get_delta)
#
# A snapshot is the normalised supervision view of one chat:
#   {parent_state, task_state, response_count, replies: [str],
#    latest_reply, agents: [{key, label, status, activity,
#    result_excerpt, completed_at}], agents_present: bool,
#    pending_dialog: bool, error_kind, model}
# "replies" entries may be None in a snapshot reconstructed from
# a persisted cursor (only the count and the last reply's text
# survive a restart); diffing treats None as "text unknown" and
# falls back to count-based detection for those positions.
# ---------------------------------------------------------------------------

def _agent_key(agent: dict) -> str:
    return str(agent.get("label") or agent.get("text") or "")[:120]


def build_snapshot(state_result: dict | None,
                   error_kind: str = "ok",
                   model: str | None = None) -> dict:
    """Normalise a driver get_state-shaped result into a
    snapshot. parent_state falls back to the legacy "state"
    field (older results / stub drivers); task_state is
    recomputed from parent + agents when both are available, so
    the P0 rule holds even for a caller that only had the
    parent state."""
    result = state_result or {}
    agents_in = result.get("agents") or []
    agents = []
    for agent in agents_in:
        if not isinstance(agent, dict):
            continue
        agents.append({
            "key": _agent_key(agent),
            "label": agent.get("label"),
            "status": agent.get("status") or "unknown",
            "activity": agent.get("activity"),
            "result_excerpt": agent.get("result_excerpt"),
            "completed_at": agent.get("completed_at"),
        })
    parent_state = result.get("parent_state") \
        or result.get("state") or "unknown"
    if "task_state" in result and result["task_state"]:
        task_state = result["task_state"]
    else:
        task_state = compute_task_state(parent_state, agents_in)
    replies = list(result.get("all_replies")
                   or ([result["latest_reply"]]
                       if result.get("latest_reply") else []))
    return {
        "parent_state": parent_state,
        "task_state": task_state,
        "response_count": result.get(
            "response_count", len(replies)),
        "replies": replies,
        "latest_reply": result.get("latest_reply")
        or (replies[-1] if replies else ""),
        "agents": agents,
        "agents_present": "agents" in result,
        "pending_dialog": result.get("pending_dialog") is not None,
        "error_kind": error_kind,
        "model": model if model is not None
        else result.get("model"),
    }


def diff_snapshots(prev: dict | None, curr: dict) -> dict:
    """What changed between two snapshots of the same chat:
    {new_replies, completed_agents, state_transition,
     pending_dialog_appeared, events}.

    events is the wait_event vocabulary, in detection order:
    each {event, detail} with event one of "agent_completed",
    "new_reply", "approval_pending", "error", "finished".
    A None prev (no baseline) diffs as "everything is new":
    all current replies and all already-done agents count —
    callers that need transition-only semantics (wait_event)
    establish their baseline first and diff from poll two on,
    except for the state-like conditions they check directly.
    """
    events: list[dict] = []
    prev = prev or {}
    prev_replies: list = prev.get("replies") or []
    curr_replies: list = curr.get("replies") or []

    # New / changed replies: positions at or beyond the previous
    # count are new; a position whose text CHANGED (and whose
    # previous text is known) is a reply still being written —
    # also reported, since its final text is new information.
    new_replies: list[str] = []
    for idx, text in enumerate(curr_replies):
        if text is None:
            continue
        if idx >= len(prev_replies):
            new_replies.append(text)
        elif prev_replies[idx] is not None \
                and prev_replies[idx] != text:
            new_replies.append(text)
    if new_replies:
        events.append({
            "event": "new_reply",
            "detail": {"count": len(new_replies),
                       "latest": new_replies[-1][:300],
                       "new_replies": [t[:500]
                                       for t in new_replies[:3]]},
        })

    # Agents: completions are transitions INTO "done" for an
    # agent key the baseline knew in another state, or a done
    # agent the baseline never saw. Only diffed when BOTH sides
    # carry agent data (a read without the agent scrape must not
    # fabricate completions).
    completed_agents: list[dict] = []
    if prev.get("agents_present", True) \
            and curr.get("agents_present", True):
        prev_status = {a["key"]: a["status"]
                       for a in prev.get("agents") or []}
        for agent in curr.get("agents") or []:
            if agent["status"] != "done":
                continue
            if prev_status.get(agent["key"]) != "done":
                completed_agents.append(agent)
                events.append({
                    "event": "agent_completed",
                    "detail": {"label": agent.get("label"),
                               "completed_at":
                                   agent.get("completed_at")},
                })

    prev_task = prev.get("task_state")
    curr_task = curr.get("task_state")
    state_transition = None
    if prev_task is not None and prev_task != curr_task:
        state_transition = {"from": prev_task, "to": curr_task}

    pending_appeared = bool(curr.get("pending_dialog")) \
        and not bool(prev.get("pending_dialog"))
    if pending_appeared:
        events.append({"event": "approval_pending",
                       "detail": {}})

    prev_kind = prev.get("error_kind") or "ok"
    curr_kind = curr.get("error_kind") or "ok"
    if curr_kind not in ("ok", "unknown") and curr_kind != prev_kind:
        events.append({"event": "error",
                       "detail": {"error_kind": curr_kind}})
    # An agent flipping to "error" is an error event too.
    if curr.get("agents_present", True) \
            and prev.get("agents_present", True):
        prev_status = {a["key"]: a["status"]
                       for a in prev.get("agents") or []}
        for agent in curr.get("agents") or []:
            if agent["status"] == "error" \
                    and prev_status.get(agent["key"]) != "error":
                events.append({
                    "event": "error",
                    "detail": {"error_kind": "unknown",
                               "agent": agent.get("label"),
                               "agent_status": "error"}})
                break

    if state_transition and curr_task == "finished":
        events.append({"event": "finished",
                       "detail": {"from": prev_task}})

    return {
        "new_replies": new_replies,
        "completed_agents": completed_agents,
        "state_transition": state_transition,
        "pending_dialog_appeared": pending_appeared,
        "events": events,
    }


# ---------------------------------------------------------------------------
# Delta cursors (P1-5)
#
# The persisted form of a snapshot (what the jobs ledger stores):
# counts and statuses survive a restart in full; reply TEXT only
# partially (the last reply, truncated like the ledger's own
# reply cap) — enough for count-based new-reply detection and
# last-reply change detection, which is what a supervisor polls
# for. The in-memory form keeps the full snapshot.
# ---------------------------------------------------------------------------

CURSOR_REPLY_CHARS = 2000


def snapshot_to_cursor(snapshot: dict) -> dict:
    """The persistable form of a snapshot."""
    replies = snapshot.get("replies") or []
    return {
        "response_count": snapshot.get("response_count",
                                       len(replies)),
        "last_reply": (snapshot.get("latest_reply") or "")[
            :CURSOR_REPLY_CHARS],
        "agents": {a["key"]: a["status"]
                   for a in snapshot.get("agents") or []},
        "agents_present": bool(snapshot.get("agents_present")),
        "parent_state": snapshot.get("parent_state"),
        "task_state": snapshot.get("task_state"),
        "pending_dialog": bool(snapshot.get("pending_dialog")),
        "error_kind": snapshot.get("error_kind") or "ok",
        "updated_at": time.time(),
    }


def cursor_to_snapshot(cursor: dict | None) -> dict | None:
    """Rebuild a diffable snapshot from a persisted cursor.
    Reply positions before the last are None (text unknown —
    see the module docstring); the last position carries the
    stored (possibly truncated) text."""
    if not cursor:
        return None
    count = int(cursor.get("response_count") or 0)
    replies: list = [None] * count
    if count:
        replies[-1] = cursor.get("last_reply") or ""
    agents = [{"key": key, "label": key, "status": status,
               "activity": None, "result_excerpt": None,
               "completed_at": None}
              for key, status in (cursor.get("agents")
                                  or {}).items()]
    return {
        "parent_state": cursor.get("parent_state") or "unknown",
        "task_state": cursor.get("task_state") or "unknown",
        "response_count": count,
        "replies": replies,
        "latest_reply": cursor.get("last_reply") or "",
        "agents": agents,
        "agents_present": bool(cursor.get("agents_present")),
        "pending_dialog": bool(cursor.get("pending_dialog")),
        "error_kind": cursor.get("error_kind") or "ok",
        "model": None,
    }


class DeltaTracker:
    """Per-(account, chat_id) read cursors for gemini_get_delta.

    load_cursor(account, chat_id) -> dict | None and
    save_cursor(account, chat_id, cursor) are injected (the jobs
    ledger in production; dicts in tests). Two ways a snapshot
    reaches the tracker:

      observe() — a plain read (get_state / batch_status /
        batch_get_state): advance the baseline silently. Fields
        the read did not measure (agents, when absent) keep
        their previous baseline values.
      diff() — gemini_get_delta: diff against the baseline,
        then advance it, and return the delta. The first read
        for a chat returns the full current picture (initial:
        every reply, every already-completed agent, the current
        state) — flagged initial so consumers know it is a dump,
        not fresh changes. cursor_reset is True when a baseline
        existed but the page now contradicts it (the reply count
        SHRANK — the chat was re-created or the page lost
        replies): the delta then re-reports the full picture.
    """

    def __init__(self, load_cursor=None, save_cursor=None) -> None:
        self._load = load_cursor or (lambda a, c: None)
        self._save = save_cursor or (lambda a, c, cur: None)
        self._memory: dict[tuple[str, str], dict] = {}
        self._lock = threading.Lock()

    # -- baseline handling -------------------------------------------

    def _baseline(self, account: str,
                  chat_id: str) -> dict | None:
        """The last-seen snapshot for a chat: memory first, then
        the persisted cursor (rehydrated)."""
        key = (account, chat_id)
        if key in self._memory:
            return self._memory[key]
        try:
            cursor = self._load(account, chat_id)
        except Exception:  # noqa: BLE001 - a bad cursor is no cursor
            cursor = None
        snapshot = cursor_to_snapshot(cursor)
        if snapshot is not None:
            self._memory[key] = snapshot
        return snapshot

    @staticmethod
    def _merge(prev: dict | None, curr: dict) -> dict:
        """Advance prev by curr, keeping sections curr did not
        measure (agents when the read carried none) at their
        previous values — an agent-blind read must not erase the
        agent baseline."""
        if prev is None:
            return curr
        merged = dict(curr)
        if not curr.get("agents_present") \
                and prev.get("agents_present"):
            merged["agents"] = prev.get("agents") or []
            merged["agents_present"] = True
            # task_state was computed without agents; recompute
            # with the retained ones so a running child still
            # holds the task open.
            merged["task_state"] = compute_task_state(
                curr.get("parent_state"), merged["agents"])
        return merged

    def _advance(self, account: str, chat_id: str,
                 snapshot: dict) -> dict:
        merged = self._merge(self._baseline(account, chat_id),
                             snapshot)
        self._memory[(account, chat_id)] = merged
        try:
            self._save(account, chat_id, snapshot_to_cursor(merged))
        except Exception:  # noqa: BLE001 - persistence is best-effort
            pass
        return merged

    # -- public API ----------------------------------------------------

    def observe(self, account: str, chat_id: str,
                snapshot: dict) -> None:
        """Advance the baseline from a plain read. Never raises."""
        if not chat_id:
            return
        with self._lock:
            self._advance(account, chat_id, snapshot)

    def diff(self, account: str, chat_id: str,
             snapshot: dict) -> dict:
        """Diff a fresh snapshot against the baseline, advance
        the baseline, and shape the gemini_get_delta payload
        (minus account/chat_id, which the caller adds)."""
        with self._lock:
            prev = self._baseline(account, chat_id)
            initial = prev is None
            reset = False
            if prev is not None and snapshot.get(
                    "response_count", 0) < prev.get(
                    "response_count", 0):
                # The page now shows FEWER replies than the
                # baseline recorded: the baseline cannot be
                # trusted (chat re-created / history rewritten).
                reset = True
                prev = None
            delta = diff_snapshots(prev, snapshot)
            self._advance(account, chat_id, snapshot)
            return {
                "initial": initial,
                "cursor_reset": reset,
                "new_replies": delta["new_replies"],
                "completed_agents": delta["completed_agents"],
                "state_transition": delta["state_transition"],
                "pending_dialog_appeared":
                    delta["pending_dialog_appeared"],
                "events": delta["events"],
            }


# ---------------------------------------------------------------------------
# Send idempotency (P1-8)
# ---------------------------------------------------------------------------

def send_fingerprint(account: str, chat_key: str, prompt: str) -> str:
    """The idempotency fingerprint of one send: sha256 over
    (account, chat key, prompt text). The ledger stores it with
    a timestamp; a repeat send_prompt for the same chat with the
    same fingerprint inside the window is verified against the
    chat's visible messages before anything is reposted."""
    digest = hashlib.sha256()
    digest.update((account or "").encode("utf-8"))
    digest.update(b"\n")
    digest.update((chat_key or "").encode("utf-8"))
    digest.update(b"\n")
    digest.update((prompt or "").encode("utf-8"))
    return digest.hexdigest()
