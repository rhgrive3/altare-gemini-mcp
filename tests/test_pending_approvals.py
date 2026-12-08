"""Checks for the human-in-the-loop approval path.

Unit-level, from fixtures — no real browser:
  - PendingApprovals store: observe creates a stable-id entry;
    re-observing the same dialog dedupes (last_seen / seen_count
    refresh, no second entry); text-less observations are not
    recorded; mark_gone_for_chat flips only that chat's entries;
    a gone entry observed again reopens as pending; set_status /
    get; list_pending filters (account, chat), pending-only, and
    carries age_seconds; persistence across a fresh instance;
    corruption tolerance; the entry bound evicts resolved
    entries before pending ones
  - ApprovalsLog actor: record(actor="manual", approval_id=...)
    round-trips; the default record is actor "auto" with no
    approval_id
  - _dialog_texts_match: exact, truncation/prefix, stub and
    different-text negatives
  - driver plumbing with stub pages: a state pass over a
    not-whitelisted dialog records ONE pending entry (reason +
    button labels); a later clean pass marks it gone; a payment
    dialog is recorded with reason "payment"
  - approve_pending_dialog: happy path clicks and logs a MANUAL
    approval carrying the approval_id; a payment dialog refuses
    as hard_excluded and clicks nothing; a password page refuses
    as hard_excluded (credential_input); a vanished dialog
    reports dialog_gone
  - TestClient smoke: gemini_get_pending_approvals serves the
    seeded store (with filters) and gemini_approve on an unknown
    id reports ApprovalNotFound, through MCP

Run with the venv python (fastmcp + playwright + httpx):
    python3 tests/test_pending_approvals.py
Exits non-zero on the first failed check.
"""

import asyncio
import json
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-pending-")
os.environ["MCP_TOKEN"] = "pending-test-token"
os.environ["UPLOAD_DIR"] = os.path.join(_TMP, "files")
os.environ["JOBS_FILE"] = os.path.join(_TMP, "jobs.json")
os.environ["APPROVALS_FILE"] = os.path.join(_TMP, "approvals.json")
os.environ["PENDING_FILE"] = os.path.join(_TMP, "pending.json")
os.environ["WATCH_FILE"] = os.path.join(_TMP, "watch.json")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from approvals_log import ApprovalsLog  # noqa: E402
import pending_approvals  # noqa: E402
from pending_approvals import PendingApprovals  # noqa: E402
from gemini_driver import SEL_STOP_BUTTON, GeminiDriver  # noqa: E402
import gemini_driver  # noqa: E402


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


APP_URL = "https://gemini.google.com/app/abc123def456"
MAIL_CARD = ("メールを送信しますか？", ["許可する", "キャンセル"])
PAYMENT_CARD = ("Confirm your purchase — pay $5 now?",
                ["Continue", "Cancel"])


def facts(containers=(), url=APP_URL, password=False, otp=False):
    return {"url": url, "has_password_input": password,
            "has_otp_input": otp,
            "containers": [
                {"text": text,
                 "buttons": [{"text": b} for b in buttons]}
                for text, buttons in containers]}


# -- pending store -------------------------------------------------------------

