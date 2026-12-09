"""Checks for the region-restriction wall: page selection,
classification, and session-comparison diagnostics.

Live incident behind this (2026-12-08): Gemini served its
region wall ("現在のところ、お住まいの国では Gemini をご利用
いただけません") to some accounts on the Altare server. Two MCP
clients (a local caller and ChatGPT) disagreed about the state
of the SAME server: one saw healthy Gemini pages, the other
kept hitting the wall. Code review found why both were right:

  - GeminiDriver._any_page() returned ctx.pages[0]
    UNCONDITIONALLY. A stale tab holding the wall at pages[0]
    poisoned every fallback read (health, status, page_info,
    login detection) even while another tab showed a healthy
    Gemini — the readers were simply looking at different tabs.
  - The wall page classified as health "unknown": it is not a
    sign-in page, not a usage limit, not a dialog, and its
    affordances prove nothing about login.

Now:

  - _any_page() prefers a chat-registered page, then a Gemini
    page that is NOT a wall; unregistered wall tabs passed on
    the way to a healthy page are closed (stale wall tabs also
    waste the container's PID budget), but when the wall is all
    there is, the wall page itself is returned so callers can
    classify it. A chat-registered wall page is never closed,
    and during the login handover nothing is probed or closed
    at all.
  - The wall has its own class everywhere: health
    "region_restricted", error_kind "region_restricted"
    (supervision taxonomy), logged_in stays null on a wall,
    _require_login raises RegionRestricted, and a watcher poll
    that reads the wall is a SKIP (never a failure, the chat
    stays watched).
  - browser_status carries per-account "pages" (every open
    tab: {url, region_wall}) and a top-level "server" block
    {pid, headless, tool_count} so two clients can verify they
    see the same server and the same browsers.

Second incident (2026-12-09): the wall has TWO English copy
families. The signed-out landing page says "Gemini isn't
currently supported in your country. Stay tuned!" — the
detector only knew the "available" phrasing, so health on the
rhgrive account reported region_restricted false with the wall
on screen. The detector now covers both verb families
(literal phrases + a tight generalised negation shape) and
the JP support-refusal variants, with the live landing text
as a regression fixture below.

Everything runs on fakes — no real browser:

Run with a python that has fastmcp + playwright + httpx installed:
    python3 tests/test_region_wall.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-wall-")
os.environ["MCP_TOKEN"] = "region-wall-test-token"
os.environ["JOBS_FILE"] = os.path.join(_TMP, "jobs.json")
os.environ["WATCH_FILE"] = os.path.join(_TMP, "watch.json")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import gemini_driver  # noqa: E402
from gemini_driver import (  # noqa: E402
    ChatSession,
    GeminiDriver,
    RegionRestricted,
)
from supervision import (  # noqa: E402
    ERROR_KINDS,
    error_kind_for_exception,
    error_kind_for_health,
)
from jobs_ledger import JobsLedger  # noqa: E402
from watcher import ChatWatcher, WatchStore  # noqa: E402


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def check_true(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok: {name}")


# The real wall copy (JP) and an EN rendering of the same wall.
WALL_JP = ("現在のところ、お住まいの国では Gemini をご利用いただけません。\n"
           "Gemini がお住まいの国でご利用いただけるようになったら、"
           "お知らせします。")
WALL_EN = ("Gemini isn't available in your country yet.\n"
           "We're working to bring Gemini to more countries.")
# The OTHER real EN wall copy, observed live 2026-12-09 on the
# rhgrive account: the signed-out landing page says "supported",
# not "available" — the detector missed it and gemini_health
# reported region_restricted false while the wall was on screen.
# This is the page's visible text, verbatim.
WALL_EN_SUPPORTED = (
    "Supercharge your creativity and productivity\n"
    "Chat to start writing, planning, learning and more "
    "with Google AI\n"
    "Gemini isn't currently supported in your country. "
    "Stay tuned!")
HEALTHY = "新しいチャット\nプロンプトを入力してください"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeLocator:
    def __init__(self, page):
        self._page = page

    async def count(self):
        return 1 if self._page.generating else 0


class FakePage:
    """The page surface the paths under test touch:
    on/is_closed/close/locator/evaluate/goto/wait_for_timeout.
    evaluate returns the page's visible text for innerText
    scripts, scripted replies/agent lists for the driver's JS
    constants, and 1 for the health liveness probe."""

    def __init__(self, url="https://gemini.google.com/app", text=""):
        self.url = url
        self.text = text
        self.replies: list[str] = []
        self.handlers: dict[str, list] = {}
        self._closed = False
        self.close_calls = 0
        self.generating = False

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def is_closed(self):
        return self._closed

    async def close(self):
        self.close_calls += 1
        self._closed = True

    def locator(self, selector):
        return FakeLocator(self)

    async def goto(self, url, **kwargs):
        self.url = url

    async def wait_for_timeout(self, ms):
        return None

    async def evaluate(self, script, arg=None):
        if script is gemini_driver._RESPONSES_JS:
            return list(self.replies)
        if script is gemini_driver._AGENTS_JS:
            return []
        if isinstance(script, str):
            if "innerText" in script:
                return self.text
            if script == "() => 1":
                return 1
        return None


class FakeContext:
    def __init__(self, pages=()):
        self.pages = list(pages)
        self.handlers: dict[str, list] = {}

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    async def new_page(self):
        page = FakePage()
        self.pages.append(page)
        return page

    async def close(self):
        pass


def make_driver(tmp, label="acc", pages=(), chats=None):
    drv = GeminiDriver(profile_dir=os.path.join(tmp, label))
    drv.account_label = label
    drv._ctx = FakeContext(pages)
    drv._pw = object()
    for chat_id, page in (chats or {}).items():
        drv._chats[chat_id] = ChatSession(chat_id=chat_id, page=page)
    return drv


# ---------------------------------------------------------------------------
# Pure wall-text detection + classification
# ---------------------------------------------------------------------------

def text_checks():
    shows = GeminiDriver._text_shows_region_wall
    check("JP wall", shows(WALL_JP), True)
    check("EN wall", shows(WALL_EN), True)
    check("EN wall (is not)",
          shows("Gemini is not available in your country."), True)
    # The "supported" copy family (live 2026-12-09 regression).
    check("EN wall (supported, live landing text)",
          shows(WALL_EN_SUPPORTED), True)
    check("EN wall (isn't supported)",
          shows("Gemini isn't supported in your country."), True)
    check("EN wall (is not supported)",
          shows("Gemini is not supported in your country."), True)
    check("EN wall (is not currently supported)",
          shows("Gemini is not currently supported in your country."),
          True)
    check("EN wall (never available, generalised shape)",
          shows("Gemini is never available in your country."), True)
    check("EN wall (curly apostrophe)",
          shows("Gemini isn’t currently supported in your country."),
          True)
    check("JP wall (support refusal)",
          shows("お住まいの国では Gemini はサポートされていません。"),
          True)
    check("JP wall (naremasen refusal)",
          shows("お住まいの国では Gemini をご利用になれません。"),
          True)
    check("empty text", shows(""), False)
    check("healthy Gemini text", shows(HEALTHY), False)
    check("country chat, no wall phrasing",
          shows("Gemini, which country has the best food? "
                "Availability varies."), False)
    check("JP country chat, no wall phrase",
          shows("お住まいの国では何が有名ですか？ Geminiに聞いてみた"),
          False)
    check("country phrase without Gemini",
          shows("This service isn't available in your country."),
          False)
    check("supported phrase without Gemini",
          shows("This service isn't supported in your country."),
          False)
    check("Gemini unavailability without country",
          shows("This Gemini feature is not available yet."), False)
    check("support discussion, no wall",
          shows("Gemini said voice calls are supported in many "
                "countries, and support in your country is coming "
                "soon."), False)
    check("negation far from the verb, no wall",
          shows("Gemini is not the only AI available in your "
                "country."), False)
    check("supported in MY country, no wall",
          shows("I asked Gemini if voice mode is supported in my "
                "country yet."), False)

    classify = GeminiDriver._classify_health
    base = {"browser_up": True, "page_alive": True,
            "usage_limit": False, "region_wall": False,
            "logged_in": None, "generating": False}
    check("classify wall", classify({**base, "region_wall": True}),
          "region_restricted")
    check("wall beats logged_out",
          classify({**base, "region_wall": True, "logged_in": False}),
          "region_restricted")
    check("wall beats usage_limit",
          classify({**base, "region_wall": True, "usage_limit": True}),
          "region_restricted")
    check("dead browser beats wall",
          classify({**base, "browser_up": False, "region_wall": True}),
          "browser_down")
    check("no wall still unknown", classify(base), "unknown")

    check("region_restricted in taxonomy",
          "region_restricted" in ERROR_KINDS, True)
    check("health -> error_kind",
          error_kind_for_health("region_restricted"),
          "region_restricted")
    check("health region wall not disk-overridden",
          error_kind_for_health("region_restricted", disk_full=True),
          "region_restricted")
    check("exception -> error_kind",
          error_kind_for_exception(RegionRestricted("walled")),
          "region_restricted")
    print("all wall text/classification checks passed")


# ---------------------------------------------------------------------------
# _any_page selection
# ---------------------------------------------------------------------------

async def any_page_checks(tmp):
    # Wall at pages[0], healthy Gemini at pages[1]: the healthy
    # page wins and the stale wall tab is closed.
    wall = FakePage(url="https://gemini.google.com/app", text=WALL_JP)
    healthy = FakePage(url="https://gemini.google.com/app", text=HEALTHY)
    drv = make_driver(tmp, "sel1", pages=[wall, healthy])
    page = await drv._any_page()
    check("healthy page selected", page is healthy, True)
    check("stale wall tab closed", wall.close_calls, 1)
    check("healthy page not closed", healthy.close_calls, 0)

    # A chat-registered page wins over everything and is never
    # closed — even when it is itself the wall.
    chat_wall = FakePage(
        url="https://gemini.google.com/app/abc123def456", text=WALL_JP)
    other = FakePage(url="https://gemini.google.com/app", text=HEALTHY)
    drv = make_driver(tmp, "sel2", pages=[other, chat_wall],
                      chats={"abc123def456": chat_wall})
    page = await drv._any_page()
    check("registered page selected", page is chat_wall, True)
    check("registered wall page NOT closed", chat_wall.close_calls, 0)
    check("other page untouched", other.close_calls, 0)

    # Login handover: legacy first-page behaviour, nothing probed
    # or closed.
    wall = FakePage(url="https://gemini.google.com/app", text=WALL_JP)
    healthy = FakePage(url="https://gemini.google.com/app", text=HEALTHY)
    drv = make_driver(tmp, "sel3", pages=[wall, healthy])
    drv._login_mode = True
    page = await drv._any_page()
    check("login mode keeps pages[0]", page is wall, True)
    check("login mode closes nothing", wall.close_calls, 0)

    # Every tab walled (none registered): the first wall page
    # itself is the fallback — callers must be able to classify
    # it — and nothing is closed.
    w1 = FakePage(url="https://gemini.google.com/app", text=WALL_EN)
    w2 = FakePage(url="https://gemini.google.com/app", text=WALL_JP)
    drv = make_driver(tmp, "sel4", pages=[w1, w2])
    page = await drv._any_page()
    check("wall returned when it is all there is", page is w1, True)
    check("no wall closed without a replacement",
          (w1.close_calls, w2.close_calls), (0, 0))
    print("all _any_page selection checks passed")


# ---------------------------------------------------------------------------
# health / login state / get_state / status on a wall
# ---------------------------------------------------------------------------

async def classification_checks(tmp):
    wall = FakePage(url="https://gemini.google.com/app", text=WALL_JP)
    drv = make_driver(tmp, "health1", pages=[wall])
    result = await drv.health()
    check("health class", result["health"], "region_restricted")
    check("health logged_in stays null", result["logged_in"], None)
    check("health wall fact", result["region_restricted"], True)
    check("health error_kind",
          error_kind_for_health(result["health"]), "region_restricted")

    # The live 2026-12-09 landing variant ("supported" copy on a
    # signed-out page): health must classify it as the wall too.
    wall_supported = FakePage(url="https://gemini.google.com/",
                              text=WALL_EN_SUPPORTED)
    drv = make_driver(tmp, "health-supported", pages=[wall_supported])
    result = await drv.health()
    check("health class (supported wall)", result["health"],
          "region_restricted")
    check("health logged_in null (supported wall)",
          result["logged_in"], None)
    check("health wall fact (supported wall)",
          result["region_restricted"], True)

    # Login detection: even a detector that would swear the page
    # is logged OUT must not get a say on a wall page.
    drv2 = make_driver(tmp, "health2", pages=[
        FakePage(url="https://gemini.google.com/app", text=WALL_EN)])
    calls = []

    async def fake_detect(page):
        calls.append(page)
        return False

    drv2._detect_login = fake_detect
    state = await drv2._login_state(drv2._ctx.pages[0])
    check("login state on wall", state, "region_restricted")
    check("detector never consulted on wall", calls, [])
    check("current-page login state on wall",
          await drv2._login_state_on_current_page(), None)

    # _require_login raises the dedicated exception on a wall.
    try:
        await drv2._require_login(drv2._ctx.pages[0])
    except RegionRestricted:
        print("ok: _require_login raises RegionRestricted")
    else:
        raise AssertionError("_require_login should raise on a wall")

    # get_state on a walled chat page: error_kind
    # region_restricted, not chat_unverified.
    old_timeout = gemini_driver.RESPONSES_WAIT_TIMEOUT
    gemini_driver.RESPONSES_WAIT_TIMEOUT = 0.0
    try:
        chat_page = FakePage(
            url="https://gemini.google.com/app/abc123def456",
            text=WALL_JP)
        drv3 = make_driver(tmp, "state1", pages=[chat_page],
                           chats={"abc123def456": chat_page})
        result = await drv3.get_state("abc123def456")
    finally:
        gemini_driver.RESPONSES_WAIT_TIMEOUT = old_timeout
    check("get_state error_kind", result.get("error_kind"),
          "region_restricted")
    check("get_state state stays unknown", result["state"], "unknown")

    # status(): wall fact + the full tab listing ride along.
    wall = FakePage(url="https://gemini.google.com/app", text=WALL_JP)
    healthy = FakePage(url="https://gemini.google.com/app",
                       text=HEALTHY)
    drv4 = make_driver(tmp, "status1", pages=[wall, healthy])
    result = await drv4.status()
    check("status region_restricted", result["region_restricted"],
          False)  # _any_page picked the healthy tab; wall tab closed
    check("status pages after cleanup", result["pages"],
          [{"url": "https://gemini.google.com/app",
            "region_wall": False}])

    # When the ONLY page is a (chat-registered) wall, status
    # reports the account-level wall fact and lists the tab.
    chat_wall = FakePage(
        url="https://gemini.google.com/app/abc123def456", text=WALL_JP)
    drv5 = make_driver(tmp, "status2", pages=[chat_wall],
                       chats={"abc123def456": chat_wall})
    result = await drv5.status()
    check("status wall account", result["region_restricted"], True)
    check("status wall logged_in", result["logged_in"], None)
    check("status wall pages", result["pages"],
          [{"url": "https://gemini.google.com/app/abc123def456",
            "region_wall": True}])
    snap = await drv5.snapshot()
    check("snapshot wall pages", snap["pages"],
          [{"url": "https://gemini.google.com/app/abc123def456",
            "region_wall": True}])
    check("snapshot wall logged_in", snap["logged_in"], None)
    print("all wall classification checks passed")


# ---------------------------------------------------------------------------
# Watcher: a wall poll is a skip
# ---------------------------------------------------------------------------

class FakeDriver:
    def __init__(self):
        self.is_running = True
        self.operation_lock = asyncio.Lock()
        self.in_login_mode = False


async def watcher_checks(tmp):
    ledger = JobsLedger(os.path.join(tmp, "watch-jobs.json"))

    async def wall_pass(label, chat_id):
        return {"chat_id": chat_id, "state": "unknown",
                "error_kind": "region_restricted"}

    watcher = ChatWatcher(
        WatchStore(os.path.join(tmp, "watch.json")),
        driver_for=lambda label: FakeDriver(),
        state_pass=wall_pass, interval=0.2, stagger=0.0)
    watcher.add("acc", "abc123def456")
    outcome = await watcher.poll_entry("acc", "abc123def456")
    check("wall poll outcome", outcome, "skipped_region_restricted")
    entry = watcher._entries[("acc", "abc123def456")]
    check("wall poll failures untouched", entry["failures"], 0)
    check_true("chat stays watched",
               ("acc", "abc123def456") in watcher)

    async def raising_pass(label, chat_id):
        raise RegionRestricted("walled")

    watcher2 = ChatWatcher(
        WatchStore(os.path.join(tmp, "watch2.json")),
        driver_for=lambda label: FakeDriver(),
        state_pass=raising_pass, interval=0.2, stagger=0.0)
    watcher2.add("acc", "abc123def456")
    outcome = await watcher2.poll_entry("acc", "abc123def456")
    check("wall exception outcome", outcome, "skipped_region_restricted")
    check_true("chat stays watched after exception",
               ("acc", "abc123def456") in watcher2)
    print("all watcher wall checks passed")


# ---------------------------------------------------------------------------
# browser_status: server block + pages
# ---------------------------------------------------------------------------

async def server_checks():
    import server
    result = await server.browser_status()
    check("server block pid", result["server"]["pid"], os.getpid())
    check("server block headless", result["server"]["headless"], True)
    check("server block tool_count", result["server"]["tool_count"], 38)
    check("down default pages", result["pages"], [])
    check_true("accounts carry pages",
               all("pages" in entry
                   for entry in result["accounts"].values()))
    print("all browser_status server/pages checks passed")


async def main():
    text_checks()
    with tempfile.TemporaryDirectory() as tmp:
        await any_page_checks(tmp)
        await classification_checks(tmp)
        await watcher_checks(tmp)
    await server_checks()
    print("ALL REGION-WALL CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
