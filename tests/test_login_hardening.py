"""Unit checks for the login-handover hardening (2026-12-08 round).

Covers, with NO real browser and NO real process ever killed:
  - match_vnc_pids over fake /proc cmdlines: our Xvnc :100 matches;
    the platform's :99 does not; a ":1000" token does not match ":100"
  - match_chrome_pids_for_profile over fake cmdlines: Chrome /
    Chromium / headless_shell processes with EXACTLY the target
    --user-data-dir match; another account's profile does not; a
    profile path that is a PREFIX of the target does not; Playwright's
    node driver never matches even when its argv mentions the path
  - _remove_stale_profile_locks: locks survive while a Chrome using
    the profile is live; with no live Chrome the three singleton
    files are removed and unrelated files are untouched
  - _interpret_chip_facts: the sidebar-footer account chip is True;
    an avatar elsewhere / no avatar / no facts are all None
    (tri-state honesty — detection never guesses)

Run with a python that can import gemini_driver (playwright
installed):  python3 tests/test_login_hardening.py
Exits non-zero on the first failed check.
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gemini_driver import (  # noqa: E402
    GeminiDriver,
    match_chrome_pids_for_profile,
    match_vnc_pids,
)

RHGRIVE = "/data/profiles/rhgrive"
DEFAULT = "/data/profiles/default"

ENTRIES = [
    # Our Xvnc and the platform's.
    (101, ["/usr/bin/Xvnc", ":100", "-rfbport", "5901",
           "-SecurityTypes", "None"]),
    (102, ["/usr/bin/Xvnc", ":99", "-rfbport", "5900"]),
    (103, ["/usr/bin/Xvnc", ":1000"]),
    # Chrome processes on the rhgrive profile.
    (201, ["/opt/google/chrome/chrome",
           f"--user-data-dir={RHGRIVE}", "--no-sandbox"]),
    (202, ["/usr/lib/chromium/chromium", "--type=zygote",
           f"--user-data-dir={RHGRIVE}"]),
    (203, ["/root/.cache/ms-playwright/chromium_headless_shell-1234/"
           "chrome-linux/headless_shell",
           f"--user-data-dir={RHGRIVE}"]),
    # Another account's Chrome — must never be selected.
    (204, ["/opt/google/chrome/chrome",
           f"--user-data-dir={DEFAULT}", "--no-sandbox"]),
    # Playwright's node driver mentioning the profile path in argv:
    # not a browser process, must never match.
    (205, ["/usr/bin/node", "/ms-playwright/driver/package/cli.js",
           "run-driver", f"--user-data-dir={RHGRIVE}"]),
    # Unrelated process.
    (206, ["/usr/bin/python3", "server.py"]),
]


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def main():
    # -- VNC matching -------------------------------------------------
    check("vnc :100 matches only ours",
          match_vnc_pids(ENTRIES, ":100"), [101])
    check("vnc :99 matches only the platform's",
          match_vnc_pids(ENTRIES, ":99"), [102])
    check("vnc unknown display matches nothing",
          match_vnc_pids(ENTRIES, ":55"), [])

    # -- Chrome-for-profile matching ----------------------------------
    check("chrome pids for rhgrive profile",
          match_chrome_pids_for_profile(ENTRIES, RHGRIVE),
          [201, 202, 203])
    check("chrome pids for default profile",
          match_chrome_pids_for_profile(ENTRIES, DEFAULT), [204])
    check("prefix profile path matches nothing",
          match_chrome_pids_for_profile(ENTRIES, "/data/profiles/rhg"),
          [])
    check("empty profile dir matches nothing",
          match_chrome_pids_for_profile(ENTRIES, ""), [])
    check("unknown profile matches nothing",
          match_chrome_pids_for_profile(ENTRIES, "/data/profiles/nope"),
          [])

    # -- stale lock removal -------------------------------------------
    with tempfile.TemporaryDirectory() as profile:
        for name in ("SingletonLock", "SingletonSocket",
                     "SingletonCookie", "Preferences"):
            with open(os.path.join(profile, name), "w") as fh:
                fh.write("x")
        removed = GeminiDriver._remove_stale_profile_locks(
            profile, live_pids=[201])
        check("locks kept while Chrome lives", removed, [])
        check("lock file still present",
              os.path.exists(os.path.join(profile, "SingletonLock")),
              True)
        removed = GeminiDriver._remove_stale_profile_locks(
            profile, live_pids=[])
        check("locks removed when no Chrome lives",
              sorted(removed),
              ["SingletonCookie", "SingletonLock", "SingletonSocket"])
        check("unrelated file untouched",
              os.path.exists(os.path.join(profile, "Preferences")),
              True)
        check("second sweep is a no-op",
              GeminiDriver._remove_stale_profile_locks(profile, []),
              [])

    # -- chip facts interpretation ------------------------------------
    interp = GeminiDriver._interpret_chip_facts
    check("chip in footer -> True",
          interp({"avatar_in_footer": True, "avatar_anywhere": True,
                  "chip_text": "あああっっq Pro"}), True)
    check("avatar only elsewhere -> None",
          interp({"avatar_in_footer": False, "avatar_anywhere": True,
                  "chip_text": ""}), None)
    check("no avatar -> None",
          interp({"avatar_in_footer": False,
                  "avatar_anywhere": False, "chip_text": ""}), None)
    check("empty facts -> None", interp({}), None)
    check("no facts -> None", interp(None), None)

    print("all login-hardening checks passed")


if __name__ == "__main__":
    main()