def store_checks():
    path = os.path.join(_TMP, "store.json")
    store = PendingApprovals(path)
    check("empty store lists nothing", store.list_pending(), [])

    first = store.observe("default", "chat111", "メールを送信しますか？",
                          button_labels=["許可する", "キャンセル"],
                          reason="action_not_whitelisted", now=1000.0)
    check("observe returns an entry", first["status"], "pending")
    check("entry fields",
          (first["account"], first["chat_id"], first["reason"]),
          ("default", "chat111", "action_not_whitelisted"))
    check("entry button labels", first["button_labels"],
          ["許可する", "キャンセル"])
    check("entry first/last seen",
          (first["first_seen"], first["last_seen"]), (1000.0, 1000.0))

    # Same dialog again: same id, no duplicate, last_seen moves.
    again = store.observe("default", "chat111", "メールを送信しますか？",
                          button_labels=["許可する", "キャンセル"],
                          reason="action_not_whitelisted", now=1040.0)
    check("dedupe: same id", again["id"], first["id"])
    check("dedupe: still one pending", len(store.list_pending()), 1)
    check("dedupe: first_seen kept", again["first_seen"], 1000.0)
    check("dedupe: last_seen refreshed", again["last_seen"], 1040.0)
    check("dedupe: seen_count", again["seen_count"], 2)

    # A different dialog / chat / account is a different entry.
    other = store.observe("default", "chat111", "ファイルを削除しますか？",
                          reason="destructive", now=1050.0)
    check("different dialog, different id",
          other["id"] != first["id"], True)
    store.observe("work", "chat111", "メールを送信しますか？",
                  reason="action_not_whitelisted", now=1060.0)
    check("three pendings", len(store.list_pending()), 3)
    check("stable id across instances",
          pending_approvals.pending_id_for(
              "default", "chat111", "メールを送信しますか？"),
          first["id"])

    # Text-less observations (page-level blocks) are not recorded.
    check("empty text not recorded",
          store.observe("default", "chat999", ""), None)
    check("none text not recorded",
          store.observe("default", "chat999", None), None)
    check("still three pendings", len(store.list_pending()), 3)

    # Filters + age.
    check("account filter",
          len(store.list_pending(account="work")), 1)
    check("chat filter",
          len(store.list_pending(chat_id="chat111")), 3)
    check("account+chat filter",
          len(store.list_pending("default", "chat111")), 2)
    aged = store.list_pending("work", now=2060.0)
    check("age_seconds", aged[0]["age_seconds"], 1000.0)

    # Gone-marking hits only the target chat's pendings.
    changed = store.mark_gone_for_chat("default", "chat111",
                                       now=3000.0)
    check("gone-marking count", changed, 2)
    check("gone entries leave the pending list",
          [e["account"] for e in store.list_pending()], ["work"])
    check("gone status recorded",
          store.get(first["id"])["status"], "gone")
    check("gone resolved_at",
          store.get(first["id"])["resolved_at"], 3000.0)

    # The same dialog seen again reopens as a fresh pending entry.
    reopened = store.observe("default", "chat111",
                             "メールを送信しますか？",
                             reason="action_not_whitelisted",
                             now=4000.0)
    check("reopen: same id", reopened["id"], first["id"])
    check("reopen: pending again", reopened["status"], "pending")
    check("reopen: fresh first_seen", reopened["first_seen"], 4000.0)
    check("reopen: seen_count reset", reopened["seen_count"], 1)

    # set_status / get round-trip.
    moved = store.set_status(first["id"], "approved", now=5000.0)
    check("set_status approved", moved["status"], "approved")
    check("approved leaves the pending list",
          [e["account"] for e in store.list_pending()], ["work"])
    check("unknown id set_status", store.set_status("nope", "gone"),
          None)
    check("unknown id get", store.get("nope"), None)

    # Persistence: a fresh instance over the same file sees it all.
    fresh = PendingApprovals(path)
    check("persistence: entries survive",
          len(fresh.list_all()), 3)
    check("persistence: statuses survive",
          fresh.get(first["id"])["status"], "approved")

    # Corruption tolerance: garbage reads empty, observe still works.
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("not json {{{")
    check("garbage file reads empty", fresh.list_pending(), [])
    fresh.observe("default", "chat777", "許可しますか？", now=6000.0)
    check("observe after garbage works",
          len(fresh.list_pending()), 1)

    # Bound: resolved entries are evicted before pending ones.
    bound_path = os.path.join(_TMP, "store-bound.json")
    bound = PendingApprovals(bound_path)
    old_max = pending_approvals.MAX_ENTRIES
    pending_approvals.MAX_ENTRIES = 5
    try:
        for i in range(4):
            entry = bound.observe("default", f"chat{i}",
                                  f"dialog {i}", now=100.0 + i)
            bound.set_status(entry["id"], "gone", now=200.0)
        for i in range(4, 7):
            bound.observe("default", f"chat{i}", f"dialog {i}",
                          now=100.0 + i)
        kept = bound.list_all()
        check("store bounded", len(kept), 5)
        check("bound keeps the pendings",
              sorted(e["status"] for e in kept),
              ["gone", "gone", "pending", "pending", "pending"])
    finally:
        pending_approvals.MAX_ENTRIES = old_max


# -- approvals log actor ---------------------------------------------------------

