"""Checks for the auto-approve mechanism (AUTO_APPROVE).

Unit-level, from fixtures — no real browser:
  - GeminiDriver._classify_dialog: a Gemini command-approval card
    approves (JP + EN); a password/OTP page blocks; a payment
    confirmation blocks (and beats an approvable dialog); a
    Google consent page / in-app consent card blocks; a
    destructive dialog blocks; a bare "Continue" with no dialog
    container is "none"; a container without a request cue is
    "none"; "許可しない" never matches the approve list
  - the ACTION WHITELIST layer: _match_actions extracts JP/EN
    action words in appearance order with EN word boundaries
    (no "test" in "latest", no "PR" in "practical"); a dialog
    describing a specific action with a whitelisted action
    approves and records matched_actions; a specific action with
    zero hits is blocked as "action_not_whitelisted"; generic
    asks need no action word; exclusions still override
  - the conditional 送信/send entry: counts only with a context
    word (チャット/指示/プロンプト, chat/instruction/prompt) in
    the same text, recorded as "送信+プロンプト" / "send+prompt";
    sending mail or an invoice stays unlisted -> pending
  - parse_auto_approve: default on, explicit off values off
  - ApprovalsLog: record/list round-trip (newest first, account
    and chat filters, dialog truncation, entry bound) and
    corruption tolerance (garbage / wrong shape -> empty, and
    recording still works afterwards)
  - get_state plumbing with stub pages: an approvable dialog is
    clicked once, reported in auto_approved, written to the log,
    and drained (the next get_state reports []); chained dialogs
    are both clicked; AUTO_APPROVE off surfaces pending_dialog
    and clicks nothing; a blocked dialog surfaces pending_dialog
    and clicks nothing
  - the model guard: a picker label flipped to Hydrogen is
    switched back to Neon before the click, or the click is
    deferred as pending "model_not_neon" when the picker cannot
    be operated; an unreadable label does not block; the guard
    can be disabled
  - TestClient smoke: gemini_get_approvals serves the on-disk
    log through MCP

Run with the venv python (fastmcp + playwright + httpx):
    python3 tests/test_auto_approve.py
Exits non-zero on the first failed check.
"""

import asyncio
import json
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-aa-")
os.environ["MCP_TOKEN"] = "auto-approve-test-token"
os.environ["UPLOAD_DIR"] = os.path.join(_TMP, "files")
os.environ["JOBS_FILE"] = os.path.join(_TMP, "jobs.json")
os.environ["APPROVALS_FILE"] = os.path.join(_TMP, "approvals.json")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from approvals_log import ApprovalsLog  # noqa: E402
from gemini_driver import (  # noqa: E402
    SEL_STOP_BUTTON,
    GeminiDriver,
    parse_auto_approve,
    parse_auto_approve_model,
)
import gemini_driver  # noqa: E402


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


# -- classifier fixtures ----------------------------------------------------

APP_URL = "https://gemini.google.com/app/abc123def456"

APPROVE_CARD = (
    "次のファイル操作を実行しますか？ src/main.py を作成します。"
    "許可しますか？",
    ["許可する", "キャンセル"])
PAYMENT_CARD = (
    "Confirm your purchase — pay $5 now?",
    ["Continue", "Cancel"])


def facts(containers=(), url=APP_URL, password=False, otp=False):
    return {"url": url, "has_password_input": password,
            "has_otp_input": otp,
            "containers": [
                {"text": text,
                 "buttons": [{"text": b} for b in buttons]}
                for text, buttons in containers]}


