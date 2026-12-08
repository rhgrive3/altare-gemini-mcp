"""Unit checks for the Chat/Task toggle selection logic.

Covers the class-token signal VERIFIED live on 2026-12-08: the pills
are `gem-segmented-button` custom elements; the selected one carries
the class token `gem-segmented-button-selected`, aria/data/bg are all
empty. Signatures below are the exact before/after pair captured by
the production self-test (digest a4881167).

Run with any python that can import gemini_driver (playwright
installed):  python3 tests/test_toggle_selection.py
Exits non-zero on the first failed check.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gemini_driver import GeminiDriver  # noqa: E402

BASE = "gem-segmented-button gem-segmented-button-size-small"
SELECTED = ("gem-segmented-button gem-segmented-button-selected "
            "gem-segmented-button-size-small")


def sig(cls):
    return {"tag": "gem-segmented-button", "role": None, "class": cls,
            "aria_selected": None, "aria_pressed": None,
            "aria_checked": None, "data_state": None,
            "bg": "rgba(0, 0, 0, 0)", "color": "rgb(31, 31, 31)",
            "font_weight": "400"}


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def main():
    sel = GeminiDriver._signature_selected
    label = GeminiDriver._selected_label

    # Single-pill class signal, both values.
    check("class: selected pill reads True", sel(sig(SELECTED)), True)
    check("class: plain pill reads False", sel(sig(BASE)), False)

    # The live pair, both directions (Chat->Task click and back).
    before = {"Chat": sig(SELECTED), "Task": sig(BASE)}
    after = {"Chat": sig(BASE), "Task": sig(SELECTED)}
    check("pair before click: Chat selected", label(before), "Chat")
    check("pair after click: Task selected", label(after), "Task")

    # Never fake it: neither or both selected decides nothing.
    check("pair none selected: undecided",
          label({"Chat": sig(BASE), "Task": sig(BASE)}), None)
    check("pair both selected: undecided",
          label({"Chat": sig(SELECTED), "Task": sig(SELECTED)}), None)

    # No class evidence at all stays undecided at the pill level.
    check("no signature: None", sel(None), None)
    check("empty class: None", sel(sig("")), None)

    # Earlier signals still win over the class list.
    aria = sig(BASE)
    aria["aria_selected"] = "true"
    check("aria-selected beats plain class", sel(aria), True)
    aria_off = sig(SELECTED)
    aria_off["aria_selected"] = "false"
    check("aria-selected=false beats -selected class",
          sel(aria_off), False)

    print("all toggle-selection checks passed")


if __name__ == "__main__":
    main()
