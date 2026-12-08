"""Checks for models/limits extraction (feature 6).

The live picker/menu work needs a browser; what must never be
wrong is the extraction honesty: GeminiDriver._extract_limit_info
returns the UI's own lines or nulls — never invented numbers.

Fixtures:
  - an EN limit banner with a reset time -> both fields
  - a JP limit banner + JP reset line -> both fields
  - a reset line with no when (e.g. "Reset your password") -> null
  - ordinary app text -> both null
  - only a reset line -> usage_limit_text stays null

Also syntax-checks _MODELS_JS / _USER_MESSAGES_JS with node when
available (they are calibrated blind and must at least parse).

Run:  python3 tests/test_models_limits.py
Exits non-zero on the first failed check.
"""

import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gemini_driver import GeminiDriver  # noqa: E402

extract = GeminiDriver._extract_limit_info


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def main():
    en = ("Gemini\nNeon\n"
          "You've reached your usage limit for Gemini.\n"
          "Your limit resets at 12:00 AM on Dec 9.\n"
          "Chat Task")
    info = extract(en)
    check("EN usage_limit_text", info["usage_limit_text"],
          "You've reached your usage limit for Gemini.")
    check("EN reset_time_text", info["reset_time_text"],
          "Your limit resets at 12:00 AM on Dec 9.")

    jp = ("Gemini に相談\n"
          "利用上限に達しました。\n"
          "次回リセット: 12月9日 9:00\n")
    info = extract(jp)
    check("JP usage_limit_text", info["usage_limit_text"],
          "利用上限に達しました。")
    check("JP reset_time_text", info["reset_time_text"],
          "次回リセット: 12月9日 9:00")

    info = extract("Settings\nReset your password\nHelp")
    check("reset without a when -> null", info["reset_time_text"],
          None)
    check("no limit line -> null", info["usage_limit_text"], None)

    info = extract("何から始めますか？\nNeon\nChat\nTask\n")
    check("ordinary text: limit null", info["usage_limit_text"],
          None)
    check("ordinary text: reset null", info["reset_time_text"], None)

    info = extract("Your limit resets tomorrow at 9 AM.")
    check("reset-only: limit null", info["usage_limit_text"], None)
    check("reset-only: reset found", info["reset_time_text"],
          "Your limit resets tomorrow at 9 AM.")

    check("empty text", extract(""),
          {"usage_limit_text": None, "reset_time_text": None})

    # JS syntax (node, when available): the blind-written snippets
    # must at least parse.
    node = shutil.which("node")
    if node:
        src = open(os.path.join(os.path.dirname(__file__), "..",
                                "gemini_driver.py"),
                   encoding="utf-8").read()
        import re
        for name in ("_MODELS_JS", "_USER_MESSAGES_JS",
                     "_ACCOUNT_CHIP_JS", "_MODEL_PICKER_TEXT_JS",
                     "_MODEL_PICKER_TAG_JS"):
            m = re.search(name + r' = """([\s\S]*?)"""', src)
            assert m, f"{name} not found"
            proc = subprocess.run(
                [node, "-e",
                 "new Function('return (' + "
                 "require('fs').readFileSync(0, 'utf8') + ')')"],
                input=m.group(1), capture_output=True, text=True)
            check(f"{name} parses", proc.returncode, 0)
    else:
        print("skip: node not available for JS syntax checks")

    print("all models/limits checks passed")


if __name__ == "__main__":
    main()
