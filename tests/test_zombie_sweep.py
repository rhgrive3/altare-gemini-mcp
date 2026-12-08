"""Checks for the zombie/orphan Chrome sweep, the launch
retry schedule, the watcher sweep triggers + capacity
protection, the MCP session-activity tracker, and the
middleware session observation.

Everything runs on fakes — no real processes are consulted or
killed:
  - /proc is a FakeProc: (pid, argv) entries served by a
    monkeypatched gemini_driver.read_proc_cmdlines, and the
    driver's _terminate_pids is replaced by a recorder that
    "kills" by removing entries (so post-kill rescans see the
    processes gone, like the real thing).
  - Launches are stubbed per driver (_launch_once replaced);
    the retry schedule is shrunk via the LAUNCH_RETRY_WAITS
    module constant.
  - The watcher runs on fake drivers/state passes; the session
    tracker runs on a fake clock.

Checks:
  - driver sweep: orphans for a DOWN profile are killed (main +
    renderer + crashpad argv shapes), stale singleton locks
    removed, counter + report updated
  - a node-driver process mentioning the profile path is NOT
    matched (not a browser process); another profile's Chrome
    is untouched; non-Chrome programs are untouched
  - a RUNNING driver's sweep refuses (kills nothing); a
    login-mode driver's sweep refuses
  - registry sweep: down profiles swept, running + login-mode
    profiles skipped, zombies_swept_total aggregates
  - start(): pthread failure -> sweep -> retry succeeds,
    launch_retried reported; non-pthread error -> no retry;
    pthread errors outlasting the schedule -> attempts capped
    at 1 + len(waits), and the NEXT start() sweeps first
    (previous-launch-failed path); BrowserCapacityReached from
    a launch is never retried
  - watcher: capacity/crash/pthread poll failures are skips
    (failures stay 0 across > max_failures polls, chat stays
    watched); a plain error still counts as a failure
  - watcher sweep triggers: periodic cadence fires the hook;
    a session drop-to-zero fires it immediately (huge periodic
    cadence set, so only the session trigger can explain it)
  - session tracker: touch/end/idle-expiry transitions,
    dropped_to_zero fires exactly once per drop and re-arms
  - middleware: an initialize response registers the session,
    requests touch it, DELETE ends it

Run with a python that has fastmcp + playwright + httpx installed:
    python3 tests/test_zombie_sweep.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import gemini_driver  # noqa: E402
from gemini_driver import (  # noqa: E402
    BrowserCapacityReached,
    DriverRegistry,
    GeminiDriver,
)
from session_activity import McpSessionActivity  # noqa: E402
from watcher import ChatWatcher, WatchStore  # noqa: E402

PROFILE_A = "/data/profiles/acc-a"
PROFILE_B = "/data/profiles/acc-b"


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def chrome(pid, profile, extra=()):
    return (pid, ["/opt/google/chrome/chrome",
                  f"--user-data-dir={profile}", *extra])


class FakeProc:
    """Fake /proc: entries served to the driver module, kills
    recorded (and entries removed, so rescans agree)."""

    def __init__(self, entries):
        self.entries = list(entries)
        self.killed = []

    def read(self):
        return list(self.entries)

    async def terminate(self, pids):
        for pid in pids:
            self.killed.append(pid)
        gone = set(pids)
        self.entries = [e for e in self.entries if e[0] not in gone]


class ProcPatch:
    """Install a FakeProc over the driver module's /proc reads
    and the driver's terminate step; restores on exit."""

    def __init__(self, entries):
        self.proc = FakeProc(entries)

    def __enter__(self):
        self._read = gemini_driver.read_proc_cmdlines
        self._term = GeminiDriver._terminate_pids
        gemini_driver.read_proc_cmdlines = self.proc.read
        GeminiDriver._terminate_pids = staticmethod(self.proc.terminate)
        return self.proc

    def __exit__(self, *exc):
        gemini_driver.read_proc_cmdlines = self._read
        GeminiDriver._terminate_pids = self._term
        return False


# ---------------------------------------------------------------------------
# Driver + registry sweep
# ---------------------------------------------------------------------------

