"""Checks for the optional WARP egress (warp.py).

Live incident behind this (2026-12-09): the Altare node's
direct egress IP is intermittently classified by Google as an
unsupported region — Gemini serves its region wall to most
accounts, most of the time, and it got worse over the morning
(the default account, healthy at 09:17, was walled by ~10:12).
warp.py routes Chrome's egress through Cloudflare WARP (a
supervised usque subprocess exposing SOCKS5 on 127.0.0.1:11080)
to test whether a different egress avoids the wall.

Covered here, all on fakes (no real usque, no real tunnel; the
socket-level probe is only exercised against a dead port):

  - parse_warp_enabled: opt-in only — 1/true enable, everything
    else (including unset and "yes") is OFF
  - disabled by default: the supervisor starts no subprocess,
    module-level effective_proxy() is None (no PROXY_SERVER),
    and the status block reports the disabled shape
  - PROXY_SERVER applies only while WARP is disabled
  - enabled + probe ok: the SOCKS proxy is handed out, status
    shows connected + egress_loc + proxy_applied
  - enabled + probe fails: launches go DIRECT (None) — Chrome
    is never sent into a dead proxy
  - probe results are cached ~30 s (one probe per burst), and
    the cache expires
  - registration runs when /data/warp/config.json is missing
    (and only then); the socks argv points at that config, binds
    127.0.0.1:11080, QUIC first
  - a failed post-start probe flips the restart to --http2
    (blocked-UDP fallback)
  - driver wiring: GeminiDriver._launch_once puts
    proxy={"server": ...} into the launch kwargs iff the
    resolved proxy is non-None — headless AND headed (the login
    handover launches through the same method)
  - browser_status carries the "warp" block and the tool count
    matches the current tool set (38 — gemini_set_task_mode has since been added)

Run with a python that has fastmcp + playwright + httpx installed:
    python3 tests/test_warp.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-warp-")
os.environ["MCP_TOKEN"] = "warp-test-token"
os.environ["JOBS_FILE"] = os.path.join(_TMP, "jobs.json")
os.environ["WATCH_FILE"] = os.path.join(_TMP, "watch.json")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")
# The ambient environment must not leak into the opt-in switch.
os.environ.pop("WARP_ENABLED", None)
os.environ.pop("PROXY_SERVER", None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import gemini_driver  # noqa: E402
import warp  # noqa: E402
from gemini_driver import GeminiDriver  # noqa: E402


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

class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeProber:
    def __init__(self, fields):
        self.fields = fields
        self.calls = 0

    async def __call__(self):
        self.calls += 1
        return self.fields


class FakeProc:
    """A usque stand-in: alive until terminated (or dead on
    arrival when alive=False)."""

    def __init__(self, alive=True, rc=0):
        self.returncode = None if alive else rc
        self._rc = rc
        self._dead = asyncio.Event()
        if not alive:
            self._dead.set()
        self.terminate_calls = 0

    async def wait(self):
        await self._dead.wait()
        return self.returncode

    def terminate(self):
        self.terminate_calls += 1
        if self.returncode is None:
            self.returncode = -15
            self._dead.set()

    def kill(self):
        if self.returncode is None:
            self.returncode = -9
            self._dead.set()


class FakeRunner:
    def __init__(self, procs=()):
        self.calls: list[list[str]] = []
        self._procs = list(procs)

    async def __call__(self, argv):
        self.calls.append(list(argv))
        if self._procs:
            return self._procs.pop(0)
        return FakeProc()


class FakeRegister:
    def __init__(self, rc=0, create=True):
        self.calls: list[tuple[str, str]] = []
        self.rc = rc
        self.create = create

    async def __call__(self, usque_bin, config_path):
        self.calls.append((usque_bin, config_path))
        if self.create:
            os.makedirs(os.path.dirname(config_path), exist_ok=True)
            with open(config_path, "w") as fh:
                fh.write("{}")
        return self.rc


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


async def wait_for(cond, timeout=3.0):
    for _ in range(int(timeout / 0.02)):
        if cond():
            return True
        await asyncio.sleep(0.02)
    return cond()


def make_manager(tmp, name, *, enabled, prober, runner=None,
                 register=None, clock=None):
    return warp.WarpManager(
        enabled=enabled,
        config_dir=os.path.join(tmp, name),
        runner=runner if runner is not None else FakeRunner(),
        register_runner=register if register is not None
        else FakeRegister(),
        prober=prober,
        clock=clock if clock is not None else FakeClock())


# ---------------------------------------------------------------------------
# Pure parsing / probe plumbing
# ---------------------------------------------------------------------------

def parse_checks():
    check("enabled None", warp.parse_warp_enabled(None), False)
    check("enabled ''", warp.parse_warp_enabled(""), False)
    check("enabled '0'", warp.parse_warp_enabled("0"), False)
    check("enabled 'false'", warp.parse_warp_enabled("false"), False)
    check("enabled 'yes' is NOT opt-in",
          warp.parse_warp_enabled("yes"), False)
    check("enabled '1'", warp.parse_warp_enabled("1"), True)
    check("enabled 'true'", warp.parse_warp_enabled("true"), True)
    check("enabled ' TRUE '", warp.parse_warp_enabled(" TRUE "), True)
    fields = warp.parse_trace("fl=123\nip=203.0.113.9\nloc=JP\n"
                              "warp=on\n")
    check("trace loc", fields.get("loc"), "JP")
    check("trace warp", fields.get("warp"), "on")
    # The real probe against a port where nothing listens must
    # fail closed (None), fast.
    import socket as _socket
    sock = _socket.socket()
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()
    check("probe of a dead port",
          warp.probe_egress_sync("127.0.0.1", dead_port, timeout=2.0),
          None)
    print("all warp parse/probe checks passed")


# ---------------------------------------------------------------------------
# Manager decisions (no supervisor)
# ---------------------------------------------------------------------------

async def decision_checks(tmp):
    # Disabled: no subprocess on start, direct launches, shape.
    runner = FakeRunner()
    mgr = make_manager(tmp, "w-disabled", enabled=False,
                       prober=FakeProber({"warp": "on", "loc": "JP"}),
                       runner=runner)
    await mgr.start()
    await asyncio.sleep(0.1)
    check("disabled starts no subprocess", runner.calls, [])
    check("disabled connected()", await mgr.connected(), False)
    check("disabled status", mgr.status(),
          {"enabled": False, "connected": False, "egress_loc": None,
           "proxy_applied": False})
    await mgr.stop()

    # Module-level: disabled + no PROXY_SERVER -> None.
    warp.set_manager(mgr)
    try:
        check("module proxy (disabled, no env)",
              await warp.effective_proxy(), None)
        # PROXY_SERVER applies while WARP is disabled...
        os.environ["PROXY_SERVER"] = "socks5://10.0.0.1:9999"
        try:
            check("module proxy (PROXY_SERVER)",
                  await warp.effective_proxy(), "socks5://10.0.0.1:9999")
        finally:
            os.environ.pop("PROXY_SERVER", None)

        # ...but an ENABLED manager ignores PROXY_SERVER entirely:
        # probe ok -> the WARP socks URL, probe bad -> direct.
        os.environ["PROXY_SERVER"] = "socks5://10.0.0.1:9999"
        try:
            ok_mgr = make_manager(
                tmp, "w-ok", enabled=True,
                prober=FakeProber({"warp": "on", "loc": "JP"}))
            warp.set_manager(ok_mgr)
            check("module proxy (warp ok beats PROXY_SERVER)",
                  await warp.effective_proxy(), warp.SOCKS_URL)
            check("warp ok status", ok_mgr.status(),
                  {"enabled": True, "connected": True,
                   "egress_loc": "JP", "proxy_applied": True})
            bad_mgr = make_manager(
                tmp, "w-bad", enabled=True, prober=FakeProber(None))
            warp.set_manager(bad_mgr)
            check("module proxy (warp bad -> direct, NOT env)",
                  await warp.effective_proxy(), None)
            check("warp bad status", bad_mgr.status(),
                  {"enabled": True, "connected": False,
                   "egress_loc": None, "proxy_applied": False})
            off_mgr = make_manager(
                tmp, "w-off", enabled=True,
                prober=FakeProber({"warp": "off", "loc": "SG"}))
            warp.set_manager(off_mgr)
            check("warp=off trace is not connected",
                  await off_mgr.connected(), False)
        finally:
            os.environ.pop("PROXY_SERVER", None)
    finally:
        warp.set_manager(None)

    # Probe caching: one probe per ~30 s window, then expiry.
    clock = FakeClock()
    prober = FakeProber({"warp": "plus", "loc": "NL"})
    mgr = make_manager(tmp, "w-cache", enabled=True, prober=prober,
                       clock=clock)
    check("cache: first connected", await mgr.connected(), True)
    check("cache: second connected", await mgr.connected(), True)
    check("cache: one probe for the burst", prober.calls, 1)
    clock.t += warp.PROBE_CACHE_SECONDS + 1
    check("cache: expired reconnects", await mgr.connected(), True)
    check("cache: probe after expiry", prober.calls, 2)
    print("all warp decision checks passed")


# ---------------------------------------------------------------------------
# Supervisor: registration, argv, transport flip
# ---------------------------------------------------------------------------

async def supervisor_checks(tmp):
    old_delay, old_backoff = (warp.POST_START_PROBE_DELAY,
                              warp.RESTART_BACKOFF_SECONDS)
    warp.POST_START_PROBE_DELAY = 0.05
    warp.RESTART_BACKOFF_SECONDS = 0.05
    try:
        # Registration path: config missing -> register runs,
        # then usque starts with the right argv.
        runner = FakeRunner()
        register = FakeRegister()
        mgr = make_manager(
            tmp, "w-sup", enabled=True,
            prober=FakeProber({"warp": "on", "loc": "JP"}),
            runner=runner, register=register)
        await mgr.start()
        check_true("usque started",
                   await wait_for(lambda: bool(runner.calls)))
        check("register called once", len(register.calls), 1)
        check("register target config", register.calls[0][1],
              mgr.config_path)
        argv = runner.calls[0]
        check("socks argv head", argv[1:3], ["-c", mgr.config_path])
        check_true("socks argv shape",
                   argv[3] == "socks" and "-b" in argv
                   and "127.0.0.1" in argv and "-p" in argv
                   and "11080" in argv, f"argv={argv}")
        check_true("quic first (no --http2)", "--http2" not in argv)
        await mgr.stop()
        check_true("stop terminates usque",
                   runner.calls and mgr._proc is None)

        # Existing config: registration is NOT run again.
        runner2 = FakeRunner()
        register2 = FakeRegister()
        mgr2 = make_manager(
            tmp, "w-sup", enabled=True,
            prober=FakeProber({"warp": "on", "loc": "JP"}),
            runner=runner2, register=register2)
        await mgr2.start()
        check_true("usque restarted",
                   await wait_for(lambda: bool(runner2.calls)))
        check("no re-register with existing config",
              register2.calls, [])
        await mgr2.stop()

        # Transport flip: post-start probe fails on QUIC -> the
        # restart uses --http2.
        cfg3 = os.path.join(tmp, "w-flip")
        os.makedirs(cfg3)
        with open(os.path.join(cfg3, "config.json"), "w") as fh:
            fh.write("{}")
        runner3 = FakeRunner()
        mgr3 = make_manager(
            tmp, "w-flip", enabled=True, prober=FakeProber(None),
            runner=runner3)
        await mgr3.start()
        check_true("http2 restart happened",
                   await wait_for(lambda: len(runner3.calls) >= 2))
        check_true("first start was quic",
                   "--http2" not in runner3.calls[0])
        check_true("second start is http2",
                   "--http2" in runner3.calls[1])
        await mgr3.stop()

        # Health watch: tunnel connects at start, then dies
        # while usque stays alive -> bounced after consecutive
        # failed health probes, transport flipped.
        class DyingProber:
            def __init__(self):
                self.calls = 0

            async def __call__(self):
                self.calls += 1
                if self.calls == 1:
                    return {"warp": "on", "loc": "SG"}
                return None

        old_interval = warp.HEALTH_INTERVAL_SECONDS
        warp.HEALTH_INTERVAL_SECONDS = 0.05
        try:
            runner4 = FakeRunner()
            mgr4 = make_manager(
                tmp, "w-sup", enabled=True, prober=DyingProber(),
                runner=runner4)
            await mgr4.start()
            check_true("health bounce restarted usque",
                       await wait_for(
                           lambda: len(runner4.calls) >= 2))
            check_true("health bounce flipped to http2",
                       "--http2" in runner4.calls[1])
            await mgr4.stop()
        finally:
            warp.HEALTH_INTERVAL_SECONDS = old_interval
    finally:
        warp.POST_START_PROBE_DELAY = old_delay
        warp.RESTART_BACKOFF_SECONDS = old_backoff
    print("all warp supervisor checks passed")


# ---------------------------------------------------------------------------
# Driver wiring: proxy lands in the launch kwargs iff resolved
# ---------------------------------------------------------------------------

async def launch_checks(tmp):
    recorder: list[dict] = []
    orig_pw = gemini_driver.async_playwright
    gemini_driver.async_playwright = lambda: FakePwStarter(recorder)
    try:
        ok_mgr = make_manager(
            tmp, "w-launch-ok", enabled=True,
            prober=FakeProber({"warp": "on", "loc": "JP"}))
        warp.set_manager(ok_mgr)
        drv = GeminiDriver(profile_dir=os.path.join(tmp, "acc-a"))
        await drv._launch_once(True, None)
        check("headless launch proxy", recorder[-1].get("proxy"),
              {"server": warp.SOCKS_URL})
        await drv.close()

        # The headed login-handover launch goes through the same
        # method and gets the same decision.
        drv = GeminiDriver(profile_dir=os.path.join(tmp, "acc-b"))
        await drv._launch_once(False, None)
        check("headed launch proxy", recorder[-1].get("proxy"),
              {"server": warp.SOCKS_URL})
        await drv.close()

        bad_mgr = make_manager(
            tmp, "w-launch-bad", enabled=True,
            prober=FakeProber(None))
        warp.set_manager(bad_mgr)
        drv = GeminiDriver(profile_dir=os.path.join(tmp, "acc-c"))
        await drv._launch_once(True, None)
        check_true("probe-fail launch has no proxy kwarg",
                   "proxy" not in recorder[-1],
                   f"kwargs={recorder[-1]}")
        await drv.close()

        warp.set_manager(make_manager(tmp, "w-launch-off",
                                      enabled=False,
                                      prober=FakeProber(None)))
        drv = GeminiDriver(profile_dir=os.path.join(tmp, "acc-d"))
        await drv._launch_once(True, None)
        check_true("disabled launch has no proxy kwarg",
                   "proxy" not in recorder[-1],
                   f"kwargs={recorder[-1]}")
        await drv.close()
    finally:
        gemini_driver.async_playwright = orig_pw
        warp.set_manager(None)
    print("all warp launch checks passed")


# ---------------------------------------------------------------------------
# browser_status: the warp block rides along, tool count unchanged
# ---------------------------------------------------------------------------

async def server_checks():
    import server
    result = await server.browser_status()
    check("browser_status warp block", result["warp"],
          {"enabled": False, "connected": False, "egress_loc": None,
           "proxy_applied": False})
    check("tool count current", result["server"]["tool_count"], 38)
    print("all warp server checks passed")


async def main():
    parse_checks()
    with tempfile.TemporaryDirectory() as tmp:
        await decision_checks(tmp)
        await supervisor_checks(tmp)
        await launch_checks(tmp)
    await server_checks()
    print("ALL WARP CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
