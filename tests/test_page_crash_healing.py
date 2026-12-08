"""Checks for page/renderer crash self-healing.

Live incident behind this (2026-12-08, account hataritu70): the
browser process stayed alive but the Gemini PAGE crashed. Tool
calls failed with TargetClosedError / "Locator.count: Page
crashed" (error_kind browser_crash), yet browser_status kept
reporting the account "up" with its chats registered — the
registry never learned the page died, and only a manual
browser_recover (close+start) from outside cured it. Under the
container's PID pressure renderer crashes recur, so recovery is
now automatic:

  - an operation raising a page-crash signature invalidates the
    driver (corpse torn down best-effort, chats deregistered,
    crash recorded as last_crash) and STILL FAILS — the hitting
    call is never silently re-executed;
  - the NEXT call for the account relaunches fresh through the
    normal start path (the pre-launch zombie sweep runs first,
    via the launch-failed flag the invalidation sets);
  - page.on("crash") / context "close" events set a crashed flag
    that start()/status()/snapshot()/health() consume the same
    way, so an event-detected crash also reports down;
  - a watcher poll hitting the crash is a browser_crash SKIP
    (chat stays watched, no failure counted) and the next tick
    relaunches and polls normally;
  - a crash on one account never touches another;
  - a NON-crash error invalidates nothing;
  - during the login handover the crash is recorded only — the
    handover owns its browser's lifecycle.

Everything runs on fakes — no real browser:

Run with a python that has fastmcp + playwright + httpx installed:
    python3 tests/test_page_crash_healing.py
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
    ChatSession,
    DriverRegistry,
    GeminiDriver,
    is_page_crash_error,
)
from supervision import error_kind_for_exception  # noqa: E402
from watcher import ChatWatcher, WatchStore  # noqa: E402

try:
    from playwright._impl._errors import TargetClosedError
except ImportError:  # pragma: no cover - shape-compatible fallback
    class TargetClosedError(Exception):
        pass


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


PAGE_CRASHED = RuntimeError("Locator.count: Page crashed")
TARGET_CLOSED = TargetClosedError(
    "Target page, context or browser has been closed")


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeLocator:
    def __init__(self, page):
        self._page = page

    async def count(self):
        if self._page.count_error is not None:
            raise self._page.count_error
        return 1 if self._page.generating else 0


class FakePage:
    """Just the page surface the driver touches on the paths
    under test: on/is_closed/locator/evaluate/goto/url."""

    def __init__(self, url="https://gemini.google.com/app/abc123def456"):
        self.url = url
        self.handlers: dict[str, list] = {}
        self._closed = False
        self.generating = False
        self.count_error: BaseException | None = None
        self.evaluate_error: BaseException | None = None
        self.goto_calls: list[str] = []

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def fire(self, event):
        for handler in self.handlers.get(event, []):
            handler(self)

    def is_closed(self):
        return self._closed

    def locator(self, selector):
        return FakeLocator(self)

    async def goto(self, url, **kwargs):
        self.goto_calls.append(url)
        self.url = url

    async def evaluate(self, script, arg=None):
        if self.evaluate_error is not None:
            raise self.evaluate_error
        if script is gemini_driver._RESPONSES_JS:
            return ["a reply"]
        if script is gemini_driver._AGENTS_JS:
            return []
        return None


class FakeContext:
    def __init__(self, pages=()):
        self.pages = list(pages)
        self.handlers: dict[str, list] = {}
        self.close_calls = 0

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    async def new_page(self):
        page = FakePage()
        self.pages.append(page)
        return page

    async def close(self):
        self.close_calls += 1


class FakePw:
    def __init__(self):
        self.stop_calls = 0

    async def stop(self):
        self.stop_calls += 1


def make_driver(tmp, label="acc"):
    """A real GeminiDriver with a fake running browser and one
    registered chat (abc123def456) on a healthy fake page."""
    drv = GeminiDriver(profile_dir=os.path.join(tmp, label))
    drv.account_label = label
    page = FakePage()
    ctx = FakeContext([page])
    drv._ctx = ctx
    drv._pw = FakePw()
    drv._chats["abc123def456"] = ChatSession(chat_id="abc123def456", page=page)
    return drv, ctx, page


def stub_relaunch(drv, events):
    """Replace _launch_once with a fake that installs a fresh
    healthy browser; returns the launch counter dict. Also
    records the pre-launch zombie sweep start() must run first
    (the invalidation set the launch-failed flag)."""
    counter = {"n": 0}

    async def sweep():
        events.append("sweep")
        return {"killed": 0, "pids": [], "removed_locks": []}

    async def launch(headless, timeout):
        counter["n"] += 1
        events.append("launch")
        page = FakePage()
        drv._ctx = FakeContext([page])
        drv._pw = FakePw()

    drv.sweep_zombie_chromes = sweep
    drv._launch_once = launch
    return counter


# ---------------------------------------------------------------------------
# Pure signature classification
# ---------------------------------------------------------------------------

def signature_checks():
    check("None is not a crash", is_page_crash_error(None), False)
    check("TargetClosedError type", is_page_crash_error(TARGET_CLOSED),
          True)
    check("Page crashed text", is_page_crash_error(PAGE_CRASHED), True)
    check("target closed text",
          is_page_crash_error(RuntimeError("Target closed")), True)
    check("session closed text",
          is_page_crash_error(RuntimeError("Session closed")), True)
    check("has been closed text",
          is_page_crash_error(RuntimeError(
              "Target page, context or browser has been closed")),
          True)

    class TargetClosedError(Exception):  # noqa: F811 - name IS the signal
        pass

    check("type name alone counts",
          is_page_crash_error(TargetClosedError("")), True)
    check("unrelated error is not a crash",
          is_page_crash_error(RuntimeError("boom")), False)
    check("nav race is not a crash",
          is_page_crash_error(RuntimeError(
              "Execution context was destroyed, most likely because "
              "of a navigation")), False)
    check("timeout is not a crash",
          is_page_crash_error(RuntimeError("Timeout 30000ms exceeded")),
          False)
    # The taxonomy agrees these classify as browser_crash.
    check("taxonomy: page crashed",
          error_kind_for_exception(PAGE_CRASHED), "browser_crash")
    check("taxonomy: target closed",
          error_kind_for_exception(TARGET_CLOSED), "browser_crash")


# ---------------------------------------------------------------------------
# Operation crash -> invalidation -> next call relaunches
# ---------------------------------------------------------------------------

async def operation_crash_checks(tmp):
    drv, ctx, page = make_driver(tmp)
    pw = drv._pw
    page.count_error = PAGE_CRASHED
    try:
        await drv.get_state("abc123def456")
    except RuntimeError as exc:
        check("hitting call still fails", exc is PAGE_CRASHED, True)
    else:
        raise AssertionError("get_state should have raised")
    check("driver down after crash", drv.is_running, False)
    check("context torn down", ctx.close_calls, 1)
    check("playwright stopped", pw.stop_calls, 1)
    check("chats deregistered", sorted(drv._chats.keys()), [])
    check("crash recorded", drv._last_crash["reason"], "RuntimeError")
    check("crash flag consumed", drv._page_crashed, False)
    check("launch-failed set for sweep", drv._launch_failed, True)
    status = await drv.status()
    check("status reports down", status["browser"], "down")
    check("status carries last_crash",
          status["last_crash"]["reason"], "RuntimeError")
    check("status open_chats empty", status["open_chats"], [])

    # The NEXT call relaunches exactly once (sweep first) and works.
    events: list[str] = []
    counter = stub_relaunch(drv, events)
    state = await drv.get_state("abc123def456")
    check("relaunch happened once", counter["n"], 1)
    check("sweep ran before relaunch", events, ["sweep", "launch"])
    check("relaunched state ok", state["state"], "finished")
    check("relaunched reply read", state["latest_reply"], "a reply")
    check("driver up again", drv.is_running, True)
    check("last_crash kept as history",
          drv._last_crash["reason"], "RuntimeError")
    # A further call launches nothing more.
    await drv.get_state("abc123def456")
    check("no extra relaunch", counter["n"], 1)


async def non_crash_error_checks(tmp):
    drv, ctx, page = make_driver(tmp, "plain")
    page.count_error = RuntimeError("some unrelated failure")
    try:
        await drv.get_state("abc123def456")
    except RuntimeError:
        pass
    else:
        raise AssertionError("get_state should have raised")
    check("non-crash: driver still up", drv.is_running, True)
    check("non-crash: chats kept", sorted(drv._chats.keys()),
          ["abc123def456"])
    check("non-crash: nothing recorded", drv._last_crash, None)
    check("non-crash: context untouched", ctx.close_calls, 0)


async def send_not_reexecuted_checks(tmp):
    drv, ctx, page = make_driver(tmp, "send")
    calls = {"n": 0}

    async def dying_page_for(chat_id):
        calls["n"] += 1
        raise TARGET_CLOSED

    drv._page_for = dying_page_for
    try:
        await drv.send_prompt("abc123def456", "hello")
    except TargetClosedError:
        pass
    else:
        raise AssertionError("send_prompt should have raised")
    check("send attempted exactly once", calls["n"], 1)
    check("send crash invalidated", drv.is_running, False)
    check("send crash recorded",
          drv._last_crash["reason"], "TargetClosedError")


# ---------------------------------------------------------------------------
# Event-flagged crashes (page.on("crash") / context close)
# ---------------------------------------------------------------------------

async def event_flag_checks(tmp):
    drv, ctx, page = make_driver(tmp, "evt")
    drv._watch_page(page)
    check("crash handler attached", len(page.handlers.get("crash", [])),
          1)
    check("close handler attached", len(page.handlers.get("close", [])),
          1)
    page.fire("crash")
    check("event sets flag", drv._page_crashed, True)
    check("event records crash",
          drv._last_crash["reason"], "page_crash_event")
    # status() consumes the flag: invalidates, reports down.
    status = await drv.status()
    check("status down after event", status["browser"], "down")
    check("status last_crash after event",
          status["last_crash"]["reason"], "page_crash_event")
    check("event crash invalidated", drv.is_running, False)

    # start() consumes the flag the same way and relaunches once.
    drv2, ctx2, page2 = make_driver(tmp, "evt2")
    drv2._watch_page(page2)
    page2.fire("crash")
    events: list[str] = []
    counter = stub_relaunch(drv2, events)
    await drv2.start()
    check("start relaunched after event", counter["n"], 1)
    check("start sweep first", events, ["sweep", "launch"])
    check("flag cleared by relaunch", drv2._page_crashed, False)

    # Our own close() is NOT a crash: the context-close handler
    # stays silent while _closing_intentionally is set.
    drv3, ctx3, page3 = make_driver(tmp, "evt3")
    drv3._closing_intentionally = True
    drv3._on_context_close()
    check("own close not a crash", drv3._last_crash, None)
    drv3._closing_intentionally = False
    drv3._on_context_close()
    check("foreign context close is a crash",
          drv3._last_crash["reason"], "context_closed")
    check("context close sets flag", drv3._page_crashed, True)

    # A page closing while others remain open is not a crash.
    drv4, ctx4, page4 = make_driver(tmp, "evt4")
    other = FakePage()
    ctx4.pages.append(other)
    drv4._watch_page(page4)
    page4._closed = True
    page4.fire("close")
    check("one page closing is not a crash", drv4._last_crash, None)
    other._closed = True
    drv4._on_page_close(other)
    check("last page closing is a crash",
          drv4._last_crash["reason"], "page_closed")


# ---------------------------------------------------------------------------
# health() honesty
# ---------------------------------------------------------------------------

async def health_checks(tmp):
    drv, ctx, page = make_driver(tmp, "health")
    page.evaluate_error = TARGET_CLOSED
    result = await drv.health()
    check("health class crash", result["health"], "browser_crash")
    check("health browser down", result["browser"], "down")
    check("health invalidated driver", drv.is_running, False)
    check("health last_crash", result["last_crash"]["reason"],
          "TargetClosedError")
    check("health open_chats empty", result["open_chats"], [])
    # And it stays down (browser_crash, from the record) until a
    # successful relaunch — never flips back to "up".
    again = await drv.health()
    check("health stays crash while down", again["health"],
          "browser_crash")
    check("health stays down", again["browser"], "down")
    # A never-launched driver is plain browser_down, no record.
    fresh = GeminiDriver(profile_dir=os.path.join(tmp, "fresh"))
    plain = await fresh.health()
    check("fresh driver health", plain["health"], "browser_down")
    check("fresh driver no crash", plain["last_crash"], None)


# ---------------------------------------------------------------------------
# Login handover: record only, never torn down
# ---------------------------------------------------------------------------

async def login_mode_checks(tmp):
    drv, ctx, page = make_driver(tmp, "login")
    drv._login_mode = True
    torn = await drv._invalidate_after_crash(PAGE_CRASHED)
    check("login-mode: no teardown", torn, False)
    check("login-mode: browser kept", drv.is_running, True)
    check("login-mode: chats kept", sorted(drv._chats.keys()),
          ["abc123def456"])
    check("login-mode: crash recorded",
          drv._last_crash["reason"], "RuntimeError")
    check("login-mode: context untouched", ctx.close_calls, 0)


# ---------------------------------------------------------------------------
# Cross-account isolation (registry)
# ---------------------------------------------------------------------------

async def cross_account_checks(tmp):
    reg = DriverRegistry(
        accounts_dir=os.path.join(tmp, "profiles"),
        legacy_profile_dir=os.path.join(tmp, "profile"),
        headless=True, max_browsers=2)
    a = reg.get("acc-a")
    b = reg.get("acc-b")
    for drv in (a, b):
        page = FakePage()
        drv._ctx = FakeContext([page])
        drv._pw = FakePw()
        drv._chats["abc123def456"] = ChatSession(chat_id="abc123def456", page=page)
    a._chats["abc123def456"].page.count_error = PAGE_CRASHED
    try:
        await a.get_state("abc123def456")
    except RuntimeError:
        pass
    check("A down after its crash", a.is_running, False)
    check("B untouched: still up", b.is_running, True)
    check("B untouched: chats kept", sorted(b._chats.keys()),
          ["abc123def456"])
    check("B untouched: no crash record", b._last_crash, None)
    snap_b = await reg.snapshot("acc-b")
    check("B snapshot up", snap_b["browser"], "up")
    snap_a = await reg.snapshot("acc-a")
    check("A snapshot down", snap_a["browser"], "down")
    check("A snapshot last_crash",
          snap_a["last_crash"]["reason"], "RuntimeError")


# ---------------------------------------------------------------------------
# Watcher: crash poll is a skip; next tick relaunches
# ---------------------------------------------------------------------------

async def watcher_checks(tmp):
    drv, ctx, page = make_driver(tmp, "watch")
    page.count_error = PAGE_CRASHED
    page.generating = True
    store = WatchStore(os.path.join(tmp, "watch.json"))
    watcher = ChatWatcher(store, driver_for=lambda label: drv,
                          state_pass=lambda label, cid:
                          drv.get_state(cid),
                          enabled=True, interval=20.0, stagger=0.0,
                          max_failures=3)
    watcher.add("watch", "abc123def456")
    outcome = await watcher.poll_entry("watch", "abc123def456")
    check("crash poll is a skip", outcome, "skipped_launch_failure")
    check("crash poll: still watched",
          ("watch", "abc123def456") in watcher, True)
    entry = watcher._entries[("watch", "abc123def456")]
    check("crash poll: no failure counted", entry["failures"], 0)
    check("crash poll invalidated driver", drv.is_running, False)

    # Next tick: the pass relaunches (stubbed) and polls normally.
    events: list[str] = []
    counter = stub_relaunch(drv, events)

    async def healthy_pass(label, chat_id):
        # The relaunched browser's page generates; _page_for
        # creates it via the fake context — mark it generating by
        # flipping the flag on whatever page the driver now uses.
        result = await drv.get_state(chat_id)
        return result

    watcher._state_pass = healthy_pass
    # Make the relaunched page report generating: patch the fake
    # context's new_page to hand out generating pages.
    orig_launch = drv._launch_once

    async def launch_gen(headless, timeout):
        await orig_launch(headless, timeout)
        for p in drv._ctx.pages:
            p.generating = True
        drv._ctx.new_page_orig = drv._ctx.new_page

        async def new_page():
            p = FakePage()
            p.generating = True
            drv._ctx.pages.append(p)
            return p

        drv._ctx.new_page = new_page

    drv._launch_once = launch_gen
    outcome = await watcher.poll_entry("watch", "abc123def456")
    check("next tick relaunched once", counter["n"], 1)
    check("next tick generating", outcome, "generating")
    check("next tick: still watched",
          ("watch", "abc123def456") in watcher, True)
    check("next tick: failures still 0",
          watcher._entries[("watch", "abc123def456")]["failures"], 0)


def main():
    tmp = tempfile.mkdtemp(prefix="gemini-mcp-crash-")
    signature_checks()
    asyncio.run(operation_crash_checks(tmp))
    asyncio.run(non_crash_error_checks(tmp))
    asyncio.run(send_not_reexecuted_checks(tmp))
    asyncio.run(event_flag_checks(tmp))
    asyncio.run(health_checks(tmp))
    asyncio.run(login_mode_checks(tmp))
    asyncio.run(cross_account_checks(tmp))
    asyncio.run(watcher_checks(tmp))
    print("all page-crash healing checks passed")


if __name__ == "__main__":
    main()