def classifier_checks():
    classify = GeminiDriver._classify_dialog

    got = classify(facts([APPROVE_CARD]))
    check("JP approval card approves", got["decision"], "approve")
    check("JP approval button", got["button_text"], "許可する")
    check("JP approval indices",
          (got["container_index"], got["button_index"]), (0, 0))

    got = classify(facts([(
        "Gemini wants to run a command. Allow it to continue?",
        ["Allow", "Deny"])]))
    check("EN approval card approves", got["decision"], "approve")
    check("EN approval button", got["button_text"], "Allow")

    got = classify(facts([APPROVE_CARD], password=True))
    check("password input blocks", got["decision"], "blocked")
    check("password reason", got["reason"], "credential_input")
    got = classify(facts([APPROVE_CARD], otp=True))
    check("OTP input blocks", got["reason"], "credential_input")

    got = classify(facts([PAYMENT_CARD]))
    check("payment blocks", got["decision"], "blocked")
    check("payment reason", got["reason"], "payment")
    got = classify(facts([(
        "このアイテムを購入しますか？支払い方法を確認してください。",
        ["購入する", "キャンセル"])]))
    check("JP payment blocks", got["reason"], "payment")
    # A blocked container anywhere beats an approvable one.
    got = classify(facts([APPROVE_CARD, PAYMENT_CARD]))
    check("blocked beats approvable", got["decision"], "blocked")
    check("blocked beats approvable: reason", got["reason"],
          "payment")

    got = classify(facts(
        [], url="https://accounts.google.com/signin/oauth/consent"))
    check("consent page blocks", got["decision"], "blocked")
    check("consent page reason", got["reason"], "auth_page")
    got = classify(facts([(
        "Grant Gemini access to your Google Account? "
        "It will be able to read your files.", ["Allow"])]))
    check("in-app consent blocks", got["reason"], "account_consent")

    got = classify(facts([(
        "アカウントを削除しますか？この操作は取り消せません。",
        ["はい", "キャンセル"])]))
    check("destructive blocks", got["decision"], "blocked")
    check("destructive reason", got["reason"], "destructive")

    check("no containers -> none",
          classify(facts([]))["decision"], "none")
    check("no facts -> none",
          classify(None)["decision"], "none")
    check("empty facts -> none",
          classify({})["decision"], "none")
    got = classify(facts([("テーマカラー", ["実行"])]))
    check("container without a request cue -> none",
          got["decision"], "none")
    got = classify(facts([("実行しますか？", ["キャンセル"])]))
    check("cue but no approve button -> none",
          got["decision"], "none")
    got = classify(facts([(
        "このコマンドの実行を許可しますか？",
        ["許可しない", "キャンセル"])]))
    check("許可しない never matches", got["decision"], "none")


def disabled_checks():
    # Field report 2026-12-09: Gemini leaves a RESOLVED approval
    # card in the DOM with both buttons disabled (greyed out,
    # scrolled above the live region). The scan must not surface
    # it as pending, must not click it, and must not let it block
    # or shadow a live dialog behind it.
    classify = GeminiDriver._classify_dialog

    def dfacts(text, buttons):
        return {"url": APP_URL, "has_password_input": False,
                "has_otp_input": False,
                "containers": [{"text": text, "buttons": [
                    {"text": t, "disabled": d} for t, d in buttons]}]}

    card_text = APPROVE_CARD[0]
    got = classify(dfacts(
        card_text, [("許可する", True), ("許可しない", True)]))
    check("resolved card (all disabled) -> none",
          got["decision"], "none")

    got = classify(dfacts(
        card_text, [("許可する", True), ("許可しない", False)]))
    check("approve button disabled -> none", got["decision"], "none")

    got = classify(dfacts(
        card_text, [("許可する", False), ("許可しない", True)]))
    check("approve enabled, deny disabled -> approve",
          got["decision"], "approve")
    check("approve enabled: button", got["button_text"], "許可する")
    check("approve enabled: indices",
          (got["container_index"], got["button_index"]), (0, 0))

    resolved = dfacts(
        card_text, [("許可する", True), ("許可しない", True)])
    live = facts([APPROVE_CARD])
    got = classify({**resolved, "containers":
                    resolved["containers"] + live["containers"]})
    check("resolved card does not shadow live card",
          got["decision"], "approve")
    check("live card index after resolved",
          got["container_index"], 1)

    resolved_pay = dfacts(
        PAYMENT_CARD[0], [("支払う", True), ("キャンセル", True)])
    got = classify({**resolved_pay, "containers":
                    resolved_pay["containers"] + live["containers"]})
    check("resolved payment card does not block",
          got["decision"], "approve")


