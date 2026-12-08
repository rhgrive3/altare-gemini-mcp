"""Checks for health classification + the retry guard (feature 5).

Unit-level, from fixtures — no browser:
  - GeminiDriver._classify_health: every class, and the precedence
    rules (browser_down > browser_crash > usage_limit > logged_out >
    generating > ok > unknown)
  - GeminiDriver._text_shows_usage_limit: English + Japanese
    markers hit; ordinary page text (incl. a bare "limit" in help
    text) does not
  - server._prompt_already_present (the double-send guard): exact
    match, whitespace-insensitive match, long-prompt prefix match
    (rendered truncated), short-prompt prefix does NOT match,
    unrelated messages do not match

Run with the venv python (fastmcp + playwright + httpx):
    python3 tests/test_health_retry.py
Exits non-zero on the first failed check.
"""

import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-hr-")
os.environ["MCP_TOKEN"] = "health-retry-test-token"
os.environ["UPLOAD_DIR"] = os.path.join(_TMP, "files")
os.environ["JOBS_FILE"] = os.path.join(_TMP, "jobs.json")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server  # noqa: E402
from gemini_driver import GeminiDriver  # noqa: E402


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def facts(**over):
    base = {"browser_up": True, "page_alive": True,
            "usage_limit": False, "logged_in": True,
            "generating": False}
    base.update(over)
    return base


def main():
    classify = GeminiDriver._classify_health

    # -- every class -----------------------------------------------------
    check("ok", classify(facts()), "ok")
    check("browser_down", classify(facts(browser_up=False)),
          "browser_down")
    check("browser_crash", classify(facts(page_alive=False)), "browser_crash")
    check("usage_limit", classify(facts(usage_limit=True)),
          "usage_limit")
    check("logged_out", classify(facts(logged_in=False)),
          "logged_out")
    check("generating", classify(facts(generating=True)),
          "generating")
    check("unknown (no login evidence)",
          classify(facts(logged_in=None)), "unknown")
    check("unknown (generating unreadable, login unknown)",
          classify(facts(logged_in=None, generating=False)),
          "unknown")

    # -- precedence --------------------------------------------------------
    check("down beats crash+limit",
          classify(facts(browser_up=False, page_alive=False,
                         usage_limit=True)), "browser_down")
    check("crash beats limit",
          classify(facts(page_alive=False, usage_limit=True)),
          "browser_crash")
    check("limit beats logged_out",
          classify(facts(usage_limit=True, logged_in=False)),
          "usage_limit")
    check("limit beats generating",
          classify(facts(usage_limit=True, generating=True)),
          "usage_limit")
    check("logged_out beats generating",
          classify(facts(logged_in=False, generating=True)),
          "logged_out")
    check("generating beats ok",
          classify(facts(logged_in=True, generating=True)),
          "generating")
    check("generating with unknown login is generating",
          classify(facts(logged_in=None, generating=True)),
          "generating")

    # -- usage-limit text ----------------------------------------------------
    shows = GeminiDriver._text_shows_usage_limit
    check("EN limit banner",
          shows("You have reached your usage limit for today."),
          True)
    check("EN limit, any case",
          shows("REACHED YOUR LIMIT — try again tomorrow"), True)
    check("JP limit banner",
          shows("利用上限に達しました。明日リセットされます。"),
          True)
    check("ordinary text is not a limit",
          shows("Gemini に相談 何から始めますか？ Neon Chat Task"),
          False)
    check("bare 'limit' in help text is not a limit",
          shows("Learn about limits and quotas in the help center."),
          False)
    check("empty text", shows(""), False)

    # -- double-send guard ---------------------------------------------------
    guard = server._prompt_already_present
    check("exact match",
          guard("1+1の答えだけを数字で返してください。",
                ["前の質問", "1+1の答えだけを数字で返してください。"]),
          True)
    check("whitespace-insensitive match",
          guard("hello   world\nfoo", ["hello world foo"]), True)
    check("long prompt, rendered truncated",
          guard("これは二度送り防止のテストです。もう一度言います、"
                "これは二度送り防止のテストです。",
                ["これは二度送り防止のテストです。もう一度言います、"
                 "これは二度…"]), True)
    check("short prompt prefix does NOT match",
          guard("はい", ["はい、お願いします"]), False)
    check("short exact still matches", guard("はい", ["はい"]), True)
    check("unrelated messages",
          guard("全然違うプロンプトのテキストです",
                ["別の会話", "関係ないメッセージ"]), False)
    check("no messages", guard("何か", []), False)
    check("empty prompt never matches", guard("", ["何か"]), False)
    check("blank messages skipped",
          guard("テストプロンプトです", ["", "   "]), False)

    print("all health + retry-guard checks passed")


if __name__ == "__main__":
    main()