async def driver_sweep_checks(tmp):
    profile = os.path.join(tmp, "acc-a")
    os.makedirs(profile)
    for name in GeminiDriver.PROFILE_LOCK_FILES:
        with open(os.path.join(profile, name), "w") as fh:
            fh.write("x")
    entries = [
        chrome(101, profile),
        chrome(102, profile, ("--type=renderer",)),
        (103, ["/opt/google/chrome/chrome_crashpad_handler",
               f"--user-data-dir={profile}"]),
        # Playwright's node driver mentions the profile path but
        # is NOT a browser process — never matched.
        (104, ["/usr/bin/node", "playwright/driver.js",
               f"--user-data-dir={profile}"]),
        # Another account's Chrome: untouched by this sweep.
        chrome(105, PROFILE_B),
        # Not Chrome at all.
        (106, ["/usr/bin/python3", "server.py"]),
    ]
    drv = GeminiDriver(profile_dir=profile)
    drv.account_label = "acc-a"
    with ProcPatch(entries) as proc:
        report = await drv.sweep_zombie_chromes()
        check("sweep killed own orphans", sorted(proc.killed),
              [101, 102, 103])
        check("sweep report killed", report["killed"], 3)
        check("sweep counter", drv.zombies_swept_total, 3)
        remaining = [pid for pid, _ in proc.entries]
        check("other processes survive", sorted(remaining),
              [104, 105, 106])
        check("locks removed once no live chrome",
              sorted(report["removed_locks"]),
              sorted(GeminiDriver.PROFILE_LOCK_FILES))
        # Second sweep: nothing left to kill.
        report2 = await drv.sweep_zombie_chromes()
        check("second sweep kills none", report2["killed"], 0)
        check("counter unchanged", drv.zombies_swept_total, 3)

    # A running driver refuses: its processes are its own.
    drv2 = GeminiDriver(profile_dir=profile)
    drv2.account_label = "acc-a"
    drv2._ctx = object()
    with ProcPatch([chrome(201, profile)]) as proc:
        report = await drv2.sweep_zombie_chromes()
        check("running driver sweep refuses", report["killed"], 0)
        check("running driver kills nothing", proc.killed, [])
    # Login mode refuses too (the handover browser is sacred).
    drv2._ctx = None
    drv2._login_mode = True
    with ProcPatch([chrome(202, profile)]) as proc:
        report = await drv2.sweep_zombie_chromes()
        check("login-mode sweep refuses", report["killed"], 0)
        check("login-mode kills nothing", proc.killed, [])


async def registry_sweep_checks(tmp):
    reg = DriverRegistry(
        accounts_dir=os.path.join(tmp, "profiles"),
        legacy_profile_dir=os.path.join(tmp, "profile"),
        headless=True, max_browsers=2)
    down = reg.get("acc-a")          # browser down -> swept
    up = reg.get("acc-b")            # running -> skipped
    up._ctx = object()
    login = reg.get("acc-c")         # login mode -> skipped
    login._login_mode = True
    entries = [chrome(301, down.profile_dir),
               chrome(302, up.profile_dir),
               chrome(303, login.profile_dir),
               chrome(304, "/somewhere/else")]
    with ProcPatch(entries) as proc:
        report = await reg.sweep_orphan_chromes()
        check("registry killed only down profile", proc.killed,
              [301])
        check("registry report", report["killed"], {"acc-a": 1})
        check("registry total", report["total"], 1)
        check("registry cumulative", report["zombies_swept_total"],
              1)
        check("registry property", reg.zombies_swept_total, 1)


# ---------------------------------------------------------------------------
# start() retry schedule
# ---------------------------------------------------------------------------

PTHREAD = RuntimeError(
    "Browser closed: [pid=42] <process did exit: exitCode=null, "
    "signal=SIGTRAP> [pid=42] pthread_create failed: Resource "
    "temporarily unavailable")


class RetryPatch:
    """Shrink the retry schedule for the duration of a check."""

    def __enter__(self):
        self._waits = gemini_driver.LAUNCH_RETRY_WAITS
        gemini_driver.LAUNCH_RETRY_WAITS = (0.01, 0.02, 0.03)
        return self

    def __exit__(self, *exc):
        gemini_driver.LAUNCH_RETRY_WAITS = self._waits
        return False


