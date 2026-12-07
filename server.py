"""FastMCP server: remote control of the Gemini web app via Playwright.

Transport : Streamable HTTP (endpoint path /mcp), bound to 0.0.0.0:$PORT.
Auth      : static bearer token from env MCP_TOKEN
            (FastMCP StaticTokenVerifier). Clients send
            `Authorization: Bearer <MCP_TOKEN>`.

NOTE on ChatGPT: ChatGPT's developer-mode connector UI expects an OAuth 2.1
flow and does not offer a static-header field (see research.md §6). This
bearer setup works today with generic MCP clients (Claude, Cursor, FastMCP
client, mcp-remote). Connecting ChatGPT itself may require adding an OAuth
provider in front — flagged as an open item, not silently assumed.

Env vars:
  MCP_TOKEN    (required) bearer token for the MCP endpoint
  PROFILE_DIR  Playwright persistent profile dir (default /data/profile)
  PORT         listen port (default 8000; Altare injects its own)
  HEADLESS     "1" (default) or "0" for the headed/noVNC handover mode
  UPLOAD_DIR   where gemini_upload_file may read files from (default /data/files)
"""

from __future__ import annotations

import base64
import os

from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.utilities.types import Image

from gemini_driver import GeminiDriver, LoginRequired

TOKEN = os.environ.get("MCP_TOKEN", "")
if not TOKEN:
    raise SystemExit("MCP_TOKEN env var is required")

PROFILE_DIR = os.environ.get("PROFILE_DIR", "/data/profile")
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", "/data/files")
PORT = int(os.environ.get("PORT", "8000"))
HEADLESS = os.environ.get("HEADLESS", "1") != "0"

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
    task_mode: ask the driver to enable Gemini Task mode first
               (UNVERIFIED selector — see gemini_driver.py).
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


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host="0.0.0.0", port=PORT)