def actor_checks():
    path = os.path.join(_TMP, "actor.json")
    log = ApprovalsLog(path)
    auto = log.record("default", "chat1", "許可する", "許可しますか？")
    check("default actor is auto", auto["actor"], "auto")
    check("auto entry has no approval_id",
          "approval_id" in auto, False)
    manual = log.record("default", "chat1", "許可する",
                        "メールを送信しますか？", actor="manual",
                        approval_id="abc123")
    check("manual actor recorded", manual["actor"], "manual")
    check("manual approval_id recorded",
          manual["approval_id"], "abc123")
    entries = log.list_entries()
    check("manual entry lists with actor",
          entries[0]["actor"], "manual")
    check("manual entry lists approval_id",
          entries[0]["approval_id"], "abc123")


# -- dialog text matching --------------------------------------------------------

def match_checks():
    match = GeminiDriver._dialog_texts_match
    check("exact match", match("許可しますか？", "許可しますか？"), True)
    check("whitespace-normalised match",
          match("a  b\nc", "a b c"), True)
    long_text = "x" * 350 + " tail"
    check("recorded truncation is a prefix",
          match(long_text[:300], long_text), True)
    check("short stub does not prefix-match",
          match("許可", "許可しますか？これは別のダイアログです"), False)
    check("different texts do not match",
          match("メールを送信しますか？", "ファイルを削除しますか？"), False)
    check("empty never matches", match("", "許可しますか？"), False)
    check("none never matches", match(None, "許可しますか？"), False)


# -- driver plumbing with stub pages ----------------------------------------------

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
    """Just enough Page for get_state + the approval paths:
    evaluate() dispatches on the JS constant's identity and
    serves scripted dialog facts; locator() serves the stop
    button and the tagged approval buttons."""

    def __init__(self, facts_queue=(), generating=False):
        self.url = APP_URL
        self._facts = list(facts_queue)
        self.generating = generating
        self.clicks = []

    async def evaluate(self, js, arg=None):
        if js is gemini_driver._DIALOGS_JS:
            if self._facts:
                return self._facts.pop(0)
            return {"has_password_input": False,
                    "has_otp_input": False, "containers": []}
        if js is gemini_driver._RESPONSES_JS:
            return ["返信テキスト"]
        raise AssertionError(f"unexpected evaluate: {js!r}")

    def locator(self, selector):
        return FakeLocator(self, selector)


def make_driver(page, log, store, auto_approve=True):
    driver = GeminiDriver(profile_dir=os.path.join(_TMP, "drv"),
                          auto_approve=auto_approve,
                          approvals_log=log, pending_store=store)
    driver.account_label = "default"

    async def fake_page_for(chat_id):
        return page

    driver._page_for = fake_page_for
    return driver


async def plumbing_checks():
    store = PendingApprovals(os.path.join(_TMP, "plumbing.json"))
    log = ApprovalsLog(os.path.join(_TMP, "plumbing-log.json"))
    chat = "abc123def456"

    # A not-whitelisted dialog is recorded once, with reason +
    # button labels; re-observing it dedupes.
    page = FakePage([facts([MAIL_CARD]), facts([MAIL_CARD])])
    driver = make_driver(page, log, store)
    state = await driver.get_state(chat)
    check("pending surfaced", state["pending_dialog"]["reason"],
          "action_not_whitelisted")
    pendings = store.list_pending()
    check("one pending recorded", len(pendings), 1)
    entry = pendings[0]
    check("pending reason", entry["reason"],
          "action_not_whitelisted")
    check("pending button labels", entry["button_labels"],
          ["許可する", "キャンセル"])
    check("pending dialog text", entry["dialog_text"],
          "メールを送信しますか？")
    await driver.get_state(chat)
    check("re-observation dedupes", len(store.list_pending()), 1)
    check("re-observation bumps seen_count",
          store.list_pending()[0]["seen_count"], 2)

    # A later clean pass marks the entry gone.
    page = FakePage([facts([])])
    driver = make_driver(page, log, store)
    await driver.get_state(chat)
    check("clean pass empties the pending list",
          store.list_pending(), [])
    check("entry marked gone", store.get(entry["id"])["status"],
          "gone")

    # A payment dialog is recorded with its classifier reason.
    page = FakePage([facts([PAYMENT_CARD])])
    driver = make_driver(page, log, store)
    await driver.get_state(chat)
    pendings = store.list_pending()
    check("payment pending recorded", len(pendings), 1)
    check("payment pending reason", pendings[0]["reason"], "payment")