def payment_amount_checks():
    # Field report 2026-12-09 (late evening): four live command
    # approvals for `gh api graphql` PR-review work sat pending
    # for 30-45 min, hard-blocked as "payment" — because a bare
    # "$" was a payment substring marker and GraphQL variables
    # ($threadId, $body, $id) are full of them. A currency
    # symbol is payment wording only as an amount ($5, ¥500).
    classify = GeminiDriver._classify_dialog
    reason = GeminiDriver._hard_exclusion_reason

    check("bare $ in GraphQL vars is not payment",
          reason("mutation($threadId: ID!, $body: String!)"), None)
    check("bare $ in shell expansion is not payment",
          reason("echo $HOME && ls $tmp"), None)
    check("$ amount is payment", reason("pay $5"), "payment")
    check("yen amount is payment", reason("合計 ¥500 です"),
          "payment")
    check("dollar without digits is not payment",
          reason("the $ sign itself"), None)

    got = classify(facts([(
        "コマンド実行を許可しますか？ レビュースレッドに返信し"
        "Resolveを実行した gh api graphql -f query="
        "'mutation($threadId: ID!, $body: String!)'",
        ["許可する", "許可しない"])]))
    check("GraphQL review command approves",
          got["decision"], "approve")

    got = classify(facts([PAYMENT_CARD]))
    check("$5 purchase still blocks", got["decision"], "blocked")
    check("$5 purchase reason", got["reason"], "payment")


def whitelist_checks():
    classify = GeminiDriver._classify_dialog
    match = GeminiDriver._match_actions

    # -- matched-action extraction -------------------------------------
    check("match git push + 実行",
          match("git push を実行しますか？"), ["push", "実行"])
    check("match JP review/analyze in appearance order",
          match("コードをレビューして問題を分析しますか？"),
          ["レビュー", "分析"])
    check("match EN run",
          match("Gemini wants to run a command. "
                "Allow it to continue?"), ["run"])
    check("match PR/CI canonical, appearance order",
          match("Approve the PR and run CI?"), ["PR", "run", "CI"])
    check("no 'test' inside 'latest'",
          match("Open the latest report?"), [])
    check("no 'read' inside 'already'", match("already"), [])
    check("no 'get' inside 'target'", match("target"), [])
    check("no 'PR' inside 'practical'", match("practical"), [])
    check("word-boundary hits still land",
          match("run the test suite"), ["run", "test"])

    # -- the whitelist gate ----------------------------------------------
    got = classify(facts([(
        "リモートの main ブランチに git push を実行しますか？",
        ["許可する", "キャンセル"])]))
    check("whitelisted action approves", got["decision"], "approve")
    check("whitelisted matched_actions",
          got["matched_actions"], ["ブランチ", "push", "実行"])

    got = classify(facts([(
        "Send the report to the team?", ["Allow", "Deny"])]))
    check("unlisted action does not approve",
          got["decision"], "blocked")
    check("unlisted action reason", got["reason"],
          "action_not_whitelisted")
    check("unlisted action surfaces the button",
          got["button_text"], "Allow")

    got = classify(facts([(
        "Open the latest report?", ["Continue", "Cancel"])]))
    check("'latest' is not a whitelist hit -> pending",
          got["reason"], "action_not_whitelisted")
    got = classify(facts([(
        "This approach is practical?", ["Continue", "Cancel"])]))
    check("'practical' is not a PR hit -> pending",
          got["reason"], "action_not_whitelisted")

    # Generic asks describe no specific action: no whitelist word
    # is required, and matched_actions is empty.
    got = classify(facts([("許可しますか？", ["許可する"])]))
    check("generic JP ask approves", got["decision"], "approve")
    check("generic JP ask matched nothing",
          got["matched_actions"], [])
    got = classify(facts([(
        "Do you want to continue?", ["Continue", "Cancel"])]))
    check("generic EN ask approves", got["decision"], "approve")
    check("generic EN ask matched nothing",
          got["matched_actions"], [])

    # Exclusions still override the whitelist layer entirely.
    got = classify(facts([(
        "ファイルを削除しますか？", ["はい", "キャンセル"])]))
    check("delete dialog blocked by exclusion, not whitelist",
          got["reason"], "destructive")
    got = classify(facts([PAYMENT_CARD]))
    check("payment still blocked as payment",
          got["reason"], "payment")


