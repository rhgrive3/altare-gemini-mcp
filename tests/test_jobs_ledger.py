"""Checks for the jobs ledger (jobs_ledger.py).

Covers, with a temp file only (no server, no browser):
  - record_send -> list_jobs / get_history round-trip, incl. the
    event list and per-account isolation
  - update_state: state/reply updates land on the same job and
    append events; an unknown chat becomes an "observed" job
  - a send with chat_id=None gets an "unresolved-…" key
  - truncation: prompt capped at 500 chars, reply at 2000
  - latest_failed: finds error / send_unconfirmed jobs, stops
    returning a job once its state moves on, honours the chat filter
  - corruption tolerance: garbage bytes, wrong-shaped JSON, and a
    missing file all load as an empty ledger and never raise; the
    ledger keeps working afterwards
  - atomic-ish writes: no .tmp-* file is left behind

Run:  python3 tests/test_jobs_ledger.py
Exits non-zero on the first failed check.
"""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from jobs_ledger import JobsLedger  # noqa: E402


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "jobs.json")
        led = JobsLedger(path)

        # Missing file -> empty, no crash.
        check("empty ledger lists nothing", led.list_jobs(), [])

        # -- round-trip ------------------------------------------------
        job = led.record_send("default", "abc123def456", "hello",
                              True, "Neon", "generating")
        check("record returns chat_id", job["chat_id"], "abc123def456")
        check("record state", job["state"], "generating")
        jobs = led.list_jobs("default")
        check("one job listed", len(jobs), 1)
        check("listed prompt", jobs[0]["prompt"], "hello")
        check("listed task_mode", jobs[0]["task_mode"], True)
        check("all-accounts list sees it", len(led.list_jobs()), 1)
        check("other account sees nothing", led.list_jobs("work"), [])

        hist = led.get_history("default", "abc123def456")
        check("history found", hist["chat_id"], "abc123def456")
        check("history has one event", len(hist["events"]), 1)
        check("history event state", hist["events"][0]["state"],
              "generating")
        check("history of unknown chat",
              led.get_history("default", "nope000000"), None)

        # -- update_state ------------------------------------------------
        led.update_state("default", "abc123def456", "finished",
                         latest_reply="the answer")
        hist = led.get_history("default", "abc123def456")
        check("state updated", hist["state"], "finished")
        check("reply updated", hist["latest_reply"], "the answer")
        check("events appended", len(hist["events"]), 2)
        check("created_at kept", hist["created_at"],
              job["created_at"])

        led.update_state("work", "zzz999yyy888", "finished",
                         latest_reply="seen elsewhere")
        obs = led.get_history("work", "zzz999yyy888")
        check("observed job created", obs["op"], "observed")

        # -- unresolved chat id ------------------------------------------
        job = led.record_send("default", None, "lost send", False,
                              "Neon", "send_unconfirmed")
        check("unresolved job has no chat_id", job["chat_id"], None)
        keys = [j for j in led.list_jobs("default")
                if j["state"] == "send_unconfirmed"]
        check("unresolved job listed", len(keys), 1)

        # -- truncation ----------------------------------------------------
        led.record_send("default", "trunc1234567", "p" * 5000, False,
                        None, "generating")
        led.update_state("default", "trunc1234567", "finished",
                         latest_reply="r" * 5000)
        hist = led.get_history("default", "trunc1234567")
        check("prompt truncated to 500", len(hist["prompt"]), 500)
        check("reply truncated to 2000", len(hist["latest_reply"]),
              2000)

        # -- latest_failed -------------------------------------------------
        check("no failed job yet", led.latest_failed("default",
                                                     "abc123def456"),
              None)
        led.record_send("default", "fail12345678", "boom", False,
                        "Neon", "error", error="RuntimeError: x")
        failed = led.latest_failed("default")
        check("latest_failed finds error job", failed["chat_id"],
              "fail12345678")
        check("latest_failed chat filter (hit)",
              led.latest_failed("default", "fail12345678")["state"],
              "error")
        check("latest_failed chat filter (miss)",
              led.latest_failed("default", "abc123def456"), None)
        led.update_state("default", "fail12345678", "finished",
                         latest_reply="recovered")
        check("recovered job no longer failed",
              led.latest_failed("default", "fail12345678"), None)
        unconf = led.latest_failed("default")
        check("send_unconfirmed counts as failed",
              unconf["state"], "send_unconfirmed")

        # -- atomic write: no temp litter ----------------------------------
        leftovers = [n for n in os.listdir(tmp)
                     if n.startswith("jobs.json.tmp")]
        check("no temp files left", leftovers, [])
        with open(path, encoding="utf-8") as fh:
            on_disk = json.load(fh)
        check("on-disk shape", sorted(on_disk.keys()),
              ["accounts", "cursors", "fingerprints", "version"])

        # -- corruption tolerance ------------------------------------------
        with open(path, "wb") as fh:
            fh.write(b"\x00\xff not json at all")
        check("garbage file -> empty ledger", led.list_jobs(), [])
        job = led.record_send("default", "after123456", "back", False,
                              None, "generating")
        check("ledger works after garbage", job["state"],
              "generating")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump([1, 2, 3], fh)
        check("wrong-shape JSON -> empty ledger", led.list_jobs(),
              [])
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"accounts": {"default": {"x": "not-a-dict",
                                                "y": {"state": "ok"}}}},
                      fh)
        jobs = led.list_jobs("default")
        check("non-dict jobs dropped, dict jobs kept",
              [j.get("state") for j in jobs], ["ok"])

    print("all jobs-ledger checks passed")


if __name__ == "__main__":
    main()
