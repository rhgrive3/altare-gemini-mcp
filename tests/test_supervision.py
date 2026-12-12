"""Checks for the supervision round (P0-1..P1-8 server side).

Pure logic + server functions against fakes — no browser:

  - supervision.compute_task_state: the production fixture
    (parent finished + 3 running agents) reads "generating"
  - supervision.agent_summary / build_snapshot / diff_snapshots:
    every event kind fires on its transition, nothing fires on
    no change
  - supervision.DeltaTracker: first read returns everything,
    the second read returns ONLY the new reply, cursors survive
    a (simulated) restart, a shrunken page reports cursor_reset
  - supervision error taxonomy: exception -> error_kind mapping,
    health -> error_kind mapping incl. the disk_full overlay
  - jobs ledger cursors + send fingerprints (P1-5 / P1-8b
    storage): roundtrip, persistence, window + chat matching
  - server.adopt_generating_chats (P1-8a): only generating jobs
    with a chat id join the watch set
  - server._wait_event (P0-3): fires on agent_completed,
    new_reply, approval_pending, error, and an already-finished
    baseline; times out cleanly; unwatched kinds do not fire
  - server._batch_status_one (P0-2): the state-separation entry
    shape + per-target failure isolation with error_kind
  - server.gemini_send_prompt idempotency (P1-8b): a duplicate
    send inside the window is verified against the chat's user
    messages and NOT reposted; an unverifiable chat proceeds
    with the honesty flag

Run with the venv python:  python3 tests/test_supervision.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-sup-")
os.environ["MCP_TOKEN"] = "supervision-test-token"
os.environ["UPLOAD_DIR"] = os.path.join(_TMP, "files")
os.environ["JOBS_FILE"] = os.path.join(_TMP, "jobs.json")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server  # noqa: E402
import supervision  # noqa: E402
from jobs_ledger import JobsLedger  # noqa: E402
from supervision import (  # noqa: E402
    DeltaTracker,
    agent_summary,
    build_snapshot,
    compute_task_state,
    diff_snapshots,
    error_kind_for_exception,
    error_kind_for_health,
    send_fingerprint,
)


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def payload(**over):
    """A driver-get_state-shaped payload."""
    base = {"chat_id": "c1", "state": "finished",
            "parent_state": "finished", "task_state": "finished",
            "agents": [], "latest_reply": "", "all_replies": [],
            "response_count": 0, "pending_dialog": None}
    base.update(over)
    return base


def agent(label, status):
    return {"label": label, "status": status, "text": label,
            "source": "test"}


# -- P0-1: task_state separation -------------------------------------------

def task_state_checks():
    check("parent generating, no agents",
          compute_task_state("generating", []), "generating")
    check("PRODUCTION fixture: finished parent + 3 running",
          compute_task_state(
              "finished",
              [agent("A", "running"), agent("B", "running"),
               agent("C", "running"), agent("D", "done"),
               agent("E", "done")]),
          "generating")
    check("finished parent + all agents done",
          compute_task_state("finished",
                             [agent("A", "done"),
                              agent("B", "stopped")]),
          "finished")
    check("finished parent, no agents",
          compute_task_state("finished", []), "finished")
    check("unknown parent + running agent",
          compute_task_state("unknown", [agent("A", "running")]),
          "generating")
    check("garbage parent, no agents",
          compute_task_state(None, None), "unknown")
    check("finished parent + subagent indicator",
          compute_task_state("finished", [], 1), "generating")
    check("finished parent + zero indicator",
          compute_task_state("finished", [], 0), "finished")

    summary = agent_summary([agent("A", "running"),
                             agent("B", "running"),
                             agent("C", "done"),
                             agent("D", "stopped"),
                             agent("E", "error")])
    check("agent_summary total", summary["total"], 5)
    check("agent_summary running", summary["running"], 2)
    check("agent_summary completed", summary["completed"], 1)
    check("agent_summary of nothing",
          agent_summary(None),
          {"total": 0, "running": 0, "completed": 0, "list": []})


# -- snapshot diffs: every event kind ---------------------------------------

def diff_checks():
    base = build_snapshot(payload(
        state="generating", parent_state="generating",
        task_state="generating",
        agents=[agent("A", "running")],
        all_replies=["r1"], response_count=1))

    done = build_snapshot(payload(
        agents=[agent("A", "done")],
        all_replies=["r1"], response_count=1))
    d = diff_snapshots(base, done)
    check("agent_completed + finished fire",
          sorted(e["event"] for e in d["events"]),
          ["agent_completed", "finished"])
    check("completed_agents listed",
          [a["label"] for a in d["completed_agents"]], ["A"])
    check("state transition recorded",
          d["state_transition"],
          {"from": "generating", "to": "finished"})

    replied = build_snapshot(payload(
        state="generating", parent_state="generating",
        task_state="generating", agents=[agent("A", "running")],
        all_replies=["r1", "r2"], response_count=2))
    d = diff_snapshots(base, replied)
    check("new_reply fires on count increase",
          [e["event"] for e in d["events"]], ["new_reply"])
    check("new_replies carries only the new text",
          d["new_replies"], ["r2"])

    streamed = build_snapshot(payload(
        state="generating", parent_state="generating",
        task_state="generating", agents=[agent("A", "running")],
        all_replies=["r1-extended"], response_count=1))
    d = diff_snapshots(base, streamed)
    check("new_reply fires on streaming growth",
          d["new_replies"], ["r1-extended"])

    dialog = build_snapshot(payload(
        state="generating", parent_state="generating",
        task_state="generating", agents=[agent("A", "running")],
        all_replies=["r1"], response_count=1,
        pending_dialog={"text": "Approve?"}))
    d = diff_snapshots(base, dialog)
    check("approval_pending fires on appearance",
          [e["event"] for e in d["events"]], ["approval_pending"])
    check("pending_dialog_appeared flag",
          d["pending_dialog_appeared"], True)

    limited = build_snapshot(payload(
        state="generating", parent_state="generating",
        task_state="generating", agents=[agent("A", "running")],
        all_replies=["r1"], response_count=1),
        error_kind="usage_limit")
    d = diff_snapshots(base, limited)
    check("error fires on classification change",
          [(e["event"], e["detail"]["error_kind"])
           for e in d["events"]],
          [("error", "usage_limit")])

    d = diff_snapshots(base, base)
    check("no change -> no events", d["events"], [])
    check("no change -> no transition", d["state_transition"],
          None)


# -- P1-5: delta tracker ------------------------------------------------------

def delta_checks():
    store: dict = {}

    def load(account, chat_id):
        return store.get((account, chat_id))

    def save(account, chat_id, cursor):
        store[(account, chat_id)] = cursor

    tracker = DeltaTracker(load_cursor=load, save_cursor=save)
    snap1 = build_snapshot(payload(
        all_replies=["r1"], response_count=1,
        agents=[agent("A", "done")]))
    d = tracker.diff("default", "c1", snap1)
    check("first read is initial", d["initial"], True)
    check("first read returns everything",
          d["new_replies"], ["r1"])
    check("first read: full picture includes completed agents",
          [a["label"] for a in d["completed_agents"]], ["A"])
    check("first read no reset", d["cursor_reset"], False)

    snap2 = build_snapshot(payload(
        all_replies=["r1", "r2"], response_count=2,
        agents=[agent("A", "done")]))
    d = tracker.diff("default", "c1", snap2)
    check("second read not initial", d["initial"], False)
    check("second read returns ONLY the new reply",
          d["new_replies"], ["r2"])

    d = tracker.diff("default", "c1", snap2)
    check("third read: nothing new", d["new_replies"], [])

    # Restart: a fresh tracker over the same store resumes.
    tracker2 = DeltaTracker(load_cursor=load, save_cursor=save)
    snap3 = build_snapshot(payload(
        all_replies=["r1", "r2", "r3"], response_count=3,
        agents=[agent("A", "done")]))
    d = tracker2.diff("default", "c1", snap3)
    check("after restart: only the newest reply",
          d["new_replies"], ["r3"])
    check("after restart: no reset", d["cursor_reset"], False)

    # The page shrank (different chat under the id / history
    # rewritten): honest reset, full picture re-reported.
    snap_small = build_snapshot(payload(
        all_replies=["only"], response_count=1))
    d = tracker2.diff("default", "c1", snap_small)
    check("shrunken page -> cursor_reset", d["cursor_reset"],
          True)
    check("reset re-reports the full picture",
          d["new_replies"], ["only"])

    # observe() advances the baseline silently.
    tracker2.observe("default", "c2", snap1)
    d = tracker2.diff("default", "c2", snap2)
    check("observe() baseline: diff shows only later changes",
          (d["initial"], d["new_replies"]), (False, ["r2"]))


# -- P1-6: taxonomy -----------------------------------------------------------

LoginRequired = type("LoginRequired", (Exception,), {})
ModelUnverified = type("ModelUnverified", (Exception,), {})


def taxonomy_checks():
    check("LoginRequired -> login_required",
          error_kind_for_exception(LoginRequired("x")),
          "login_required")
    check("ModelUnverified -> model_unverified",
          error_kind_for_exception(ModelUnverified("x")),
          "model_unverified")
    check("closed target -> browser_crash",
          error_kind_for_exception(RuntimeError(
              "Target page, context or browser has been closed")),
          "browser_crash")
    check("net error -> network",
          error_kind_for_exception(
              RuntimeError("net::ERR_NAME_NOT_RESOLVED")),
          "network")
    check("TimeoutError -> network",
          error_kind_for_exception(TimeoutError("slow")),
          "network")
    check("ENOSPC -> disk_full",
          error_kind_for_exception(
              OSError(28, "No space left on device")),
          "disk_full")
    check("usage limit text -> usage_limit",
          error_kind_for_exception(
              RuntimeError("usage limit reached")),
          "usage_limit")
    check("plain error -> unknown",
          error_kind_for_exception(ValueError("nope")), "unknown")
    check("every kind is in the enum",
          all(error_kind_for_exception(e) in supervision.ERROR_KINDS
              for e in (LoginRequired(""), ValueError(""))), True)

    check("health ok", error_kind_for_health("ok"), "ok")
    check("health generating is ok-kind",
          error_kind_for_health("generating"), "ok")
    check("health logged_out",
          error_kind_for_health("logged_out"), "logged_out")
    check("health browser_crash",
          error_kind_for_health("browser_crash"), "browser_crash")
    check("health usage_limit",
          error_kind_for_health("usage_limit"), "usage_limit")
    check("health disk_full class",
          error_kind_for_health("disk_full"), "disk_full")
    check("disk overlay beats ok",
          error_kind_for_health("ok", disk_full=True), "disk_full")
    check("disk overlay does NOT beat logged_out",
          error_kind_for_health("logged_out", disk_full=True),
          "logged_out")
    check("health garbage", error_kind_for_health("???"),
          "unknown")


# -- ledger cursors + fingerprints ---------------------------------------------

def ledger_checks():
    path = os.path.join(_TMP, "ledger-sup.json")
    led = JobsLedger(path)
    check("cursor initially absent", led.get_cursor("a", "c"),
          None)
    led.set_cursor("a", "c", {"response_count": 3})
    check("cursor roundtrip", led.get_cursor("a", "c"),
          {"response_count": 3})
    led2 = JobsLedger(path)
    check("cursor persists across instances",
          led2.get_cursor("a", "c"), {"response_count": 3})

    fp = send_fingerprint("a", "chat1", "hello world")
    check("fingerprint stable",
          send_fingerprint("a", "chat1", "hello world"), fp)
    check("fingerprint differs by prompt",
          send_fingerprint("a", "chat1", "other") != fp, True)
    check("fingerprint differs by chat",
          send_fingerprint("a", "chat2", "hello world") != fp,
          True)
    check("fingerprint differs by account",
          send_fingerprint("b", "chat1", "hello world") != fp,
          True)

    led.record_fingerprint("a", "chat1", fp, ts=1000.0)
    hit = led.find_fingerprint("a", "chat1", fp, 600.0,
                               now=1200.0)
    check("fingerprint found inside window",
          hit is not None and hit["chat"], "chat1")
    check("fingerprint expired outside window",
          led.find_fingerprint("a", "chat1", fp, 600.0,
                               now=2000.0), None)
    check("fingerprint wrong chat",
          led.find_fingerprint("a", "chat2", fp, 600.0,
                               now=1200.0), None)
    led3 = JobsLedger(path)
    check("fingerprint persists across instances",
          led3.find_fingerprint("a", "chat1", fp, 600.0,
                                now=1200.0) is not None, True)


# -- P1-8a: watcher adoption ----------------------------------------------------

class FakeWatch:
    def __init__(self):
        self.added = []

    def add(self, account, chat_id):
        self.added.append((account, chat_id))
        return True


def adoption_checks():
    led = JobsLedger(os.path.join(_TMP, "ledger-adopt.json"))
    server.ledger = led
    server._record_send("default", "chatGen", "p1", False, None,
                        result={"chat_id": "chatGen",
                                "state": "generating"})
    server._record_send("default", "chatDone", "p2", False, None,
                        result={"chat_id": "chatDone",
                                "state": "generating"})
    led.update_state("default", "chatDone", "finished")
    server._record_send("default", "new", "p3", False, None,
                        result={"chat_id": None,
                                "state": "generating"})
    watch = FakeWatch()
    adopted = server.adopt_generating_chats(led, watch)
    check("only the generating chat with an id is adopted",
          adopted, [("default", "chatGen")])
    check("watch set matches", watch.added,
          [("default", "chatGen")])


# -- P0-3: wait_event -------------------------------------------------------------

class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


def scripted(sequence):
    """state_fn returning sequence[min(call, len-1)] per chat."""
    calls = {"n": 0}

    async def fn(label, chat_id):
        item = sequence[min(calls["n"], len(sequence) - 1)]
        calls["n"] += 1
        if isinstance(item, Exception):
            raise item
        return item

    return fn


async def wait_event_checks():
    targets = [{"chat_id": "c1"}]

    # agent_completed
    clock = FakeClock()
    fn = scripted([
        payload(state="generating", parent_state="generating",
                task_state="generating",
                agents=[agent("A", "running")]),
        payload(agents=[agent("A", "done")]),
    ])
    out = await server._wait_event(fn, targets, None, 60,
                                   poll_seconds=3.0,
                                   sleep=clock.sleep, clock=clock)
    check("wait_event agent_completed fired",
          sorted(f["event"] for f in out["fired"]),
          ["agent_completed", "finished"])
    check("wait_event agent_completed not timed out",
          out["timed_out"], False)

    # new_reply only
    clock = FakeClock()
    fn = scripted([
        payload(state="generating", parent_state="generating",
                task_state="generating", all_replies=["r1"],
                response_count=1),
        payload(state="generating", parent_state="generating",
                task_state="generating",
                all_replies=["r1", "r2"], response_count=2),
        payload(state="generating", parent_state="generating",
                task_state="generating",
                all_replies=["r1", "r2"], response_count=2),
    ])
    out = await server._wait_event(fn, targets, ["new_reply"], 9,
                                   poll_seconds=3.0,
                                   sleep=clock.sleep, clock=clock)
    check("wait_event new_reply fired",
          [f["event"] for f in out["fired"]], ["new_reply"])
    check("wait_event new_reply detail carries the text",
          out["fired"][0]["detail"]["new_replies"], ["r2"])

    # approval_pending
    clock = FakeClock()
    fn = scripted([
        payload(state="generating", parent_state="generating",
                task_state="generating"),
        payload(state="generating", parent_state="generating",
                task_state="generating",
                pending_dialog={"text": "Approve merge?"}),
    ])
    out = await server._wait_event(fn, targets,
                                   ["approval_pending"], 60,
                                   poll_seconds=3.0,
                                   sleep=clock.sleep, clock=clock)
    check("wait_event approval_pending fired",
          [f["event"] for f in out["fired"]],
          ["approval_pending"])

    # error: the read itself starts failing
    clock = FakeClock()
    fn = scripted([
        payload(state="generating", parent_state="generating",
                task_state="generating"),
        RuntimeError("net::ERR_CONNECTION_REFUSED"),
    ])
    out = await server._wait_event(fn, targets, ["error"], 60,
                                   poll_seconds=3.0,
                                   sleep=clock.sleep, clock=clock)
    check("wait_event error fired",
          [(f["event"], f["detail"]["error_kind"])
           for f in out["fired"]],
          [("error", "network")])
    check("wait_event error snapshot keeps the target",
          out["snapshot"][0]["error_kind"], "network")

    # already finished at baseline -> immediate fire, no waiting
    clock = FakeClock()
    fn = scripted([payload()])
    out = await server._wait_event(fn, targets, ["finished"], 60,
                                   poll_seconds=3.0,
                                   sleep=clock.sleep, clock=clock)
    check("wait_event finished fires from the baseline",
          [f["event"] for f in out["fired"]], ["finished"])
    check("wait_event baseline fire waited nothing",
          out["waited_seconds"], 0.0)

    # timeout: nothing ever changes
    clock = FakeClock()
    fn = scripted([payload(state="generating",
                           parent_state="generating",
                           task_state="generating")])
    out = await server._wait_event(fn, targets, None, 10,
                                   poll_seconds=3.0,
                                   sleep=clock.sleep, clock=clock)
    check("wait_event timeout flag", out["timed_out"], True)
    check("wait_event timeout fired empty", out["fired"], [])
    check("wait_event timeout snapshot present",
          len(out["snapshot"]), 1)

    # unwatched kinds do not fire
    clock = FakeClock()
    fn = scripted([
        payload(state="generating", parent_state="generating",
                task_state="generating",
                agents=[agent("A", "running")]),
        payload(agents=[agent("A", "done")]),
    ])
    out = await server._wait_event(fn, targets, ["new_reply"], 7,
                                   poll_seconds=3.0,
                                   sleep=clock.sleep, clock=clock)
    check("unwatched agent_completed does not fire",
          (out["timed_out"], out["fired"]), (True, []))

    # over-cap timeout clamps like wait_any
    clock = FakeClock()
    fn = scripted([payload(state="generating",
                           parent_state="generating",
                           task_state="generating")])
    out = await server._wait_event(fn, targets, None, 99999,
                                   poll_seconds=100.0,
                                   cap_seconds=600,
                                   sleep=clock.sleep, clock=clock)
    check("wait_event cap applied", out["cap_applied"], True)
    check("wait_event effective timeout",
          out["effective_timeout_seconds"], 600.0)


# -- P0-2: batch_status -----------------------------------------------------------

class StatusDriver:
    async def get_state(self, chat_id):
        if chat_id == "locked":
            raise LoginRequired("signed out")
        return payload(
            chat_id=chat_id,
            parent_state="finished", task_state="generating",
            agents=[agent("A", "running"), agent("B", "running"),
                    agent("C", "running"), agent("D", "done"),
                    agent("E", "done")],
            latest_reply="x" * 700, all_replies=["x" * 700],
            response_count=1)

    async def get_current_model(self, chat_id=None):
        return {"selected_model": "Neon",
                "options_visible": ["Neon"], "verified": True}


class StatusRegistry:
    def get(self, label=None):
        return StatusDriver()


async def batch_status_checks():
    server.registry = StatusRegistry()
    entry = await server._batch_status_one(0, {"chat_id": "c1"})
    check("batch_status ok", entry["ok"], True)
    check("batch_status parent_state", entry["parent_state"],
          "finished")
    check("batch_status task_state (parent done, agents run)",
          entry["task_state"], "generating")
    check("batch_status agents summary",
          (entry["agents"]["total"], entry["agents"]["running"],
           entry["agents"]["completed"]), (5, 3, 2))
    check("batch_status model", entry["model"], "Neon")
    check("batch_status excerpt capped at 500",
          len(entry["latest_reply_excerpt"]), 500)
    check("batch_status error_kind ok", entry["error_kind"], "ok")
    check("batch_status pending_dialog false",
          entry["pending_dialog"], False)

    bad = await server._batch_status_one(1, {"chat_id": "locked"})
    check("batch_status failure isolated", bad["ok"], False)
    check("batch_status failure error_kind",
          bad["error_kind"], "login_required")
    missing = await server._batch_status_one(2, {"account": "x"})
    check("batch_status missing chat_id",
          (missing["ok"], missing["error"]),
          (False, "MissingField"))


# -- P1-8b: send idempotency --------------------------------------------------------

class GuardDriver:
    def __init__(self):
        self.sends = []
        self.messages = []
        self.messages_readable = True

    async def send_prompt(self, chat_id, text, task_mode=False,
                          model=None, strict_model=False):
        self.sends.append((chat_id, text))
        self.messages.append(text)
        return {"chat_id": chat_id, "sent": True,
                "state": "generating"}

    async def get_user_messages(self, chat_id):
        if not self.messages_readable:
            return []
        return list(self.messages)

    async def get_state(self, chat_id):
        return payload(chat_id=chat_id)


class GuardRegistry:
    def __init__(self):
        self.fake = GuardDriver()

    def get(self, label=None):
        return self.fake


async def idempotency_checks():
    registry = GuardRegistry()
    server.registry = registry
    server.ledger = JobsLedger(os.path.join(_TMP,
                                            "ledger-guard.json"))
    drv = registry.fake

    first = await server.gemini_send_prompt("chatA",
                                            "do the thing")
    check("first send goes out", len(drv.sends), 1)
    check("first send not flagged already_sent",
          first.get("already_sent"), None)

    second = await server.gemini_send_prompt("chatA",
                                             "do the thing")
    check("duplicate send NOT reposted", len(drv.sends), 1)
    check("duplicate reports already_sent",
          second.get("already_sent"), True)
    check("duplicate reports sent false",
          second.get("sent"), False)

    third = await server.gemini_send_prompt("chatA",
                                            "a different prompt")
    check("different prompt sends", len(drv.sends), 2)
    check("different prompt not already_sent",
          third.get("already_sent"), None)

    # Unverifiable: the fingerprint matches but the chat's
    # messages cannot be read -> proceed, and SAY so.
    drv.messages_readable = False
    fourth = await server.gemini_send_prompt("chatA",
                                             "do the thing")
    check("unverifiable duplicate proceeds", len(drv.sends), 3)
    check("unverifiable duplicate is flagged",
          fourth.get("idempotency_unverified"), True)


def main():
    task_state_checks()
    diff_checks()
    delta_checks()
    taxonomy_checks()
    ledger_checks()
    adoption_checks()
    asyncio.run(wait_event_checks())
    asyncio.run(batch_status_checks())
    asyncio.run(idempotency_checks())
    print("all supervision checks passed")


if __name__ == "__main__":
    main()
