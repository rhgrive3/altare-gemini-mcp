"""Checks for core-dump suppression (core_guard.py).

Context: on 2026-12-08, 43 Chrome core dumps (core.*, up to
1.5 GiB each) filled the Altare server's home dir to
16.79/15 GiB and the platform refused to start the app. The
guard has two halves, both exercised here without a server or
a browser:

  - disable_core_dumps: a fake `resource` module records the
    setrlimit(RLIMIT_CORE, (0, 0)) call; a fake whose setrlimit
    raises must produce (False, message), never an exception —
    the guard must not be able to block startup. The real call
    on this host succeeds too.
  - is_core_dump_name: only `core` and `core.<digits>` match.
  - sweep_core_dumps on a real temp tree: removes core.123 and
    core, preserves corex.txt, a DIRECTORY named core.5 (and
    the file inside it), and a core.77 in a directory that was
    not in the sweep list; missing dirs are tolerated; the
    returned counts/bytes are exact.
  - sweep with injected listdir/remove/getsize: the injected
    list drives the sweep, an OSError from listdir is
    tolerated, and a directory under /data is refused without
    listdir ever being called for it.

Run with the venv python:
    python3 tests/test_core_guard.py
Exits non-zero on the first failed check.
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core_guard import (  # noqa: E402
    disable_core_dumps,
    is_core_dump_name,
    sweep_core_dumps,
)


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def check_true(name, cond, detail=""):
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok: {name}")


def write(path, data: bytes):
    with open(path, "wb") as fh:
        fh.write(data)


# ---------------------------------------------------------------------------
# disable_core_dumps
# ---------------------------------------------------------------------------

class FakeResource:
    RLIMIT_CORE = 4  # arbitrary sentinel, must be passed through

    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def setrlimit(self, which, limits):
        self.calls.append((which, limits))
        if self.fail:
            raise ValueError("operation not permitted (fake)")


def test_disable_with_fake_resource():
    fake = FakeResource()
    ok, msg = disable_core_dumps(fake)
    check("disable: ok flag", ok, True)
    check("disable: message", msg, "RLIMIT_CORE set to 0")
    check("disable: setrlimit called with (RLIMIT_CORE, (0, 0))",
          fake.calls, [(FakeResource.RLIMIT_CORE, (0, 0))])


def test_disable_failure_never_raises():
    fake = FakeResource(fail=True)
    ok, msg = disable_core_dumps(fake)  # must not raise
    check("disable failure: ok flag", ok, False)
    check_true("disable failure: message reports the failure",
               "failed" in msg, msg)


def test_disable_real_resource():
    ok, msg = disable_core_dumps()
    check("disable real: ok flag", ok, True)
    check("disable real: message", msg, "RLIMIT_CORE set to 0")


# ---------------------------------------------------------------------------
# is_core_dump_name
# ---------------------------------------------------------------------------

def test_name_matching():
    for name in ("core", "core.5", "core.123", "core.11671"):
        check_true(f"name matches: {name}", is_core_dump_name(name))
    for name in ("corex.txt", "core.bak", "core.", "core.12a",
                 "xcore.1", "CORE.1", "core.1.2", ""):
        check_true(f"name rejected: {name!r}", not is_core_dump_name(name))


# ---------------------------------------------------------------------------
# sweep_core_dumps on a real tree
# ---------------------------------------------------------------------------

def test_sweep_real_tree():
    root = tempfile.mkdtemp(prefix="core-guard-")
    dir_a = os.path.join(root, "a")
    dir_b = os.path.join(root, "b")
    dir_c = os.path.join(root, "c")  # never swept
    for d in (dir_a, dir_b, dir_c):
        os.makedirs(d)
    write(os.path.join(dir_a, "core.123"), b"x" * 100)
    write(os.path.join(dir_a, "core"), b"y" * 50)
    write(os.path.join(dir_a, "corex.txt"), b"keep")
    write(os.path.join(dir_a, "other.txt"), b"keep")
    core_dir = os.path.join(dir_a, "core.5")  # a DIRECTORY with a dump name
    os.makedirs(core_dir)
    write(os.path.join(core_dir, "inside.txt"), b"keep")
    write(os.path.join(dir_b, "core.9"), b"z" * 10)
    write(os.path.join(dir_c, "core.77"), b"not swept")

    missing = os.path.join(root, "does-not-exist")
    result = sweep_core_dumps([dir_a, missing, dir_b])

    check("sweep: removed count", result["removed"], 3)
    check("sweep: freed bytes", result["bytes"], 160)
    check("sweep: no errors", result["errors"], [])
    check_true("sweep: core.123 gone",
               not os.path.exists(os.path.join(dir_a, "core.123")))
    check_true("sweep: core gone",
               not os.path.exists(os.path.join(dir_a, "core")))
    check_true("sweep: core.9 gone",
               not os.path.exists(os.path.join(dir_b, "core.9")))
    check_true("sweep: corex.txt preserved",
               os.path.exists(os.path.join(dir_a, "corex.txt")))
    check_true("sweep: other.txt preserved",
               os.path.exists(os.path.join(dir_a, "other.txt")))
    check_true("sweep: directory core.5 preserved",
               os.path.isdir(core_dir))
    check_true("sweep: file inside core.5 preserved",
               os.path.exists(os.path.join(core_dir, "inside.txt")))
    check_true("sweep: core.77 outside the swept dirs preserved",
               os.path.exists(os.path.join(dir_c, "core.77")))


def test_sweep_empty_and_missing_only():
    missing = os.path.join(tempfile.gettempdir(), "core-guard-nope-xyz")
    result = sweep_core_dumps([missing, ""])
    check("sweep missing-only: removed", result["removed"], 0)
    check("sweep missing-only: bytes", result["bytes"], 0)


# ---------------------------------------------------------------------------
# sweep_core_dumps with injected filesystem functions
# ---------------------------------------------------------------------------

def test_sweep_injected():
    listed = {"/home/x": ["core.1", "keep.txt", "core"],
              "/home/y": ["core.42"]}
    removed_paths = []

    def fake_listdir(d):
        return listed[d]

    def fake_remove(p):
        removed_paths.append(p)

    result = sweep_core_dumps(
        ["/home/x", "/home/y"],
        listdir=fake_listdir,
        isfile=lambda p: True,
        getsize=lambda p: 7,
        remove=fake_remove,
    )
    check("injected sweep: removed", result["removed"], 3)
    check("injected sweep: bytes", result["bytes"], 21)
    check("injected sweep: paths", sorted(removed_paths),
          ["/home/x/core", "/home/x/core.1", "/home/y/core.42"])


def test_sweep_injected_listdir_error_tolerated():
    def boom(d):
        raise OSError("permission denied (fake)")

    result = sweep_core_dumps(["/home/x"], listdir=boom,
                               isfile=lambda p: True,
                               getsize=lambda p: 1,
                               remove=lambda p: None)
    check("injected sweep OSError: removed", result["removed"], 0)


def test_sweep_refuses_data_dir():
    called = []

    def recording_listdir(d):
        called.append(d)
        return ["core.1"]

    result = sweep_core_dumps(
        ["/data", "/data/profiles"],
        listdir=recording_listdir,
        isfile=lambda p: True,
        getsize=lambda p: 1,
        remove=lambda p: None,
    )
    check("data guard: removed", result["removed"], 0)
    check("data guard: listdir never called", called, [])


def main():
    test_disable_with_fake_resource()
    test_disable_failure_never_raises()
    test_disable_real_resource()
    test_name_matching()
    test_sweep_real_tree()
    test_sweep_empty_and_missing_only()
    test_sweep_injected()
    test_sweep_injected_listdir_error_tolerated()
    test_sweep_refuses_data_dir()
    print("ALL CORE-GUARD CHECKS PASSED")


if __name__ == "__main__":
    main()
