"""Checks for multi-account support (DriverRegistry + server tools).

Unit checks (no server, no browser):
  - label sanitisation: valid labels normalised (strip/lowercase);
    traversal and junk ("..", "a/b", "a\\b", "a b", "-x") rejected
  - profile-dir resolution: the default account adopts the LEGACY
    profile dir while it exists and no profiles/default does; a
    profiles/default dir wins once present; named accounts resolve
    to their subdir; with neither dir present, default -> the new
    profiles/default path
  - label discovery from disk (invalid dir names ignored)
  - registry laziness: creating a driver launches NO browser, the
    resolved profile dir is pinned, known_labels merges disk +
    created drivers

TestClient smoke (in-process MCP, throwaway token, tmp profile
dirs — no browser is ever launched):
  - tools/list -> 38 tools, incl. accounts_overview, and the gemini
    tools carry an "account" parameter
  - browser_status -> top-level default-account fields PLUS an
    "accounts" map that includes "default"
  - accounts_overview -> the default account reported down /
    logged_in null WITHOUT launching anything
  - an invalid account label is rejected by a gemini tool

Run with a python that has fastmcp + playwright + httpx installed:
    python3 tests/test_multi_account.py
Exits non-zero on the first failed check.
"""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gemini_driver import (  # noqa: E402
    DriverRegistry,
    discover_account_labels,
    resolve_profile_dir,
    sanitize_account_label,
)


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def check_raises(name, fn):
    try:
        fn()
    except ValueError:
        print(f"ok: {name}")
        return
    raise AssertionError(f"{name}: expected ValueError, none raised")


def unit_checks():
    # -- sanitisation -------------------------------------------------
    check("label None -> default", sanitize_account_label(None), "default")
    check("label '' -> default", sanitize_account_label(""), "default")
    check("label plain", sanitize_account_label("work"), "work")
    check("label normalised", sanitize_account_label("  Work_2 "),
          "work_2")
    check("label digits/dash", sanitize_account_label("alt-2"), "alt-2")
    for bad in ("..", "../etc", "a/b", "a\\b", "a b", "a.b", "-x",
                "_x", "a/b/c", ".", "é"):
        check_raises(f"label rejected: {bad!r}",
                     lambda b=bad: sanitize_account_label(b))

    with tempfile.TemporaryDirectory() as tmp:
        accounts_dir = os.path.join(tmp, "profiles")
        legacy_dir = os.path.join(tmp, "profile")

        # -- resolution: neither dir exists -> new default path -------
        check("resolve default, nothing on disk",
              resolve_profile_dir("default", accounts_dir, legacy_dir),
              os.path.join(accounts_dir, "default"))
        check("resolve named, nothing on disk",
              resolve_profile_dir("work", accounts_dir, legacy_dir),
              os.path.join(accounts_dir, "work"))

        # -- resolution: legacy exists -> adopted in place ------------
        os.makedirs(legacy_dir)
        check("resolve default adopts legacy dir",
              resolve_profile_dir("default", accounts_dir, legacy_dir),
              legacy_dir)
        check("resolve named ignores legacy dir",
              resolve_profile_dir("work", accounts_dir, legacy_dir),
              os.path.join(accounts_dir, "work"))

        # -- resolution: profiles/default exists -> it wins -----------
        os.makedirs(os.path.join(accounts_dir, "default"))
        check("resolve default prefers profiles/default once present",
              resolve_profile_dir("default", accounts_dir, legacy_dir),
              os.path.join(accounts_dir, "default"))

        # -- discovery --------------------------------------------------
        os.makedirs(os.path.join(accounts_dir, "work"))
        os.makedirs(os.path.join(accounts_dir, "Bad Name"))
        os.makedirs(os.path.join(accounts_dir, "..hidden"))
        check("discover labels (invalid names ignored)",
              discover_account_labels(accounts_dir),
              ["default", "work"])
        check("discover with missing accounts dir",
              discover_account_labels(os.path.join(tmp, "nope")),
              ["default"])

        # -- registry: lazy, pinned, merged -----------------------------
        reg = DriverRegistry(accounts_dir=accounts_dir,
                             legacy_profile_dir=legacy_dir,
                             headless=True)
        drv = reg.get("work")
        check("registry driver not launched", drv.is_running, False)
        check("registry driver profile dir",
              drv.profile_dir, os.path.join(accounts_dir, "work"))
        check("registry default resolves to profiles/default",
              reg.get("default").profile_dir,
              os.path.join(accounts_dir, "default"))
        check("registry known labels merge disk + created",
              reg.known_labels(), ["default", "work"])
        check("registry running labels empty", reg.running_labels(), [])
        check_raises("registry rejects bad label",
                     lambda: reg.get("../evil"))


