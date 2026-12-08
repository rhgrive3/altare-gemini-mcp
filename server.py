"""FastMCP server: remote control of the Gemini web app via Playwright.

Transport : Streamable HTTP (endpoint path /mcp), bound to 0.0.0.0:$PORT.
Auth      : static bearer token from env MCP_TOKEN
            (FastMCP StaticTokenVerifier). Clients send
            `Authorization: Bearer <MCP_TOKEN>`.

NOTE on ChatGPT: ChatGPT's custom-MCP registration UI offers only
"No authentication" or "OAuth" — there is NO field for a static
bearer token. So ChatGPT is registered with auth "none" and the
token embedded in the URL (/mcp?token=<MCP_TOKEN>);
QueryTokenAuthMiddleware below turns that query token into the
usual bearer header before FastMCP's verifier sees the request.
Clients that can send headers (Claude, Cursor, FastMCP client,
mcp-remote) use the plain bearer header instead. (An earlier
research.md §6 note worried an OAuth 2.1 flow would be required;
the query-token route sidesteps that — the token still gates
every request, it just travels in the URL instead of a header.)

Env vars:
  MCP_TOKEN    (required) bearer token for the MCP endpoint
  PROFILE_DIR  Playwright persistent profile dir (default /data/profile)
  PORT         listen port (default 8000; Altare injects its own)
  HEADLESS     "1" (default) or "0" for the headed/noVNC handover mode
  UPLOAD_DIR   where gemini_upload_file may read files from (default /data/files)
  NOVNC_DIR    noVNC static files (default /opt/novnc, baked into the image)

Login handover: browser_login_start() puts the driver into a headed
mode under TigerVNC's Xvnc (localhost only, no VNC password). The noVNC
web client is served on this same port at /vnc/ and the VNC stream is
relayed over a WebSocket at /vnc/websockify — both gated by MCP_TOKEN
(query param, bearer header, or the cookie set by the /vnc/ page).
See README "Getting the Google login into the profile".
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import os
from pathlib import Path
from urllib.parse import parse_qs

from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.utilities.types import Image
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket

from gemini_driver import GeminiDriver, LoginRequired

TOKEN = os.environ.get("MCP_TOKEN", "")
if not TOKEN:
    raise SystemExit("MCP_TOKEN env var is required")

PROFILE_DIR = os.environ.get("PROFILE_DIR", "/data/profile")
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", "/data/files")
PORT = int(os.environ.get("PORT", "8000"))
HEADLESS = os.environ.get("HEADLESS", "1") != "0"
NOVNC_DIR = Path(os.environ.get("NOVNC_DIR", "/opt/novnc"))
VNC_HOST, VNC_PORT = "127.0.0.1", GeminiDriver.VNC_PORT
VNC_COOKIE = "vnc_token"

verifier = StaticTokenVerifier(
    tokens={TOKEN: {"client_id": "owner", "scopes": ["gemini:use"]}},
    required_scopes=["gemini:use"],
)

mcp = FastMCP("gemini-remote", auth=verifier)
driver = GeminiDriver(profile_dir=PROFILE_DIR, headless=HEADLESS)


def _err(exc: Exception) -> dict:
    return {"error": type(exc).__name__, "detail": str(exc)}


# ---------------------------------------------------------------------------
# Browser lifecycle
# ---------------------------------------------------------------------------

@mcp.tool
async def browser_status() -> dict:
    """Report browser up/down, Gemini login state, and open chats."""
    try:
        return await driver.status()
    except Exception as exc:  # noqa: BLE001 - surface, don't crash the tool
        return _err(exc)


@mcp.tool
async def browser_recover() -> dict:
    """Restart the Chromium context (same persistent profile) and report status."""
    try:
        return await driver.recover()
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def browser_login_start() -> dict:
    """Start the Google-login handover: stop the headless browser,
    start Xvnc (TigerVNC, localhost only), and relaunch Chromium HEADED
    on the same persistent profile, open on the Gemini app.

    Then open /vnc/ on this server (with the MCP token) in a browser
    and log in to Google interactively — automation never types Google
    credentials. Finish with browser_login_done()."""
    try:
        return await driver.login_start()
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def browser_login_done() -> dict:
    """End the login handover: close the headed browser, stop the VNC
    stack, relaunch the normal headless browser on the same profile,
    and return browser_status."""
    try:
        return await driver.login_done()
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def browser_screenshot() -> Image | dict:
    """Screenshot of the browser's current/main page — whatever is open
    right now, no chat required. Launches the browser if it is down.
    Returns PNG image content (or an error dict)."""
    try:
        png = await driver.main_screenshot()
        return Image(data=png, format="png")
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def browser_page_info() -> dict:
    """Describe the browser's current/main page, for selector
    calibration: {url, title, visible_text_sample (first ~2000 chars of
    visible text), elements (up to ~60 visible buttons/links/inputs with
    text / aria-label / placeholder)}. Launches the browser if it is
    down. No chat required — works on the logged-out landing page."""
    try:
        return await driver.page_info()
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def browser_probe(selector: str = "", text: str = "",
                        contains: bool = False, chat_id: str = "",
                        limit: int = 20) -> dict:
    """Generic live-DOM diagnostic for selector calibration.

    Finds elements by CSS `selector`, or by visible `text` (exact
    match, or substring when `contains` is true), on the current main
    page — or on the page for `chat_id` when given. Returns each
    match's tag, role, class, aria-label / aria-selected /
    aria-pressed, text, bounding rect, visibility, and an outerHTML
    snippet. Use this to see what an element on the live page really
    is before trusting a selector."""
    try:
        return await driver.probe(
            selector=selector or None, text=text or None,
            contains=contains, chat_id=chat_id or None,
            limit=limit)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# ---------------------------------------------------------------------------
# Chats
# ---------------------------------------------------------------------------

@mcp.tool
async def gemini_new_chat() -> dict:
    """Open a fresh Gemini chat. Returns its URL; chat_id is assigned by
    Gemini after the first prompt is sent."""
    try:
        return await driver.new_chat()
    except LoginRequired as exc:
        return _err(exc)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_list_chats() -> dict:
    """List chats from the Gemini side navigation plus locally open chats."""
    try:
        return await driver.list_chats()
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_switch_chat(chat_id: str) -> dict:
    """Open (or focus) the page for an existing chat id."""
    try:
        return await driver.switch_chat(chat_id)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_send_prompt(chat_id: str, text: str,
                             task_mode: bool = False,
                             model: str = "Neon") -> dict:
    """Send a prompt to a chat.

    chat_id: an existing Gemini chat id, or "new" for a fresh chat.
    task_mode: ask the driver to enable Gemini Task mode first. The
               driver verifies the toggle's selection state before
               and after clicking and reports task_mode=None (with
               evidence) when the switch cannot be verified.
    model: model label to select in the picker (default "Neon";
           pass "" to leave the current selection unchanged).
    Returns the resolved chat_id and state ("generating" right after send).
    """
    try:
        return await driver.send_prompt(
            chat_id, text, task_mode=task_mode, model=model or None)
    except LoginRequired as exc:
        return _err(exc)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_get_state(chat_id: str) -> dict:
    """Return generating/finished state and the latest reply text of a chat."""
    try:
        return await driver.get_state(chat_id)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_stop(chat_id: str) -> dict:
    """Stop an in-progress generation in a chat."""
    try:
        return await driver.stop(chat_id)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_upload_file(chat_id: str, path: str) -> dict:
    """Attach a file to a chat's prompt. `path` is relative to UPLOAD_DIR
    on the server (files must be placed there first, e.g. via SFTP/console
    file manager); absolute paths outside UPLOAD_DIR are refused."""
    safe = os.path.normpath(os.path.join(UPLOAD_DIR, path))
    if not safe.startswith(os.path.normpath(UPLOAD_DIR) + os.sep):
        return {"error": "PathOutsideUploadDir", "detail": path}
    try:
        return await driver.upload_file(chat_id, safe)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_download_latest(chat_id: str) -> dict:
    """STUB: list downloadable-looking links in the chat. Real downloading
    of Gemini-generated files is not implemented yet (needs live-DOM work)."""
    try:
        return await driver.download_latest_info(chat_id)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_screenshot(chat_id: str) -> dict:
    """Screenshot a chat page. Returns base64 PNG (data field) — note some
    MCP clients prefer image content blocks; this JSON form is the portable
    skeleton version."""
    try:
        png = await driver.screenshot(chat_id)
        return {"chat_id": chat_id, "mime": "image/png",
                "data_base64": base64.b64encode(png).decode("ascii")}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# ---------------------------------------------------------------------------
# noVNC login-handover HTTP layer (same port as the MCP endpoint)
#
# Access is gated by MCP_TOKEN at THIS layer — via ?token=, the
# Authorization bearer header, or the cookie the /vnc/ index sets —
# because Xvnc itself runs passwordless (it binds localhost only and
# is reachable from outside solely through the WebSocket relay below).
# websockify is deliberately NOT used: the relay is a small ASGI
# WebSocket endpoint bridging to 127.0.0.1:5901 (the driver's own
# Xvnc — the platform's x11vnc on 5900 is password-protected and not
# ours to use), so no second public port is needed (Altare Docker
# Apps expose exactly one).
# ---------------------------------------------------------------------------

def _token_ok(request: Request) -> bool:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        if hmac.compare_digest(auth[7:].strip(), TOKEN):
            return True
    query_token = request.query_params.get("token", "")
    if query_token and hmac.compare_digest(query_token, TOKEN):
        return True
    cookie_token = request.cookies.get(VNC_COOKIE, "")
    if cookie_token and hmac.compare_digest(cookie_token, TOKEN):
        return True
    return False


def _set_gate_cookie(response: HTMLResponse) -> HTMLResponse:
    response.set_cookie(VNC_COOKIE, TOKEN, path="/", httponly=True,
                        samesite="lax")
    return response


@mcp.custom_route("/vnc/", methods=["GET"], include_in_schema=False)
async def vnc_index(request: Request) -> HTMLResponse | PlainTextResponse:
    """Serve the FULL noVNC client (vnc.html — toolbar, extra-keys and
    on-screen keyboard, as in Codespaces). Token required; a valid
    visit also sets the gate cookie so the client's static assets and
    its WebSocket (which cannot carry custom headers) are authorised.

    No patching needed: the full client's ui.js reads its WebSocket
    path from the `path` URL query parameter (initSetting ->
    WebUtil.getConfigVar, fragment then query string, default
    'websockify'), so the handed-out URL carries
    ?path=vnc/websockify and the client connects to our relay route.
    """
    if not _token_ok(request):
        return PlainTextResponse("unauthorized", status_code=401)
    index = NOVNC_DIR / "vnc.html"
    if not index.is_file():
        return PlainTextResponse(
            "noVNC client files not found in this image", status_code=503)
    return _set_gate_cookie(HTMLResponse(index.read_text(encoding="utf-8")))


@mcp.custom_route("/vnc/lite", methods=["GET"], include_in_schema=False)
async def vnc_lite(request: Request) -> HTMLResponse | PlainTextResponse:
    """Fallback: the minimal noVNC client (vnc_lite.html), same token
    gate and cookie as the full client. Registered before the
    /vnc/{path:path} catch-all so the exact path wins."""
    if not _token_ok(request):
        return PlainTextResponse("unauthorized", status_code=401)
    index = NOVNC_DIR / "vnc_lite.html"
    if not index.is_file():
        return PlainTextResponse(
            "noVNC client files not found in this image", status_code=503)
    html = index.read_text(encoding="utf-8")
    # Point the lite client's default WebSocket path at our relay
    # route. (If this string ever drifts in a future noVNC release,
    # the /websockify alias route below still matches the old default.)
    html = html.replace(
        "readQueryVariable('path', 'websockify')",
        "readQueryVariable('path', 'vnc/websockify')",
    )
    return _set_gate_cookie(HTMLResponse(html))


@mcp.custom_route("/vnc/{path:path}", methods=["GET"], include_in_schema=False)
async def vnc_static(request: Request) -> FileResponse | PlainTextResponse:
    """Serve noVNC static assets (core/, app/, vendor/, ...) under the
    same token gate, with path traversal out of NOVNC_DIR refused."""
    if not _token_ok(request):
        return PlainTextResponse("unauthorized", status_code=401)
    rel = request.path_params["path"]
    target = (NOVNC_DIR / rel).resolve()
    if not str(target).startswith(str(NOVNC_DIR.resolve()) + os.sep):
        return PlainTextResponse("not found", status_code=404)
    if not target.is_file():
        return PlainTextResponse("not found", status_code=404)
    return FileResponse(target)


def _relay_log(message: str) -> None:
    # print (not logging) so the line lands in the app's stdout log —
    # that is where the Altare console shows server output.
    print(f"[vnc-relay] {message}", flush=True)


async def vnc_websockify(websocket: WebSocket) -> None:
    """Relay one WebSocket to our Xvnc on 127.0.0.1:5901 (RFB bytes
    both ways). Token-gated like the HTTP routes; a bad gate closes
    with 4401 before any byte reaches the VNC server.

    The VNC server is connected — and its RFB greeting read — BEFORE
    the WebSocket is accepted: if either fails, the socket closes
    with 4502 immediately instead of leaving the noVNC client hanging
    on "Connecting" over an open-but-silent socket (the failure mode
    of the old :99/5900 platform collision)."""
    client = (f"{websocket.client.host}:{websocket.client.port}"
              if websocket.client else "unknown")
    if not _token_ok(websocket):
        _relay_log(f"rejected (bad token) client={client}")
        await websocket.close(code=4401)
        return
    try:
        reader, writer = await asyncio.open_connection(VNC_HOST, VNC_PORT)
        greeting = await asyncio.wait_for(reader.readexactly(12),
                                            timeout=5)
        if not greeting.startswith(b"RFB "):
            raise ValueError(f"unexpected greeting {greeting!r}")
    except Exception as exc:  # noqa: BLE001 - any failure: fail fast
        _relay_log(f"VNC unreachable at {VNC_HOST}:{VNC_PORT} "
                   f"client={client}: {exc!r}")
        await websocket.close(code=4502)  # VNC server not (really) running
        return
    # noVNC offers the "binary" subprotocol; browsers require the
    # server to select one of the offered subprotocols.
    offered = websocket.headers.get("sec-websocket-protocol", "")
    offered_list = [p.strip() for p in offered.split(",") if p.strip()]
    subprotocol = ("binary" if "binary" in offered_list
                   else offered_list[0] if offered_list else None)
    await websocket.accept(subprotocol=subprotocol)
    _relay_log(f"connected client={client} -> {VNC_HOST}:{VNC_PORT} "
               f"greeting={greeting!r}")
    # The greeting was consumed pre-accept; it belongs to the client.
    await websocket.send_bytes(greeting)
    counters = {"up": 0, "down": len(greeting)}

    async def ws_to_tcp() -> None:
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                data = message.get("bytes")
                if data is None and message.get("text") is not None:
                    data = message["text"].encode()
                if data:
                    counters["up"] += len(data)
                    writer.write(data)
                    await writer.drain()
        except Exception:  # noqa: BLE001 - any failure ends the relay
            pass
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def tcp_to_ws() -> None:
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                counters["down"] += len(data)
                await websocket.send_bytes(data)
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                await websocket.close()
            except Exception:  # noqa: BLE001
                pass

    tasks = [asyncio.ensure_future(ws_to_tcp()),
             asyncio.ensure_future(tcp_to_ws())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        _relay_log(f"disconnected client={client} "
                   f"up={counters['up']}B down={counters['down']}B")


class QueryTokenAuthMiddleware:
    """ASGI wrapper: also accept the MCP token as a ?token= query param.

    WHY: ChatGPT's custom-MCP registration UI offers only "No
    authentication" or "OAuth" — there is no field for a static
    bearer token. The user therefore registers this server in
    ChatGPT with authentication set to "none" and the token embedded
    in the URL: https://.../mcp?token=<MCP_TOKEN>.

    Behaviour: for HTTP requests that carry NO Authorization header
    but a ?token= matching MCP_TOKEN (constant-time compare), inject
    `Authorization: Bearer <MCP_TOKEN>` into the scope before the app
    processes it, so FastMCP's StaticTokenVerifier sees the usual
    header. A wrong ?token= injects nothing (the app 401s as usual);
    a request that already has an Authorization header is passed
    through untouched. WebSocket scopes are skipped — the /vnc
    relay does its own ?token= gate. (The /vnc HTTP routes also pass
    through here, but they already accept ?token= themselves, so
    their behaviour is unchanged.)
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = scope.get("headers", [])
            has_auth = any(name.lower() == b"authorization"
                           for name, _ in headers)
            if not has_auth:
                query = parse_qs(
                    scope.get("query_string", b"").decode("utf-8", "ignore"))
                query_token = query.get("token", [""])[0]
                if query_token and hmac.compare_digest(query_token, TOKEN):
                    scope = dict(scope)
                    scope["headers"] = [
                        *headers,
                        (b"authorization",
                         f"Bearer {TOKEN}".encode("latin-1")),
                    ]
        await self.app(scope, receive, send)


def build_app():
    """The ASGI app: FastMCP streamable-HTTP (bearer auth intact) plus
    the /vnc WebSocket relay routes appended to its router, wrapped
    in QueryTokenAuthMiddleware (see its docstring)."""
    app = mcp.http_app(path="/mcp", transport="streamable-http")
    app.router.routes.append(
        WebSocketRoute("/vnc/websockify", vnc_websockify))
    # Alias matching noVNC's built-in default path, in case the lite
    # page's path patch above (or a missing ?path= on the full client)
    # ever leaves a client asking for plain /websockify.
    app.router.routes.append(
        WebSocketRoute("/websockify", vnc_websockify))
    return QueryTokenAuthMiddleware(app)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(build_app(), host="0.0.0.0", port=PORT)
