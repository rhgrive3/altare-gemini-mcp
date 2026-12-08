"""Checks for patient selected-model label reads.

Live bug (2026-12-08 ~20:24 JST): on a WARM page
gemini_get_model verified "Neon" from the picker-primary-text
label instantly, but on a COLD page (fresh browser launch +
navigate) the same call returned verified:false — "no
picker-primary-text label and the menu did not open" — while a
browser_probe seconds later found the label span present and
visible. The label renders a few seconds after navigation and
the model read did not wait for it. _read_selected_model_text
now polls on the MODEL_LABEL_WAIT_* window, so get_models,
get_current_model and verify_model (strict mode) all inherit
the patience; a label still absent after the window stays
honestly unverified.

Unit-level, stub pages only — no real browser:
  - label read returns nothing twice, then "Neon" ->
    verify_model verifies with >= 3 label reads, no click
  - label always absent and the menu never opens ->
    verify_model unverified after the window (reads > 1,
    elapsed inside the window bounds)
  - label present on the first read -> exactly 1 read
  - get_current_model inherits the patience (late label ->
    selected "Neon", verified)

The wait constants are shrunk for the suite (same code path,
just a shorter window) so the run stays fast.

Run with the venv python (fastmcp + playwright + httpx):
    python3 tests/test_model_label_wait.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile
import time

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-mlw-")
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
NEON_FACTS = [{"text": "Neon", "clickable": True, "top": 438.0}]


class FakeLocator:
    def __init__(self, page, present):
        self.page = page
        self.present = present

    @property
    def first(self):
        return self

    async def count(self):
        return 1 if self.present else 0

    async def click(self, timeout=None):
        self.page.picker_clicks += 1


class FakeKeyboard:
    async def press(self, key):
        pass


class ColdPickerPage:
    """Serves a scripted queue of picker-primary-text fact reads
    (repeating the last entry once the queue drains) and a queue
    of _MODELS_JS menu reads. Counts label reads. The picker
    locator is present iff `picker_present` (when absent, the
    menu can never open — the permanently-unreadable picker)."""

    def __init__(self, facts_queue, menus=(), picker_present=True):
        self.url = CHAT_URL
        self._facts_queue = list(facts_queue)
        self._menus = list(menus)
        self.picker_present = picker_present
        self.label_reads = 0
        self.picker_clicks = 0
        self.option_clicks = 0
        self.keyboard = FakeKeyboard()

    def _facts(self):
        if len(self._facts_queue) > 1:
            return self._facts_queue.pop(0)
        return self._facts_queue[0] if self._facts_queue else []

    async def evaluate(self, js, arg=None):
        if js is gemini_driver._MODEL_PICKER_TEXT_JS:
            self.label_reads += 1
            return self._facts()
        if js is gemini_driver._MODEL_PICKER_TAG_JS:
            return bool(self._facts())
        if js is gemini_driver._MODELS_JS:
            if len(self._menus) > 1:
                return self._menus.pop(0)
            return self._menus[0] if self._menus else []
        raise AssertionError(f"unexpected evaluate: {js!r}")

    def locator(self, selector):
        if selector in (gemini_driver.SEL_MODEL_PICKER,
                        gemini_driver.SEL_MODEL_PICKER_TAGGED):
            return FakeLocator(self, self.picker_present)
        raise AssertionError(f"unexpected locator: {selector!r}")

    def get_by_text(self, text, exact=False):
        raise AssertionError("no option click expected in this suite")

    async def wait_for_timeout(self, ms):
        pass

    async def title(self):
        return "stub"


def make_driver(page=None):
    log = ApprovalsLog(os.path.join(_TMP, "approvals.json"))
    driver = GeminiDriver(profile_dir=os.path.join(_TMP, "drv"),
                          approvals_log=log)
    driver.account_label = "default"
    if page is not None:
        async def fake_page_for(chat_id):
            return page

        driver._page_for = fake_page_for
    return driver


async def label_wait_checks():
    # Shrink the interval: same code path, faster suite.
    gemini_driver.MODEL_LABEL_WAIT_INTERVAL = 0.05

    # Nothing twice, then "Neon": verify_model verifies from the
    # label alone, with >= 3 label reads and no click at all.
    gemini_driver.MODEL_LABEL_WAIT_TIMEOUT = 5.0
    page = ColdPickerPage([[], [], NEON_FACTS])
    driver = make_driver()
    out = await driver.verify_model(page, "Neon")
    check("late label: verified", out["verified"], True)
    check("late label: selected", out["selected"], "Neon")
    check_true("late label: >= 3 label reads",
               page.label_reads >= 3, f"reads={page.label_reads}")
    check("late label: no picker click", page.picker_clicks, 0)
    check("late label: no option click", page.option_clicks, 0)

    # Label present on the first read: exactly 1 read, no delay.
    page = ColdPickerPage([NEON_FACTS])
    started = time.monotonic()
    out = await driver.verify_model(page, "Neon")
    elapsed = time.monotonic() - started
    check("immediate label: verified", out["verified"], True)
    check("immediate label: single read", page.label_reads, 1)
    check_true("immediate label: no wait", elapsed < 0.3,
               f"elapsed={elapsed:.2f}")

    # Label always absent, menu never opens: unverified after
    # the full window — strict mode would abort as before.
    gemini_driver.MODEL_LABEL_WAIT_TIMEOUT = 0.4
    page = ColdPickerPage([[]], picker_present=False)
    started = time.monotonic()
    out = await driver.verify_model(page, "Neon")
    elapsed = time.monotonic() - started
    check("absent label: verified", out["verified"], False)
    check("absent label: selected", out["selected"], None)
    check_true("absent label: polled more than once",
               page.label_reads > 1, f"reads={page.label_reads}")
    check_true("absent label: waited out the window",
               elapsed >= 0.35, f"elapsed={elapsed:.2f}")
    check_true("absent label: elapsed bounded", elapsed < 2.0,
               f"elapsed={elapsed:.2f}")

    # get_current_model inherits the patience: late label ->
    # selected "Neon", verified.
    gemini_driver.MODEL_LABEL_WAIT_TIMEOUT = 5.0
    page = ColdPickerPage(
        [[], [], NEON_FACTS],
        menus=[[{"label": "Neon", "selected": True}]])
    driver = make_driver(page)
    out = await driver.get_current_model("abc123def456")
    check("get_current_model late label: selected",
          out["selected_model"], "Neon")
    check("get_current_model late label: verified",
          out["verified"], True)
    check_true("get_current_model late label: >= 3 label reads",
               page.label_reads >= 3, f"reads={page.label_reads}")

    print("all model-label-wait checks passed")


def main():
    asyncio.run(label_wait_checks())
    print("all model-label-wait suites passed")


if __name__ == "__main__":
    main()