# -- TestClient smoke ---------------------------------------------------

TOKEN = "smoke-test-token-not-the-real-one"

BASE_HEADERS = {"Accept": "application/json, text/event-stream",
                "Content-Type": "application/json"}
AUTH_HEADERS = {**BASE_HEADERS, "Authorization": f"Bearer {TOKEN}"}
INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-03-26",
                         "capabilities": {},
                         "clientInfo": {"name": "smoke", "version": "0"}}}


def _result_payload(response):
    ctype = response.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        for line in response.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:])
        raise AssertionError("SSE response carried no data line")
    return response.json()


def _tool_result(payload):
    """The dict a tool returned, from structuredContent or the
    JSON text content block."""
    result = payload["result"]
    if result.get("structuredContent"):
        return result["structuredContent"]
    for block in result.get("content", []):
        if block.get("type") == "text":
            return json.loads(block["text"])
    raise AssertionError(f"no usable tool result in {payload!r}")


def smoke_checks(tmp):
    os.environ["MCP_TOKEN"] = TOKEN
    os.environ["PROFILE_DIR"] = os.path.join(tmp, "profile")
    os.environ["ACCOUNTS_DIR"] = os.path.join(tmp, "profiles")
    # Isolate the resident watcher's set: the smoke send below is
    # observed "generating", and the watcher must not persist it
    # to the production-default /data/watch.json (a later suite's
    # app would resume it and poll it with a real driver).
    os.environ["WATCH_FILE"] = os.path.join(tmp, "watch.json")

    from starlette.testclient import TestClient

    import server

    app = server.build_app()
    with TestClient(app) as client:
        r = client.post("/mcp", json=INITIALIZE, headers=AUTH_HEADERS)
        check("smoke initialize status", r.status_code, 200)
        session_id = r.headers.get("mcp-session-id")
        headers = {**AUTH_HEADERS, "mcp-session-id": session_id}
        client.post("/mcp",
                    json={"jsonrpc": "2.0",
                          "method": "notifications/initialized"},
                    headers=headers)

        def call(name, arguments, req_id):
            resp = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": req_id,
                      "method": "tools/call",
                      "params": {"name": name, "arguments": arguments}},
                headers=headers)
            check(f"call {name} status", resp.status_code, 200)
            return _tool_result(_result_payload(resp))

        # tools/list: 38 tools, accounts_overview present, account
        # param on the gemini tools.
        r = client.post("/mcp",
                        json={"jsonrpc": "2.0", "id": 2,
                              "method": "tools/list", "params": {}},
                        headers=headers)
        tools = _result_payload(r)["result"]["tools"]
        check("smoke tools/list count", len(tools), 38)
        by_name = {t["name"]: t for t in tools}
        check("gemini_set_task_mode present",
              "gemini_set_task_mode" in by_name, True)
        check("gemini_get_watch present",
              "gemini_get_watch" in by_name, True)
        check("gemini_batch_status present",
              "gemini_batch_status" in by_name, True)
        check("gemini_wait_event present",
              "gemini_wait_event" in by_name, True)
        check("gemini_get_delta present",
              "gemini_get_delta" in by_name, True)
        check("gemini_get_model present",
              "gemini_get_model" in by_name, True)
        check("server_disk_usage present",
              "server_disk_usage" in by_name, True)
        check("server_cleanup_caches present",
              "server_cleanup_caches" in by_name, True)
        check("accounts_overview present",
              "accounts_overview" in by_name, True)
        for name in ("gemini_new_chat", "gemini_list_chats",
                     "gemini_switch_chat", "gemini_send_prompt",
                     "gemini_get_state", "gemini_stop",
                     "gemini_upload_file", "gemini_download_latest",
                     "gemini_screenshot", "browser_screenshot",
                     "browser_page_info", "browser_probe",
                     "browser_login_start", "browser_login_done",
                     "browser_recover", "gemini_get_history",
                     "gemini_health", "gemini_retry",
                     "gemini_get_models", "gemini_get_limits",
                     "gemini_get_agents", "gemini_get_approvals"):
            props = by_name[name]["inputSchema"].get("properties", {})
            check(f"{name} has account param", "account" in props, True)
        send_props = by_name["gemini_send_prompt"]["inputSchema"] \
            .get("properties", {})
        check("gemini_send_prompt has strict_model param",
              "strict_model" in send_props, True)

        # browser_status: legacy top-level fields + accounts map.
        status = call("browser_status", {}, 3)
        check("status top-level browser", status.get("browser"), "down")
        check("status accounts includes default",
              "default" in status.get("accounts", {}), True)
        check("status accounts.default browser",
              status["accounts"]["default"].get("browser"), "down")

        # accounts_overview: default reported from disk only.
        overview = call("accounts_overview", {}, 4)
        entries = {e["account"]: e for e in overview["accounts"]}
        check("overview includes default", "default" in entries, True)
        check("overview default browser",
              entries["default"]["browser"], "down")
        check("overview default logged_in",
              entries["default"]["logged_in"], None)
        check("overview default open_chats",
              entries["default"]["open_chats"], [])

        # The overview/status calls must not have launched anything.
        check("no browser launched by reporting",
              server.registry.running_labels(), [])

        # Disk tools: usage resolves the data dir to the tmp root
        # (the common parent of PROFILE_DIR / ACCOUNTS_DIR) and
        # launches nothing; cleanup with every browser down frees
        # nothing on an empty tree but succeeds, and a planted
        # cache dir in the default profile is reclaimed.
        usage = call("server_disk_usage", {}, 6)
        check("disk usage data_dir", usage.get("data_dir"), tmp)
        check("disk usage has default profile",
              "default" in usage.get("profiles", {}), True)
        check("disk usage launches nothing",
              server.registry.running_labels(), [])
        cache_dir = os.path.join(
            server.registry.profile_dir_for("default"),
            "Default", "Cache")
        os.makedirs(cache_dir, exist_ok=True)
        with open(os.path.join(cache_dir, "blob"), "wb") as fh:
            fh.write(b"x" * 64)
        cleaned = call("server_cleanup_caches", {}, 7)
        check("cleanup freed the planted cache",
              cleaned.get("total_freed_bytes"), 64)
        check("cleanup removed the cache dir",
              os.path.exists(cache_dir), False)
        check("cleanup skipped nobody", cleaned.get("skipped"), [])
        check("cleanup launches nothing",
              server.registry.running_labels(), [])

        # Invalid account label is rejected.
        bad = call("gemini_get_state",
                   {"chat_id": "abcdef123456", "account": "../evil"}, 5)
        check("invalid account rejected", bad.get("error"), "ValueError")

    print("all multi-account smoke checks passed")


def main():
    unit_checks()
    with tempfile.TemporaryDirectory() as tmp:
        smoke_checks(tmp)
    print("all multi-account checks passed")


if __name__ == "__main__":
    main()
