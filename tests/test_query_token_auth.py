"""Smoke checks for QueryTokenAuthMiddleware (server.py).

ChatGPT's custom-MCP UI has no bearer-token field, so the server
also accepts the token as /mcp?token=<MCP_TOKEN> and the middleware
turns it into the usual Authorization header. Checks:
  1. POST /mcp initialize, correct ?token=, no header -> NOT 401
  2. POST /mcp initialize, wrong ?token=              -> 401
  3. POST /mcp initialize, no token at all            -> 401
  4. POST /mcp initialize, bearer header              -> 200
  5. tools/list with header auth                      -> 35 tools

Run with a python that has fastmcp + playwright + httpx installed:
    python3 tests/test_query_token_auth.py
Uses a throwaway MCP_TOKEN; the real token is never needed here.
Exits non-zero on the first failed check.
"""

import json
import os
import sys
import tempfile

TOKEN = "smoke-test-token-not-the-real-one"
os.environ["MCP_TOKEN"] = TOKEN
# Keep the resident watcher's persisted set out of the production
# default (/data/watch.json): the app lifespan starts the watcher
# under TestClient, and it must find an empty, throwaway set.
os.environ["WATCH_FILE"] = os.path.join(
    tempfile.mkdtemp(prefix="gemini-mcp-qta-"), "watch.json")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from starlette.testclient import TestClient  # noqa: E402

import server  # noqa: E402

BASE_HEADERS = {"Accept": "application/json, text/event-stream",
                "Content-Type": "application/json"}
AUTH_HEADERS = {**BASE_HEADERS, "Authorization": f"Bearer {TOKEN}"}
INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-03-26",
                         "capabilities": {},
                         "clientInfo": {"name": "smoke", "version": "0"}}}


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def _result_payload(response):
    """Extract the JSON-RPC payload from a streamable-HTTP response
    (plain JSON or an SSE `data:` line)."""
    ctype = response.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        for line in response.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:])
        raise AssertionError("SSE response carried no data line")
    return response.json()


def main():
    app = server.build_app()
    with TestClient(app) as client:
        # 1. Correct ?token=, no Authorization header -> reaches the app.
        r = client.post(f"/mcp?token={TOKEN}", json=INITIALIZE,
                        headers=BASE_HEADERS)
        check("query token accepted (not 401)", r.status_code != 401, True)
        check("query token initialize status", r.status_code, 200)

        # 2. Wrong ?token= -> nothing injected -> 401 as usual.
        r = client.post("/mcp?token=wrong-token", json=INITIALIZE,
                        headers=BASE_HEADERS)
        check("wrong query token status", r.status_code, 401)

        # 3. No token at all -> 401.
        r = client.post("/mcp", json=INITIALIZE, headers=BASE_HEADERS)
        check("no token status", r.status_code, 401)

        # 4. Bearer header still works exactly as before.
        r = client.post("/mcp", json=INITIALIZE, headers=AUTH_HEADERS)
        check("header bearer initialize status", r.status_code, 200)
        session_id = r.headers.get("mcp-session-id")
        check("session id issued", bool(session_id), True)

        # 5. tools/list with header auth -> all 35 tools.
        session_headers = {**AUTH_HEADERS, "mcp-session-id": session_id}
        client.post("/mcp",
                    json={"jsonrpc": "2.0",
                          "method": "notifications/initialized"},
                    headers=session_headers)
        r = client.post("/mcp",
                        json={"jsonrpc": "2.0", "id": 2,
                              "method": "tools/list", "params": {}},
                        headers=session_headers)
        check("tools/list status", r.status_code, 200)
        tools = _result_payload(r)["result"]["tools"]
        check("tools/list count", len(tools), 35)

    print("all query-token auth checks passed")


if __name__ == "__main__":
    main()
