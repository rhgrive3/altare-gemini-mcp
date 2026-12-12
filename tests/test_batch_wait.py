"""Checks for batch send + completion watching (features 1-2).

No real browser: server.registry / server.ledger are swapped for
fakes, and _wait_any runs on stubbed state/sleep/clock.

  - _run_batch: results in request order; a stub's per-item error
    entries stay isolated; the concurrency cap (3) is respected
    while parallelism actually happens
  - _batch_send_one against a fake registry: a good item returns
    ok + records a ledger job; a raising item returns ok:false +
    records an 'error' job; a malformed item and a missing-field
    item fail in place without touching the driver
  - _wait_any: early return the moment one target finishes (with
    the finisher's full payload and the rest's states); timeout
    returns timed_out with all states; an over-cap timeout is
    clamped and reported; a target whose state read raises rides
    along as "unknown" and never finishes the wait

Run with the venv python:  python3 tests/test_batch_wait.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-bw-")
os.environ["MCP_TOKEN"] = "batch-wait-test-token"
os.environ["UPLOAD_DIR"] = os.path.join(_TMP, "files")
os.environ["JOBS_FILE"] = os.path.join(_TMP, "jobs.json")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server  # noqa: E402
from jobs_ledger import JobsLedger  # noqa: E402


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


# -- _run_batch ------------------------------------------------------------

async def run_batch_checks():
    async def stub(index, item):
        await asyncio.sleep(0.01)
        if item.get("boom"):
            return {"index": index, "ok": False, "error": "Boom"}
        return {"index": index, "ok": True, "echo": item["text"]}

    items = [{"text": "a"}, {"text": "b", "boom": True},
             {"text": "c"}, {"text": "d"}]
    results = await server._run_batch(items, stub)
    check("batch order preserved",
          [r["index"] for r in results], [0, 1, 2, 3])
    check("batch success entries",
          [r["ok"] for r in results], [True, False, True, True])
    check("batch failure isolated", results[1]["error"], "Boom")
    check("batch echo", results[2]["echo"], "c")

    running = {"now": 0, "max": 0}

    async def counting(index, item):
        running["now"] += 1
        running["max"] = max(running["max"], running["now"])
        await asyncio.sleep(0.02)
        running["now"] -= 1
        return {"index": index, "ok": True}

    await server._run_batch([{}] * 9, counting)
    check("concurrency never exceeds cap",
          running["max"] <= server.MAX_BATCH_CONCURRENCY, True)
    check("concurrency actually parallel", running["max"] > 1, True)


# -- _batch_send_one against a fake registry --------------------------------

class FakeDriver:
    def __init__(self):
        self.calls = []

    async def send_prompt(self, chat_id, text, task_mode=False,
                          model=None):
        self.calls.append((chat_id, text))
        if "explode" in text:
            raise RuntimeError("driver blew up")
        return {"chat_id": "f00df00df00df00d", "sent": True,
                "state": "generating"}


class FakeRegistry:
    def __init__(self):
        self.fake = FakeDriver()

    def get(self, label=None):
        return self.fake


async def batch_send_one_checks():
    server.registry = FakeRegistry()
    server.ledger = JobsLedger(os.path.join(_TMP, "jobs2.json"))

    good = await server._batch_send_one(
        0, {"chat_id": "new", "text": "hello there"})
    check("good item ok", good["ok"], True)
    check("good item chat", good["chat_id"], "f00df00df00df00d")
    check("good item state", good["state"], "generating")

    bad = await server._batch_send_one(
        1, {"account": "work", "chat_id": "new",
            "text": "explode please"})
    check("raising item isolated", bad["ok"], False)
    check("raising item error type", bad["error"], "RuntimeError")
    check("raising item account", bad["account"], "work")

    malformed = await server._batch_send_one(2, "not-a-dict")
    check("malformed item", (malformed["ok"], malformed["error"]),
          (False, "BadItem"))
    missing = await server._batch_send_one(3, {"chat_id": "new"})
    check("missing text", (missing["ok"], missing["error"]),
          (False, "MissingField"))
    badlabel = await server._batch_send_one(
        4, {"account": "../evil", "chat_id": "new", "text": "x"})
    check("bad account label", badlabel["ok"], False)

    jobs = server.ledger.list_jobs()
    by_prompt = {j["prompt"]: j for j in jobs}
    check("ledger recorded the good send",
          by_prompt["hello there"]["state"], "generating")
    check("ledger recorded the failed send",
          by_prompt["explode please"]["state"], "error")
    check("ledger has exactly the two attempts", len(jobs), 2)


# -- _wait_any ---------------------------------------------------------------

class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


async def wait_any_checks():
    clock = FakeClock()
    calls = {"n": 0}

    async def state_fn(label, chat_id):
        calls["n"] += 1
        # chat "bbb" finishes on the second poll round.
        if chat_id == "bbb" and calls["n"] > 2:
            return {"chat_id": chat_id, "state": "finished",
                    "latest_reply": "done!"}
        return {"chat_id": chat_id, "state": "generating",
                "latest_reply": ""}

    targets = [{"chat_id": "aaa"}, {"chat_id": "bbb"}]
    out = await server._wait_any(state_fn, targets, 120,
                                 poll_seconds=5.0, sleep=clock.sleep,
                                 clock=clock)
    check("wait_any early return: not timed out",
          out["timed_out"], False)
    check("wait_any finisher", out["finished"]["chat_id"], "bbb")
    check("wait_any finisher payload",
          out["finished"]["latest_reply"], "done!")
    check("wait_any reports the rest",
          [s["state"] for s in out["states"]],
          ["generating", "finished"])
    check("wait_any waited one poll interval",
          out["waited_seconds"], 5.0)

    # Timeout: nothing ever finishes.
    clock2 = FakeClock()

    async def never(label, chat_id):
        return {"chat_id": chat_id, "sent": True,
                "state": "generating"}

    out = await server._wait_any(never, [{"chat_id": "aaa"}], 12,
                                 poll_seconds=5.0,
                                 sleep=clock2.sleep, clock=clock2)
    check("wait_any timeout flag", out["timed_out"], True)
    check("wait_any timeout has no finisher", out["finished"], None)
    check("wait_any timeout states",
          [s["state"] for s in out["states"]], ["generating"])

    # Over-cap timeout is clamped and reported.
    clock3 = FakeClock()
    out = await server._wait_any(never, [{"chat_id": "aaa"}], 99999,
                                 poll_seconds=5.0, cap_seconds=600,
                                 sleep=clock3.sleep, clock=clock3)
    check("wait_any cap applied", out["cap_applied"], True)
    check("wait_any effective timeout",
          out["effective_timeout_seconds"], 600.0)
    check("wait_any stopped at the cap", clock3.now <= 600.0, True)

    # A raising target rides along as unknown, never finishes.
    clock4 = FakeClock()

    async def flaky(label, chat_id):
        if chat_id == "bad":
            raise RuntimeError("page gone")
        return {"chat_id": chat_id, "state": "finished",
                "latest_reply": "ok"}

    out = await server._wait_any(
        flaky, [{"chat_id": "bad"}, {"chat_id": "good"}], 30,
        poll_seconds=5.0, sleep=clock4.sleep, clock=clock4)
    check("wait_any raising target is unknown",
          out["states"][0]["state"], "unknown")
    check("wait_any healthy target finishes",
          out["finished"]["chat_id"], "good")


def main():
    asyncio.run(run_batch_checks())
    asyncio.run(batch_send_one_checks())
    asyncio.run(wait_any_checks())
    print("all batch + wait checks passed")


if __name__ == "__main__":
    main()
