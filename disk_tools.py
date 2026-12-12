"""Disk-usage reporting and Chrome-cache cleanup for the data dir.

Why this exists: the Altare data folder is capped at 15 GiB and on
2026-12-08 it read 14.26 GiB used. The persistent part of /data is
the Chrome profiles (one per Google account) plus uploads and the
jobs/approvals JSON files. Chrome profiles grow mostly through
their caches, so this module provides:

  - resolve_data_dir()  — where the data dir is, resolved the same
    way server.py resolves PROFILE_DIR / ACCOUNTS_DIR (both live
    directly under it), with a DATA_DIR env override.
  - build_usage_report() — read-only size attribution: per
    top-level entry of the data dir, and per profile a breakdown
    by immediate child name, so an operator can SEE what eats the
    disk before deleting anything.
  - cleanup_profiles() / cleanup_profile() — delete ONLY a fixed
    whitelist of cache locations inside profiles whose browser is
    down. Login state (Cookies, Login Data, Local Storage,
    IndexedDB, Preferences, ...) is never on the list, so a
    cleanup cannot log anyone out.
  - read_cgroup_resources() — the container's cgroup PID/memory
    readings behind gemini_health's "resources" object (is a
    launch failure a PID-budget problem or a memory problem?).

Everything here is pure filesystem work — no browser is launched
and no Playwright import is needed — so the functions are unit
tested against fake trees (tests/test_disk_tools.py).

Path safety: every deletion target is resolved and must stay
inside its (resolved) profile dir; a cache name that is a symlink
pointing outside the profile is refused, never followed.
"""

from __future__ import annotations

import glob
import os
import shutil

# ---------------------------------------------------------------------------
# Data-dir resolution
# ---------------------------------------------------------------------------

def resolve_data_dir(profile_dir: str, accounts_dir: str,
                     environ: dict | None = None) -> str:
    """Resolve the data dir (the Altare data folder, /data).

    DATA_DIR in the environment wins when set. Otherwise the data
    dir is the common parent of the profile locations: PROFILE_DIR
    (/data/profile) and ACCOUNTS_DIR (/data/profiles) both live
    directly under it in every supported layout. When the two
    parents disagree (a hand-rolled layout), PROFILE_DIR's parent
    wins — it holds the original default-account login."""
    env = os.environ if environ is None else environ
    explicit = str(env.get("DATA_DIR") or "").strip()
    if explicit:
        return os.path.abspath(explicit)
    parents = []
    for path in (profile_dir, accounts_dir):
        if path:
            parents.append(os.path.dirname(os.path.abspath(path)))
    if not parents:
        return os.path.abspath(os.sep + "data")
    if len(parents) == 2 and parents[0] == parents[1]:
        return parents[0]
    return parents[0]


# ---------------------------------------------------------------------------
# Size walks (read-only)
# ---------------------------------------------------------------------------

def tree_size(path: str) -> int:
    """Total bytes of a file or a directory tree. Symlinks are
    counted as their own link size and never followed (a profile
    must not be able to inflate — or incriminate — some other
    tree). Unreadable / vanishing entries count as 0: this is a
    report, not an audit."""
    try:
        if os.path.islink(path) or not os.path.isdir(path):
            return os.path.getsize(path)
    except OSError:
        return 0
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                continue
    return total


def breakdown(path: str, limit: int = 10) -> dict:
    """Size attribution for one directory: every immediate child
    (subdirectory sized recursively, loose file by its own size),
    sorted largest first and truncated to `limit` entries, plus
    the directory's total. Child names are the keys an operator
    recognises ("Default", "Cache", "Local Storage", ...)."""
    entries = []
    total = 0
    try:
        children = sorted(os.listdir(path))
    except OSError:
        children = []
    for name in children:
        size = tree_size(os.path.join(path, name))
        total += size
        entries.append({"name": name, "bytes": size})
    entries.sort(key=lambda e: (-e["bytes"], e["name"]))
    return {"path": path, "total_bytes": total,
            "entries": entries[:limit]}