def send_checks():
    classify = GeminiDriver._classify_dialog
    match = GeminiDriver._match_actions

    # -- conditional 送信 / send ------------------------------------------
    check("send needs context: mail matches nothing",
          match("メールを送信しますか"), [])
    check("send + prompt JP",
          match("プロンプトを送信しますか"), ["送信+プロンプト"])
    check("send + first context by position",
          match("チャットで指示を送信しますか"), ["送信+チャット"])
    check("send + prompt EN",
          match("Send this prompt?"), ["send+prompt"])
    check("send without context EN matches nothing",
          match("Send the invoice to the client?"), [])

    got = classify(facts([(
        "プロンプトを送信しますか？", ["許可する", "キャンセル"])]))
    check("prompt send approves", got["decision"], "approve")
    check("prompt send matched_actions",
          got["matched_actions"], ["送信+プロンプト"])

    got = classify(facts([(
        "メールを送信しますか？", ["許可する", "キャンセル"])]))
    check("mail send does not approve", got["decision"], "blocked")
    check("mail send reason", got["reason"],
          "action_not_whitelisted")

    got = classify(facts([(
        "Send the invoice to the client?", ["Allow", "Deny"])]))
    check("invoice send does not approve",
          got["reason"], "action_not_whitelisted")
    got = classify(facts([(
        "Send this prompt?", ["Allow", "Deny"])]))
    check("EN prompt send approves", got["decision"], "approve")
    check("EN prompt send matched_actions",
          got["matched_actions"], ["send+prompt"])


def parse_checks():
    check("AUTO_APPROVE unset -> on", parse_auto_approve(None), True)
    check("AUTO_APPROVE '1' -> on", parse_auto_approve("1"), True)
    check("AUTO_APPROVE 'true' -> on", parse_auto_approve("true"),
          True)
    check("AUTO_APPROVE junk -> on", parse_auto_approve("junk"),
          True)
    check("AUTO_APPROVE '0' -> off", parse_auto_approve("0"), False)
    check("AUTO_APPROVE 'false' -> off",
          parse_auto_approve("false"), False)
    check("AUTO_APPROVE 'No' -> off", parse_auto_approve("No"),
          False)
    check("AUTO_APPROVE ' off ' -> off",
          parse_auto_approve(" off "), False)


# -- approvals log ------------------------------------------------------------