async def retry_checks(tmp):
    profile = os.path.join(tmp, "retry")

    # pthread, pthread, success: sweeps between, retried flag set.
    drv = GeminiDriver(profile_dir=profile)
    drv.account_label = "retry"
    events = []

    async def sweep():
        events.append("sweep")
        return {"killed": 0, "pids": [], "removed_locks": []}

    attempts = {"n": 0}

    async def flaky(headless, timeout):
        attempts["n"] += 1
        events.append(f"launch{attempts['n']}")
        if attempts["n"] < 3:
            raise PTHREAD
        drv._ctx = object()

    drv.sweep_zombie_chromes = sweep
    drv._launch_once = flaky
    with RetryPatch():
        await drv.start()
    check("retry attempts", attempts["n"], 3)
    check("retry event order", events,
          ["launch1", "sweep", "launch2", "sweep", "launch3"])
    report = drv.consume_launch_report()
    check("launch_retried reported", report.get("launch_retried"),
          True)
    check("launch_failed cleared", drv._launch_failed, False)

    # Non-pthread error: no retry, no sweep, propagates.
    drv2 = GeminiDriver(profile_dir=profile)
    events2 = []

    async def sweep2():
        events2.append("sweep")
        return {"killed": 0, "pids": [], "removed_locks": []}

    async def broken(headless, timeout):
        events2.append("launch")
        raise ValueError("some other launch problem")

    drv2.sweep_zombie_chromes = sweep2
    drv2._launch_once = broken
    with RetryPatch():
        try:
            await drv2.start()
            raised = None
        except ValueError as exc:
            raised = exc
    check("non-pthread propagates", isinstance(raised, ValueError),
          True)
    check("non-pthread single attempt", events2, ["launch"])
    check("non-pthread marks failed", drv2._launch_failed, True)

    # Capacity refusal from a launch: never retried.
    drv3 = GeminiDriver(profile_dir=profile)
    events3 = []

    async def sweep3():
        events3.append("sweep")
        return {"killed": 0, "pids": [], "removed_locks": []}

    async def refused(headless, timeout):
        events3.append("launch")
        raise BrowserCapacityReached("cap reached")

    drv3.sweep_zombie_chromes = sweep3
    drv3._launch_once = refused
    with RetryPatch():
        try:
            await drv3.start()
            raised3 = None
        except BrowserCapacityReached as exc:
            raised3 = exc
    check("capacity propagates", raised3 is not None, True)
    check("capacity single attempt", events3, ["launch"])

    # pthread forever: attempts capped at 1 + len(waits); the
    # NEXT start() sweeps BEFORE launching (previous-failure path).
    drv4 = GeminiDriver(profile_dir=profile)
    events4 = []

    async def sweep4():
        events4.append("sweep")
        return {"killed": 0, "pids": [], "removed_locks": []}

    async def always_pthread(headless, timeout):
        events4.append("launch")
        raise PTHREAD

    drv4.sweep_zombie_chromes = sweep4
    drv4._launch_once = always_pthread
    with RetryPatch():
        try:
            await drv4.start()
            raised4 = None
        except RuntimeError as exc:
            raised4 = exc
    check("exhausted schedule propagates", raised4 is PTHREAD, True)
    check("attempts capped", events4.count("launch"), 4)
    check("sweeps before each retry", events4.count("sweep"), 3)
    check("still marked failed", drv4._launch_failed, True)

    async def now_works(headless, timeout):
        events4.append("launch-ok")
        drv4._ctx = object()

    drv4._launch_once = now_works
    events4.clear()
    with RetryPatch():
        await drv4.start()
    check("next start sweeps first", events4, ["sweep", "launch-ok"])


# ---------------------------------------------------------------------------
# Watcher: capacity protection + sweep triggers
# ---------------------------------------------------------------------------

class FakeDriver:
    def __init__(self):
        self.operation_lock = asyncio.Lock()
        self.in_login_mode = False


def make_watcher(tmp, state_pass, **kw):
    store = WatchStore(os.path.join(tmp, "watch.json"))
    return ChatWatcher(store, driver_for=lambda label: FakeDriver(),
                       state_pass=state_pass, **kw)


async def watcher_protection_checks(tmp):
    calls = {"n": 0}

    async def capacity_pass(label, chat_id):
        calls["n"] += 1
        raise BrowserCapacityReached("cap reached")

    watcher = make_watcher(tmp, capacity_pass, max_failures=3)
    watcher.add("acc", "chat1")
    for _ in range(5):  # more than max_failures
        outcome = await watcher.poll_entry("acc", "chat1")
        check("capacity poll outcome", outcome, "skipped_capacity")
    entry = watcher._entries[("acc", "chat1")]
    check("capacity failures stay 0", entry["failures"], 0)
    check("chat still watched", ("acc", "chat1") in watcher, True)

    async def pthread_pass(label, chat_id):
        raise RuntimeError("pthread_create: Resource temporarily "
                           "unavailable")

    watcher2 = make_watcher(tmp, pthread_pass, max_failures=3)
    watcher2.add("acc", "chat2")
    outcome = await watcher2.poll_entry("acc", "chat2")
    check("pthread poll outcome", outcome, "skipped_launch_failure")
    check("pthread failures stay 0",
          watcher2._entries[("acc", "chat2")]["failures"], 0)

    async def kind_pass(label, chat_id):
        return {"state": "unknown",
                "error_kind": "browser_capacity_reached"}

    watcher3 = make_watcher(tmp, kind_pass, max_failures=3)
    watcher3.add("acc", "chat3")
    outcome = await watcher3.poll_entry("acc", "chat3")
    check("result-kind capacity outcome", outcome, "skipped_capacity")

    async def plain_fail(label, chat_id):
        raise ValueError("a real failure")

    watcher4 = make_watcher(tmp, plain_fail, max_failures=3)
    watcher4.add("acc", "chat4")
    outcome = await watcher4.poll_entry("acc", "chat4")
    check("plain failure still counts", outcome, "failed")
    check("plain failure counted",
          watcher4._entries[("acc", "chat4")]["failures"], 1)


