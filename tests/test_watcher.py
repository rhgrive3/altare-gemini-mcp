"""Checks for the resident chat watcher (watcher.py).

The watcher polls chats the server has seen generating until
they finish — mechanically, in-server, independent of any client
polling. Everything here runs on fake drivers + a fake registry;
no browser, no network:

  - a chat enters the set when observed generating and leaves
    when a poll shows finished; the completion lands in the jobs
    ledger (the state pass used here is shaped exactly like
    server.py's: driver get_state + ledger update_state)
  - repeated failures (raised pass, or state "unknown") drop the
    chat after the configured bound, logged by outcome "dropped"
  - the set persists to disk: a NEW watcher over the same store
    file resumes watching the same chats (simulated restart)
  - WATCHER disabled (enabled=False): no task, no polls, add()
    is a no-op
  - a busy driver (operation lock held — a live send) is SKIPPED,
    not blocked on and not counted as a failure; an account in
    login handover is skipped too
  - a down browser is relaunched through the driver's own start
    path (the fake's get_state mimics _page_for -> start(), the
    path that carries the MAX_BROWSERS cap guard), and the
    watcher never sends a prompt (the fake's send raises)
  - polls within one tick are staggered (injected sleep records
    the pause between polls)
  - start()/stop() drive the real background loop

Run with the venv python:
    python3 tests/test_watcher.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile
import time

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-watch-")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from jobs_ledger import JobsLedger  # noqa: E402
from watcher import (  # noqa: E402
    ChatWatcher,
    WatchStore,
    parse_watcher_enabled,
)


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def check_true(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok: {name}")


class FakeDriver:
    """The GeminiDriver surface the watcher uses: is_running,
    operation_lock, in_login_mode, and get_state(). Like the real
    driver's _page_for, get_state relaunches a down browser via
    start() first (the cap-guarded path). Scripted outcomes are
    dicts (returned) or Exceptions (raised); an exhausted script
    defaults to finished."""

    def __init__(self, script=(), running=True):
        self.is_running = running
        self.operation_lock = asyncio.Lock()
        self.in_login_mode = False
        self._script = list(script)
        self.starts = 0
        self.state_calls = 0

    async def start(self):
        self.starts += 1
        self.is_running = True

    async def get_state(self, chat_id):
        if not self.is_running:
            await self.start()
        self.state_calls += 1
        item = self._script.pop(0) if self._script else {
            "state": "finished", "latest_reply": "done"}
        if isinstance(item, Exception):
            raise item
        return {"chat_id": chat_id, **item}

    async def send_prompt(self, *args, **kwargs):
        raise AssertionError("the watcher must never send prompts")


def make_pass(drivers, ledger):
    """A state pass shaped exactly like server._watcher_state_pass
    (driver get_state + jobs-ledger recording)."""

    async def state_pass(label, chat_id):
        result = await drivers[label].get_state(chat_id)
        ledger.update_state(label, chat_id,
                            result.get("state", "unknown"),
                            latest_reply=result.get("latest_reply"))
        return result

    return state_pass


def make_watcher(drivers, ledger, store_path, **kwargs):
    kwargs.setdefault("interval", 0.2)
    kwargs.setdefault("stagger", 0.0)
    return ChatWatcher(WatchStore(store_path),
                       driver_for=lambda label: drivers[label],
                       state_pass=make_pass(drivers, ledger),
                       **kwargs)


def force_due(watcher):
    for entry in watcher._entries.values():
        entry["next_due"] = 0.0


def env_checks():
    check("WATCHER unset -> on", parse_watcher_enabled(None), True)
    check("WATCHER 1 -> on", parse_watcher_enabled("1"), True)
    check("WATCHER junk -> on", parse_watcher_enabled("yes"), True)
    for raw in ("0", "false", "no", "off", " OFF "):
        check(f"WATCHER {raw!r} -> off",
              parse_watcher_enabled(raw), False)
    print("all watcher env checks passed")


async def lifecycle_checks():
    store = os.path.join(_TMP, "life.json")
    ledger = JobsLedger(os.path.join(_TMP, "life-jobs.json"))
    drivers = {"default": FakeDriver([
        {"state": "generating"},
        {"state": "finished", "latest_reply": "答えは42"},
    ])}
    watcher = make_watcher(drivers, ledger, store)

    # Observed generating -> enters the set.
    watcher.add("default", "chat1")
    check_true("entered on generating",
               ("default", "chat1") in watcher)
    status = watcher.status()
    check("status watching count", len(status["chats"]), 1)
    check("status last_state", status["chats"][0]["last_state"],
          "generating")

    # Poll 1: still generating -> stays, polls counted.
    force_due(watcher)
    outcomes = await watcher.poll_due()
    check("poll 1 outcome", outcomes[0]["outcome"], "generating")
    check_true("still watched after generating",
               ("default", "chat1") in watcher)
    check("polls counted", watcher.status()["chats"][0]["polls"], 1)

    # Poll 2: finished -> leaves the set, completion in the ledger.
    force_due(watcher)
    outcomes = await watcher.poll_due()
    check("poll 2 outcome", outcomes[0]["outcome"], "finished")
    check_true("left on finished",
               ("default", "chat1") not in watcher)
    job = ledger.get_history("default", "chat1")
    check("ledger state", job["state"], "finished")
    check("ledger reply", job["latest_reply"], "答えは42")

    # remove() is idempotent; add() ignores a missing chat id.
    watcher.remove("default", "chat1")
    watcher.add("default", None)
    watcher.add("default", "")
    check("no phantom entries", watcher.status()["chats"], [])
    print("all watcher lifecycle checks passed")


async def failure_checks():
    store = os.path.join(_TMP, "fail.json")
    ledger = JobsLedger(os.path.join(_TMP, "fail-jobs.json"))
    boom = RuntimeError("page exploded")
    drivers = {"default": FakeDriver([boom, boom, boom, boom])}
    watcher = make_watcher(drivers, ledger, store, max_failures=3)
    watcher.add("default", "chatX")
    outcomes = []
    for _ in range(3):
        force_due(watcher)
        outcomes.extend(await watcher.poll_due())
    check("failure outcomes",
          [o["outcome"] for o in outcomes],
          ["failed", "failed", "dropped"])
    check("state calls", drivers["default"].state_calls, 3)
    check_true("dropped from set",
               ("default", "chatX") not in watcher)

    # "unknown" states count toward the same bound.
    drivers2 = {"default": FakeDriver([{"state": "unknown"}])}
    watcher2 = make_watcher(drivers2, ledger, store, max_failures=1)
    watcher2.add("default", "chatY")
    force_due(watcher2)
    outcomes = await watcher2.poll_due()
    check("unknown outcome", outcomes[0]["outcome"], "dropped")
    print("all watcher failure checks passed")


async def skip_checks():
    store = os.path.join(_TMP, "skip.json")
    ledger = JobsLedger(os.path.join(_TMP, "skip-jobs.json"))
    drivers = {"default": FakeDriver([{"state": "generating"}])}
    watcher = make_watcher(drivers, ledger, store)
    watcher.add("default", "chatB")

    # Busy driver (a live send holds the operation lock): skipped,
    # no state call, no failure counted.
    await drivers["default"].operation_lock.acquire()
    try:
        outcome = await watcher.poll_entry("default", "chatB")
    finally:
        drivers["default"].operation_lock.release()
    check("busy outcome", outcome, "skipped_busy")
    check("busy: no state call", drivers["default"].state_calls, 0)
    entry = watcher._entries[("default", "chatB")]
    check("busy: failures untouched", entry["failures"], 0)

    # Login handover in progress: skipped the same way.
    drivers["default"].in_login_mode = True
    outcome = await watcher.poll_entry("default", "chatB")
    check("login outcome", outcome, "skipped_login")
    check("login: no state call", drivers["default"].state_calls, 0)
    print("all watcher skip checks passed")


async def relaunch_checks():
    store = os.path.join(_TMP, "down.json")
    ledger = JobsLedger(os.path.join(_TMP, "down-jobs.json"))
    drivers = {"default": FakeDriver(
        [{"state": "finished", "latest_reply": "ok"}], running=False)}
    watcher = make_watcher(drivers, ledger, store)
    watcher.add("default", "chatD")
    force_due(watcher)
    outcomes = await watcher.poll_due()
    check("down-browser outcome", outcomes[0]["outcome"], "finished")
    check("relaunch via start path", drivers["default"].starts, 1)
    print("all watcher relaunch checks passed")


async def stagger_checks():
    store = os.path.join(_TMP, "stagger.json")
    ledger = JobsLedger(os.path.join(_TMP, "stagger-jobs.json"))
    drivers = {"a": FakeDriver(), "b": FakeDriver()}
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    watcher = make_watcher(drivers, ledger, store, stagger=0.5,
                           sleep=fake_sleep)
    watcher.add("a", "chatA")
    watcher.add("b", "chatB")
    force_due(watcher)
    outcomes = await watcher.poll_due()
    check("stagger: both polled", len(outcomes), 2)
    check("stagger: one pause between polls", sleeps, [0.5])
    print("all watcher stagger checks passed")


async def persistence_checks():
    store = os.path.join(_TMP, "persist.json")
    ledger = JobsLedger(os.path.join(_TMP, "persist-jobs.json"))
    drivers = {"default": FakeDriver([{"state": "generating"}]),
               "other": FakeDriver([{"state": "generating"}])}
    first = make_watcher(drivers, ledger, store)
    first.add("default", "chatP")
    first.add("other", "chatQ")
    force_due(first)
    await first.poll_due()  # both: one generating poll on record

    # Simulated restart: a brand-new watcher over the same store.
    second = make_watcher(drivers, ledger, store)
    check("before start: nothing loaded", second.status()["chats"],
          [])
    check("start returns True", await second.start(), True)
    try:
        chats = {(c["account"], c["chat_id"]): c
                 for c in second.status()["chats"]}
        check("resumed set", sorted(chats),
              [("default", "chatP"), ("other", "chatQ")])
        check("polls preserved", chats[("default", "chatP")]["polls"],
              1)
        check("running", second.status()["running"], True)
        check("double start refused", await second.start(), False)
    finally:
        await second.stop()
    check("stopped", second.status()["running"], False)
    print("all watcher persistence checks passed")


async def disabled_checks():
    store = os.path.join(_TMP, "disabled.json")
    ledger = JobsLedger(os.path.join(_TMP, "disabled-jobs.json"))
    drivers = {"default": FakeDriver()}
    watcher = make_watcher(drivers, ledger, store, enabled=False)
    watcher.add("default", "chatZ")
    check("disabled: add is a no-op", watcher.status()["chats"], [])
    check("disabled: start refused", await watcher.start(), False)
    check("disabled: not running", watcher.status()["running"],
          False)
    check("disabled: enabled flag", watcher.status()["enabled"],
          False)
    check("disabled: no polls", await watcher.poll_due(), [])
    check("disabled: no state calls", drivers["default"].state_calls,
          0)
    print("all watcher disabled checks passed")


async def loop_checks():
    store = os.path.join(_TMP, "loop.json")
    ledger = JobsLedger(os.path.join(_TMP, "loop-jobs.json"))
    drivers = {"default": FakeDriver([
        {"state": "generating"},
        {"state": "generating"},
        {"state": "finished", "latest_reply": "loop done"},
    ])}
    watcher = make_watcher(drivers, ledger, store, interval=0.05)
    watcher.add("default", "chatL")
    check("loop start", await watcher.start(), True)
    try:
        deadline = time.monotonic() + 3.0
        while ("default", "chatL") in watcher \
                and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        check_true("loop watched to completion",
                   ("default", "chatL") not in watcher)
        job = ledger.get_history("default", "chatL")
        check("loop ledger state", job["state"], "finished")
    finally:
        await watcher.stop()
    print("all watcher loop checks passed")


async def sweep_checks():
    # Dialog coverage (2026-12-10): finished chats keep being
    # re-scanned, and a finished read WITH a dialog retains the
    # chat in the watch set.
    store = os.path.join(_TMP, "sweep.json")
    ledger = JobsLedger(os.path.join(_TMP, "sweep-jobs.json"))
    dialog = {"reason": "action_not_whitelisted", "text": "許可?"}
    drivers = {"default": FakeDriver([
        {"state": "finished", "latest_reply": "done"},       # poll
        {"state": "finished"},                               # sweep 1
        {"state": "finished", "pending_dialog": dialog},     # sweep 2
        {"state": "finished", "pending_dialog": dialog},     # retained poll
        {"state": "finished"},                               # dialog cleared
    ])}
    watcher = make_watcher(drivers, ledger, store,
                           sweep_interval=0.2, sweep_window=3600.0)
    watcher.add("default", "chatS")

    force_due(watcher)
    outcomes = await watcher.poll_due()
    check("sweep: finish outcome", outcomes[0]["outcome"], "finished")
    check_true("sweep: left watch set",
               ("default", "chatS") not in watcher)
    recent = watcher.status()["recently_finished"]
    check("sweep: recorded recent", len(recent), 1)
    check("sweep: recent chat", recent[0]["chat_id"], "chatS")

    def force_sweep_due():
        for entry in watcher._recent.values():
            entry["next_due"] = 0.0

    force_sweep_due()
    outcomes = await watcher.sweep_due()
    check("sweep: quiet outcome", outcomes[0]["outcome"],
          "still_finished")
    check("sweep: still tracked",
          len(watcher.status()["recently_finished"]), 1)

    force_sweep_due()
    outcomes = await watcher.sweep_due()
    check("sweep: dialog outcome", outcomes[0]["outcome"], "dialog")
    check_true("sweep: dialog re-watched",
               ("default", "chatS") in watcher)
    check("sweep: recent drained",
          watcher.status()["recently_finished"], [])

    # Retained: polls keep the chat while the dialog persists,
    # then a clean finished read releases it back to the sweep.
    force_due(watcher)
    outcomes = await watcher.poll_due()
    check("sweep: retained outcome", outcomes[0]["outcome"],
          "finished_dialog")
    check_true("sweep: retained in set",
               ("default", "chatS") in watcher)
    force_due(watcher)
    outcomes = await watcher.poll_due()
    check("sweep: released outcome", outcomes[0]["outcome"],
          "finished")
    check_true("sweep: released from set",
               ("default", "chatS") not in watcher)
    check("sweep: back in recent",
          len(watcher.status()["recently_finished"]), 1)

    # Window expiry ends coverage.
    watcher._recent[("default", "chatS")]["finished_at"] = \
        time.time() - 7200.0
    drivers["default"] = FakeDriver([{"state": "finished"}])
    watcher._driver_for = lambda label: drivers[label]
    force_sweep_due()
    outcomes = await watcher.sweep_due()
    check("sweep: expired outcome", outcomes[0]["outcome"], "expired")
    check("sweep: expired drained",
          watcher.status()["recently_finished"], [])

    # A finished chat nobody watched still gets swept, and a
    # generating rescan re-enters the watch set.
    drivers2 = {"default": FakeDriver([{"state": "generating"}])}
    watcher2 = make_watcher(drivers2, ledger, store,
                            sweep_interval=0.2, sweep_window=3600.0)
    watcher2.note_finished("default", "chatN")
    check("sweep: noted recent",
          len(watcher2.status()["recently_finished"]), 1)
    for entry in watcher2._recent.values():
        entry["next_due"] = 0.0
    outcomes = await watcher2.sweep_due()
    check("sweep: revived outcome", outcomes[0]["outcome"],
          "generating")
    check_true("sweep: revived watched",
               ("default", "chatN") in watcher2)
    check("sweep: revived recent drained",
          watcher2.status()["recently_finished"], [])

    # The sweep set persists across a restart.
    watcher2.note_finished("default", "chatP")
    watcher3 = make_watcher(drivers2, ledger, store,
                            sweep_interval=0.2, sweep_window=3600.0)
    check("sweep: restart loads recent",
          await watcher3.start(), True)
    try:
        check("sweep: recent survived restart",
              [c["chat_id"] for c in
               watcher3.status()["recently_finished"]],
              ["chatP"])
    finally:
        await watcher3.stop()
    print("all watcher sweep checks passed")


def main():
    env_checks()
    asyncio.run(lifecycle_checks())
    asyncio.run(failure_checks())
    asyncio.run(skip_checks())
    asyncio.run(relaunch_checks())
    asyncio.run(stagger_checks())
    asyncio.run(persistence_checks())
    asyncio.run(disabled_checks())
    asyncio.run(loop_checks())
    asyncio.run(sweep_checks())
    print("all watcher suites passed")


if __name__ == "__main__":
    main()
