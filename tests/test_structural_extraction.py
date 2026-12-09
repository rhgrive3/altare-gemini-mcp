"""Checks for STRUCTURAL extraction (2026-12-09 round).

Live field reports (ChatGPT operator, relayed by the user)
showed the old keyword-based scrape fabricating agents and
states out of transcript prose:

  - a reply saying 「テスト失敗1件」 was classified as a
    sub-agent error;
  - a finished chat whose work report contained 「実行中」 read
    as still generating;
  - some Task chats returned 0 replies although the UI showed
    them (responses nested under the task region, not rendered
    as top-level <model-response> elements).

What is covered here:

  - _agent_status_from_structure: status from the step's OWN
    status evidence only (data-status attr / status icon /
    spinner / status-element label) — keyword-laden body text
    never decides ("テスト失敗1件" + running evidence reads
    running, NOT error; "実行中" in the body + done evidence
    reads done)
  - _scrape_agents_detailed capture reasons: ok /
    panel_not_found / page_loading / region_restricted /
    browser_down / driver_busy / chat_unverified are distinct
  - get_state: (a) a Task chat with a real panel (one running,
    one errored agent) detects exactly those 2 agents and reads
    generating; (b) a finished Task chat whose transcript is
    full of status keywords detects ZERO agents and reads
    finished; (b2) a finished Task chat whose panel shows 2
    done agents reads finished with those 2; (c) a plain chat
    with keyword-laden replies: zero agents, finished;
    a page_loading first capture is retried after the settle
    wait and the second capture wins
  - the real _AGENTS_JS / _RESPONSES_JS run under node against
    a minimal DOM shim: panel-scoped agent extraction, no
    transcript leakage, and reply extraction for (d) responses
    nested under the task region + the standard structures
    (nested model-response counted once, bare
    response-container read as the reply)

Run:  python3 tests/test_structural_extraction.py
Exits non-zero on the first failed check.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-structural-")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import gemini_driver  # noqa: E402
from approvals_log import ApprovalsLog  # noqa: E402
from gemini_driver import GeminiDriver  # noqa: E402

CHAT_ID = "abc123def456"
CHAT_URL = f"https://gemini.google.com/app/{CHAT_ID}"

WALL_TEXT = ("現在のところ、お住まいの国では Gemini を"
             "ご利用いただけません。")


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def check_true(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok: {name}")


# ---------------------------------------------------------------------------
# Pure status resolution
# ---------------------------------------------------------------------------

def status_checks():
    s = GeminiDriver._agent_status_from_structure
    check("attr running", s({"status_attr": "running"}), "running")
    check("attr in_progress", s({"status_attr": "in_progress"}),
          "running")
    check("attr completed", s({"status_attr": "completed"}), "done")
    check("attr FAILED", s({"status_attr": "FAILED"}), "error")
    check("attr cancelled", s({"status_attr": "cancelled"}),
          "stopped")
    check("icon check_circle", s({"status_icon": "check_circle"}),
          "done")
    check("icon error", s({"status_icon": "error"}), "error")
    check("spinner -> running", s({"spinner": True}), "running")
    check("status label fallback",
          s({"status_text": "完了"}), "done")
    check("no evidence -> unknown", s({}), "unknown")
    check("unmapped attr falls through to label",
          s({"status_attr": "mystery", "status_text": "Done"}),
          "done")
    check("attr beats spinner",
          s({"status_attr": "done", "spinner": True}), "done")

    # The field-report false positives, at the entry level: the
    # step's BODY text is keyword-laden; its status evidence is
    # structural. The body must not win.
    entries = GeminiDriver._agent_entries_from_candidates([
        {"text": "検証担当\nテスト失敗1件を報告しました",
         "source": "panel", "status_text": "実行中",
         "status_attr": None, "status_icon": None,
         "spinner": True},
        {"text": "実装担当\n実行中のタスクをすべて処理しました",
         "source": "panel", "status_text": None,
         "status_attr": "completed", "status_icon": None,
         "spinner": False},
    ])
    check("keyword body + running evidence -> running",
          entries[0]["status"], "running")
    check("keyword body + done evidence -> done",
          entries[1]["status"], "done")
    print("ok: status resolution")


# ---------------------------------------------------------------------------
# Capture reasons (stub pages)
# ---------------------------------------------------------------------------

class NoLocator:
    @property
    def first(self):
        return self

    async def count(self):
        return 0

    async def click(self, timeout=None):
        raise AssertionError("no click expected")


class CapturePage:
    """Serves a scripted _AGENTS_JS result; the wall probe's
    body-text script returns `body_text`."""

    def __init__(self, agents_data, body_text="", url=CHAT_URL,
                 closed=False):
        self.url = url
        self._agents_data = agents_data
        self._body_text = body_text
        self._closed = closed
        self.agents_calls = 0

    def is_closed(self):
        return self._closed

    async def evaluate(self, js, arg=None):
        if js is gemini_driver._AGENTS_JS:
            self.agents_calls += 1
            if callable(self._agents_data):
                return self._agents_data(self.agents_calls)
            return self._agents_data
        if isinstance(js, str) and "innerText" in js:
            return self._body_text
        if js is gemini_driver._RESPONSES_JS:
            return ["a reply"]
        if js is gemini_driver._DIALOGS_JS:
            return {"has_password_input": False,
                    "has_otp_input": False, "containers": []}
        raise AssertionError(f"unexpected evaluate: {js!r}")

    def locator(self, selector):
        return NoLocator()

    async def title(self):
        return "stub"


def panel_data(entries):
    return {"panel_found": True,
            "panel": {"tag": "div", "class": "panel",
                      "aria_label": None},
            "entries": entries, "ready_state": "complete",
            "app_mounted": True}


def no_panel(ready="complete", mounted=True):
    return {"panel_found": False, "panel": None, "entries": [],
            "ready_state": ready, "app_mounted": mounted}


def make_driver(page):
    log = ApprovalsLog(os.path.join(_TMP, "approvals.json"))
    driver = GeminiDriver(profile_dir=os.path.join(_TMP, "drv"),
                          approvals_log=log)
    driver.account_label = "default"

    async def fake_page_for(chat_id):
        return page

    driver._page_for = fake_page_for
    return driver


PANEL_RUNNING = {"text": "Researcher\nSearching\nrunning",
                 "source": "panel", "status_text": "running",
                 "status_attr": "running", "status_icon": None,
                 "spinner": True}
PANEL_ERROR = {"text": "Coder\nEditing\nError",
               "source": "panel", "status_text": "Error",
               "status_attr": None, "status_icon": "error",
               "spinner": False}
PANEL_DONE = {"text": "Planner\nPlan drafted\nCompleted",
              "source": "panel", "status_text": "Completed",
              "status_attr": "done", "status_icon": None,
              "spinner": False}
PANEL_DONE_2 = {"text": "Scout\nFound 3 relevant files\ndone",
                "source": "panel", "status_text": "done",
                "status_attr": None, "status_icon": None,
                "spinner": False}


async def capture_reason_checks():
    drv = make_driver(CapturePage(panel_data([PANEL_RUNNING])))
    det = await drv._scrape_agents_detailed(
        drv._chats_page if False else
        CapturePage(panel_data([PANEL_RUNNING])),
        expected_chat_id=CHAT_ID)
    check("capture ok reason", det["capture_reason"], "ok")
    check("capture ok panel_found", det["panel_found"], True)
    check("capture ok agents", len(det["agents"]), 1)

    page = CapturePage(no_panel())
    det = await make_driver(page)._scrape_agents_detailed(
        page, expected_chat_id=CHAT_ID)
    check("no panel -> panel_not_found", det["capture_reason"],
          "panel_not_found")
    check("no panel -> no agents", det["agents"], [])

    page = CapturePage(no_panel(ready="loading", mounted=False))
    det = await make_driver(page)._scrape_agents_detailed(
        page, expected_chat_id=CHAT_ID)
    check("loading page -> page_loading", det["capture_reason"],
          "page_loading")

    page = CapturePage(no_panel(), body_text=WALL_TEXT)
    det = await make_driver(page)._scrape_agents_detailed(
        page, expected_chat_id=CHAT_ID)
    check("wall page -> region_restricted", det["capture_reason"],
          "region_restricted")

    page = CapturePage(panel_data([]), closed=True)
    det = await make_driver(page)._scrape_agents_detailed(
        page, expected_chat_id=CHAT_ID)
    check("closed page -> browser_down", det["capture_reason"],
          "browser_down")

    page = CapturePage(panel_data([]),
                       url="https://gemini.google.com/app/"
                           "000000000000")
    det = await make_driver(page)._scrape_agents_detailed(
        page, expected_chat_id=CHAT_ID)
    check("wrong chat -> chat_unverified", det["capture_reason"],
          "chat_unverified")

    # driver_busy: another task holds the operation lock.
    drv = make_driver(CapturePage(panel_data([PANEL_RUNNING])))
    page = CapturePage(panel_data([PANEL_RUNNING]))
    holder_started = asyncio.Event()

    async def hold():
        async with drv.hold_operation_lock():
            holder_started.set()
            await asyncio.sleep(0.3)

    task = asyncio.create_task(hold())
    await holder_started.wait()
    det = await drv._scrape_agents_detailed(
        page, expected_chat_id=CHAT_ID)
    check("lock held elsewhere -> driver_busy",
          det["capture_reason"], "driver_busy")
    await task
    # ...but a capture INSIDE the holder's own call chain (the
    # watcher's state pass shape) proceeds.
    async with drv.hold_operation_lock():
        det = await drv._scrape_agents_detailed(
            page, expected_chat_id=CHAT_ID)
    check("own lock -> capture proceeds", det["capture_reason"],
          "ok")
    print("ok: capture reasons")


# ---------------------------------------------------------------------------
# get_state integration: cases (a), (b), (b2), (c) + settle retry
# ---------------------------------------------------------------------------

class StatePage(CapturePage):
    def __init__(self, agents_data, replies, body_text=""):
        super().__init__(agents_data, body_text=body_text)
        self._replies = replies

    async def evaluate(self, js, arg=None):
        if js is gemini_driver._RESPONSES_JS:
            return self._replies
        return await super().evaluate(js, arg)


KEYWORD_REPORT = (
    "作業報告: 10武器を検証しました。実行中のタスクはありません。"
    "テスト失敗1件を差し戻し、すべて完了しました。")


async def state_checks():
    # (a) real panel: one running + one errored agent, parent
    # finished (no Stop button) -> task generating, exactly 2.
    page = StatePage(panel_data([PANEL_RUNNING, PANEL_ERROR]),
                     ["the parent reply"])
    state = await make_driver(page).get_state(CHAT_ID)
    check("(a) agents detected", len(state["agents"]), 2)
    check("(a) agent statuses",
          [a["status"] for a in state["agents"]],
          ["running", "error"])
    check("(a) task_state generating", state["task_state"],
          "generating")
    check("(a) capture ok", state["capture_reason"], "ok")
    check("(a) panel_found", state["panel_found"], True)

    # (b) finished Task chat: transcript full of status
    # keywords, panel not rendered -> ZERO agents, finished.
    page = StatePage(no_panel(), [KEYWORD_REPORT])
    state = await make_driver(page).get_state(CHAT_ID)
    check("(b) zero agents", state["agents"], [])
    check("(b) state finished", state["state"], "finished")
    check("(b) capture panel_not_found",
          state["capture_reason"], "panel_not_found")
    check("(b) reply kept", state["response_count"], 1)

    # (b2) finished Task chat WITH a rendered panel of done
    # agents -> the panel's agents, still finished.
    page = StatePage(panel_data([PANEL_DONE, PANEL_DONE_2]),
                     [KEYWORD_REPORT])
    state = await make_driver(page).get_state(CHAT_ID)
    check("(b2) panel agents kept", len(state["agents"]), 2)
    check("(b2) state finished", state["state"], "finished")

    # (c) plain chat, keyword-laden replies -> zero agents,
    # finished (same shape as (b) by construction; asserted
    # separately because the operator hit it on plain chats).
    page = StatePage(no_panel(),
                     ["テスト失敗1件がありました",
                      "前の作業は実行中ではなく完了しています"])
    state = await make_driver(page).get_state(CHAT_ID)
    check("(c) zero agents", state["agents"], [])
    check("(c) state finished", state["state"], "finished")
    check("(c) replies counted", state["response_count"], 2)

    # Settle retry: first capture says page_loading, second
    # finds the panel -> the second capture wins.
    calls = {"n": 0}

    def flaky(call_no):
        calls["n"] += 1
        if call_no == 1:
            return no_panel(ready="loading", mounted=False)
        return panel_data([PANEL_RUNNING])

    old_wait = gemini_driver.STATE_SETTLE_WAIT
    gemini_driver.STATE_SETTLE_WAIT = 0
    try:
        page = StatePage(flaky, ["a reply"])
        state = await make_driver(page).get_state(CHAT_ID)
    finally:
        gemini_driver.STATE_SETTLE_WAIT = old_wait
    check("settle retry: captures ran twice", calls["n"], 2)
    check("settle retry: panel found", state["panel_found"], True)
    check("settle retry: capture ok", state["capture_reason"],
          "ok")
    check("settle retry: agent running -> generating",
          state["task_state"], "generating")
    print("ok: get_state structural cases")


# ---------------------------------------------------------------------------
# Node DOM fixtures: the real JS against a minimal DOM shim
# ---------------------------------------------------------------------------

NODE_HARNESS = r"""
'use strict';
// Minimal DOM shim: just the surface _AGENTS_JS / _RESPONSES_JS
// use (querySelectorAll with simple selectors, contains,
// innerText, getAttribute, visibility via rect/computed style).
class El {
  constructor(tag, attrs, children, text) {
    this.tagName = (tag || 'div').toUpperCase();
    this.attrs = attrs || {};
    this.children = children || [];
    this.ownText = text || '';
    for (const c of this.children) c.parent = this;
  }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name)
      ? this.attrs[name] : null;
  }
  get innerText() {
    const parts = [];
    if (this.ownText) parts.push(this.ownText);
    for (const c of this.children) {
      const t = c.innerText;
      if (t) parts.push(t);
    }
    return parts.join('\n');
  }
  contains(other) {
    let n = other;
    while (n) { if (n === this) return true; n = n.parent; }
    return false;
  }
  getBoundingClientRect() { return {width: 10, height: 10}; }
  descendants() {
    const out = [];
    const walk = (el) => {
      for (const c of el.children) { out.push(c); walk(c); }
    };
    walk(this);
    return out;
  }
  querySelectorAll(selector) {
    const simples = selector.split(',').map(s => s.trim())
      .filter(Boolean);
    return this.descendants().filter(
      el => simples.some(s => matchSimple(el, s)));
  }
}
function matchSimple(el, simple) {
  const m = simple.match(/^([a-zA-Z][a-zA-Z0-9-]*)?(.*)$/);
  if (m[1] && el.tagName !== m[1].toUpperCase()) return false;
  const rest = m[2] || '';
  const tokenRe = /\.([a-zA-Z0-9_-]+)|\[([a-zA-Z0-9_-]+)(?:(\*?=)"([^"]*)")?\]/g;
  let t;
  while ((t = tokenRe.exec(rest)) !== null) {
    if (t[1] !== undefined) {
      const classes = (el.getAttribute('class') || '').split(/\s+/);
      if (!classes.includes(t[1])) return false;
    } else {
      const val = el.getAttribute(t[2]);
      if (val === null) return false;
      if (t[3] === '*=' && !String(val).includes(t[4])) return false;
      if (t[3] === '=' && String(val) !== t[4]) return false;
    }
  }
  return true;
}
global.window = global;
global.getComputedStyle = () => ({display: 'block',
                                  visibility: 'visible'});