def log_checks():
    path = os.path.join(_TMP, "log-checks.json")
    log = ApprovalsLog(path)
    check("empty log lists nothing", log.list_entries(), [])

    first = log.record("default", "chat111", "許可する", "許可しますか？")
    check("record returns the entry",
          (first["account"], first["chat_id"], first["button_text"]),
          ("default", "chat111", "許可する"))
    check("record carries a timestamp", first["at"] > 0, True)
    log.record("work", "chat222", "Allow", "Allow it?")
    log.record("default", "chat333", "実行", "実行しますか？")

    entries = log.list_entries()
    check("list is newest first",
          [e["chat_id"] for e in entries],
          ["chat333", "chat222", "chat111"])
    check("account filter",
          [e["chat_id"] for e in log.list_entries("default")],
          ["chat333", "chat111"])
    check("chat filter",
          [e["chat_id"] for e in
           log.list_entries(chat_id="chat222")], ["chat222"])
    check("account+chat filter",
          log.list_entries("work", "chat111"), [])

    log.record("default", "chat444", "はい", "x" * 400)
    stored = log.list_entries("default", "chat444")[0]
    check("dialog text truncated to 300",
          len(stored["dialog_text"]), 300)
    check("record without actions stores an empty list",
          stored["matched_actions"], [])
    log.record("default", "chat445", "許可する", "pushしますか？",
               matched_actions=["push", "実行"])
    stored = log.list_entries("default", "chat445")[0]
    check("matched_actions round-trips",
          stored["matched_actions"], ["push", "実行"])

    # Corruption tolerance: garbage and wrong shape both read as
    # empty, and recording afterwards works (overwrites the junk).
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("this is not json {{{")
    check("garbage file reads empty", log.list_entries(), [])
    log.record("default", "chat555", "許可", "許可しますか？")
    check("record after garbage works",
          [e["chat_id"] for e in log.list_entries()], ["chat555"])
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"entries": "not-a-list"}, fh)
    check("wrong shape reads empty", log.list_entries(), [])

    # Bound: the log keeps only the newest MAX_ENTRIES entries.
    import approvals_log
    bound_path = os.path.join(_TMP, "log-bound.json")
    bound = ApprovalsLog(bound_path)
    total = approvals_log.MAX_ENTRIES + 5
    for i in range(total):
        bound.record("default", f"chat{i:04d}", "許可する", "…")
    kept = bound.list_entries(limit=0)
    check("log bounded to MAX_ENTRIES", len(kept),
          approvals_log.MAX_ENTRIES)
    check("oldest entries dropped", kept[-1]["chat_id"],
          "chat0005")


# -- get_state plumbing with stub pages ---------------------------------------

class FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    @property
    def first(self):
        return self

    async def count(self):
        if self.selector == SEL_STOP_BUTTON:
            return 1 if self.page.generating else 0
        if self.selector.startswith("[data-gemini-approve-btn"):
            return 1
        return 0

    async def click(self, timeout=None):
        self.page.clicks.append(self.selector)


class FakePage:
    """Just enough Page for get_state + the approval scan:
    evaluate() dispatches on the JS constant's identity and serves
    scripted dialog facts; locator() serves the stop button and
    the tagged approval buttons. model_label is what the closed
    model picker shows (None = no label on the page)."""

    def __init__(self, facts_queue=(), generating=False,
                 model_label="Neon"):
        self.url = APP_URL
        self._facts = list(facts_queue)
        self.generating = generating
        self.clicks = []
        self.model_label = model_label

    async def evaluate(self, js, arg=None):
        if js is gemini_driver._DIALOGS_JS:
            if self._facts:
                return self._facts.pop(0)
            return {"has_password_input": False,
                    "has_otp_input": False, "containers": []}
        if js is gemini_driver._RESPONSES_JS:
            return ["返信テキスト"]
        if js is gemini_driver._MODEL_PICKER_TEXT_JS:
            if self.model_label is None:
                return []
            return [{"text": self.model_label, "clickable": True,
                     "top": 900}]
        raise AssertionError(f"unexpected evaluate: {js!r}")

    def locator(self, selector):
        return FakeLocator(self, selector)


def make_driver(page, log, auto_approve=True,
                auto_approve_model=None):
    driver = GeminiDriver(profile_dir=os.path.join(_TMP, "drv"),
                          auto_approve=auto_approve,
                          auto_approve_model=auto_approve_model,
                          approvals_log=log)
    driver.account_label = "default"

    async def fake_page_for(chat_id):
        return page

    driver._page_for = fake_page_for
    return driver