def disk_usage_fraction(path: str) -> float | None:
    """Used fraction (0..1) of the filesystem holding `path`,
    via shutil.disk_usage — the cheap server-level fact behind
    gemini_health's disk_full classification (P1-6). None when
    the filesystem cannot be read. No tree walk: this is the
    filesystem's own accounting, not our attribution."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    if usage.total <= 0:
        return None
    return usage.used / usage.total


# ---------------------------------------------------------------------------
# cgroup resource readings (gemini_health.resources)
#
# The container's own PID and memory budgets, read from cgroupfs.
# These answer the question live supervision kept asking during
# the pthread_create launch failures: is the launch dying on the
# PID budget (zombie Chrome processes pile up against
# pids.max) or on memory? Read-only; every missing/unreadable
# file reads as None — the reader never guesses.
# ---------------------------------------------------------------------------

# (result key, v2 path, v1 path) for each reading. v2 is the
# unified hierarchy; the v1 fallbacks are the per-controller
# mounts, used only when the v2 file is absent.
_CGROUP_FILES = (
    ("pids_current",
     "/sys/fs/cgroup/pids.current",
     "/sys/fs/cgroup/pids/pids.current"),
    ("pids_max",
     "/sys/fs/cgroup/pids.max",
     "/sys/fs/cgroup/pids/pids.max"),
    ("memory_current_bytes",
     "/sys/fs/cgroup/memory.current",
     "/sys/fs/cgroup/memory/memory.usage_in_bytes"),
    ("memory_max_bytes",
     "/sys/fs/cgroup/memory.max",
     "/sys/fs/cgroup/memory/memory.limit_in_bytes"),
)


def _read_text_default(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def _parse_cgroup_value(raw: str | None):
    """One cgroup file's content -> int, the string "max", or
    None. cgroupfs writes plain integers for current/limit
    values and the literal "max" for an unlimited v2 limit;
    "max" is reported AS the string (an unlimited budget is a
    different fact from an unreadable file, which is None).
    Anything unparsable is None — honest over clever."""
    if raw is None:
        return None
    text = raw.strip()
    if text == "max":
        return "max"
    try:
        return int(text)
    except ValueError:
        return None


def read_cgroup_resources(read_text=None) -> dict:
    """The container's cgroup PID/memory readings:
    {pids_current, pids_max, memory_current_bytes,
    memory_max_bytes, pids_used_pct}. Each value is an int, the
    string "max" (unlimited limit), or None (file absent or
    unreadable). pids_used_pct is derived only when both PID
    values are ints (rounded to 0.1). `read_text(path) -> str |
    None` is injectable for tests; the default reads the real
    cgroupfs, v2 paths first with v1 fallbacks."""
    read = read_text or _read_text_default
    out: dict = {}
    for key, v2_path, v1_path in _CGROUP_FILES:
        raw = read(v2_path)
        if raw is None:
            raw = read(v1_path)
        out[key] = _parse_cgroup_value(raw)
    # memory.current counts page cache too, so a near-ceiling
    # reading can be mostly reclaimable file cache rather than
    # real pressure (2026-12-12: 4.44/4.72 GB with two browsers
    # up — anon vs file was indistinguishable). memory.stat
    # splits it: anon is the unreclaimable part that matters.
    stat_raw = read("/sys/fs/cgroup/memory.stat")
    stat = {}
    if stat_raw:
        for line in stat_raw.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                stat[parts[0]] = int(parts[1])
    out["memory_anon_bytes"] = stat.get("anon")
    out["memory_file_bytes"] = stat.get("file")
    out["memory_kernel_bytes"] = stat.get("kernel")
    current, maximum = out["pids_current"], out["pids_max"]
    if isinstance(current, int) and isinstance(maximum, int) \
            and maximum > 0:
        out["pids_used_pct"] = round(100.0 * current / maximum, 1)
    else:
        out["pids_used_pct"] = None
    return out


def process_census(proc_root: str = "/proc") -> dict:
    """Thread census by process category, from /proc.

    pids.current counts THREADS, and the recurring ceiling
    hits (492/512, 507/512) could not be attributed from the
    cgroup totals alone. Categories: chrome renderer / gpu /
    utility / zygote / browser (by --type=), python, other.
    Each value is {"processes": n, "threads": n}. Unreadable
    entries are skipped; never raises."""
    census: dict[str, dict] = {}
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return census
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, entry, "cmdline"),
                      "rb") as fh:
                cmdline = fh.read().decode("utf-8", "replace")
            threads = 1
            with open(os.path.join(proc_root, entry, "status"),
                      encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("Threads:"):
                        threads = int(line.split()[1])
                        break
        except (OSError, ValueError, IndexError):
            continue
        if "chrome" in cmdline or "chromium" in cmdline:
            category = "chrome_browser"
            for kind in ("renderer", "gpu-process", "utility",
                         "zygote"):
                if f"--type={kind}" in cmdline:
                    category = f"chrome_{kind.replace('-process', '')}"
                    break
        elif "python" in cmdline:
            category = "python"
        else:
            category = "other"
        bucket = census.setdefault(
            category, {"processes": 0, "threads": 0})
        bucket["processes"] += 1
        bucket["threads"] += threads
    return census


def build_usage_report(data_dir: str,
                       profiles: list[tuple[str, str]]) -> dict:
    """The server_disk_usage payload.

    `profiles` is [(account label, profile dir), ...] as resolved
    by the server's registry (the default account may live OUTSIDE
    accounts_dir — it adopts the legacy PROFILE_DIR — so profiles
    are passed in, never re-derived here).

    Returns {data_dir, filesystem: {total, used, free} | None,
    total_bytes, entries: [top-level breakdown], profiles:
    {label: breakdown}}. Pure disk reads; launches nothing."""
    report: dict = {"data_dir": data_dir}
    try:
        usage = shutil.disk_usage(data_dir)
        report["filesystem"] = {"total": usage.total,
                                "used": usage.used,
                                "free": usage.free}
    except OSError:
        report["filesystem"] = None
    top = breakdown(data_dir, limit=100)
    report["total_bytes"] = top["total_bytes"]
    report["entries"] = top["entries"]
    per_profile = {}
    for label, path in profiles:
        per_profile[label] = breakdown(path)
    report["profiles"] = per_profile
    return report


# ---------------------------------------------------------------------------
# Cache cleanup
#
# The whitelist is the whole safety story: ONLY the relative paths
# below are ever deleted, each tried at the profile root and under
# "Default/" (Chrome keeps most of them in the profile's Default
# folder; some builds put GPU/shader caches at the root). Anything
# not on this list — Cookies, Login Data, Web Data, Preferences,
# Local Storage, IndexedDB, Sessions, History — is login state or
# user data and is never touched.
# ---------------------------------------------------------------------------

CACHE_SUBPATHS: tuple[str, ...] = (
    "Cache",
    "Code Cache",
    "GPUCache",
    "ShaderCache",
    "GrShaderCache",
    "DawnCache",
    "blob_storage",
    os.path.join("Service Worker", "CacheStorage"),
    os.path.join("Crashpad", "reports"),
)

# Chrome's metrics writer leaves temp files next to the profile
# root (and in Default/) while running; stale ones are garbage.
BROWSERMETRICS_TMP_PATTERN = "BrowserMetrics*.tmp"

# Defensive second gate: even if a future whitelist entry were
# mis-aimed, a target whose final component is one of these names
# is refused outright.
PROTECTED_NAMES = frozenset({
    "Cookies", "Cookies-journal", "Login Data", "Login Data-journal",
    "Web Data", "Web Data-journal", "Preferences", "Secure Preferences",
    "Local Storage", "Session Storage", "IndexedDB", "Sessions",
    "History", "History-journal", "Bookmarks", "Favicons",
})


def _profile_bases(profile_dir: str) -> list[str]:
    """The roots cache locations are tried under: the profile dir
    itself and its Default/ folder (when present)."""
    bases = [profile_dir]
    default_dir = os.path.join(profile_dir, "Default")
    if os.path.isdir(default_dir):
        bases.append(default_dir)
    return bases


def plan_profile_cleanup(profile_dir: str) -> list[str]:
    """Absolute paths that cleanup_profile WOULD delete for one
    profile: every whitelisted cache location that currently
    exists, at the profile root and under Default/, plus stale
    BrowserMetrics temp files. Existence only — safety resolution
    happens at deletion time."""
    targets: list[str] = []
    for base in _profile_bases(profile_dir):
        for sub in CACHE_SUBPATHS:
            candidate = os.path.join(base, sub)
            if os.path.lexists(candidate):
                targets.append(candidate)
        for tmp in sorted(glob.glob(os.path.join(
                base, BROWSERMETRICS_TMP_PATTERN))):
            if os.path.isfile(tmp):
                targets.append(tmp)
    return targets


def _delete_target(target: str) -> int:
    """Delete one planned target, returning the bytes it held.
    A symlink is unlinked itself (its referent is never removed
    through the link); a real directory goes via rmtree; a file
    via unlink."""
    size = tree_size(target)
    if os.path.islink(target) or not os.path.isdir(target):
        os.unlink(target)
    else:
        shutil.rmtree(target)
    return size


def cleanup_profile(profile_dir: str) -> dict:
    """Delete the whitelisted caches of ONE profile whose browser
    is down (the caller enforces the down check — see
    cleanup_profiles). Every target is resolved first and must
    stay inside the resolved profile dir; anything escaping (a
    cache name symlinked outside) is refused, not followed.
    Returns {profile_dir, freed_bytes, removed, refused, errors}."""
    result: dict = {"profile_dir": profile_dir, "freed_bytes": 0,
                    "removed": [], "refused": [], "errors": []}
    root = os.path.realpath(profile_dir)
    for target in plan_profile_cleanup(profile_dir):
        resolved = os.path.realpath(target)
        if os.path.basename(resolved) in PROTECTED_NAMES:
            result["refused"].append(
                {"path": target, "reason": "protected name"})
            continue
        if resolved != root and not resolved.startswith(root + os.sep):
            result["refused"].append(
                {"path": target,
                 "reason": "resolves outside the profile dir"})
            continue
        try:
            freed = _delete_target(target)
        except OSError as exc:
            result["errors"].append(
                {"path": target, "error": str(exc)})
            continue
        result["freed_bytes"] += freed
        result["removed"].append(target)
    return result


def cleanup_profiles(profiles: list[tuple[str, str]],
                     running: set[str]) -> dict:
    """Cleanup orchestration for server_cleanup_caches.

    `profiles` is [(account label, profile dir), ...]; `running`
    is the set of labels whose browser is currently up. A running
    profile is SKIPPED untouched — deleting cache files from under
    a live Chrome would corrupt its in-flight state — and reported
    in "skipped". Down profiles go through cleanup_profile.
    Returns {profiles: {label: cleanup_profile result}, skipped:
    [{account, reason}], total_freed_bytes}."""
    results: dict = {}
    skipped: list[dict] = []
    total = 0
    for label, path in profiles:
        if label in running:
            skipped.append({"account": label,
                            "reason": "browser running"})
            continue
        outcome = cleanup_profile(path)
        outcome = {"account": label, **outcome}
        results[label] = outcome
        total += outcome["freed_bytes"]
    return {"profiles": results, "skipped": skipped,
            "total_freed_bytes": total}
