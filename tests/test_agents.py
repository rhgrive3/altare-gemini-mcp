"""Checks for Task-mode agent monitoring (feature 3).

The live scrape needs a running Task chat (calibration comes from
the raw_texts the tool returns there); what is covered here is
the honest mapping layer:

  - _agent_status_from_text: EN + JP fixtures for running / done /
    stopped / error / unknown, and the precedence rules (an error
    mention inside a completed summary is an error; a stopped
    mention beats running)
  - _agent_entries_from_candidates: dedupe, empty-drop, label =
    first 120 chars, text capped at 300, source carried through,
    a keyword-less structural candidate is kept as "unknown"
  - _AGENTS_JS parses under node (when available)

Run:  python3 tests/test_agents.py
Exits non-zero on the first failed check.
"""

import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gemini_driver import GeminiDriver  # noqa: E402

status = GeminiDriver._agent_status_from_text
entries = GeminiDriver._agent_entries_from_candidates


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def main():
    # -- status mapping ------------------------------------------------
    check("JP running", status("ファイルを検索中…"), "running")
    check("JP running 2", status("コードを実行中"), "running")
    check("EN running", status("Working on step 2"), "running")
    check("EN thinking", status("Thinking…"), "running")
    check("JP done", status("計算が完了しました"), "done")
    check("EN done", status("Done — summary written"), "done")
    check("JP stopped", status("ユーザーにより停止"), "stopped")
    check("EN stopped", status("Stopped by user"), "stopped")
    check("JP error", status("エラーが発生しました"), "error")
    check("EN error", status("Error: tool failed"), "error")
    check("no keyword -> unknown",
          status("サブエージェント 3"), "unknown")
    check("empty -> unknown", status(""), "unknown")

    # -- precedence ------------------------------------------------------
    check("error beats done",
          status("一部の処理に失敗しました（全体は完了）"), "error")
    check("stopped beats running",
          status("実行中だったタスクを停止しました"), "stopped")
    check("error beats stopped",
          status("エラーにより停止"), "error")

    # -- entries -----------------------------------------------------------
    cands = [
        {"text": "ファイルを検索中…", "source": "container"},
        {"text": "ファイルを検索中…", "source": "text"},  # dup
        {"text": "   ", "source": "text"},  # empty
        {"text": "計算が完了しました", "source": "text"},
        {"text": "調査担当", "source": "container"},  # no keyword
    ]
    out = entries(cands)
    check("entries deduped + empties dropped", len(out), 3)
    check("entry 1", (out[0]["status"], out[0]["source"]),
          ("running", "container"))
    check("entry 2", out[1]["status"], "done")
    check("keyword-less structural entry kept as unknown",
          out[2]["status"], "unknown")
    check("label is the text head", out[0]["label"],
          "ファイルを検索中…")
    check("no candidates -> no entries", entries([]), [])
    check("None candidates -> no entries", entries(None), [])

    long = entries([{"text": "あ" * 500, "source": "container"}])
    check("label capped at 120", len(long[0]["label"]), 120)
    check("text capped at 300", len(long[0]["text"]), 300)

    # -- JS syntax -----------------------------------------------------------
    node = shutil.which("node")
    if node:
        src = open(os.path.join(os.path.dirname(__file__), "..",
                                "gemini_driver.py"),
                   encoding="utf-8").read()
        m = re.search(r'_AGENTS_JS = """([\s\S]*?)"""', src)
        assert m, "_AGENTS_JS not found"
        proc = subprocess.run(
            [node, "-e",
             "new Function('return (' + "
             "require('fs').readFileSync(0, 'utf8') + ')')"],
            input=m.group(1), capture_output=True, text=True)
        check("_AGENTS_JS parses", proc.returncode, 0)
    else:
        print("skip: node not available for JS syntax check")

    print("all agent-monitoring checks passed")


if __name__ == "__main__":
    main()
