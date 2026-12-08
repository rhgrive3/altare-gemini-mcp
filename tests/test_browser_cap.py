"""Checks for the concurrent-browser cap (MAX_BROWSERS).

Unit checks (no server, no real browser — fake drivers injected
into a DriverRegistry):
  - parse_max_browsers: default 2, junk -> 2, <1 clamps to 1
  - registry default cap is 2; constructor override wins
  - under the cap: a launch closes nothing, guard returns None
  - at the cap: the least-recently-used IDLE browser is closed
    (exactly one), the newer one survives
  - a busy (generating) LRU browser is skipped; the next idle one
    is closed instead
  - the account in login handover is never closed, even when idle
  - ALL other browsers busy: nothing is closed, the launch
    proceeds, and the report carries browser_cap_warning
  - cap=1 with two idle browsers up: both are closed, LRU first
  - the launching account itself is never a close candidate
  - last-used ordering: touch() makes an account the newest, so
    the OTHER idle browser becomes the eviction victim
  - registry.get() installs the launch guard on real drivers and
    records last-used
  - GeminiDriver launch-report merging: closed labels accumulate
    deduped across launches, consume clears, empty reports drop
  - GeminiDriver.is_idle on a real (unlaunched) driver: down ->
    False; login mode -> False; up with no chats -> True

Run with a python that has fastmcp + playwright + httpx installed:
    python3 tests/test_browser_cap.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gemini_driver import (  # noqa: E402
    DriverRegistry,
    GeminiDriver,
    parse_max_browsers,
)


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


class FakeDriver:
    """Duck-typed stand-in for GeminiDriver in the registry's
    running map: just what the cap enforcement reads."""

    def __init__(self, label, running=True, idle=True):
        self.account_label = label
        self._running = running
        self._idle = idle
        self.close_calls = 0

    @property
    def is_running(self):
        return self._running

    async def is_idle(self):
        return self._running and self._idle

    async def close(self):
        self.close_calls += 1
        self._running = False


def make_registry(tmp, max_browsers=2):
    return DriverRegistry(accounts_dir=os.path.join(tmp, "profiles"),
                          legacy_profile_dir=os.path.join(tmp, "profile"),
                          headless=True, max_browsers=max_browsers)


def inject(reg, fake, last_used):
    reg._drivers[fake.account_label] = fake
    reg._last_used[fake.account_label] = last_used
    return fake


def unit_checks():
    check("parse None -> 2", parse_max_browsers(None), 2)
    check("parse '3' -> 3", parse_max_browsers("3"), 3)
    check("parse junk -> 2", parse_max_browsers("many"), 2)
    check("parse '' -> 2", parse_max_browsers(""), 2)
    check("parse '0' -> 1", parse_max_browsers("0"), 1)
    check("parse '-4' -> 1", parse_max_browsers("-4"), 1)

    with tempfile.TemporaryDirectory() as tmp:
        reg = make_registry(tmp)
        check("registry default cap", reg.max_browsers, 2)
        reg_env = DriverRegistry(
            accounts_dir=os.path.join(tmp, "profiles"),
            legacy_profile_dir=os.path.join(tmp, "profile"),
            headless=True)
        check("registry env-default cap", reg_env.max_browsers, 2)
        reg3 = make_registry(tmp, max_browsers=3)
        check("registry override cap", reg3.max_browsers, 3)

        # get() installs the guard and records last-used.
        drv = reg.get("real")
        check("guard installed by get()",
              drv.launch_guard is not None, True)
        check("get() records last-used", "real" in reg._last_used, True)
        check("driver knows its label", drv.account_label, "real")


def driver_report_checks():
    drv = GeminiDriver(profile_dir="/tmp/never-launched-cap-test")
    check("no report initially", drv.consume_launch_report(), None)
    drv._note_launch_report({"closed_idle_browsers": ["a"]})
    drv._note_launch_report({"closed_idle_browsers": ["b", "a"],
                             "browser_cap_warning": "w1"})
    drv._note_launch_report({"closed_idle_browsers": []})
    report = drv.consume_launch_report()
    check("merged closed labels", report["closed_idle_browsers"],
          ["a", "b"])
    check("merged warning kept", report["browser_cap_warning"], "w1")
    check("consume clears", drv.consume_launch_report(), None)
    drv._note_launch_report({"closed_idle_browsers": []})
    check("empty report dropped", drv.consume_launch_report(), None)


async def driver_idle_checks():
    drv = GeminiDriver(profile_dir="/tmp/never-launched-cap-test")
    check("is_idle when down", await drv.is_idle(), False)
    drv._ctx = object()  # pretend launched; no chats open
    check("is_idle up, no chats", await drv.is_idle(), True)
    drv._login_mode = True
    check("is_idle in login mode", await drv.is_idle(), False)


async def cap_checks():
    with tempfile.TemporaryDirectory() as tmp:
        # -- under the cap: nothing closed, no report --------------
        reg = make_registry(tmp)
        a = inject(reg, FakeDriver("a"), last_used=100.0)
        launching = FakeDriver("c", running=False)
        report = await reg._enforce_browser_cap(launching)
        check("under cap -> no report", report, None)
        check("under cap -> nothing closed", a.close_calls, 0)

        # -- at the cap: LRU idle closed, newer survives -----------
        reg = make_registry(tmp)
        a = inject(reg, FakeDriver("a"), last_used=100.0)
        b = inject(reg, FakeDriver("b"), last_used=200.0)
        launching = FakeDriver("c", running=False)
        report = await reg._enforce_browser_cap(launching)
        check("at cap closed", report["closed_idle_browsers"], ["a"])
        check("at cap no warning", "browser_cap_warning" in report,
              False)
        check("LRU closed once", a.close_calls, 1)
        check("newer untouched", b.close_calls, 0)
        check("running labels after close", reg.running_labels(),
              ["b"])

        # -- busy LRU skipped, next idle closed ---------------------
        reg = make_registry(tmp)
        a = inject(reg, FakeDriver("a", idle=False), last_used=100.0)
        b = inject(reg, FakeDriver("b"), last_used=200.0)
        report = await reg._enforce_browser_cap(
            FakeDriver("c", running=False))
        check("busy LRU skipped", report["closed_idle_browsers"],
              ["b"])
        check("busy LRU still up", a.close_calls, 0)

        # -- login-handover account never closed --------------------
        reg = make_registry(tmp)
        a = inject(reg, FakeDriver("a"), last_used=100.0)
        b = inject(reg, FakeDriver("b"), last_used=200.0)
        reg._login_account = "a"
        report = await reg._enforce_browser_cap(
            FakeDriver("c", running=False))
        check("login account skipped", report["closed_idle_browsers"],
              ["b"])
        check("login account still up", a.close_calls, 0)

        # -- all busy: proceed with warning, close nothing ----------
        reg = make_registry(tmp)
        a = inject(reg, FakeDriver("a", idle=False), last_used=100.0)
        b = inject(reg, FakeDriver("b", idle=False), last_used=200.0)
        report = await reg._enforce_browser_cap(
            FakeDriver("c", running=False))
        check("all busy closed none", report["closed_idle_browsers"],
              [])
        check("all busy warns",
              "browser_cap_warning" in report, True)
        check("all busy a up", a.close_calls, 0)
        check("all busy b up", b.close_calls, 0)

        # -- cap=1, two idle up: both closed, LRU first -------------
        reg = make_registry(tmp, max_browsers=1)
        inject(reg, FakeDriver("a"), last_used=100.0)
        inject(reg, FakeDriver("b"), last_used=200.0)
        report = await reg._enforce_browser_cap(
            FakeDriver("c", running=False))
        check("cap=1 closes both LRU-first",
              report["closed_idle_browsers"], ["a", "b"])
        check("cap=1 running after", reg.running_labels(), [])

        # -- the launching account is never its own victim ----------
        reg = make_registry(tmp)
        inject(reg, FakeDriver("a"), last_used=100.0)
        inject(reg, FakeDriver("b"), last_used=200.0)
        launching = inject(reg, FakeDriver("c"), last_used=50.0)
        report = await reg._enforce_browser_cap(launching)
        check("launcher not a victim",
              "c" in report["closed_idle_browsers"], False)
        check("launcher case closed LRU other",
              report["closed_idle_browsers"], ["a"])

        # -- touch() reshuffles the LRU order ------------------------
        reg = make_registry(tmp)
        a = inject(reg, FakeDriver("a"), last_used=100.0)
        b = inject(reg, FakeDriver("b"), last_used=200.0)
        reg.touch("a")  # a was just used -> b is now the LRU
        report = await reg._enforce_browser_cap(
            FakeDriver("c", running=False))
        check("touch makes other the victim",
              report["closed_idle_browsers"], ["b"])
        check("touched account survives", a.close_calls, 0)
        check("victim closed", b.close_calls, 1)


def main():
    os.environ.pop("MAX_BROWSERS", None)
    unit_checks()
    driver_report_checks()
    asyncio.run(driver_idle_checks())
    asyncio.run(cap_checks())
    print("all browser-cap checks passed")


if __name__ == "__main__":
    main()
