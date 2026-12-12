"""Checks for the disk tooling (disk_tools.py) + Chrome cache caps.

Unit checks (no server, no real browser):
  - resolve_data_dir: DATA_DIR env wins; the common parent of
    PROFILE_DIR / ACCOUNTS_DIR otherwise; PROFILE_DIR's parent
    wins when the two disagree
  - usage walk on a fake tree: sizes attributed correctly to
    top-level data-dir entries and to per-profile breakdowns
    (largest first, top-10 truncation)
  - cleanup deletes ONLY the whitelisted cache locations (profile
    root + Default/) and preserves every login-state file
    byte-for-byte; freed bytes are the caches' exact sum
  - cleanup_profiles skips a profile whose browser is running
    (running set injected) and cleans the down ones
  - path safety: a cache name symlinked OUTSIDE the profile is
    refused and its referent untouched; a symlink resolving
    INSIDE the profile is unlinked, referent preserved
  - launch args: a fake Playwright captures launch_persistent_
    context kwargs for both the headless and the headed path;
    both carry --disk-cache-size / --media-cache-size = 64 MiB

Run with a python that has fastmcp + playwright + httpx installed:
    python3 tests/test_disk_tools.py
Exits non-zero on the first failed check.
"""

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import gemini_driver  # noqa: E402
from disk_tools import (  # noqa: E402
    build_usage_report,
    cleanup_profile,
    cleanup_profiles,
    plan_profile_cleanup,
    process_census,
    read_cgroup_resources,
    resolve_data_dir,
)
from gemini_driver import GeminiDriver  # noqa: E402


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def write(path, size):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"x" * size)


def read(path):
    with open(path, "rb") as fh:
        return fh.read()


# -- resolve_data_dir ---------------------------------------------------

def test_resolve_data_dir():
    check("DATA_DIR env wins",
          resolve_data_dir("/data/profile", "/data/profiles",
                           {"DATA_DIR": "/mnt/data"}),
          "/mnt/data")
    check("common parent of profile dirs",
          resolve_data_dir("/data/profile", "/data/profiles", {}),
          "/data")
    check("profile parent wins on disagreement",
          resolve_data_dir("/a/profile", "/b/profiles", {}), "/a")
    check("blank DATA_DIR ignored",
          resolve_data_dir("/data/profile", "/data/profiles",
                           {"DATA_DIR": "  "}),
          "/data")


# -- usage walk -----------------------------------------------------------

def test_usage_report():
    with tempfile.TemporaryDirectory() as tmp:
        data = os.path.join(tmp, "data")
        default_profile = os.path.join(data, "profile")
        acct1 = os.path.join(data, "profiles", "acct1")
        write(os.path.join(default_profile, "Default", "Cache", "a"), 100)
        write(os.path.join(default_profile, "Default", "Cookies"), 50)
        write(os.path.join(default_profile, "Local State"), 10)
        write(os.path.join(acct1, "Default", "GPUCache", "b"), 200)
        write(os.path.join(acct1, "ShaderCache", "c"), 30)
        write(os.path.join(data, "files", "upload.bin"), 1000)
        write(os.path.join(data, "jobs.json"), 40)

        report = build_usage_report(
            data, [("default", default_profile), ("acct1", acct1)])
        check("report data_dir", report["data_dir"], data)
        check("report total_bytes", report["total_bytes"],
              160 + 230 + 1000 + 40)
        check("top-level attribution",
              [(e["name"], e["bytes"]) for e in report["entries"]],
              [("files", 1000), ("profiles", 230),
               ("profile", 160), ("jobs.json", 40)])
        check("filesystem present",
              report["filesystem"] is not None, True)
        check("filesystem total >= used",
              report["filesystem"]["total"] >= report["filesystem"]["used"],
              True)
        prof = report["profiles"]["default"]
        check("default profile total", prof["total_bytes"], 160)
        check("default profile breakdown",
              [(e["name"], e["bytes"]) for e in prof["entries"]],
              [("Default", 150), ("Local State", 10)])
        acct = report["profiles"]["acct1"]
        check("acct1 profile total", acct["total_bytes"], 230)
        check("acct1 profile breakdown",
              [(e["name"], e["bytes"]) for e in acct["entries"]],
              [("Default", 200), ("ShaderCache", 30)])

        # Top-10 truncation, largest first.
        many = os.path.join(tmp, "many")
        for i in range(12):
            write(os.path.join(many, f"sub{i:02d}", "f"), (i + 1) * 10)
        rep = build_usage_report(tmp, [("many", many)])
        entries = rep["profiles"]["many"]["entries"]
        check("breakdown truncated to 10", len(entries), 10)
        check("breakdown largest first",
              entries[0], {"name": "sub11", "bytes": 120})
        check("breakdown total counts all",
              rep["profiles"]["many"]["total_bytes"],
              sum((i + 1) * 10 for i in range(12)))


# -- cleanup ---------------------------------------------------------------