const el = (tag, attrs, children, text) =>
  new El(tag, attrs, children, text);

function buildAgentsA() {
  const step1 = el('div', {'data-test-id': 'task-step-1',
                           'data-status': 'running'}, [
    el('span', {'class': 'step-title'}, [], 'Researcher'),
    el('mat-progress-spinner', {}, []),
  ]);
  const step2 = el('div', {'data-test-id': 'task-step-2'}, [
    el('span', {'class': 'step-title'}, [], 'Coder'),
    el('span', {'class': 'step-status'}, [], 'Error'),
  ]);
  const panel = el('div', {'data-test-id': 'agent-panel'},
                   [step1, step2]);
  const convo = el('conversation-container', {}, [
    el('model-response', {}, [
      el('message-content', {}, [], 'テスト失敗1件がありました'),
    ]),
  ]);
  const body = el('body', {}, [el('main', {}, [convo, panel])]);
  return {body, readyState: 'complete'};
}
function buildAgentsBC() {
  const convo = el('conversation-container', {}, [
    el('model-response', {}, [
      el('message-content', {}, [],
         '作業報告: 実行中のタスクはありません。'
         + 'テスト失敗1件を差し戻し、完了しました。'),
    ]),
  ]);
  const body = el('body', {}, [el('main', {}, [convo])]);
  return {body, readyState: 'complete'};
}
function buildRepliesD() {
  const region = el('div', {'data-test-id': 'task-response'}, [
    el('div', {'class': 'response-text'}, [], '最終報告の本文です'),
    el('div', {'class': 'response-text'}, [], '補足の回答です'),
  ]);
  const body = el('body', {}, [el('main', {}, [region])]);
  return {body, readyState: 'complete'};
}
function buildRepliesStandard() {
  const convo = el('conversation-container', {}, [
    el('model-response', {}, [
      el('message-content', {}, [], '通常の回答です'),
    ]),
    el('response-container', {}, [
      el('div', {}, [], 'コンテナだけの回答です'),
    ]),
  ]);
  const body = el('body', {}, [el('main', {}, [convo])]);
  return {body, readyState: 'complete'};
}
const builders = {agents_a: buildAgentsA, agents_bc: buildAgentsBC,
                  replies_d: buildRepliesD,
                  replies_standard: buildRepliesStandard};
