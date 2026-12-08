"""Core-dump suppression: no multi-GiB core.* files, ever again.

Why this exists: Chrome crashes write core dumps into the process
working directory / $HOME. On 2026-12-08, 43 of them (up to
1.5 GiB each) filled the Altare server's home dir to
16.79/15 GiB and the platform refused to start the app at all;
they had to be deleted by hand through the console file manager.

Two defences, both applied by server.py at import time — before
any browser can launch:

  - disable_core_dumps() sets RLIMIT_CORE to (0, 0) for this
    process. Chrome is a child process and inherits the limit,
    so its crashes stop writing core files in the first place.
    Failure NEVER propagates: a platform without setrlimit must
    not block startup.

  - sweep_core_dumps() deletes core.* files left behind by
    earlier runs (e.g. dumps written before this fix shipped)
    from the given directories — in practice the process working
    directory and $HOME. Files only: a directory named core.5 is
    left alone, non-matching names (corex.txt) are left alone,
    and /data (the persistent volume with the logins) is refused
    outright even if passed by mistake.
"""

from __future__ import annotations

import os
import re

# "core" or "core.<digits>" — the shapes the kernel / systemd-coredump
# style patterns and Chrome crashes actually produced here (core.657,
# core.1093, ...). Anything else (corex.txt, core.bak, core.5 as a
# name is fine only when it is a FILE) is not a dump we own.
_CORE_NAME_RE = re.compile(r"^core(?:\.\d+)?$")

# The persistent data volume: profiles/logins live there and a
# sweep must never delete anything under it, whatever the caller
# passes.
_PROTECTED_PREFIXES = ("/data",)


def is_core_dump_name(name: str) -> bool:
    """True for `core` and `core.<digits>` names only."""
    return bool(_CORE_NAME_RE.match(name))


def disable_core_dumps(resource_module=None) -> tuple[bool, str]:
    """Set RLIMIT_CORE to (0, 0). Returns (ok, message); the
    message is what server.py logs after the `[core-dumps]` tag.
    Never raises — a failure to set the limit is a log line,
    not a startup blocker. `resource_module` is injectable for
    tests (a fake recording the call, or one that raises)."""
    if resource_module is None:
        try:
            import resource as resource_module
        except ImportError:
            return False, "resource module unavailable; core dumps NOT disabled"
    try:
        resource_module.setrlimit(resource_module.RLIMIT_CORE, (0, 0))
    except Exception as exc:  # noqa: BLE001 — must never block startup
        return False, f"setrlimit(RLIMIT_CORE, (0, 0)) failed: {exc!r}"
    return True, "RLIMIT_CORE set to 0"


def sweep_core_dumps(directories, *, listdir=None, isfile=None,
                     getsize=None, remove=None) -> dict:
    """Delete pre-existing core.* files from `directories`.

    Returns {"removed": n, "bytes": b, "errors": [...]}. Missing
    or unreadable directories are tolerated silently (boot must
    go on). Directories resolving to a protected prefix (/data)
    are skipped. Only regular files whose NAME matches
    is_core_dump_name are removed; directories and symlinks-to-
    directories are never touched (os.remove on a symlink
    removes the link itself, never its target). The filesystem
    functions are injectable for tests.
    """
    listdir = os.listdir if listdir is None else listdir
    isfile = os.path.isfile if isfile is None else isfile
    getsize = os.path.getsize if getsize is None else getsize
    remove = os.remove if remove is None else remove

    removed = 0
    freed = 0
    errors: list[str] = []
    for directory in directories:
        if not directory:
            continue
        resolved = os.path.realpath(directory)
        if any(resolved == p or resolved.startswith(p + os.sep)
               for p in _PROTECTED_PREFIXES):
            continue
        try:
            names = listdir(directory)
        except OSError:
            continue  # missing dir at boot is normal, not an error
        for name in names:
            if not is_core_dump_name(name):
                continue
            path = os.path.join(directory, name)
            try:
                if not isfile(path):
                    continue  # a directory named core.5 is not a dump
                size = getsize(path)
                remove(path)
            except OSError as exc:
                errors.append(f"{path}: {exc}")
                continue
            removed += 1
            freed += size
    return {"removed": removed, "bytes": freed, "errors": errors}