async def approve_checks():
    store = PendingApprovals(os.path.join(_TMP, "approve.json"))
    log = ApprovalsLog(os.path.join(_TMP, "approve-log.json"))
    chat = "abc123def456"

    # Happy path: the recorded mail dialog is still there; the
    # manual approval clicks it and logs actor "manual".
    entry = store.observe("default", chat, MAIL_CARD[0],
                          button_labels=MAIL_CARD[1],
                          reason="action_not_whitelisted")
    page = FakePage([facts([MAIL_CARD])])
    driver = make_driver(page, log, store)
    result = await driver.approve_pending_dialog(chat, entry)
    check("manual approve lands", result["approved"], True)
    check("manual approve clicked the button", page.clicks,
          ['[data-gemini-approve-btn="0:0"]'])
    check("manual approve button text", result["button_text"],
          "許可する")
    logged = log.list_entries()
    check("manual approval logged", len(logged), 1)
    check("logged actor is manual", logged[0]["actor"], "manual")
    check("logged approval_id links the entry",
          logged[0]["approval_id"], entry["id"])

    # Hard exclusion: a payment dialog refuses even a human.
    entry = store.observe("default", chat, PAYMENT_CARD[0],
                          button_labels=PAYMENT_CARD[1],
                          reason="payment")
    page = FakePage([facts([PAYMENT_CARD])])
    driver = make_driver(page, log, store)
    result = await driver.approve_pending_dialog(chat, entry)
    check("payment approve refused", result["approved"], False)
    check("payment refuse is hard_excluded",
          result["error_kind"], "hard_excluded")
    check("payment refuse reason", result["reason"], "payment")
    check("payment refuse clicked nothing", page.clicks, [])
    check("payment refuse logged nothing",
          len(log.list_entries()), 1)

    # Hard exclusion: a credential page refuses before matching.
    page = FakePage([facts([MAIL_CARD], password=True)])
    driver = make_driver(page, log, store)
    mail_entry = store.list_pending(
        chat_id=chat)[0] if store.list_pending(chat_id=chat) else None
    result = await driver.approve_pending_dialog(chat, mail_entry)
    check("credential page refuses", result["error_kind"],
          "hard_excluded")
    check("credential refuse reason", result["reason"],
          "credential_input")
    check("credential refuse clicked nothing", page.clicks, [])

    # Dialog gone: nothing on the page matches the entry.
    page = FakePage([facts([])])
    driver = make_driver(page, log, store)
    result = await driver.approve_pending_dialog(chat, mail_entry)
    check("gone dialog reported", result["approved"], False)
    check("gone dialog reason", result["reason"], "dialog_gone")
    check("gone dialog clicked nothing", page.clicks, [])


# -- TestClient smoke --------------------------------------------------------------

TOKEN = "pending-smoke-token"
BASE_HEADERS = {"Accept": "application/json, text/event-stream",
                "Content-Type": "application/json"}
AUTH_HEADERS = {**BASE_HEADERS, "Authorization": f"Bearer {TOKEN}"}
INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-03-26",
                         "capabilities": {},
                         "clientInfo": {"name": "smoke",
                                        "version": "0"}}}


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
    # Seed the on-disk store the server will read (PENDING_FILE
    # was pointed at this path before server is imported).
    seed = PendingApprovals(os.environ["PENDING_FILE"])
    first = seed.observe("default", "chat111", "メールを送信しますか？",
                         button_labels=["許可する", "キャンセル"],
                         reason="action_not_whitelisted")
    seed.observe("work", "chat222", "Confirm your purchase?",
                 reason="payment")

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

        out = call("gemini_get_pending_approvals", {}, 3)
        check("get_pending count", out["count"], 2)
        check("get_pending carries age",
              "age_seconds" in out["pending"][0], True)
        out = call("gemini_get_pending_approvals",
                   {"account": "work"}, 4)
        check("get_pending account filter",
              [e["chat_id"] for e in out["pending"]], ["chat222"])
        out = call("gemini_get_pending_approvals",
                   {"chat_id": "chat111"}, 5)
        check("get_pending chat filter",
              [e["id"] for e in out["pending"]], [first["id"]])

        out = call("gemini_approve", {"approval_id": "deadbeef"}, 6)
        check("approve unknown id not approved",
              out["approved"], False)
        check("approve unknown id error", out["error"],
              "ApprovalNotFound")

    print("all pending-approvals smoke checks passed")


def main():
    store_checks()
    actor_checks()
    match_checks()
    asyncio.run(plumbing_checks())
    asyncio.run(approve_checks())
    smoke_checks()
    print("all pending-approvals checks passed")


if __name__ == "__main__":
    main()
