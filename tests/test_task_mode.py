"""Checks for the fail-closed Task-mode round (stub pages).

  - _task_input_state (pure): the composer's task-form evidence —
    known Task marker -> True, known Chat marker -> False, no
    composer -> False, unknown prompt text -> None (undecided,
    never a success), and the language-independent differential:
    the prompt text visibly changed when Task was selected -> True
  - ensure_task_mode (driver, stub toggle page): Chat -> click ->
    Task pill + task-form composer verifies; already-Task verifies
    with NO pill click; a pill that flips while the composer stays
    in Chat form does NOT verify; missing pills do NOT verify
  - set_task_mode_for_chat: the switch-without-send op — verifies
    and never touches the composer/keyboard (nothing typed, ever)
  - send_prompt(task_mode=True): aborts with TaskModeUnverified
    (composer NEVER touched) when the switch cannot verify, and
    sends normally once Task mode verifies
  - supervision taxonomy: TaskModeUnverified classifies as
    error_kind "task_mode_unverified", which is in ERROR_KINDS

Run with the venv python:  python3 tests/test_task_mode.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-taskmode-")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import gemini_driver  # noqa: E402
from approvals_log import ApprovalsLog  # noqa: E402
from gemini_driver import GeminiDriver, TaskModeUnverified  # noqa: E402
from supervision import ERROR_KINDS, error_kind_for_exception  # noqa: E402


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def check_true(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok: {name}")


CHAT_URL = "https://gemini.google.com/app/abc123def456"
CHAT_PLACEHOLDER = "Ask Gemini"
TASK_PLACEHOLDER = "Describe a task"

BASE = "gem-segmented-button gem-segmented-button-size-small"
SELECTED = ("gem-segmented-button gem-segmented-button-selected "
            "gem-segmented-button-size-small")


def sig(selected):
    return {"tag": "gem-segmented-button", "role": None,
            "class": SELECTED if selected else BASE,
            "aria_selected": None, "aria_pressed": None,
            "aria_checked": None, "data_state": None,
            "bg": "rgba(0, 0, 0, 0)", "color": "rgb(31, 31, 31)",
            "font_weight": "400"}


# -- stub locators -----------------------------------------------------------

class ZeroLocator:
    """count() 0: mode picker absent, no Stop button."""

    @property
    def first(self):
        return self

    async def count(self):
        return 0

    async def click(self, timeout=None):
        raise AssertionError("zero locator clicked")


class PillLocator:
    def __init__(self, page, label):
        self.page = page
        self.label = label

    @property
    def first(self):
        return self

    async def count(self):
        return 1 if self.page.pills_present else 0

    async def click(self, timeout=None):
        self.page.pill_clicks += 1
        if self.page.click_applies:
            self.page.selected = self.label
            self.page.placeholder = (
                TASK_PLACEHOLDER if self.label == "Task"
                else CHAT_PLACEHOLDER)


class ComposerLocator:
    """The composer for the happy-path send: records typing; with
    page.composer_explodes set, ANY touch fails the suite (a mode
    abort / a no-send op must never reach it)."""

    def __init__(self, page):
        self.page = page

    @property
    def first(self):
        return self

    def _touch(self):
        if self.page.composer_explodes:
            self.page.composer_touched = True
            raise AssertionError("composer touched unexpectedly")

    async def count(self):
        self._touch()
        return 1

    async def wait_for(self, state=None, timeout=None):
        self._touch()

    async def click(self, timeout=None):
        self._touch()

    async def fill(self, *a, **k):
        self._touch()
        self.page.typed_text = a[0] if a else ""

    async def inner_text(self):
        self._touch()
        return self.page.typed_text


class SendLocator:
    def __init__(self, page):
        self.page = page

    @property
    def first(self):
        return self

    async def count(self):
        return 1

    async def wait_for(self, state=None, timeout=None):
        pass

    async def click(self, timeout=None):
        self.page.send_clicked = True
        if self.page.typed_text:
            self.page.messages.append(self.page.typed_text)
            self.page.typed_text = ""


class FakeKeyboard:
    def __init__(self, page):
        self.page = page

    async def press(self, key):
        pass

    async def insert_text(self, text):
        self.page.typed_text = text


class TogglePage:
    """A chat page with a working (or stuck) Chat/Task toggle and
    a composer whose prompt text follows the mode."""

    def __init__(self, selected="Chat", click_applies=True,
                 pills_present=True, placeholder_follows=True,
                 panel_found=False, placeholder_override=None):
        self.url = CHAT_URL
        self.selected = selected
        self.click_applies = click_applies
        self.pills_present = pills_present
        if placeholder_override is not None:
            self.placeholder = placeholder_override
        else:
            self.placeholder = (TASK_PLACEHOLDER
                                if selected == "Task"
                                else CHAT_PLACEHOLDER)
        self._placeholder_follows = placeholder_follows
        self.panel_found = panel_found
        self.pill_clicks = 0
        self.composer_explodes = False
        self.composer_touched = False
        self.typed_text = ""
        self.messages = []
        self.send_clicked = False
        self.keyboard = FakeKeyboard(self)

    async def evaluate(self, js, arg=None):
        if js is gemini_driver._TOGGLE_JS:
            if not self.pills_present:
                return None
            return sig(self.selected == arg)
        if js is gemini_driver._COMPOSER_JS:
            placeholder = self.placeholder
            if not self._placeholder_follows:
                placeholder = CHAT_PLACEHOLDER
            return {"present": True, "placeholder": placeholder,
                    "tag": "div", "class": "composer"}
        if js is gemini_driver._USER_MESSAGES_JS:
            return list(self.messages)
        if js is gemini_driver._DIALOGS_JS:
            return {"has_password_input": False,
                    "has_otp_input": False, "containers": []}
        if js is gemini_driver._AGENTS_JS:
            return {"panel_found": self.panel_found,
                    "panel": ({"tag": "div", "class": "agent-panel",
                               "aria_label": None}
                              if self.panel_found else None),
                    "entries": [],
                    "ready_state": "complete",
                    "app_mounted": True}
        raise AssertionError(f"unexpected evaluate: {js!r}")

    def locator(self, selector):
        if selector in ('[data-gemini-toggle="Task"]',
                        '[data-gemini-toggle="Chat"]'):
            label = "Task" if "Task" in selector else "Chat"
            return PillLocator(self, label)
        if selector == gemini_driver.SEL_PROMPT_INPUT:
            return ComposerLocator(self)
        if selector == gemini_driver.SEL_SEND_BUTTON:
            return SendLocator(self)
        return ZeroLocator()

    async def title(self):
        return "stub"


_DRIVER_SEQ = [0]


def make_driver(page):
    _DRIVER_SEQ[0] += 1
    log = ApprovalsLog(os.path.join(_TMP, "approvals.json"))
    driver = GeminiDriver(
        profile_dir=os.path.join(_TMP, f"drv{_DRIVER_SEQ[0]}"),
        approvals_log=log)
    driver.account_label = "default"

    async def fake_page_for(chat_id):
        return page

    async def logged_in(_p):
        return True

    async def no_wall(_p):
        return False

    driver._page_for = fake_page_for
    driver._detect_login = logged_in
    driver._page_shows_region_wall = no_wall
    return driver


# -- pure input-state checks --------------------------------------------------

def input_state_checks():
    state = GeminiDriver._task_input_state

    def facts(placeholder, present=True):
        return {"present": present, "placeholder": placeholder}

    check("task marker -> True",
          state(facts("Describe a task")), True)
    check("task marker substring/case-insensitive -> True",
          state(facts("DESCRIBE A TASK here")), True)
    check("chat marker -> False", state(facts("Ask Gemini")), False)
    check("no composer -> False",
          state(facts(None, present=False)), False)
    check("no facts -> None", state(None), None)
    check("unknown prompt, no before -> None",
          state(facts("タスクを説明してください")), None)
    check("differential: prompt changed on switch -> True",
          state(facts("タスクを説明してください"),
                placeholder_before="Gemini に質問"), True)
    check("differential: prompt unchanged -> None",
          state(facts("タスクを説明してください"),
                placeholder_before="タスクを説明してください"), None)
    check("chat marker beats differential -> False",
          state(facts("Ask Gemini"), placeholder_before="Other"),
          False)
    check("empty prompt -> None", state(facts("  ")), None)
    print("ok: _task_input_state")


# -- ensure_task_mode ----------------------------------------------------------

async def ensure_checks():
    # Chat -> click -> Task, composer follows: verified.
    page = TogglePage(selected="Chat")
    driver = make_driver(page)
    out = await driver.ensure_task_mode(page)
    check("switch verifies", out["verified"], True)
    check("switch mode is task", out["mode"], "task")
    check("switch clicked the pill once", page.pill_clicks, 1)
    check("switch how: pill", out["how"]["pill_selected"], "Task")
    check("switch how: input", out["how"]["task_input"], True)

    # Already Task: verified with NO click.
    page = TogglePage(selected="Task")
    driver = make_driver(page)
    out = await driver.ensure_task_mode(page)
    check("already-task verifies", out["verified"], True)
    check("already-task: no pill click", page.pill_clicks, 0)

    # Stuck toggle (click lands, selection never changes): the
    # re-read loop runs its course and reports unverified.
    page = TogglePage(selected="Chat", click_applies=False)
    driver = make_driver(page)
    out = await driver.ensure_task_mode(page)
    check("stuck toggle does not verify", out["verified"], False)
    check("stuck toggle mode reads chat", out["mode"], "chat")
    check_true("stuck toggle carries a warning",
               bool(out.get("warning")))

    # Pill flips but the composer stays in Chat form: NOT verified
    # (pill selection alone is not proof).
    page = TogglePage(selected="Chat", placeholder_follows=False)
    driver = make_driver(page)
    out = await driver.ensure_task_mode(page)
    check("pill-only flip does not verify", out["verified"], False)
    check("pill-only flip: input state False",
          out["how"]["task_input"], False)

    # No toggle pills on the page at all: NOT verified.
    page = TogglePage(selected="Chat", pills_present=False)
    driver = make_driver(page)
    out = await driver.ensure_task_mode(page)
    check("missing pills do not verify", out["verified"], False)

    print("ok: ensure_task_mode")


async def existing_chat_checks():
    # Field report 2026-12-09: an EXISTING chat has no Chat/Task
    # toggle, so the pill path can never verify it — yet a Task
    # chat must still send. The fallback evidence: composer
    # marker, structural agent panel, durable Task history.

    # No pills, composer positively in task form (marker):
    # verifies via the composer alone, no click possible.
    page = TogglePage(selected="Task", pills_present=False)
    driver = make_driver(page)
    out = await driver.ensure_task_mode(page)
    check("existing task chat verifies", out["verified"], True)
    check("existing task chat via", out["verification_via"],
          "composer_marker")
    check("existing task chat: no pill click", page.pill_clicks, 0)

    # No pills, composer prompt in an unlisted locale (no marker,
    # no differential possible), but the agent panel renders:
    # verifies via the panel.
    page = TogglePage(selected="Chat", pills_present=False,
                      placeholder_override="タスクを入力",
                      panel_found=True)
    driver = make_driver(page)
    out = await driver.ensure_task_mode(page)
    check("panel chat verifies", out["verified"], True)
    check("panel chat via", out["verification_via"], "agent_panel")

    # Same page WITHOUT the panel: nothing positive — unverified.
    page = TogglePage(selected="Chat", pills_present=False,
                      placeholder_override="タスクを入力")
    driver = make_driver(page)
    out = await driver.ensure_task_mode(page)
    check("unknown composer + no panel does not verify",
          out["verified"], False)
    check("unknown composer: via is None",
          out["verification_via"], None)

    # A plain chat (chat-form composer, no panel, no history)
    # still does NOT verify — the fail-closed contract holds.
    page = TogglePage(selected="Chat", pills_present=False)
    driver = make_driver(page)
    out = await driver.ensure_task_mode(page)
    check("plain existing chat does not verify",
          out["verified"], False)

    # History: a chat this driver verified before verifies again
    # from the durable record — even with a chat-form composer
    # (the conflict is reported, not hidden).
    page = TogglePage(selected="Chat", pills_present=False)
    driver = make_driver(page)
    driver._remember_task_chat("abc123def456")
    out = await driver.ensure_task_mode(page)
    check("history chat verifies", out["verified"], True)
    check("history chat via", out["verification_via"], "history")
    check("history chat: conflict flagged",
          out["how"]["composer_conflict"], True)

    # A verified ensure RECORDS the chat, so a later driver over
    # the same profile verifies it from history.
    page = TogglePage(selected="Task", pills_present=False)
    driver = make_driver(page)
    out = await driver.ensure_task_mode(page)
    check("first pass verifies", out["verified"], True)
    page2 = TogglePage(selected="Chat", pills_present=False)
    driver2 = GeminiDriver(
        profile_dir=driver.profile_dir,
        approvals_log=ApprovalsLog(
            os.path.join(_TMP, "approvals.json")))
    driver2.account_label = "default"
    out2 = await driver2.ensure_task_mode(page2)
    check("recorded history verifies later", out2["verified"],
          True)
    check("recorded history via", out2["verification_via"],
          "history")

    print("ok: existing-chat task-mode verification")


async def no_send_op_checks():
    # The switch-without-send op: verifies, and the composer /
    # keyboard are never touched (exploding composer proves it).
    page = TogglePage(selected="Chat")
    page.composer_explodes = True
    driver = make_driver(page)
    out = await driver.set_task_mode_for_chat("abc123def456")
    check("no-send op verifies", out["verified"], True)
    check("no-send op chat id", out["chat_id"], "abc123def456")
    check("no-send op never touched the composer",
          page.composer_touched, False)
    check("no-send op typed nothing", page.typed_text, "")
    check("no-send op never clicked send", page.send_clicked, False)
    print("ok: set_task_mode_for_chat (no send)")


async def send_gate_checks():
    # Unverifiable mode: send aborts, composer NEVER touched.
    page = TogglePage(selected="Chat", click_applies=False)
    page.composer_explodes = True
    driver = make_driver(page)
    raised = None
    try:
        await driver.send_prompt("abc123def456", "do not send",
                                 task_mode=True)
    except TaskModeUnverified as exc:
        raised = exc
    check_true("unverified send raises TaskModeUnverified",
               raised is not None)
    check("abort carries verified=False",
          raised.verification["verified"], False)
    check("abort never touched the composer",
          page.composer_touched, False)
    check("abort typed nothing", page.typed_text, "")
    check("abort never clicked send", page.send_clicked, False)

    # Verified mode: the send proceeds end to end.
    page = TogglePage(selected="Chat")
    driver = make_driver(page)
    out = await driver.send_prompt("abc123def456", "hello task",
                                   task_mode=True)
    check("verified send returns the chat id",
          out["chat_id"], "abc123def456")
    check("verified send state generating",
          out["state"], "generating")
    check("verified send clicked send", page.send_clicked, True)
    check("verified send carries the mode check",
          out["task_mode"]["verified"], True)

    # task_mode=False is untouched by the gate (legacy behaviour):
    # a Chat-mode chat sends without any toggle interaction.
    page = TogglePage(selected="Chat")
    driver = make_driver(page)
    out = await driver.send_prompt("abc123def456", "plain chat",
                                   task_mode=False)
    check("plain send still works", out["state"], "generating")
    check("plain send: no pill click", page.pill_clicks, 0)

    print("ok: send_prompt task-mode gate")


def taxonomy_checks():
    check_true("task_mode_unverified in ERROR_KINDS",
               "task_mode_unverified" in ERROR_KINDS)
    exc = TaskModeUnverified("boom", {"verified": False})
    check("TaskModeUnverified classifies",
          error_kind_for_exception(exc), "task_mode_unverified")
    print("ok: error taxonomy")


def main():
    input_state_checks()
    taxonomy_checks()
    asyncio.run(ensure_checks())
    asyncio.run(existing_chat_checks())
    asyncio.run(no_send_op_checks())
    asyncio.run(send_gate_checks())
    print("all task-mode checks passed")


if __name__ == "__main__":
    main()