PROTECTED_FILES = {
    "Cookies": 999,
    "Login Data": 888,
    "Web Data": 777,
    "Preferences": 666,
    "History": 555,
    os.path.join("Default", "Cookies"): 444,
    os.path.join("Default", "Local Storage", "leveldb", "x"): 333,
    os.path.join("Default", "IndexedDB", "y"): 222,
    os.path.join("Default", "Sessions", "z"): 111,
}

CACHE_FILES = {
    os.path.join("Cache", "a"): 100,
    os.path.join("Code Cache", "b"): 50,
    os.path.join("GPUCache", "c"): 25,
    os.path.join("Default", "Cache", "d"): 200,
    os.path.join("Default", "Service Worker", "CacheStorage", "e"): 60,
    os.path.join("Default", "blob_storage", "f"): 10,
    os.path.join("Default", "Crashpad", "reports", "g"): 5,
    os.path.join("Default", "ShaderCache", "h"): 15,
    "BrowserMetrics-1234.tmp": 7,
}


def make_profile(root):
    for rel, size in CACHE_FILES.items():
        write(os.path.join(root, rel), size)
    for rel, size in PROTECTED_FILES.items():
        write(os.path.join(root, rel), size)


def test_cleanup_whitelist():
    with tempfile.TemporaryDirectory() as tmp:
        profile = os.path.join(tmp, "profile")
        make_profile(profile)
        planned = plan_profile_cleanup(profile)
        check("plan finds every cache target", len(planned), 9)
        result = cleanup_profile(profile)
        check("freed bytes are the caches' exact sum",
              result["freed_bytes"], sum(CACHE_FILES.values()))
        check("removed count", len(result["removed"]), 9)
        check("nothing refused", result["refused"], [])
        check("no errors", result["errors"], [])
        for rel in CACHE_FILES:
            check(f"cache file gone: {rel}",
                  os.path.exists(os.path.join(profile, rel)), False)
        for rel, size in PROTECTED_FILES.items():
            path = os.path.join(profile, rel)
            check(f"protected file intact: {rel}",
                  os.path.exists(path) and len(read(path)) == size,
                  True)


def test_cleanup_skips_running():
    with tempfile.TemporaryDirectory() as tmp:
        down = os.path.join(tmp, "down")
        up = os.path.join(tmp, "up")
        make_profile(down)
        make_profile(up)
        outcome = cleanup_profiles(
            [("down-acct", down), ("up-acct", up)],
            running={"up-acct"})
        check("running profile skipped",
              outcome["skipped"],
              [{"account": "up-acct", "reason": "browser running"}])
        check("only the down profile cleaned",
              sorted(outcome["profiles"].keys()), ["down-acct"])
        check("total freed is the down profile's caches",
              outcome["total_freed_bytes"], sum(CACHE_FILES.values()))
        check("running profile's cache untouched",
              os.path.exists(os.path.join(up, "Cache", "a")), True)
        check("down profile's cache gone",
              os.path.exists(os.path.join(down, "Cache", "a")), False)


def test_cleanup_path_safety():
    with tempfile.TemporaryDirectory() as tmp:
        profile = os.path.join(tmp, "profile")
        os.makedirs(os.path.join(profile, "Default"))
        outside = os.path.join(tmp, "outside")
        write(os.path.join(outside, "precious.txt"), 42)
        # Cache -> symlink escaping the profile: must be refused.
        os.symlink(outside, os.path.join(profile, "Cache"))
        # Default/Cache -> symlink resolving INSIDE the profile:
        # the link is unlinked, the referent survives.
        real_cache = os.path.join(profile, "real-cache")
        write(os.path.join(real_cache, "keep.bin"), 24)
        os.symlink(real_cache, os.path.join(profile, "Default", "Cache"))

        result = cleanup_profile(profile)
        refused_paths = [r["path"] for r in result["refused"]]
        check("escaping symlink refused",
              os.path.join(profile, "Cache") in refused_paths, True)
        check("outside referent untouched",
              read(os.path.join(outside, "precious.txt")), b"x" * 42)
        check("escaping link itself left in place",
              os.path.islink(os.path.join(profile, "Cache")), True)
        check("inside symlink unlinked",
              os.path.lexists(os.path.join(profile, "Default", "Cache")),
              False)
        check("inside referent preserved",
              read(os.path.join(real_cache, "keep.bin")), b"x" * 24)


# -- launch cache caps ------------------------------------------------------

class FakeContext:
    async def close(self):
        pass


class FakeChromium:
    def __init__(self, record):
        self._record = record

    async def launch_persistent_context(self, user_data_dir, **kwargs):
        self._record.append(kwargs)
        return FakeContext()


class FakePlaywright:
    def __init__(self, record):
        self.chromium = FakeChromium(record)

    async def stop(self):
        pass


class FakePlaywrightFactory:
    def __init__(self, record):
        self._record = record

    async def start(self):
        return FakePlaywright(self._record)


