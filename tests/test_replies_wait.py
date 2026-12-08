"""Checks for patient reply extraction on existing chats.

Live bug (2026-12-08): gemini_switch_chat to an existing chat
returned OK, but an immediate gemini_get_state reported state
"finished" with latest_reply "" and response_count 0 — the
conversation DOM had not rendered yet when extraction ran; the
same call ~5s later returned the real reply. get_state (and
switch_chat) now poll the extraction on chat pages until a reply
appears or the wait window passes.

Unit-level, stub pages only — no real browser:
  - extraction returns [] twice then a reply -> get_state returns
    the reply and made >= 3 extraction attempts
  - extraction always [] on a chat URL -> get_state returns empty
    after the wait window (attempts > 1, elapsed bounded)
  - home/new-chat URL -> no waiting (single attempt)
  - reply present on the first pass -> single attempt, no delay
  - switch_chat waits out the render too (attempts >= 2 when the
    first pass is empty)

The wait constants are shrunk for the suite (same code path, just
a shorter window) so the run stays fast.

Run with the venv python (fastmcp + playwright + httpx):
    python3 tests/test_replies_wait.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile
import time

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-rw-")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from approvals_log import ApprovalsLog  # noqa: E402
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


CHAT_URL = "https://gemini.google.com/app/abc123def456"
HOME_URL = "https://gemini.google.com/app"


class StubLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    @property
    def first(self):
        return self

    async def count(self):
        return 0  # no Stop button, no approval buttons

    async def click(self, timeout=None):
        raise AssertionError("no click expected in this suite")


class StubPage:
    """Serves a scripted queue of extraction results for
    _RESPONSES_JS (repeating the last entry once the queue drains)
    and empty dialog facts for _DIALOGS_JS. Counts extractions."""

    def __init__(self, url, replies_queue):
        self.url = url
        self._queue = list(replies_queue)
        self.extractions = 0

    async def evaluate(self, js, arg=None):
        if js is gemini_driver._RESPONSES_JS:
            self.extractions += 1
            if len(self._queue) > 1:
                return self._queue.pop(0)
            return self._queue[0] if self._queue else []
        if js is gemini_driver._DIALOGS_JS:
            return {"has_password_input": False,
                    "has_otp_input": False, "containers": []}
        raise AssertionError(f"unexpected evaluate: {js!r}")

    def locator(self, selector):
        return StubLocator(self, selector)

    async def title(self):
        return "stub"


def make_driver(page):
    log = ApprovalsLog(os.path.join(_TMP, "approvals.json"))
    driver = GeminiDriver(profile_dir=os.path.join(_TMP, "drv"),
                          approvals_log=log)
    driver.account_label = "default"

    async def fake_page_for(chat_id):
        return page

    driver._page_for = fake_page_for
    return driver


async def wait_checks():
    # Shrink the window: same code path, faster suite.
    gemini_driver.RESPONSES_WAIT_INTERVAL = 0.05

    # [] twice, then the reply: get_state returns it, >= 3 attempts.
    gemini_driver.RESPONSES_WAIT_TIMEOUT = 5.0
    page = StubPage(CHAT_URL, [[], [], ["やっと出た返信"]])
    driver = make_driver(page)
    state = await driver.get_state("abc123def456")
    check("late reply: latest_reply", state["latest_reply"],
          "やっと出た返信")
    check("late reply: response_count", state["response_count"], 1)
    check_true("late reply: >= 3 extraction attempts",
               page.extractions >= 3, f"attempts={page.extractions}")

    # Always empty on a chat URL: truthful empty after the window.
    gemini_driver.RESPONSES_WAIT_TIMEOUT = 0.4
    page = StubPage(CHAT_URL, [[]])
    driver = make_driver(page)
    started = time.monotonic()
    state = await driver.get_state("abc123def456")
    elapsed = time.monotonic() - started
    check("always empty: latest_reply", state["latest_reply"], "")
    check("always empty: response_count", state["response_count"], 0)
    check("always empty: state", state["state"], "unknown")
    check("always empty: error kind", state["error_kind"], "chat_unverified")
    check_true("always empty: polled more than once",
               page.extractions > 1, f"attempts={page.extractions}")
    check_true("always empty: waited out the window",
               elapsed >= 0.35, f"elapsed={elapsed:.2f}")
    check_true("always empty: elapsed bounded",
               elapsed < 2.0, f"elapsed={elapsed:.2f}")

    # Home/new-chat URL: no waiting, single attempt.
    page = StubPage(HOME_URL, [[]])
    driver = make_driver(page)
    started = time.monotonic()
    state = await driver.get_state("new")
    elapsed = time.monotonic() - started
    check("home: single extraction", page.extractions, 1)
    check("home: response_count", state["response_count"], 0)
    check_true("home: no wait", elapsed < 0.3,
               f"elapsed={elapsed:.2f}")

    # Reply already rendered on a chat page: single attempt.
    gemini_driver.RESPONSES_WAIT_TIMEOUT = 5.0
    page = StubPage(CHAT_URL, [["最初からある返信"]])
    driver = make_driver(page)
    state = await driver.get_state("abc123def456")
    check("immediate reply: latest_reply", state["latest_reply"],
          "最初からある返信")
    check("immediate reply: single extraction", page.extractions, 1)

    # switch_chat waits out the render too.
    page = StubPage(CHAT_URL, [[], ["切り替え後の返信"]])
    driver = make_driver(page)
    out = await driver.switch_chat("abc123def456")
    check("switch: chat_id", out["chat_id"], "abc123def456")
    check_true("switch: waited (>= 2 extractions)",
               page.extractions >= 2, f"attempts={page.extractions}")

    # Exact conversation identity, not merely a matching URL substring.
    for wrong in (HOME_URL, "https://gemini.google.com/app/ffffffff",
                  "https://example.org/app/abc123def456",
                  CHAT_URL + "dead", CHAT_URL + "/other"):
        page = StubPage(wrong, [["not our conversation"]])
        driver = make_driver(page)
        for read in (driver.get_state, driver.switch_chat):
            try:
                await read("abc123def456")
            except gemini_driver.ChatUnverified:
                pass
            else:
                raise AssertionError(f"accepted wrong chat: {wrong}")
    check("query is allowed",
          GeminiDriver._chat_id_from_url(CHAT_URL + "?hl=ja"),
          "abc123def456")

    print("all replies-wait checks passed")


def main():
    asyncio.run(wait_checks())
    print("all replies-wait suites passed")


if __name__ == "__main__":
    main()