const scenario = process.argv[2];
const built = builders[scenario]();
global.document = {
  readyState: built.readyState,
  body: built.body,
  querySelectorAll: (sel) => built.body.querySelectorAll(sel),
};
const AGENTS_JS = eval(process.env.AGENTS_JS_SRC);
const RESPONSES_JS = eval(process.env.RESPONSES_JS_SRC);
const agentsCfg = JSON.parse(process.env.AGENTS_CFG);
const responsesCfg = JSON.parse(process.env.RESPONSES_CFG);
const out = {};
if (scenario.startsWith('agents')) out.agents = AGENTS_JS(agentsCfg);
if (scenario.startsWith('replies'))
  out.replies = RESPONSES_JS(responsesCfg);
console.log(JSON.stringify(out));
"""


def run_node(scenario):
    env = dict(os.environ)
    env["AGENTS_JS_SRC"] = gemini_driver._AGENTS_JS
    env["RESPONSES_JS_SRC"] = gemini_driver._RESPONSES_JS
    env["AGENTS_CFG"] = json.dumps(gemini_driver._AGENTS_CFG)
    env["RESPONSES_CFG"] = json.dumps(gemini_driver._RESPONSES_CFG)
    harness = os.path.join(_TMP, "harness.js")
    with open(harness, "w", encoding="utf-8") as fh:
        fh.write(NODE_HARNESS)
    proc = subprocess.run(["node", harness, scenario],
                          capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise AssertionError(
            f"node {scenario} failed: {proc.stderr[:400]}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def node_checks():
    node = shutil.which("node")
    if not node:
        print("skip: node not available for DOM fixtures")
        return
    # (a) at the DOM level: panel found, exactly the 2 steps,
    # structural evidence carried; the transcript's
    # 「テスト失敗1件」 reply is NOT an entry.
    out = run_node("agents_a")["agents"]
    check("node (a) panel_found", out["panel_found"], True)
    check("node (a) entry count", len(out["entries"]), 2)
    e1, e2 = out["entries"]
    check("node (a) running attr", e1["status_attr"], "running")
    check("node (a) spinner seen", e1["spinner"], True)
    check("node (a) error label", e2["status_text"], "Error")
    entries = GeminiDriver._agent_entries_from_candidates(
        out["entries"])
    check("node (a) mapped statuses",
          [e["status"] for e in entries], ["running", "error"])

    # (b)/(c) at the DOM level: keyword transcript, no panel.
    out = run_node("agents_bc")["agents"]
    check("node (b) panel_found", out["panel_found"], False)
    check("node (b) zero entries", out["entries"], [])
    check("node (b) app mounted", out["app_mounted"], True)

    # (d) replies nested under the task region.
    out = run_node("replies_d")["replies"]
    check("node (d) task-region replies", out,
          ["最終報告の本文です", "補足の回答です"])

    # Standard structures: nested model-response counted once;
    # a bare response-container read as the reply.
    out = run_node("replies_standard")["replies"]
    check("node standard replies", out,
          ["通常の回答です", "コンテナだけの回答です"])
    print("ok: node DOM fixtures")


def main():
    status_checks()
    asyncio.run(capture_reason_checks())
    asyncio.run(state_checks())
    node_checks()
    print("all structural-extraction checks passed")


if __name__ == "__main__":
    main()