async def capture_launch_args(headless):
    record = []
    original = gemini_driver.async_playwright
    gemini_driver.async_playwright = \
        lambda: FakePlaywrightFactory(record)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            driver = GeminiDriver(
                profile_dir=os.path.join(tmp, "profile"),
                headless=headless, browser_channel="chromium")
            await driver.start(headless=headless)
            await driver.close()
    finally:
        gemini_driver.async_playwright = original
    check(f"one launch captured (headless={headless})",
          len(record), 1)
    return record[0].get("args", [])


def test_launch_cache_caps():
    check("cache args constant",
          list(GeminiDriver.CACHE_ARGS),
          ["--disk-cache-size=67108864",
           "--media-cache-size=67108864"])
    for headless in (True, False):
        args = asyncio.run(capture_launch_args(headless))
        check(f"disk cache cap (headless={headless})",
              "--disk-cache-size=67108864" in args, True)
        check(f"media cache cap (headless={headless})",
              "--media-cache-size=67108864" in args, True)


def test_cgroup_resources():
    """read_cgroup_resources with injected file reads: v2 values,
    'max' kept as the string, v1 fallback, all-missing nulls,
    derived pids_used_pct only from two ints."""
    v2 = {
        "/sys/fs/cgroup/pids.current": "412\n",
        "/sys/fs/cgroup/pids.max": "1024\n",
        "/sys/fs/cgroup/memory.current": "1073741824\n",
        "/sys/fs/cgroup/memory.max": "max\n",
        "/sys/fs/cgroup/memory.stat":
            "anon 734003200\nfile 340000000\nkernel 12345\n",
    }
    out = read_cgroup_resources(read_text=v2.get)
    check("cgroup v2 pids_current", out["pids_current"], 412)
    check("cgroup v2 pids_max", out["pids_max"], 1024)
    check("cgroup v2 pids_used_pct", out["pids_used_pct"], 40.2)
    check("cgroup v2 memory_current", out["memory_current_bytes"],
          1073741824)
    check("cgroup v2 memory_max 'max' string", out["memory_max_bytes"],
          "max")
    check("cgroup memory anon", out["memory_anon_bytes"], 734003200)
    check("cgroup memory file", out["memory_file_bytes"], 340000000)

    v1_only = {
        "/sys/fs/cgroup/pids/pids.current": "7",
        "/sys/fs/cgroup/pids/pids.max": "100",
        "/sys/fs/cgroup/memory/memory.usage_in_bytes": "2048",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes": "4096",
    }
    out = read_cgroup_resources(read_text=v1_only.get)
    check("cgroup v1 fallback pids", out["pids_current"], 7)
    check("cgroup v1 fallback pct", out["pids_used_pct"], 7.0)
    check("cgroup v1 fallback memory_max", out["memory_max_bytes"],
          4096)

    out = read_cgroup_resources(read_text=lambda path: None)
    check("cgroup all missing", out,
          {"pids_current": None, "pids_max": None,
           "memory_current_bytes": None, "memory_max_bytes": None,
           "memory_anon_bytes": None, "memory_file_bytes": None,
           "memory_kernel_bytes": None, "pids_used_pct": None})

    unlimited = {
        "/sys/fs/cgroup/pids.current": "5",
        "/sys/fs/cgroup/pids.max": "max",
    }
    out = read_cgroup_resources(read_text=unlimited.get)
    check("cgroup unlimited pids_max", out["pids_max"], "max")
    check("cgroup unlimited pct is null", out["pids_used_pct"], None)

    junk = {"/sys/fs/cgroup/pids.current": "not-a-number"}
    out = read_cgroup_resources(read_text=junk.get)
    check("cgroup junk reads null", out["pids_current"], None)


def test_process_census():
    with tempfile.TemporaryDirectory() as tmp:
        def fake(pid, cmdline, threads):
            d = os.path.join(tmp, str(pid))
            os.makedirs(d)
            with open(os.path.join(d, "cmdline"), "wb") as fh:
                fh.write(cmdline.replace(" ", chr(0)).encode())
            with open(os.path.join(d, "status"), "w") as fh:
                fh.write(f"Name:\tx\nThreads:\t{threads}\n")
        fake(1, "/opt/chrome/chrome --type=renderer", 40)
        fake(2, "/opt/chrome/chrome --type=gpu-process", 25)
        fake(3, "/opt/chrome/chrome", 60)
        fake(4, "python3 server.py", 12)
        out = process_census(tmp)
    check("census renderer", out["chrome_renderer"],
          {"processes": 1, "threads": 40})
    check("census gpu", out["chrome_gpu"]["threads"], 25)
    check("census browser", out["chrome_browser"]["threads"], 60)
    check("census python", out["python"]["threads"], 12)


def main():
    test_resolve_data_dir()
    test_usage_report()
    test_cleanup_whitelist()
    test_cleanup_skips_running()
    test_cleanup_path_safety()
    test_launch_cache_caps()
    test_cgroup_resources()
    test_process_census()
    print("all disk-tools checks passed")


if __name__ == "__main__":
    main()
