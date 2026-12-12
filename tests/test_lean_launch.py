"""Checks for the lean Chrome launch flags (LEAN_CHROME) and the
idle-browser reaper (BROWSER_IDLE_CLOSE_MINUTES).

Why these exist (2026-12-09): the Altare container's cgroup
pids_max is 512 and Chrome's cost is process/thread COUNT, not
RAM — measured live: idle server ~11 pids, two lightly-used
browsers + server = 423 pids at only ~1.5/4.7 GiB memory. The
lean flags trim renderer processes and per-process thread pools
at launch; the idle reaper closes browsers that have had no
operation for BROWSER_IDLE_CLOSE_MINUTES so idle accounts do
not hold their pids between workflows.

Covered here, all on fakes (no real browser, no network):

  - parse_lean_chrome: default ON; only 0/false/no/off disables
  - parse_browser_idle_close_minutes: default 15, junk -> 15,
    zero/negative -> 0 (reaper disabled, never "close now")
  - lean_launch_args: the new switches are present; the three
    Playwright-default booleans are deduped OUT (Playwright
    passes them itself); --disable-features is emitted ONCE,
    merged — Playwright's own disabled features survive
    alongside the lean additions, MediaRouter appears once;
    dedupe also applies against the driver's own base args and
    folds in an existing --disable-features value
  - driver wiring (fake Playwright): headless AND headed
    launches carry the lean switches and keep the base args;
    LEAN_CHROME=0 (constructor or env) launches stock; a launch
    records driver activity
  - activity tracking: a _crash_guarded operation updates
    last_activity; pure reporting (snapshot) does not
  - registry idle reaper (fake clock via explicit `now`):
    closes only a browser that is old-activity AND provably
    idle; recent activity, a generating chat, a pending dialog,
    a watched account, the login handover (driver flag and
    registry handover account), missing activity, and a down
    browser each block the close; threshold boundary closes;
    idle_close_minutes=0 disables; registry env default is 15
    and a constructor override wins
  - watcher wiring: the idle-close hook receives the watch
    set's account labels, a failing hook is swallowed, and the
    real loop runs the hook on its periodic trigger

Run with a python that has fastmcp + playwright + httpx installed:
    python3 tests/test_lean_launch.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile
import time

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-lean-")
os.environ["MCP_TOKEN"] = "lean-test-token"
os.environ["JOBS_FILE"] = os.path.join(_TMP, "jobs.json")
os.environ["WATCH_FILE"] = os.path.join(_TMP, "watch.json")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")
# The ambient environment must not leak into the switches.
os.environ.pop("LEAN_CHROME", None)
os.environ.pop("BROWSER_IDLE_CLOSE_MINUTES", None)
os.environ.pop("WARP_ENABLED", None)
os.environ.pop("PROXY_SERVER", None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import gemini_driver  # noqa: E402
from gemini_driver import (  # noqa: E402
    DriverRegistry,
    GeminiDriver,
    lean_launch_args,
    parse_browser_idle_close_minutes,
    parse_lean_chrome,
)
from watcher import ChatWatcher, WatchStore  # noqa: E402


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def check_true(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok: {name}")


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeContext:
    def __init__(self):
        self.pages: list = []
        self.handlers: dict[str, list] = {}

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    async def close(self):
        pass


class FakeChromium:
    def __init__(self, recorder):
        self.recorder = recorder

    async def launch_persistent_context(self, user_data_dir, **kwargs):
        self.recorder.append(kwargs)
        return FakeContext()


class FakePwHandle:
    def __init__(self, recorder):
        self.chromium = FakeChromium(recorder)

    async def stop(self):
        pass


class FakePwStarter:
    def __init__(self, recorder):
        self.recorder = recorder

    async def start(self):
        return FakePwHandle(self.recorder)


class FakeDriver:
    """Duck-typed stand-in for GeminiDriver in the registry's
    driver map: just what close_idle_browsers reads. `idle` is
    the scripted is_idle() verdict (False stands in for every
    busy proof: generating chat, pending dialog, unverifiable —
    the registry only ever sees the bool; the proof itself is
    covered by test_browser_cap.py's is_idle checks)."""

    def __init__(self, label, running=True, idle=True,
                 last_activity=None, login=False):
        self.account_label = label
        self._running = running
        self._idle = idle
        self.last_activity = last_activity
        self.in_login_mode = login
        self.close_calls = 0

    @property
    def is_running(self):
        return self._running

    async def is_idle(self):
        return self._running and self._idle

    async def close(self):
        self.close_calls += 1
        self._running = False


def make_registry(tmp, **kwargs):
    kwargs.setdefault("idle_close_minutes", 15.0)
    return DriverRegistry(
        accounts_dir=os.path.join(tmp, "profiles"),
        legacy_profile_dir=os.path.join(tmp, "profile"),
        headless=True, **kwargs)


def inject(reg, fake):
    reg._drivers[fake.account_label] = fake
    return fake


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def parse_checks():
    check("lean None -> on", parse_lean_chrome(None), True)
    check("lean '1' -> on", parse_lean_chrome("1"), True)
    check("lean junk -> on", parse_lean_chrome("yes"), True)
    for raw in ("0", "false", "no", "off", " OFF "):
        check(f"lean {raw!r} -> off", parse_lean_chrome(raw), False)

    check("idle None -> 15", parse_browser_idle_close_minutes(None),
          15.0)
    check("idle '20' -> 20",
          parse_browser_idle_close_minutes("20"), 20.0)
    check("idle '7.5' -> 7.5",
          parse_browser_idle_close_minutes("7.5"), 7.5)
    check("idle junk -> 15",
          parse_browser_idle_close_minutes("soon"), 15.0)
    check("idle '' -> 15", parse_browser_idle_close_minutes(""), 15.0)
    check("idle '0' -> disabled",
          parse_browser_idle_close_minutes("0"), 0.0)
    check("idle '-3' -> disabled",
          parse_browser_idle_close_minutes("-3"), 0.0)
    print("all lean/idle parse checks passed")


# ---------------------------------------------------------------------------
# lean_launch_args composition
# ---------------------------------------------------------------------------

def args_checks():
    base = ["--no-sandbox", "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-blink-features=AutomationControlled",
            "--disk-cache-size=67108864",
            "--media-cache-size=67108864"]
    out = lean_launch_args(base)
    for want in ("--renderer-process-limit=2", "--process-per-site",
                 "--num-raster-threads=1", "--disable-sync"):
        check_true(f"lean arg {want}", want in out, f"args={out}")
    # The three Playwright-default booleans are deduped OUT of our
    # list — Playwright passes them itself on the same command
    # line, so they still reach Chrome exactly once.
    for dup in ("--disable-background-networking",
                "--disable-component-update",
                "--disable-default-apps"):
        check_true(f"deduped Playwright default {dup}",
                   dup not in out, f"args={out}")
    features = [a for a in out if a.startswith("--disable-features=")]
    check("exactly one --disable-features", len(features), 1)
    feats = features[0].split("=", 1)[1].split(",")
    for want in ("Translate", "InterestFeedContentSuggestions",
                 # Playwright's own list must survive the merge:
                 "HttpsUpgrades", "DestroyProfileOnBrowserClose",
                 "PaintHolding", "ThirdPartyStoragePartitioning"):
        check_true(f"merged feature {want}", want in feats,
                   f"features={feats}")
    check("MediaRouter merged once", feats.count("MediaRouter"), 1)
    check("no duplicated features", len(feats), len(set(feats)))

    # Dedupe against the driver's own base args.
    out2 = lean_launch_args(["--disable-sync",
                             "--renderer-process-limit=4"])
    check_true("existing --disable-sync deduped",
               "--disable-sync" not in out2, f"args={out2}")
    check_true("existing renderer limit deduped",
               "--renderer-process-limit=2" not in out2,
               f"args={out2}")

    # An existing --disable-features value is folded into the merge.
    out3 = lean_launch_args(["--disable-features=CustomFeature"])
    merged = [a for a in out3
              if a.startswith("--disable-features=")][0]
    feats3 = merged.split("=", 1)[1].split(",")
    check_true("existing feature folded in",
               "CustomFeature" in feats3, f"features={feats3}")
    check_true("lean feature still added",
               "Translate" in feats3, f"features={feats3}")
    print("all lean args checks passed")


# ---------------------------------------------------------------------------
# Driver wiring: the flags land in the launch kwargs
# ---------------------------------------------------------------------------

async def launch_checks(tmp):
    recorder: list[dict] = []
    orig_pw = gemini_driver.async_playwright
    gemini_driver.async_playwright = lambda: FakePwStarter(recorder)
    try:
        drv = GeminiDriver(profile_dir=os.path.join(tmp, "acc-a"))
        check("driver lean default on", drv.lean_chrome, True)
        check("activity unset before launch", drv.last_activity, None)
        await drv._launch_once(True, None)
        args = recorder[-1]["args"]
        for want in ("--renderer-process-limit=2",
                     "--process-per-site", "--num-raster-threads=1",
                     "--disable-sync"):
            check_true(f"headless launch has {want}", want in args,
                       f"args={args}")
        check("headless one --disable-features",
              len([a for a in args
                   if a.startswith("--disable-features=")]), 1)
        # Base args intact.
        for want in ("--no-sandbox", "--disable-dev-shm-usage",
                     "--disable-gpu",
                     "--disable-blink-features=AutomationControlled",
                     "--disk-cache-size=67108864"):
            check_true(f"base arg kept {want}", want in args,
                       f"args={args}")
        check_true("launch notes activity",
                   drv.last_activity is not None
                   and abs(drv.last_activity - time.time()) < 60,
                   f"last_activity={drv.last_activity}")
        await drv.close()

        # Headed (login handover) launches go through the same
        # method and get the same lean set.
        drv = GeminiDriver(profile_dir=os.path.join(tmp, "acc-b"))
        await drv._launch_once(False, None)
        args = recorder[-1]["args"]
        check_true("headed launch has lean switches",
                   "--renderer-process-limit=2" in args
                   and "--process-per-site" in args,
                   f"args={args}")
        await drv.close()

        # Constructor opt-out: stock launch, no lean switches and
        # no --disable-features of ours at all.
        drv = GeminiDriver(profile_dir=os.path.join(tmp, "acc-c"),
                           lean_chrome=False)
        await drv._launch_once(True, None)
        args = recorder[-1]["args"]
        for absent in ("--renderer-process-limit=2",
                       "--process-per-site", "--num-raster-threads=1",
                       "--disable-sync"):
            check_true(f"opt-out lacks {absent}", absent not in args,
                       f"args={args}")
        check_true("opt-out has no --disable-features",
                   not any(a.startswith("--disable-features=")
                           for a in args), f"args={args}")
        await drv.close()

        # Env opt-out at construction time.
        os.environ["LEAN_CHROME"] = "0"
        try:
            drv = GeminiDriver(profile_dir=os.path.join(tmp, "acc-d"))
            check("env LEAN_CHROME=0 -> off", drv.lean_chrome, False)
        finally:
            os.environ.pop("LEAN_CHROME", None)
    finally:
        gemini_driver.async_playwright = orig_pw
    print("all lean launch checks passed")


# ---------------------------------------------------------------------------
# Activity tracking
# ---------------------------------------------------------------------------

class _ProbeDriver(GeminiDriver):
    """A driver with one extra crash-guarded operation, to prove
    the decorator funnel notes activity for guarded ops."""

    @gemini_driver._crash_guarded
    async def probe_op(self):
        return "ok"


class _FakePage:
    def __init__(self, generating=False):
        self.generating = generating
        self.closed = False

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True


async def prune_checks(tmp):
    drv = GeminiDriver(profile_dir=os.path.join(tmp, "acc-prune"))

    async def fake_generating(page):
        return page.generating
    drv._is_generating = fake_generating
    pages = {}
    for i, cid in enumerate(["aaaa1111", "bbbb2222", "cccc3333"]):
        page = _FakePage(generating=(cid == "aaaa1111"))
        pages[cid] = page
        session = gemini_driver.ChatSession(chat_id=cid, page=page)
        session.last_used = 1000.0 + i
        drv._chats[cid] = session
    await drv._prune_chat_pages(keep="cccc3333")
    check("prune keeps cap", sorted(drv._chats),
          ["aaaa1111", "cccc3333"])
    check_true("prune closed LRU idle page", pages["bbbb2222"].closed)
    check_true("prune spared generating page",
               not pages["aaaa1111"].closed)
    print("all prune checks passed")


async def activity_checks(tmp):
    drv = _ProbeDriver(profile_dir=os.path.join(tmp, "acc-act"))
    check("activity starts unset", drv.last_activity, None)
    check("probe op result", await drv.probe_op(), "ok")
    check_true("guarded op notes activity",
               drv.last_activity is not None
               and abs(drv.last_activity - time.time()) < 60,
               f"last_activity={drv.last_activity}")
    drv.note_activity(1234.5)
    check("note_activity explicit", drv.last_activity, 1234.5)

    # Watcher polls run under suppress_activity: they must not
    # refresh the idle clock (the finished-chat sweep otherwise
    # keeps finished browsers alive indefinitely).
    with gemini_driver.suppress_activity():
        await drv.probe_op()
    check("suppressed op is not activity", drv.last_activity,
          1234.5)
    await drv.probe_op()
    check_true("unsuppressed op notes activity again",
               drv.last_activity > 1234.5)

    # Pure reporting is not activity: snapshot of a down driver
    # launches nothing and must not move the clock (otherwise
    # merely looking at an account would keep its browser alive).
    drv2 = GeminiDriver(profile_dir=os.path.join(tmp, "acc-rep"))
    await drv2.snapshot()
    check("snapshot is not activity", drv2.last_activity, None)
    print("all activity checks passed")


# ---------------------------------------------------------------------------
# Registry idle reaper
# ---------------------------------------------------------------------------

async def reaper_checks():
    now = 100_000.0
    old = now - 20 * 60.0        # 20 min ago (threshold 15)
    recent = now - 5 * 60.0      # 5 min ago
    boundary = now - 15 * 60.0   # exactly at the threshold

    with tempfile.TemporaryDirectory() as tmp:
        # Registry env default + constructor override.
        reg = DriverRegistry(
            accounts_dir=os.path.join(tmp, "profiles"),
            legacy_profile_dir=os.path.join(tmp, "profile"),
            headless=True)
        check("registry idle default", reg.idle_close_minutes, 15.0)
        check("registry idle override",
              make_registry(tmp, idle_close_minutes=30.0)
              .idle_close_minutes, 30.0)

        # Eligible: old activity + provably idle -> closed.
        reg = make_registry(tmp)
        a = inject(reg, FakeDriver("a", last_activity=old))
        b = inject(reg, FakeDriver("b", last_activity=old))
        closed = await reg.close_idle_browsers(now=now)
        check("eligible closed", closed, ["a", "b"])
        check("close called once each",
              (a.close_calls, b.close_calls), (1, 1))

        # Recent activity blocks.
        reg = make_registry(tmp)
        a = inject(reg, FakeDriver("a", last_activity=recent))
        check("recent activity kept",
              await reg.close_idle_browsers(now=now), [])
        check("recent not closed", a.close_calls, 0)

        # Exactly at the threshold closes.
        reg = make_registry(tmp)
        inject(reg, FakeDriver("a", last_activity=boundary))
        check("boundary closes",
              await reg.close_idle_browsers(now=now), ["a"])

        # Busy proofs block: generating chat (is_idle False) and
        # pending approval dialog (is_idle False — the dialog
        # branch of the same proof).
        reg = make_registry(tmp)
        gen = inject(reg, FakeDriver("gen", idle=False,
                                     last_activity=old))
        dlg = inject(reg, FakeDriver("dlg", idle=False,
                                     last_activity=old))
        check("generating + dialog kept",
              await reg.close_idle_browsers(now=now), [])
        check("busy not closed",
              (gen.close_calls, dlg.close_calls), (0, 0))

        # A watched account is never reaped, however idle.
        reg = make_registry(tmp)
        w = inject(reg, FakeDriver("w", last_activity=old))
        check("watched kept",
              await reg.close_idle_browsers(
                  now=now, watched_labels={"w"}), [])
        check("watched not closed", w.close_calls, 0)

        # Login handover blocks: the driver's own flag, and the
        # registry's handover account.
        reg = make_registry(tmp)
        hov = inject(reg, FakeDriver("hov", last_activity=old,
                                     login=True))
        reg2 = make_registry(tmp)
        hov2 = inject(reg2, FakeDriver("hov2", last_activity=old))
        reg2._login_account = "hov2"
        check("login-mode driver kept",
              await reg.close_idle_browsers(now=now), [])
        check("handover account kept",
              await reg2.close_idle_browsers(now=now), [])
        check("handover not closed",
              (hov.close_calls, hov2.close_calls), (0, 0))

        # No recorded activity = unproven = kept; a down browser
        # is skipped entirely.
        reg = make_registry(tmp)
        na = inject(reg, FakeDriver("na", last_activity=None))
        down = inject(reg, FakeDriver("down", running=False,
                                      last_activity=old))
        check("no-activity + down kept",
              await reg.close_idle_browsers(now=now), [])
        check("neither closed",
              (na.close_calls, down.close_calls), (0, 0))

        # Disabled reaper (0 minutes) closes nothing.
        reg = make_registry(tmp, idle_close_minutes=0.0)
        a = inject(reg, FakeDriver("a", last_activity=old))
        check("disabled reaper closes nothing",
              await reg.close_idle_browsers(now=now), [])
        check("disabled not closed", a.close_calls, 0)
    print("all idle reaper checks passed")


# ---------------------------------------------------------------------------
# Watcher wiring
# ---------------------------------------------------------------------------

async def watcher_checks(tmp):
    store = WatchStore(os.path.join(tmp, "watch.json"))
    calls: list[set] = []

    async def hook(watched):
        calls.append(set(watched))
        return ["someone"]

    async def state_pass(label, chat_id):
        return {"state": "generating"}

    class _Drv:
        is_running = True
        in_login_mode = False
        operation_lock = asyncio.Lock()

    watcher = ChatWatcher(store, driver_for=lambda label: _Drv(),
                          state_pass=state_pass, idle_close_hook=hook)
    watcher.add("default", "chat1")
    watcher.add("other", "chat2")
    await watcher._run_idle_close("test")
    check("hook got watched labels", calls, [{"default", "other"}])

    # A failing hook is swallowed — the watcher loop must survive.
    async def bad_hook(watched):
        raise RuntimeError("boom")

    watcher2 = ChatWatcher(store, driver_for=lambda label: _Drv(),
                           state_pass=state_pass,
                           idle_close_hook=bad_hook)
    await watcher2._run_idle_close("test")  # must not raise
    print("ok: failing hook swallowed")

    # No hook wired: a no-op.
    watcher3 = ChatWatcher(store, driver_for=lambda label: _Drv(),
                           state_pass=state_pass)
    await watcher3._run_idle_close("test")
    print("ok: missing hook is a no-op")

    # The real loop runs the hook on its periodic trigger
    # (sweep_every_ticks=1 -> every tick), with the live watch set.
    calls.clear()
    loop_watcher = ChatWatcher(
        WatchStore(os.path.join(tmp, "watch-loop.json")),
        driver_for=lambda label: _Drv(), state_pass=state_pass,
        interval=0.05, stagger=0.0, sweep_every_ticks=1,
        idle_close_hook=hook)
    loop_watcher.add("default", "chat1")
    await loop_watcher.start()
    try:
        for _ in range(50):
            if calls:
                break
            await asyncio.sleep(0.02)
    finally:
        await loop_watcher.stop()
    check_true("loop ran the idle-close hook", len(calls) >= 1,
               f"calls={calls}")
    check("loop hook watched labels", calls[0], {"default"})
    print("all watcher idle-close checks passed")


async def main():
    parse_checks()
    args_checks()
    await launch_checks(_TMP)
    await activity_checks(_TMP)
    await prune_checks(_TMP)
    await reaper_checks()
    await watcher_checks(_TMP)
    print("ALL LEAN LAUNCH + IDLE REAPER CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