async def plumbing_checks():
    log_path = os.path.join(_TMP, "plumbing.json")

    # Approvable dialog: clicked once, reported, logged, drained.
    log = ApprovalsLog(log_path)
    page = FakePage([facts([APPROVE_CARD]), facts([])])
    driver = make_driver(page, log)
    state = await driver.get_state("abc123def456")
    check("approval is nonterminal", state["state"], "generating")
    check("one click landed", page.clicks,
          ['[data-gemini-approve-btn="0:0"]'])
    check("auto_approved reported", len(state["auto_approved"]), 1)
    check("auto_approved button",
          state["auto_approved"][0]["button_text"], "許可する")
    check("auto_approved matched_actions",
          state["auto_approved"][0]["matched_actions"],
          ["実行", "作成"])
    check("no pending dialog", "pending_dialog" in state, False)
    check("click written to the log",
          [e["chat_id"] for e in log.list_entries()],
          ["abc123def456"])
    check("log entry carries matched_actions",
          log.list_entries()[0]["matched_actions"], ["実行", "作成"])
    state2 = await driver.get_state("abc123def456")
    check("second get_state drains to empty",
          state2["auto_approved"], [])
    check("no second click", len(page.clicks), 1)

    # Chained dialogs: both clicked within one get_state.
    page = FakePage([facts([APPROVE_CARD]), facts([APPROVE_CARD]),
                     facts([])])
    driver = make_driver(page, log)
    state = await driver.get_state("abc123def456")
    check("chained dialogs both clicked", len(page.clicks), 2)
    check("chained auto_approved", len(state["auto_approved"]), 2)

    # AUTO_APPROVE off: detected + surfaced, never clicked.
    page = FakePage([facts([APPROVE_CARD])])
    driver = make_driver(page, log, auto_approve=False)
    state = await driver.get_state("abc123def456")
    check("disabled: no click", page.clicks, [])
    check("disabled: nothing approved", state["auto_approved"], [])
    check("disabled: pending reason",
          state["pending_dialog"]["reason"], "auto_approve_disabled")
    check("disabled: pending button",
          state["pending_dialog"]["button_text"], "許可する")

    # Blocked dialog: surfaced, never clicked, never logged.
    before = len(log.list_entries(limit=0))
    page = FakePage([facts([PAYMENT_CARD])])
    driver = make_driver(page, log)
    state = await driver.get_state("abc123def456")
    check("blocked: no click", page.clicks, [])
    check("blocked: pending reason",
          state["pending_dialog"]["reason"], "payment")
    check("blocked: nothing new in the log",
          len(log.list_entries(limit=0)), before)

    # Not-whitelisted action: surfaced as pending, never clicked.
    page = FakePage([facts([(
        "メールを送信しますか？", ["許可する", "キャンセル"])])])
    driver = make_driver(page, log)
    state = await driver.get_state("abc123def456")
    check("not whitelisted: no click", page.clicks, [])
    check("not whitelisted: nothing approved",
          state["auto_approved"], [])
    check("not whitelisted: pending reason",
          state["pending_dialog"]["reason"],
          "action_not_whitelisted")
    check("not whitelisted: nothing new in the log",
          len(log.list_entries(limit=0)), before)


async def model_guard_checks():
    """The Neon -> Hydrogen label-flip guard (field report
    2026-12-10): approving while the picker shows Hydrogen
    locks the chat onto Hydrogen, so the pass switches back
    first or defers the click."""
    log = ApprovalsLog(os.path.join(_TMP, "model-guard.json"))

    check("guard model default", parse_auto_approve_model(None),
          "Neon")
    check("guard model empty off", parse_auto_approve_model(""),
          "")
    check("guard model off", parse_auto_approve_model("off"), "")
    check("guard model explicit",
          parse_auto_approve_model("Hydrogen"), "Hydrogen")

    # Label flipped to Hydrogen; switching back works -> click.
    page = FakePage([facts([APPROVE_CARD]), facts([])],
                    model_label="Hydrogen")
    driver = make_driver(page, log)
    switched = []

    async def fixing_set_model(pg, model):
        switched.append(model)
        pg.model_label = model
        return {"model": model}

    driver.set_model = fixing_set_model
    state = await driver.get_state("abc123def456")
    check("flip: switch attempted", switched, ["Neon"])
    check("flip: click after switch", len(page.clicks), 1)
    check("flip: approved reported",
          len(state["auto_approved"]), 1)

    # Label flipped; picker inoperable -> no click, pending
    # carries the reason + observed label for the next poll.
    page = FakePage([facts([APPROVE_CARD])],
                    model_label="Hydrogen")
    driver = make_driver(page, log)

    async def stuck_set_model(pg, model):
        return {"model": None, "warning": "picker not found"}

    driver.set_model = stuck_set_model
    state = await driver.get_state("abc123def456")
    check("stuck flip: no click", page.clicks, [])
    check("stuck flip: nothing approved",
          state["auto_approved"], [])
    check("stuck flip: pending reason",
          state["pending_dialog"]["reason"], "model_not_neon")
    check("stuck flip: pending label",
          state["pending_dialog"]["model_label"], "Hydrogen")

    # Label unreadable: no evidence of a flip -> click as before.
    page = FakePage([facts([APPROVE_CARD]), facts([])],
                    model_label=None)
    driver = make_driver(page, log)
    state = await driver.get_state("abc123def456")
    check("unreadable label: click lands", len(page.clicks), 1)

    # Guard disabled: Hydrogen label does not block the click.
    page = FakePage([facts([APPROVE_CARD]), facts([])],
                    model_label="Hydrogen")
    driver = make_driver(page, log, auto_approve_model="")
    state = await driver.get_state("abc123def456")
    check("guard off: click lands", len(page.clicks), 1)


