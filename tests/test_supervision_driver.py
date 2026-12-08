"""Checks for the supervision round, driver side (stub pages).

  - get_state state separation (P0-1): parent finished (no Stop
    button) + 3 running / 2 done Task agents on the page ->
    state/task_state "generating", parent_state "finished",
    agents carried in the result
  - agent entry details (P1-7): label / activity / result_excerpt
    / completed_at read from the entry's own lines; fields the
    entry does not show stay null; a running agent never gets a
    result_excerpt
  - verify_model (P0-4): already-selected verifies with no
    option click; a different selection is switched and verified
    on the re-read; an unreadable/empty menu never verifies
  - get_current_model (P0-4): the picker's selection, verified
    flag honest when the picker cannot be read
  - send_prompt strict_model (P0-4): with an unverifiable picker
    the send aborts with ModelUnverified and the composer is
    NEVER touched (nothing typed, nothing posted)

Run with the venv python:  python3 tests/test_supervision_driver.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-supdrv-")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import gemini_driver  # noqa: E402
from approvals_log import ApprovalsLog  # noqa: E402
from gemini_driver import GeminiDriver, ModelUnverified  # noqa: E402


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def check_true(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok: {name}")


CHAT_URL = "https://gemini.google.com/app/abc123def456"

RUNNING_1 = {"text": "Researcher\nSearching the web for sources\n"
                     "running", "source": "stub"}
RUNNING_2 = {"text": "Coder\nEditing server.py\nrunning",
             "source": "stub"}
RUNNING_3 = {"text": "Reviewer\nChecking the diff\nrunning",
             "source": "stub"}
DONE_1 = {"text": "Planner\nPlan drafted\nCompleted at 14:32",
          "source": "stub"}
DONE_2 = {"text": "Scout\nFound 3 relevant files\ndone",
          "source": "stub"}


# -- get_state stub ---------------------------------------------------------

class NoLocator:
    """count() 0 everywhere: no Stop button (parent finished),
    no approval buttons."""

    @property
    def first(self):
        return self

    async def count(self):
        return 0

    async def click(self, timeout=None):
        raise AssertionError("no click expected")


class StatePage:
    def __init__(self, agents):
        self.url = CHAT_URL
        self._agents = agents

    async def evaluate(self, js, arg=None):
        if js is gemini_driver._RESPONSES_JS:
            return ["the parent reply"]
        if js is gemini_driver._DIALOGS_JS:
            return {"has_password_input": False,
                    "has_otp_input": False, "containers": []}
        if js is gemini_driver._AGENTS_JS:
            return self._agents
        raise AssertionError(f"unexpected evaluate: {js!r}")

    def locator(self, selector):
        return NoLocator()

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


async def state_separation_checks():
    page = StatePage([RUNNING_1, RUNNING_2, RUNNING_3,
                      DONE_1, DONE_2])
    driver = make_driver(page)
    state = await driver.get_state("abc123def456")
    check("parent_state is finished", state["parent_state"],
          "finished")
    check("task_state generating (children still run)",
          state["task_state"], "generating")
    check("state field follows task_state", state["state"],
          "generating")
    check("agents carried in get_state", len(state["agents"]), 5)
    statuses = [a["status"] for a in state["agents"]]
    check("agent statuses", statuses,
          ["running", "running", "running", "done", "done"])

    # No agents at all: task_state falls back to the parent.
    page = StatePage([])
    driver = make_driver(page)
    state = await driver.get_state("abc123def456")
    check("no agents: task_state = parent", state["task_state"],
          "finished")
    check("no agents: state finished", state["state"], "finished")

    print("ok: state separation")


# -- P1-7 agent details -------------------------------------------------------

def agent_detail_checks():
    entries = GeminiDriver._agent_entries_from_candidates(
        [RUNNING_1, DONE_1, DONE_2])
    r, d1, d2 = entries
    check("running: label is the first line", r["label"],
          "Researcher")
    check("running: activity is the latest work line",
          r["activity"], "Searching the web for sources")
    check("running: no result_excerpt", r["result_excerpt"], None)
    check("running: no completed_at", r["completed_at"], None)

    check("done: label", d1["label"], "Planner")
    check("done: activity skips the completion line",
          d1["activity"], "Plan drafted")
    check("done: completed_at verbatim", d1["completed_at"],
          "14:32")
    check_true("done: result_excerpt carries the result lines",
               d1["result_excerpt"] is not None
               and "Plan drafted" in d1["result_excerpt"],
               f"got {d1['result_excerpt']!r}")
    check_true("done: result_excerpt capped at 300",
               len(d1["result_excerpt"]) <= 300)

    check("done (bare 'done' line): completed_at null",
          d2["completed_at"], None)
    check("done: activity", d2["activity"],
          "Found 3 relevant files")

    single = GeminiDriver._agent_entries_from_candidates(
        [{"text": "Solo agent running", "source": "stub"}])[0]
    check("single-line: label is the line", single["label"],
          "Solo agent running")
    check("single-line: activity null", single["activity"], None)
    check("single-line: excerpt null", single["result_excerpt"],
          None)

    print("ok: agent details")


# -- P0-4 model picker stubs ---------------------------------------------------

class PickerLocator:
    def __init__(self, page, present=True):
        self.page = page
        self.present = present

    @property
    def first(self):
        return self

    async def count(self):
        return 1 if self.present else 0

    async def click(self, timeout=None):
        self.page.picker_clicks += 1


class OptionLocator:
    def __init__(self, page):
        self.page = page

    @property
    def first(self):
        return self

    async def count(self):
        return 1

    async def click(self, timeout=None):
        self.page.option_clicks += 1


class ExplodingLocator:
    """The composer: any touch fails the suite — a strict abort
    must never reach it."""

    def __init__(self, page):
        self.page = page

    @property
    def first(self):
        return self

    async def count(self):
        self.page.composer_touched = True
        raise AssertionError("composer touched during strict abort")

    async def click(self, timeout=None):
        self.page.composer_touched = True
        raise AssertionError("composer touched during strict abort")

    async def fill(self, *a, **k):
        self.page.composer_touched = True
        raise AssertionError("composer touched during strict abort")


class FakeKeyboard:
    async def press(self, key):
        pass


class ModelPage:
    """Serves a queue of _MODELS_JS menu reads (last repeats)."""

    def __init__(self, menus, picker_present=True):
        self.url = CHAT_URL
        self._menus = list(menus)
        self.picker_present = picker_present
        self.picker_clicks = 0
        self.option_clicks = 0
        self.composer_touched = False
        self.keyboard = FakeKeyboard()

    async def evaluate(self, js, arg=None):
        if js is gemini_driver._MODELS_JS:
            if len(self._menus) > 1:
                return self._menus.pop(0)
            return self._menus[0] if self._menus else []
        raise AssertionError(f"unexpected evaluate: {js!r}")

    def locator(self, selector):
        if selector == gemini_driver.SEL_MODEL_PICKER:
            return PickerLocator(self, self.picker_present)
        return ExplodingLocator(self)

    def get_by_text(self, text, exact=False):
        return OptionLocator(self)

    async def wait_for_timeout(self, ms):
        pass

    async def title(self):
        return "stub"


def menu(*items):
    return [{"label": label, "selected": selected}
            for label, selected in items]


async def verify_model_checks():
    driver = make_driver(StatePage([]))

    # Already selected: verifies, no option click.
    page = ModelPage([menu(("Hydrogen", False), ("Neon", True))])
    out = await driver.verify_model(page, "Neon")
    check("already selected verifies", out["verified"], True)
    check("already selected: no option click",
          page.option_clicks, 0)
    check("already selected: label", out["selected"], "Neon")

    # Different selection: switch, re-read, verified.
    page = ModelPage([menu(("Hydrogen", True), ("Neon", False)),
                      menu(("Hydrogen", False), ("Neon", True))])
    out = await driver.verify_model(page, "Neon")
    check("switch verifies on re-read", out["verified"], True)
    check("switch clicked the option once", page.option_clicks, 1)
    check("switch: selected now Neon", out["selected"], "Neon")

    # Switch clicked but the re-read disagrees: NOT verified.
    page = ModelPage([menu(("Hydrogen", True), ("Neon", False)),
                      menu(("Hydrogen", True), ("Neon", False))])
    out = await driver.verify_model(page, "Neon")
    check("unconfirmed switch does not verify",
          out["verified"], False)

    # Requested model not among the options.
    page = ModelPage([menu(("Hydrogen", True))])
    out = await driver.verify_model(page, "Neon")
    check("absent model does not verify", out["verified"], False)
    check("absent model: no click attempted",
          page.option_clicks, 0)

    # Picker missing entirely.
    page = ModelPage([menu(("Neon", True))], picker_present=False)
    out = await driver.verify_model(page, "Neon")
    check("missing picker does not verify", out["verified"],
          False)

    # get_current_model: readable picker.
    page = ModelPage([menu(("Hydrogen", False), ("Neon", True))])
    driver2 = make_driver(page)
    out = await driver2.get_current_model("abc123def456")
    check("get_current_model selected", out["selected_model"],
          "Neon")
    check("get_current_model verified", out["verified"], True)
    check("get_current_model options", out["options_visible"],
          ["Hydrogen", "Neon"])

    # get_current_model: unreadable picker -> honest unverified.
    page = ModelPage([menu(("Neon", True))], picker_present=False)
    driver3 = make_driver(page)
    out = await driver3.get_current_model("abc123def456")
    check("get_current_model unreadable: selected null",
          out["selected_model"], None)
    check("get_current_model unreadable: verified false",
          out["verified"], False)

    print("ok: verify_model / get_current_model")


async def strict_abort_checks():
    # Menu reads empty -> the picker cannot be verified -> the
    # send must abort BEFORE the composer is touched.
    page = ModelPage([[]])
    driver = make_driver(page)

    async def page_for(chat_id, _p=page):
        return _p

    async def logged_in(_p):
        return True

    driver._page_for = page_for
    driver._detect_login = logged_in
    raised = None
    try:
        await driver.send_prompt("abc123def456", "do not send",
                                 model="Neon", strict_model=True)
    except ModelUnverified as exc:
        raised = exc
    check_true("strict abort raises ModelUnverified",
               raised is not None)
    check("strict abort carries the verification",
          raised.verification["verified"], False)
    check("strict abort never touched the composer",
          page.composer_touched, False)

    print("ok: strict_model abort")


def main():
    asyncio.run(state_separation_checks())
    agent_detail_checks()
    asyncio.run(verify_model_checks())
    asyncio.run(strict_abort_checks())
    print("all supervision driver checks passed")


if __name__ == "__main__":
    main()