async def watcher_sweep_trigger_checks(tmp):
    async def generating_pass(label, chat_id):
        return {"state": "generating"}

    # Periodic: sweep every 2 ticks.
    sweeps = []

    async def hook():
        sweeps.append("periodic-run")
        return {"total": 0}

    watcher = make_watcher(tmp, generating_pass, interval=0.02,
                           stagger=0.0, sweep_hook=hook,
                           sweep_every_ticks=2)
    await watcher.start()
    await asyncio.sleep(0.35)
    await watcher.stop()
    check("periodic sweep fired", len(sweeps) >= 2, True)

    # Session-end: huge periodic cadence, so only the session
    # trigger can fire the hook.
    sweeps2 = []
    state = {"ended": False}

    async def hook2():
        sweeps2.append("session-run")
        return {"total": 0}

    def session_check():
        if state["ended"]:
            state["ended"] = False  # consuming, like the tracker
            return True
        return False

    watcher2 = make_watcher(tmp, generating_pass, interval=0.02,
                            stagger=0.0, sweep_hook=hook2,
                            sweep_every_ticks=100000,
                            session_check=session_check)
    await watcher2.start()
    await asyncio.sleep(0.1)
    check("no sweep before session end", len(sweeps2), 0)
    state["ended"] = True
    await asyncio.sleep(0.15)
    await watcher2.stop()
    check("session-end sweep fired", len(sweeps2), 1)


# ---------------------------------------------------------------------------
# Session tracker + middleware observation
# ---------------------------------------------------------------------------

def session_tracker_checks():
    now = {"t": 1000.0}
    tracker = McpSessionActivity(clock=lambda: now["t"],
                                 idle_timeout=60.0)
    check("no sessions -> no drop", tracker.dropped_to_zero(), False)
    tracker.touch("s1")
    check("one active", tracker.active_count(), 1)
    check("active -> no drop", tracker.dropped_to_zero(), False)
    tracker.end("s1")
    check("drop fires", tracker.dropped_to_zero(), True)
    check("drop fires once", tracker.dropped_to_zero(), False)
    # Idle expiry is also a drop.
    tracker.touch("s2")
    check("re-armed", tracker.dropped_to_zero(), False)
    now["t"] += 61.0
    check("idle expiry drops", tracker.dropped_to_zero(), True)
    check("expired count", tracker.active_count(), 0)
    # Two sessions: one ending is not a drop.
    tracker.touch("a")
    tracker.touch("b")
    tracker.end("a")
    check("partial end no drop", tracker.dropped_to_zero(), False)
    tracker.end("b")
    check("last end drops", tracker.dropped_to_zero(), True)


async def middleware_checks():
    os.environ.setdefault("MCP_TOKEN", "test-token-zombie")
    import server as srv

    tracker = McpSessionActivity()
    seen_scopes = []

    async def fake_app(scope, receive, send):
        seen_scopes.append(scope)
        if scope.get("path") == "/mcp":
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"mcp-session-id", b"sess-1")]})
            await send({"type": "http.response.body", "body": b"{}"})

    mw = srv.QueryTokenAuthMiddleware(fake_app,
                                      session_activity=tracker)

    async def receive():
        return {"type": "http.request", "body": b"{}"}

    sent = []

    async def send(message):
        sent.append(message)

    base = {"type": "http", "path": "/mcp", "method": "POST",
            "headers": [], "query_string": b""}
    await mw(dict(base), receive, send)
    check("initialize response registers session",
          tracker.active_count(), 1)
    await mw({**base, "headers": [(b"mcp-session-id", b"sess-1")]},
             receive, send)
    check("request touches session", tracker.active_count(), 1)
    await mw({**base, "method": "DELETE",
              "headers": [(b"mcp-session-id", b"sess-1")]},
             receive, send)
    check("DELETE ends session", tracker.active_count(), 0)
    check("middleware drop visible", tracker.dropped_to_zero(), True)


async def async_main(tmp):
    await driver_sweep_checks(tmp)
    await registry_sweep_checks(tmp)
    await retry_checks(tmp)
    await watcher_protection_checks(tmp)
    await watcher_sweep_trigger_checks(tmp)
    await middleware_checks()


def main():
    session_tracker_checks()
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(async_main(tmp))
    print("all zombie-sweep checks passed")


if __name__ == "__main__":
    main()
