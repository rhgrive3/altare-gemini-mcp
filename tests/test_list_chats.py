"""Checks for the rebuilt gemini_list_chats extraction.

Live bug (2026-12-08): list_chats returned chats: [] on the real
logged-in UI — the old implementation scraped the locator
'nav a[href*="/app/"]' once, immediately after goto; the sidebar
conversation links are not reliably under a <nav> and the sidebar
renders asynchronously. The rebuild extracts every /app/<id>
anchor document-wide via JS (_CHAT_LIST_JS), shapes them in
Python (_chats_from_anchors), and waits out the sidebar render
like get_state waits out the conversation render.

Unit-level, fixtures + stub pages only — no real browser:
  - _chats_from_anchors: multiple chats keep DOM order; an
    untitled chat keeps ""; duplicate ids dedupe (first wins);
    non-chat hrefs are skipped; title whitespace collapses;
    garbage entries are ignored
  - list_chats with a stub page: anchors appearing on the second
    pass are returned (patient wait engaged); an always-empty
    sidebar returns [] after the window (attempts > 1, elapsed
    bounded); anchors on the first pass cost one extraction
  - list_chats cold start: the browser is down and the page is
    about:blank — start() runs first, the page is navigated to
    the Gemini app BEFORE any extraction, and chats are returned
    (live bug 2026-12-08: cold list_chats returned [] and only a
    browser_recover made it work)

The wait constants are shrunk for the suite (same code path, just
a shorter window) so the run stays fast.

Run with the venv python (fastmcp + playwright + httpx):
    python3 tests/test_list_chats.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile
import time

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-lc-")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gemini_driver import GeminiDriver  # noqa: E402
import gemini_driver  # noqa: E402


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def check_true(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok: {name}")


def a(href, title):
    return {"href": href, "title": title}


ANCHORS = [
    a("/app/3e7d715491b402a4", "バグ修正ラウンド"),
    a("https://gemini.google.com/app/0ee6c2e54f71b70b", "性能レビュー"),
    a("/app/abc123def456", ""),
]
EXPECTED = [
    {"chat_id": "3e7d715491b402a4", "title": "バグ修正ラウンド"},
    {"chat_id": "0ee6c2e54f71b70b", "title": "性能レビュー"},
    {"chat_id": "abc123def456", "title": ""},
]


def shaping_checks():
    shape = GeminiDriver._chats_from_anchors
    check("multiple chats, DOM order, untitled kept",
          shape(ANCHORS), EXPECTED)
    check("duplicate ids dedupe, first wins",
          shape([a("/app/abc123def456", "先勝ち"),
                 a("/app/abc123def456", "重複")]),
          [{"chat_id": "abc123def456", "title": "先勝ち"}])
    check("non-chat hrefs skipped",
          shape([a("/app", "ホーム"),
                 a("https://gemini.google.com/app", "ホーム2"),
                 a("/apps/abc123def456", "紛らわしい"),
                 a("/app/abc123", "短すぎるid"),
                 a("", "空")]),
          [])
    check("title whitespace collapses",
          shape([a("/app/abc123def456", "  複数\n  行の\tタイトル ")]),
          [{"chat_id": "abc123def456", "title": "複数 行の タイトル"}])
    check("garbage entries ignored",
          shape([None, "x", {}, {"href": None, "title": None},
                 a("/app/abc123def456", "正常")]),
          [{"chat_id": "abc123def456", "title": "正常"}])
    check("empty input", shape([]), [])
    check("None input", shape(None), [])
    print("all list-chats shaping checks passed")


class StubPage:
    """Serves a scripted queue of anchor lists for _CHAT_LIST_JS
    (repeating the last entry once the queue drains). goto is a
    no-op; the page never navigates anywhere real."""

    def __init__(self, anchors_queue):
        self.url = "https://gemini.google.com/app"
        self._queue = list(anchors_queue)
        self.extractions = 0

    async def goto(self, url, wait_until=None, timeout=None):
        self.url = url

    async def evaluate(self, js, arg=None):
        if js is gemini_driver._CHAT_LIST_JS:
            self.extractions += 1
            if len(self._queue) > 1:
                return self._queue.pop(0)
            return self._queue[0] if self._queue else []
        raise AssertionError(f"unexpected evaluate: {js!r}")


def make_driver(page):
    driver = GeminiDriver(profile_dir=os.path.join(_TMP, "drv"))
    driver.account_label = "default"

    async def fake_any_page():
        return page

    async def fake_start(headless=None, launch_timeout_ms=None):
        return None

    driver._any_page = fake_any_page
    driver.start = fake_start
    return driver


async def patient_checks():
    gemini_driver.RESPONSES_WAIT_INTERVAL = 0.05

    # Sidebar renders late: second pass finds the chats.
    gemini_driver.RESPONSES_WAIT_TIMEOUT = 5.0
    page = StubPage([[], ANCHORS])
    driver = make_driver(page)
    out = await driver.list_chats()
    check("late sidebar: chats", out["chats"], EXPECTED)
    check("late sidebar: open ids", out["open_chat_ids"], [])
    check_true("late sidebar: >= 2 extractions",
               page.extractions >= 2, f"attempts={page.extractions}")

    # Always-empty sidebar: truthful [] after the window.
    gemini_driver.RESPONSES_WAIT_TIMEOUT = 0.4
    page = StubPage([[]])
    driver = make_driver(page)
    started = time.monotonic()
    out = await driver.list_chats()
    elapsed = time.monotonic() - started
    check("empty sidebar: chats", out["chats"], [])
    check_true("empty sidebar: polled more than once",
               page.extractions > 1, f"attempts={page.extractions}")
    check_true("empty sidebar: elapsed bounded",
               elapsed < 2.0, f"elapsed={elapsed:.2f}")

    # Anchors on the first pass: single extraction, no wait.
    gemini_driver.RESPONSES_WAIT_TIMEOUT = 5.0
    page = StubPage([ANCHORS])
    driver = make_driver(page)
    out = await driver.list_chats()
    check("immediate sidebar: chats", out["chats"], EXPECTED)
    check("immediate sidebar: single extraction", page.extractions, 1)

    print("all list-chats patient checks passed")


class ColdStubPage(StubPage):
    """A freshly launched context's page: about:blank, recording
    the order of goto vs evaluate calls."""

    def __init__(self, anchors_queue):
        super().__init__(anchors_queue)
        self.url = "about:blank"
        self.events = []

    async def goto(self, url, wait_until=None, timeout=None):
        self.events.append(("goto", url))
        self.url = url

    async def evaluate(self, js, arg=None):
        self.events.append(("evaluate",))
        return await super().evaluate(js, arg)


async def cold_checks():
    gemini_driver.RESPONSES_WAIT_TIMEOUT = 5.0
    gemini_driver.RESPONSES_WAIT_INTERVAL = 0.05

    # Cold start (live bug 2026-12-08): the account browser was
    # down, list_chats came back [] with the page at about:blank.
    # The driver must start() the browser first and navigate the
    # blank page to the app BEFORE extracting.
    page = ColdStubPage([ANCHORS])
    driver = GeminiDriver(profile_dir=os.path.join(_TMP, "cold"))
    driver.account_label = "default"
    started = {"called": False}

    async def fake_start(headless=None, launch_timeout_ms=None):
        started["called"] = True

    async def fake_any_page():
        if not started["called"]:
            raise AssertionError(
                "page requested before start(): cold browser")
        return page

    driver.start = fake_start
    driver._any_page = fake_any_page
    out = await driver.list_chats()
    check("cold start: chats", out["chats"], EXPECTED)
    check_true("cold start: start() called", started["called"])
    kinds = [event[0] for event in page.events]
    check_true("cold start: goto before first evaluate",
               "goto" in kinds
               and kinds.index("goto") < kinds.index("evaluate"),
               str(page.events))
    check("cold start: goto target", page.events[0][1],
          gemini_driver.GEMINI_APP)

    print("all list-chats cold-start checks passed")


def main():
    shaping_checks()
    asyncio.run(patient_checks())
    asyncio.run(cold_checks())
    print("all list-chats suites passed")


if __name__ == "__main__":
    main()
