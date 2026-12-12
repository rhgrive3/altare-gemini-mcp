"""Resident chat watcher: mechanical completion-watching, in-server.

Until now, a Gemini chat's generation was only observed while some
CLIENT (ChatGPT, a tool caller) happened to poll gemini_get_state —
send a prompt via ChatGPT and the reply "comes back" immediately,
so in practice nobody watched, and approval dialogs that appeared
mid-generation sat unclicked until the next manual check. The
watcher removes the client from that loop: it lives inside this
server as an asyncio background task and polls every chat the
server has SEEN generating, on its own clock.

Behaviour:
  - Started at app startup (FastMCP lifespan, see server.py) and
    stopped cleanly at shutdown. Env WATCHER=0/false/no/off
    disables it entirely (no task, no polls; the watch set is
    still reported by gemini_get_watch as disabled).
  - Watch set: a chat enters when send_prompt or get_state (tool
    layer, or the watcher itself) observes it generating, and
    leaves when a poll shows it finished. The set is persisted to
    disk (env WATCH_FILE, default /data/watch.json) with the same
    atomic-write / corruption-tolerant rules as the jobs ledger,
    so a restart or redeploy resumes watching the same chats.
  - Poll loop: every POLL_INTERVAL_SECONDS, each due chat gets the
    SAME state pass the gemini_get_state tool runs (driver
    get_state — which includes the auto-approve pass — plus the
    jobs-ledger recording, via the injected state_pass callable).
    Polls are staggered so several watched chats do not fire at
    once. A chat whose polls keep failing (state "unknown" or a
    raised pass) is dropped after MAX_CONSECUTIVE_FAILURES
    consecutive failures, with the drop logged.
  - Browser care: a watched chat whose account browser is DOWN is
    relaunched by the state pass itself (driver get_state ->
    _page_for -> start()), i.e. through the registry's normal
    launch path, so the MAX_BROWSERS cap machinery (LRU-idle
    eviction, never the login-handover account) applies unchanged.
    The watcher launches nothing by itself. An account in login
    handover is never polled.
  - Locking: each poll takes the driver's operation_lock — the
    same lock send_prompt holds — but NON-blockingly: a locked
    driver means a live operation is in flight, so that chat is
    skipped this tick (not a failure) instead of racing it.
  - The watcher NEVER sends prompts and never clicks anything
    beyond the auto-approve path inside the state pass.
  - Capacity/crash protection: a poll whose state pass fails
    because the browser could not launch — the strict cap's
    browser_capacity_reached refusal, a browser crash, or a
    pthread_create thread-exhaustion error — is a SKIP, not a
    failure: it does not count toward the drop bound. A watched
    chat is never dropped because the container was full.
  - Region-wall protection: a poll that reads Gemini's
    region-restriction wall (error_kind region_restricted) is
    likewise a SKIP — the wall is an egress-region condition,
    not a property of the chat, and it may clear on its own;
    the chat stays watched and is never dropped for it.
  - Page-crash self-healing composes with the above: when a
    poll's state pass hits a crashed PAGE (TargetClosedError /
    "Page crashed"), the driver invalidates itself inside the
    pass (browser torn down, crash recorded), the poll classifies
    as a browser_crash SKIP (chat stays watched, no failure
    counted), and the NEXT tick's pass relaunches the browser
    through the normal start path and resumes polling the chat.
  - Zombie sweep: every SWEEP_EVERY_TICKS ticks the loop runs
    the injected sweep_hook (the registry's orphan-Chrome sweep)
    — and also immediately when the injected session_check
    reports that the last active MCP client session just ended
    (see session_activity.py). The sweep only ever kills
    ORPHANED Chrome processes; running browsers — including the
    ones this watcher is watching — are never touched, so
    watching continues undisturbed after clients disconnect.
  - Idle close: on the SAME triggers as the zombie sweep, the
    loop runs the injected idle_close_hook (the registry's idle
    reaper, DriverRegistry.close_idle_browsers) with the set of
    accounts that currently have a chat in the watch set. The
    reaper closes browsers with no operation for
    BROWSER_IDLE_CLOSE_MINUTES that are provably idle; watched
    accounts are passed as exclusions and are never reaped (the
    watcher is itself using those browsers). Like the sweep, it
    rides this loop — WATCHER=0 disables it too.

Honest scope note: the watcher only watches chats this server has
seen send/generate. A chat created entirely outside this server
(other device, other client) is not watched until some tool call
observes it generating here.

Dialog coverage beyond the generating window (2026-12-10): a
chat that reads "finished" can still grow an approval dialog
afterwards — the agent resumes, or a dialog surfaces only once
the run settles — and a finished chat used to leave the set at
exactly that moment, so the dialog sat until a human opened the
chat (field report 2026-12-10: the user hand-clicked a dialog on
a chat the watcher had already dropped as finished). Two
mechanisms close that hole:
  - Retention: a poll that reads finished WITH an unresolved
    dialog (result pending_dialog) keeps the chat in the set on
    the slower sweep cadence instead of dropping it, until the
    dialog clears or the sweep window elapses.
  - Finished-chat sweep: every chat observed finished (by a
    poll, or by the tool layer via note_finished) is recorded in
    a persisted "recent" set and re-scanned every
    SWEEP_INTERVAL_SECONDS for SWEEP_WINDOW_SECONDS. A sweep
    that finds the chat generating again, or carrying a dialog,
    puts it back in the watch set; a quiet finished chat simply
    ages out. Sweeps are the same state pass under the same
    lock/skip rules, capped per tick so they cannot starve live
    polls of the two browser slots.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import zlib

from supervision import error_kind_for_exception

WATCH_VERSION = 1
# Poll cadence: how often a watched chat is re-checked. 20s keeps
# completion latency low without hammering the Gemini UI; the
# per-chat due times are staggered across the interval.
POLL_INTERVAL_SECONDS = 20.0
# Pause between individual polls inside one tick, so a tick that
# finds several chats due does not fire them all in the same
# instant.
STAGGER_SECONDS = 2.0
# Consecutive failed polls (exception or non-generating/
# non-finished state) after which a chat is dropped from the set.
MAX_CONSECUTIVE_FAILURES = 10
# Zombie-sweep cadence: the poll loop runs the sweep hook every
# this many ticks (a tick is at most POLL_INTERVAL_SECONDS, so
# the default is roughly every five minutes).
SWEEP_EVERY_TICKS = 15
# Finished-chat sweep (dialog coverage): how often a recently
# finished chat is re-scanned for a late approval dialog, and
# how long after finishing it stays eligible. Two hours covers
# the observed field case (a dialog surfacing tens of minutes
# after a "finished" read) with room to spare, while bounding
# the extra browser launches to a handful of chats.
SWEEP_INTERVAL_SECONDS = 300.0
SWEEP_WINDOW_SECONDS = 2 * 3600.0
# Most finished-chat rescans per tick, so a burst of finishes
# cannot monopolise the browser cap ahead of live polls.
SWEEP_MAX_PER_TICK = 2

# Error kinds that mean "the browser could not launch this
# tick" — a full container (strict cap refusal) or a crashed /
# thread-exhausted launch. Polls failing this way are skips,
# never failures: capacity and PID exhaustion are environmental,
# and the chat may well proceed on the next tick.
_LAUNCH_SKIP_KINDS = ("browser_capacity_reached", "browser_crash")
_THREAD_EXHAUSTION_MARKERS = ("pthread_create",
                              "resource temporarily unavailable")


def _launch_skip_reason(exc: BaseException | None = None,
                        error_kind: str | None = None) -> str | None:
    """Why a failed poll is a launch skip rather than a failure:
    "capacity" / "launch_failure", or None when the failure is a
    real one that counts toward the drop bound. Classifies an
    exception (via the shared taxonomy + the thread-exhaustion
    signature) or an already-classified error_kind from a state
    result."""
    kind = error_kind
    if exc is not None:
        kind = error_kind_for_exception(exc)
        if kind not in _LAUNCH_SKIP_KINDS:
            message = str(exc).lower()
            if any(marker in message
                   for marker in _THREAD_EXHAUSTION_MARKERS):
                return "launch_failure"
    if kind == "browser_capacity_reached":
        return "capacity"
    if kind == "browser_crash":
        return "launch_failure"
    if kind == "region_restricted":
        return "region_restricted"
    if kind == "chat_unverified":
        return "chat_unverified"
    return None


def parse_watcher_enabled(raw: str | None) -> bool:
    """WATCHER env value -> bool. Default ON; only an explicit
    0/false/no/off disables the resident watcher."""
    if raw is None:
        return True
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


class WatchStore:
    """Thread-safe JSON file holding the watch set.

    Shape: {"version": 1, "chats": {"<account>": {"<chat_id>":
    {"since": epoch, "last_state": str|None, "polls": int,
    "failures": int}}}, "recent": {"<account>": {"<chat_id>":
    {"finished_at": epoch}}}}. "recent" is the finished-chat
    sweep set; files written before it existed simply load it as
    empty. Same robustness rules as the jobs ledger: atomic-ish
    writes (temp file + os.replace), corruption loads as empty,
    and a failed save is swallowed (printed) — the store is a
    record, never a reason to fail a poll."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _read_file(self) -> dict:
        """The raw persisted payload, or {} on ANY problem
        (missing file, bad JSON, wrong shape). Never raises."""
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:  # noqa: BLE001 - corruption-tolerant
            return {}
        return data if isinstance(data, dict) else {}

    def load(self) -> dict:
        """The persisted watch set as {account: {chat_id: entry}}.
        ANY problem (missing file, bad JSON, wrong shape) yields
        an empty set. Never raises."""
        data = self._read_file()
        if not isinstance(data.get("chats"), dict):
            return {}
        out: dict = {}
        for label, chats in data["chats"].items():
            if not isinstance(chats, dict):
                continue
            bucket = {}
            for chat_id, entry in chats.items():
                if not isinstance(entry, dict):
                    continue
                bucket[str(chat_id)] = {
                    "since": float(entry.get("since") or 0.0),
                    "last_state": entry.get("last_state"),
                    "polls": int(entry.get("polls") or 0),
                    "failures": int(entry.get("failures") or 0),
                }
            if bucket:
                out[str(label)] = bucket
        return out

    def load_recent(self) -> dict:
        """The persisted finished-chat sweep set as
        {account: {chat_id: {"finished_at": epoch}}}. Same
        corruption tolerance as load(); a file without the key
        (written by an older build) yields an empty set."""
        data = self._read_file()
        if not isinstance(data.get("recent"), dict):
            return {}
        out: dict = {}
        for label, chats in data["recent"].items():
            if not isinstance(chats, dict):
                continue
            bucket = {}
            for chat_id, entry in chats.items():
                if not isinstance(entry, dict):
                    continue
                bucket[str(chat_id)] = {
                    "finished_at": float(entry.get("finished_at")
                                         or 0.0),
                }
            if bucket:
                out[str(label)] = bucket
        return out

    def save(self, chats: dict, recent: dict | None = None) -> None:
        """Persist {account: {chat_id: entry}} (only the durable
        fields are written), plus the sweep set when given.
        Best-effort: never raises."""
        try:
            directory = os.path.dirname(self.path) or "."
            os.makedirs(directory, exist_ok=True)
            payload = {"version": WATCH_VERSION, "chats": {}}
            for label, bucket in chats.items():
                payload["chats"][label] = {
                    chat_id: {
                        "since": entry.get("since", 0.0),
                        "last_state": entry.get("last_state"),
                        "polls": entry.get("polls", 0),
                        "failures": entry.get("failures", 0),
                    }
                    for chat_id, entry in bucket.items()}
            if recent is not None:
                payload["recent"] = {
                    label: {
                        chat_id: {
                            "finished_at": entry.get(
                                "finished_at", 0.0),
                        }
                        for chat_id, entry in bucket.items()}
                    for label, bucket in recent.items()}
            tmp = f"{self.path}.tmp-{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception as exc:  # noqa: BLE001 - never crash a poll
            print(f"[watcher] save to {self.path} failed: {exc!r}",
                  flush=True)