# -- TestClient smoke: gemini_get_approvals -----------------------------------

TOKEN = "auto-approve-smoke-token"
BASE_HEADERS = {"Accept": "application/json, text/event-stream",
                "Content-Type": "application/json"}
AUTH_HEADERS = {**BASE_HEADERS, "Authorization": f"Bearer {TOKEN}"}
INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-03-26",
                         "capabilities": {},
                         "clientInfo": {"name": "smoke", "version": "0"}}}


def _result_payload(response):
    ctype = response.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        for line in response.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:])
        raise AssertionError("SSE response carried no data line")
    return response.json()


def _tool_result(payload):
    result = payload["result"]
    if result.get("structuredContent"):
        return result["structuredContent"]
    for block in result.get("content", []):
        if block.get("type") == "text":
            return json.loads(block["text"])
    raise AssertionError(f"no usable tool result in {payload!r}")


def smoke_checks():
    # Seed the on-disk log the server will read (APPROVALS_FILE
    # was pointed at this path before server was imported).
    seed = ApprovalsLog(os.environ["APPROVALS_FILE"])
    seed.record("default", "chat111", "許可する", "許可しますか？")
    seed.record("work", "chat222", "Allow", "Allow it?")

    os.environ["MCP_TOKEN"] = TOKEN
    from starlette.testclient import TestClient

    import server

    app = server.build_app()
    with TestClient(app) as client:
        r = client.post("/mcp", json=INITIALIZE, headers=AUTH_HEADERS)
        check("smoke initialize status", r.status_code, 200)
        headers = {**AUTH_HEADERS,
                   "mcp-session-id": r.headers.get("mcp-session-id")}
        client.post("/mcp",
                    json={"jsonrpc": "2.0",
                          "method": "notifications/initialized"},
                    headers=headers)

        def call(name, arguments, req_id):
            resp = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": req_id,
                      "method": "tools/call",
                      "params": {"name": name, "arguments": arguments}},
                headers=headers)
            check(f"call {name} status", resp.status_code, 200)
            return _tool_result(_result_payload(resp))

        out = call("gemini_get_approvals", {}, 3)
        check("get_approvals count", out["count"], 2)
        check("get_approvals newest first",
              out["approvals"][0]["chat_id"], "chat222")
        out = call("gemini_get_approvals", {"account": "default"}, 4)
        check("get_approvals account filter",
              [e["chat_id"] for e in out["approvals"]], ["chat111"])
        out = call("gemini_get_approvals",
                   {"account": "default", "chat_id": "chat222"}, 5)
        check("get_approvals chat filter", out["count"], 0)

    print("all auto-approve smoke checks passed")


def main():
    classifier_checks()
    disabled_checks()
    payment_amount_checks()
    whitelist_checks()
    send_checks()
    parse_checks()
    log_checks()
    asyncio.run(plumbing_checks())
    asyncio.run(model_guard_checks())
    smoke_checks()
    print("all auto-approve checks passed")


if __name__ == "__main__":
    main()