class ChatWatcher:
    """The resident watcher. Dependencies are injected so the
    whole state machine is testable with fake drivers:

      store       WatchStore (persistence)
      driver_for  callable(label) -> driver with .is_running,
                  .operation_lock (asyncio.Lock), .in_login_mode
      state_pass  async callable(label, chat_id) -> get_state-
                  shaped dict; in production this is the tool
                  layer's pass (driver get_state + jobs-ledger
                  recording). It relaunches a down browser through
                  the driver's normal start path.
      sweep_hook  optional async callable() -> sweep report:
                  the registry's orphan-Chrome sweep, run
                  periodically and when the last client session
                  ends (session_check, an optional sync callable
                  returning True once per drop-to-zero).
      idle_close_hook
                  optional async callable(watched_labels) ->
                  list of closed labels: the registry's idle
                  reaper, run on the sweep's triggers with the
                  watch set's account labels as exclusions."""

    def __init__(self, store: WatchStore, driver_for, state_pass,
                 *, enabled: bool = True,
                 interval: float = POLL_INTERVAL_SECONDS,
                 stagger: float = STAGGER_SECONDS,
                 max_failures: int = MAX_CONSECUTIVE_FAILURES,
                 sweep_hook=None,
                 sweep_every_ticks: int = SWEEP_EVERY_TICKS,
                 sweep_interval: float = SWEEP_INTERVAL_SECONDS,
                 sweep_window: float = SWEEP_WINDOW_SECONDS,
                 sweep_max_per_tick: int = SWEEP_MAX_PER_TICK,
                 session_check=None,
                 idle_close_hook=None,
                 clock=time.time, monotonic=time.monotonic,
                 sleep=asyncio.sleep) -> None:
        self._store = store
        self._driver_for = driver_for
        self._state_pass = state_pass
        self.enabled = bool(enabled)
        self.interval = float(interval)
        self.stagger = float(stagger)
        self.max_failures = int(max_failures)
        # Optional zombie-sweep wiring: sweep_hook is an async
        # callable() -> sweep report (the registry's orphan
        # sweep); it runs every sweep_every_ticks ticks and when
        # session_check (a sync callable() -> bool, consuming)
        # reports the last MCP client session just ended.
        self._sweep_hook = sweep_hook
        self._sweep_every = max(1, int(sweep_every_ticks))
        self._session_check = session_check
        # Optional idle-close wiring: idle_close_hook is an async
        # callable(watched_labels: set[str]) -> list[str] (the
        # registry's idle reaper); it runs on the sweep's triggers
        # (periodic cadence + last-session-end) and receives the
        # accounts with a chat in the watch set, which the reaper
        # must never close.
        self._idle_close_hook = idle_close_hook
        # Finished-chat sweep settings (dialog coverage): how
        # often a finished chat is re-scanned, how long it stays
        # eligible, and how many rescans one tick may run.
        self.sweep_interval = float(sweep_interval)
        self.sweep_window = float(sweep_window)
        self.sweep_max_per_tick = max(1, int(sweep_max_per_tick))
        self._tick_count = 0
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        # (account, chat_id) -> entry dict (durable fields plus
        # the in-memory-only "next_due" monotonic timestamp).
        self._entries: dict[tuple[str, str], dict] = {}
        # Finished-chat sweep set: (account, chat_id) ->
        # {"finished_at": epoch, "next_due": monotonic}. A chat
        # lives here from its finished observation until the
        # sweep window elapses or a rescan finds it generating
        # or carrying a dialog (then it re-enters _entries).
        self._recent: dict[tuple[str, str], dict] = {}
        self._task: asyncio.Task | None = None
        self._stop: asyncio.Event | None = None

    # -- watch-set mutation -------------------------------------------

    def _stagger_offset(self, label: str, chat_id: str) -> float:
        """Deterministic per-chat offset inside one interval, so
        first polls of different chats do not align."""
        if self.interval <= 0:
            return 0.0
        seed = zlib.crc32(f"{label}:{chat_id}".encode("utf-8"))
        return (seed % 1000) / 1000.0 * self.interval

    def _persist(self) -> None:
        chats: dict = {}
        for (label, chat_id), entry in self._entries.items():
            chats.setdefault(label, {})[chat_id] = entry
        recent: dict = {}
        for (label, chat_id), entry in self._recent.items():
            recent.setdefault(label, {})[chat_id] = entry
        self._store.save(chats, recent)

    def add(self, label: str, chat_id: str | None,
            state: str = "generating") -> None:
        """Enter (or refresh) a chat in the watch set. Called by
        the tool layer whenever a send or a state observation sees
        the chat generating. A no-op when disabled or chat-less.
        Entering the watch set leaves the finished-chat sweep
        set: the faster poll cadence takes over coverage."""
        if not self.enabled or not chat_id:
            return
        key = (label, chat_id)
        self._recent.pop(key, None)
        entry = self._entries.get(key)
        if entry is None:
            self._entries[key] = {
                "since": self._clock(),
                "last_state": state,
                "polls": 0,
                "failures": 0,
                "next_due": self._monotonic()
                + self._stagger_offset(label, chat_id),
            }
            print(f"[watcher] watching {label}/{chat_id}", flush=True)
        else:
            entry["last_state"] = state
        self._persist()

    def remove(self, label: str, chat_id: str | None) -> None:
        """Leave the watch set (finished, or dropped). Idempotent."""
        if not chat_id:
            return
        if self._entries.pop((label, chat_id), None) is not None:
            self._persist()

    def remove_account(self, label: str) -> list[str]:
        """Drop every watch/sweep entry for one account (the
        force-close escape hatch). Returns removed chat ids."""
        removed = [cid for (lab, cid) in list(self._entries)
                   if lab == label]
        for cid in removed:
            self._entries.pop((label, cid), None)
        for key in [k for k in self._recent if k[0] == label]:
            self._recent.pop(key, None)
        if removed:
            self._persist()
        return removed

    def note_finished(self, label: str, chat_id: str | None) -> None:
        """Record a chat as finished for the dialog-coverage
        sweep: it will be re-scanned every sweep_interval until
        the sweep window elapses. Called by poll_entry when a
        watched chat finishes, and by the tool layer when a
        client observation sees a chat finished (so chats that
        were never watched still get swept). A chat currently in
        the watch set is not recorded — its polls cover it. A
        repeat call refreshes the window."""
        if not self.enabled or not chat_id:
            return
        key = (label, chat_id)
        if key in self._entries:
            return
        entry = self._recent.get(key)
        if entry is None:
            self._recent[key] = {
                "finished_at": self._clock(),
                "next_due": self._monotonic()
                + self._stagger_offset(label, chat_id)
                * (self.sweep_interval / self.interval
                   if self.interval > 0 else 1.0),
            }
        else:
            entry["finished_at"] = self._clock()
        self._persist()

    def __contains__(self, key: tuple[str, str]) -> bool:
        return key in self._entries

    # -- polling --------------------------------------------------------

    async def poll_entry(self, label: str, chat_id: str) -> str:
        """One poll of one watched chat. Returns the outcome:
        "generating" / "finished" (entry removed) / "failed"
        (failure counted) / "dropped" (failure bound reached,
        entry removed) / "skipped_busy" / "skipped_login" /
        "not_watched". Never raises."""
        key = (label, chat_id)
        entry = self._entries.get(key)
        if entry is None:
            return "not_watched"
        try:
            driver = self._driver_for(label)
        except Exception as exc:  # noqa: BLE001 - counts as a failure
            return self._note_failure(key, entry, f"driver: {exc!r}")
        if getattr(driver, "in_login_mode", False):
            # Never disturb a login handover; not a failure.
            entry["next_due"] = self._monotonic() + self.interval
            return "skipped_login"
        lock = driver.operation_lock
        if lock.locked():
            # A live operation (e.g. a user's send) holds the
            # driver: skip this tick, do not queue on the lock.
            entry["next_due"] = self._monotonic() + self.interval
            return "skipped_busy"
        try:
            # Take the lock through the driver's owner-tracking
            # hold when it offers one, so the state pass's own
            # panel capture does not read its own lock as
            # driver_busy; duck-typed drivers without it get the
            # raw lock, as before.
            hold = getattr(driver, "hold_operation_lock", None)
            if callable(hold):
                async with hold():
                    result = await self._state_pass(label, chat_id)
            else:
                async with lock:
                    result = await self._state_pass(label, chat_id)
        except Exception as exc:  # noqa: BLE001 - counts as a failure
            skip = _launch_skip_reason(exc=exc)
            if skip is not None:
                return self._note_skip(key, entry, skip)
            return self._note_failure(key, entry, f"pass: {exc!r}")
        state = (result or {}).get("state")
        entry["polls"] = entry.get("polls", 0) + 1
        if state == "finished":
            if (result or {}).get("pending_dialog") is not None:
                # Finished WITH an unresolved dialog: the dialog
                # is exactly what the polls exist to catch, so
                # the chat stays in the set — on the slower sweep
                # cadence, since a dialog the auto-approve pass
                # just declined will not change by the second —
                # until it clears or the sweep window elapses.
                since = entry.get("dialog_since")
                if since is None:
                    entry["dialog_since"] = since = self._clock()
                if self._clock() - since <= self.sweep_window:
                    entry["last_state"] = "finished"
                    entry["failures"] = 0
                    entry["next_due"] = self._monotonic() \
                        + self.sweep_interval
                    self._persist()
                    print(f"[watcher] finished with dialog "
                          f"{label}/{chat_id} — retained for "
                          f"rescans", flush=True)
                    return "finished_dialog"
            # Completion is already in the jobs ledger — the state
            # pass records it. The chat leaves the set and enters
            # the finished-chat sweep, which keeps re-scanning it
            # for a late dialog until the window elapses.
            self._entries.pop(key, None)
            self._persist()
            self.note_finished(label, chat_id)
            print(f"[watcher] finished {label}/{chat_id} "
                  f"(polls={entry['polls']})", flush=True)
            return "finished"
        if state == "generating":
            entry["last_state"] = "generating"
            entry["failures"] = 0
            entry.pop("dialog_since", None)
            entry["next_due"] = self._monotonic() + self.interval
            self._persist()
            return "generating"
        skip = _launch_skip_reason(
            error_kind=(result or {}).get("error_kind"))
        if skip is not None:
            return self._note_skip(key, entry, skip)
        return self._note_failure(
            key, entry, f"state {state!r}")

    def _note_skip(self, key, entry, why: str) -> str:
        """A poll that could not run for environmental reasons
        (browser capacity reached, launch crashed / thread-
        exhausted, region wall): reschedule without counting a failure and
        without counting the poll — like the busy-lock skip, the
        chat simply waits for a better tick. Returns the outcome
        name ("skipped_capacity" / "skipped_launch_failure" /
        "skipped_region_restricted")."""
        entry["next_due"] = self._monotonic() + self.interval
        return f"skipped_{why}"

    def _note_failure(self, key, entry, why: str) -> str:
        entry["failures"] = entry.get("failures", 0) + 1
        entry["polls"] = entry.get("polls", 0) + 1
        if entry["failures"] >= self.max_failures:
            self._entries.pop(key, None)
            self._persist()
            # A dropped chat may still surface a dialog later;
            # the finished-chat sweep keeps an eye on it.
            self.note_finished(key[0], key[1])
            print(f"[watcher] dropping {key[0]}/{key[1]} after "
                  f"{entry['failures']} consecutive failures "
                  f"({why})", flush=True)
            return "dropped"
        entry["next_due"] = self._monotonic() + self.interval
        self._persist()
        return "failed"

    async def poll_due(self) -> list[dict]:
        """Poll every chat whose due time has arrived, staggered
        by self.stagger between individual polls. Returns one
        {account, chat_id, outcome} per poll, in poll order."""
        now = self._monotonic()
        due = [key for key, entry in self._entries.items()
               if entry.get("next_due", 0.0) <= now]
        outcomes: list[dict] = []
        for index, (label, chat_id) in enumerate(due):
            if index > 0 and self.stagger > 0:
                await self._sleep(self.stagger)
            outcome = await self.poll_entry(label, chat_id)
            outcomes.append({"account": label, "chat_id": chat_id,
                             "outcome": outcome})
        return outcomes

    # -- finished-chat sweep (dialog coverage) --------------------------

    async def sweep_due(self) -> list[dict]:
        """Re-scan due recently-finished chats, oldest first,
        capped at sweep_max_per_tick so the browser slots stay
        available for live work. Returns one {account, chat_id,
        outcome} per rescan."""
        now = self._monotonic()
        due = sorted(
            (key for key, entry in self._recent.items()
             if entry.get("next_due", 0.0) <= now),
            key=lambda k: self._recent[k].get("finished_at", 0.0))
        outcomes: list[dict] = []
        for index, (label, chat_id) in enumerate(
                due[:self.sweep_max_per_tick]):
            if index > 0 and self.stagger > 0:
                await self._sleep(self.stagger)
            outcome = await self._sweep_entry(label, chat_id)
            outcomes.append({"account": label, "chat_id": chat_id,
                             "outcome": outcome})
        return outcomes

    async def _sweep_entry(self, label: str, chat_id: str) -> str:
        """One rescan of one finished chat. Same guards and skip
        rules as a poll (login handover untouched, busy driver
        skipped, launch/capacity/region problems reschedule
        without penalty). Outcomes: "generating" / "dialog"
        (chat re-entered the watch set), "still_finished",
        "expired" (window elapsed, tracking ended), "failed",
        "skipped_busy" / "skipped_login" / "skipped_*",
        "not_tracked". Never raises."""
        key = (label, chat_id)
        entry = self._recent.get(key)
        if entry is None:
            return "not_tracked"

        def reschedule(outcome: str) -> str:
            entry["next_due"] = self._monotonic() \
                + self.sweep_interval
            return outcome

        try:
            driver = self._driver_for(label)
        except Exception:  # noqa: BLE001 - rescan again later
            return reschedule("failed")
        if getattr(driver, "in_login_mode", False):
            return reschedule("skipped_login")
        lock = driver.operation_lock
        if lock.locked():
            return reschedule("skipped_busy")
        try:
            hold = getattr(driver, "hold_operation_lock", None)
            if callable(hold):
                async with hold():
                    result = await self._state_pass(label, chat_id)
            else:
                async with lock:
                    result = await self._state_pass(label, chat_id)
        except Exception as exc:  # noqa: BLE001 - rescan again later
            skip = _launch_skip_reason(exc=exc)
            if skip is not None:
                return reschedule(f"skipped_{skip}")
            return reschedule("failed")
        if (result or {}).get("pending_dialog") is not None:
            # A late dialog: back into the watch set, where the
            # retention rule keeps it covered until it clears.
            self._recent.pop(key, None)
            self.add(label, chat_id, state="finished")
            watch_entry = self._entries.get(key)
            if watch_entry is not None:
                watch_entry["dialog_since"] = self._clock()
                watch_entry["next_due"] = self._monotonic() \
                    + self.sweep_interval
                self._persist()
            print(f"[watcher] sweep found dialog on finished "
                  f"{label}/{chat_id} — re-watching", flush=True)
            return "dialog"
        state = (result or {}).get("state")
        if state == "generating":
            self._recent.pop(key, None)
            self.add(label, chat_id)
            print(f"[watcher] sweep found {label}/{chat_id} "
                  f"generating again — re-watching", flush=True)
            return "generating"
        skip = _launch_skip_reason(
            error_kind=(result or {}).get("error_kind"))
        if skip is not None:
            return reschedule(f"skipped_{skip}")
        if state == "finished":
            if self._clock() - entry.get("finished_at", 0.0) \
                    > self.sweep_window:
                self._recent.pop(key, None)
                self._persist()
                print(f"[watcher] sweep window elapsed for "
                      f"{label}/{chat_id} — coverage ended",
                      flush=True)
                return "expired"
            return reschedule("still_finished")
        return reschedule("failed")

    # -- lifecycle ------------------------------------------------------

    async def start(self) -> bool:
        """Load the persisted set and start the poll loop.
        Returns False when disabled or already running. Never
        raises — a watcher failure must not fail app startup."""
        if not self.enabled or self._task is not None:
            return False
        try:
            persisted = self._store.load()
        except Exception as exc:  # noqa: BLE001 - load never raises,
            print(f"[watcher] load failed: {exc!r}", flush=True)
            persisted = {}  # but belt-and-braces costs nothing
        now = self._monotonic()
        index = 0
        for label, bucket in persisted.items():
            for chat_id, saved in bucket.items():
                key = (label, chat_id)
                if key in self._entries:
                    continue
                self._entries[key] = {
                    "since": saved.get("since") or self._clock(),
                    "last_state": saved.get("last_state"),
                    "polls": saved.get("polls", 0),
                    "failures": saved.get("failures", 0),
                    # Resume promptly but staggered, not in a burst.
                    "next_due": now + index * self.stagger,
                }
                index += 1
        # Resume the finished-chat sweep set the same way,
        # dropping entries whose window already elapsed while
        # the server was down.
        try:
            persisted_recent = self._store.load_recent()
        except Exception as exc:  # noqa: BLE001 - same tolerance
            print(f"[watcher] recent load failed: {exc!r}",
                  flush=True)
            persisted_recent = {}
        cutoff = self._clock() - self.sweep_window
        for label, bucket in persisted_recent.items():
            for chat_id, saved in bucket.items():
                key = (label, chat_id)
                if key in self._entries or key in self._recent:
                    continue
                finished_at = saved.get("finished_at") or 0.0
                if finished_at < cutoff:
                    continue
                self._recent[key] = {
                    "finished_at": finished_at,
                    "next_due": now + index * self.stagger,
                }
                index += 1
        self._stop = asyncio.Event()
        self._task = asyncio.ensure_future(self._run())
        print(f"[watcher] started (interval={self.interval}s, "
              f"watching {len(self._entries)} chat(s), "
              f"sweeping {len(self._recent)} finished)", flush=True)
        return True

    async def stop(self) -> None:
        """Stop the poll loop cleanly and persist the set."""
        if self._task is None:
            return
        task, self._task = self._task, None
        if self._stop is not None:
            self._stop.set()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        self._persist()
        print("[watcher] stopped", flush=True)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _run_sweep(self, why: str) -> None:
        """Run the injected zombie-sweep hook once. Never raises:
        a failed sweep is logged and the loop carries on."""
        if self._sweep_hook is None:
            return
        try:
            report = await self._sweep_hook()
        except Exception as exc:  # noqa: BLE001 - keep watching
            print(f"[watcher] zombie sweep ({why}) failed: "
                  f"{exc!r}", flush=True)
            return
        total = (report or {}).get("total", 0)
        if total:
            print(f"[watcher] zombie sweep ({why}): killed "
                  f"{total} orphan process(es)", flush=True)

    async def _run_idle_close(self, why: str) -> None:
        """Run the injected idle-close hook once, with the
        account labels that have a chat in the watch set (the
        reaper never closes those). Never raises: a failed pass
        is logged and the loop carries on."""
        if self._idle_close_hook is None:
            return
        watched = {label for (label, _chat_id) in self._entries}
        try:
            closed = await self._idle_close_hook(watched)
        except Exception as exc:  # noqa: BLE001 - keep watching
            print(f"[watcher] idle close ({why}) failed: "
                  f"{exc!r}", flush=True)
            return
        if closed:
            print(f"[watcher] idle close ({why}): closed "
                  f"{len(closed)} browser(s): "
                  f"{', '.join(closed)}", flush=True)

    async def _run(self) -> None:
        assert self._stop is not None
        while not self._stop.is_set():
            self._tick_count += 1
            try:
                await self.poll_due()
                await self.sweep_due()
            except Exception as exc:  # noqa: BLE001 - keep watching
                print(f"[watcher] tick failed: {exc!r}", flush=True)
            # Zombie sweep + idle close triggers: the last MCP
            # client session ending (session_check consumes the
            # transition), and the periodic cadence. The sweep
            # only kills orphan processes; the idle close only
            # closes provably-idle, unwatched browsers — running
            # browsers in active use are never touched by either,
            # so watched chats keep being watched.
            if self._session_check is not None:
                try:
                    sessions_ended = bool(self._session_check())
                except Exception as exc:  # noqa: BLE001
                    print(f"[watcher] session check failed: "
                          f"{exc!r}", flush=True)
                    sessions_ended = False
                if sessions_ended:
                    await self._run_sweep("session-end")
                    await self._run_idle_close("session-end")
            if self._sweep_hook is not None \
                    and self._tick_count % self._sweep_every == 0:
                await self._run_sweep("periodic")
            if self._idle_close_hook is not None \
                    and self._tick_count % self._sweep_every == 0:
                await self._run_idle_close("periodic")
            # Sleep until the nearest due time (bounded by the
            # interval, so a newly added chat is picked up within
            # one interval even mid-sleep).
            now = self._monotonic()
            waits = [entry.get("next_due", now + self.interval) - now
                     for entry in self._entries.values()]
            delay = min([self.interval, *waits]) if waits \
                else self.interval
            delay = max(0.05, delay)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    # -- reporting --------------------------------------------------------

    def status(self) -> dict:
        """gemini_get_watch payload: enabled/running, the poll
        interval, the current watch set (oldest first), and the
        finished-chat sweep set (oldest finish first)."""
        chats = [
            {"account": label, "chat_id": chat_id,
             "watching_since": entry.get("since"),
             "last_state": entry.get("last_state"),
             "polls": entry.get("polls", 0)}
            for (label, chat_id), entry in sorted(
                self._entries.items(),
                key=lambda kv: kv[1].get("since", 0.0))
        ]
        recent = [
            {"account": label, "chat_id": chat_id,
             "finished_at": entry.get("finished_at")}
            for (label, chat_id), entry in sorted(
                self._recent.items(),
                key=lambda kv: kv[1].get("finished_at", 0.0))
        ]
        return {"enabled": self.enabled,
                "running": self.running,
                "poll_interval_seconds": self.interval,
                "chats": chats,
                "recently_finished": recent}
