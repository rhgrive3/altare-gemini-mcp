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
  PROFILE_DIR  Legacy single-account profile dir (default /data/profile);
               it is adopted in place as the "default" account's profile
  ACCOUNTS_DIR Base dir for per-account profiles (default /data/profiles);
               account <label> lives at ACCOUNTS_DIR/<label> (except
               "default", which resolves to PROFILE_DIR while that dir
               exists — see gemini_driver.resolve_profile_dir)
  PORT         listen port (default 8000; Altare injects its own)
  HEADLESS     "1" (default) or "0" for the headed/noVNC handover mode
  UPLOAD_DIR   where gemini_upload_file may read files from (default /data/files)
  JOBS_FILE    jobs-ledger path (default /data/jobs.json — under the
               data folder so send/state history survives redeploys)
  APPROVALS_FILE approvals-log path (default /data/approvals.json —
               under the data folder; every approved dialog is
               recorded there, see gemini_get_approvals)
  PENDING_FILE pending-approvals store path (default
               /data/pending_approvals.json — under the data folder;
               dialogs detected but NOT auto-approved are recorded
               there for human review, see
               gemini_get_pending_approvals / gemini_approve)
  DATA_DIR     the Altare data folder (default: resolved as the
               common parent of PROFILE_DIR / ACCOUNTS_DIR, i.e.
               /data); only used by the server_disk_usage /
               server_cleanup_caches tools
  AUTO_APPROVE "1" (default) lets the driver click Gemini in-app
               approval prompts itself (strict scope: no auth pages,
               no credential inputs, no payment/consent/destructive
               dialogs — those surface as pending_dialog instead).
               "0" disables clicking; detection still runs.
  AUTO_APPROVE_MODEL model label the auto-approve pass requires
               before clicking (default "Neon"): approving while
               the picker shows another model (the Neon -> Hydrogen
               label-flip bug) would lock the chat onto it, so the
               pass switches back first or defers the click with
               pending reason "model_not_neon". "off" disables
               the guard.
  WATCHER      "1" (default) runs the resident chat watcher
               (watcher.py): chats observed generating are polled
               to completion in-server, independent of any client
               polling. "0" disables it entirely.
  WATCH_FILE   watch-set path (default /data/watch.json — under
               the data folder so the set survives redeploys)
  WARP_ENABLED "1"/"true" routes the browsers' egress through
               Cloudflare WARP (warp.py): a supervised usque
               subprocess exposes a SOCKS5 proxy on
               127.0.0.1:11080, and launches use it ONLY while a
               probe through the tunnel reports WARP egress —
               otherwise launches go direct. Default OFF. The
               free WARP account is registered at runtime into
               WARP_DIR (default /data/warp — under the data
               folder so it survives redeploys); no account is
               baked into the image.
  PROXY_SERVER static proxy ("socks5://host:port") applied to
               every browser launch when WARP is NOT enabled;
               ignored while WARP_ENABLED is set (WARP-or-direct
               is the whole decision then).
  MAX_BROWSERS cap on simultaneously running account browsers
               (default 2 — the 4 GiB container cannot run more;
               profiles on disk are unlimited). Before a launch
               that would exceed the cap, the least-recently-used
               IDLE browsers are closed (never one in login mode or
               with a generating chat); results report any closures
               as "closed_idle_browsers".
  LEAN_CHROME  "1" (default) launches Chrome with lean flags
               (renderer-process limit, process-per-site, one
               raster thread, extra background subsystems off —
               see gemini_driver.lean_launch_args) to cut the
               per-browser pid/thread count in the 512-pid
               container. "0" restores the stock launch flags.
  BROWSER_IDLE_CLOSE_MINUTES
               idle-reaper threshold (default 15): a running
               browser with NO operation for this long is closed
               when it is provably idle (no generating chat, no
               pending approval dialog, not a watched account,
               not the login handover) — see
               DriverRegistry.close_idle_browsers. "0" disables
               the reaper. Driven by the resident watcher, so
               WATCHER=0 disables it too.
  NOVNC_DIR    noVNC static files (default /opt/novnc, baked into the image)

Login handover: browser_login_start(account) puts THAT account's
driver into a headed mode under TigerVNC's Xvnc (localhost only, no
VNC password). The VNC stack is single, so only one account can be
in login mode at a time. The noVNC web client is served on this same
port at /vnc/ and the VNC stream is relayed over a WebSocket at
/vnc/websockify — both gated by MCP_TOKEN (query param, bearer
header, or the cookie set by the /vnc/ page).
See README "Getting the Google login into the profile".

Multi-account: every Gemini/browser tool takes an optional `account`
label (default "default") and is routed to that account's own
driver/profile by DriverRegistry. Browsers launch lazily, on first
use of their account only.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs

from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.utilities.types import Image
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket

import gemini_driver
from gemini_driver import (
    DriverRegistry,
    GeminiDriver,
    LoginRequired,
    ModelUnverified,
    TaskModeUnverified,
    sanitize_account_label,
)
from approvals_log import ApprovalsLog
from pending_approvals import PendingApprovals
from core_guard import disable_core_dumps, sweep_core_dumps
from disk_tools import (
    build_usage_report,
    cleanup_profiles,
    disk_usage_fraction,
    process_census,
    read_cgroup_resources,
    resolve_data_dir,
)
from jobs_ledger import JobsLedger
from session_activity import McpSessionActivity
from supervision import (
    DeltaTracker,
    agent_summary,
    build_snapshot,
    diff_snapshots,
    error_kind_for_exception,
    error_kind_for_health,
    send_fingerprint,
)
from watcher import ChatWatcher, WatchStore, parse_watcher_enabled
import warp

# Core dumps FIRST, before anything else in this process runs:
# Chrome crashes used to litter the container home with core.*
# files up to 1.5 GiB each (2026-12-08: 43 dumps, 16.79/15 GiB,
# and the platform refused to start the app). Disable dumps for
# this process — Chrome children inherit the limit — and sweep
# any strays earlier runs left in the working directory / $HOME
# (/data is never swept; core_guard refuses it). Neither step may
# block startup, so both report and move on.
_ok, _msg = disable_core_dumps()
print(f"[core-dumps] {_msg}", flush=True)
_swept = sweep_core_dumps([os.getcwd(), os.path.expanduser("~")])
print(f"[core-dumps] swept {_swept['removed']} pre-existing core "
      f"file(s), {_swept['bytes']} byte(s) freed", flush=True)

TOKEN = os.environ.get("MCP_TOKEN", "")
if not TOKEN:
    raise SystemExit("MCP_TOKEN env var is required")

PROFILE_DIR = os.environ.get("PROFILE_DIR", "/data/profile")
ACCOUNTS_DIR = os.environ.get("ACCOUNTS_DIR", "/data/profiles")
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", "/data/files")
JOBS_FILE = os.environ.get("JOBS_FILE", "/data/jobs.json")
APPROVALS_FILE = os.environ.get("APPROVALS_FILE",
                                "/data/approvals.json")
PENDING_FILE = os.environ.get("PENDING_FILE",
                              "/data/pending_approvals.json")
WATCH_FILE = os.environ.get("WATCH_FILE", "/data/watch.json")
WATCHER_ENABLED = parse_watcher_enabled(os.environ.get("WATCHER"))
PORT = int(os.environ.get("PORT", "8000"))
HEADLESS = os.environ.get("HEADLESS", "1") != "0"
NOVNC_DIR = Path(os.environ.get("NOVNC_DIR", "/opt/novnc"))
VNC_HOST, VNC_PORT = "127.0.0.1", GeminiDriver.VNC_PORT
VNC_COOKIE = "vnc_token"

verifier = StaticTokenVerifier(
    tokens={TOKEN: {"client_id": "owner", "scopes": ["gemini:use"]}},
    required_scopes=["gemini:use"],
)

@asynccontextmanager
async def _app_lifespan(_app):
    """App startup/shutdown: run the resident chat watcher
    (watcher.py) for the app's lifetime, and the WARP egress
    supervisor (warp.py — a no-op unless WARP_ENABLED is set).
    The watcher global is created further below with the
    registry/ledger — it is resolved here at startup time, not
    at import time. Neither failure ever fails startup."""
    w = globals().get("watcher")
    if w is not None:
        try:
            await w.start()
        except Exception as exc:  # noqa: BLE001
            print(f"[watcher] startup failed: {exc!r}", flush=True)
        # Adoption (P1-8): chats the jobs ledger last saw
        # "generating" join the watch set, so generations in
        # flight across this restart are watched to completion
        # even when the persisted watch file never recorded them.
        led = globals().get("ledger")
        if led is not None:
            try:
                adopted = adopt_generating_chats(led, w)
                if adopted:
                    print(f"[watcher] adopted {len(adopted)} "
                          f"generating chat(s) from the jobs "
                          f"ledger: {adopted}", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[watcher] ledger adoption failed: {exc!r}",
                      flush=True)
    # WARP egress supervisor (warp.py): supervises the usque
    # tunnel subprocess when WARP_ENABLED is set; disabled it
    # starts nothing. Best-effort like the watcher — a WARP
    # failure degrades launches to direct, never startup.
    try:
        await warp.start()
    except Exception as exc:  # noqa: BLE001
        print(f"[warp] startup failed: {exc!r}", flush=True)
    try:
        yield
    finally:
        try:
            await warp.stop()
        except Exception:  # noqa: BLE001
            pass
        if w is not None:
            try:
                await w.stop()
            except Exception:  # noqa: BLE001
                pass


mcp = FastMCP("gemini-remote", auth=verifier, lifespan=_app_lifespan)
# Approvals log (auto-approval audit trail on disk; see
# approvals_log.py). Recording is best-effort by design — a log
# failure never fails the click it records.
approvals_log = ApprovalsLog(APPROVALS_FILE)
# Pending-approvals store (dialogs detected but NOT auto-approved,
# queued for human review; see pending_approvals.py). Recording is
# best-effort by design — a store failure never fails the state
# pass that observed the dialog.
pending_store = PendingApprovals(PENDING_FILE)
registry = DriverRegistry(accounts_dir=ACCOUNTS_DIR,
                          legacy_profile_dir=PROFILE_DIR,
                          headless=HEADLESS,
                          approvals_log=approvals_log,
                          pending_store=pending_store)
# Back-compat alias: the default account's driver (created, NOT
# launched). Everything else should go through the registry with an
# explicit account label.
driver = registry.get("default")
# Jobs ledger (send/state history on disk; see jobs_ledger.py).
# Recording is best-effort by design — a ledger failure never fails
# the operation it records.
ledger = JobsLedger(JOBS_FILE)

# Delta cursors for gemini_get_delta (supervision.DeltaTracker):
# the last-seen snapshot per (account, chat), in memory, persisted
# through the jobs ledger so a restart resumes cursors instead of
# re-reporting whole chats. Plain reads (get_state / batch_status
# / batch_get_state) advance the baseline via _observe_read;
# gemini_get_delta diffs against it.
delta_tracker = DeltaTracker(load_cursor=ledger.get_cursor,
                             save_cursor=ledger.set_cursor)


async def _watcher_state_pass(label: str, chat_id: str) -> dict:
    """The watcher's poll: the SAME state pass the gemini_get_state
    tool runs — driver get_state (whose auto-approve pass clicks
    in-scope approval dialogs) plus the jobs-ledger recording via
    _record_state (defined below; resolved at call time). A down
    browser is relaunched by the driver's own start path, so the
    MAX_BROWSERS cap machinery applies unchanged."""
    # Watcher polls are not user activity: they must not keep
    # the idle reaper from closing finished browsers.
    with gemini_driver.suppress_activity():
        result = await registry.get(label).get_state(chat_id)
    _record_state(label, chat_id, result)
    return result


# MCP client-session activity, fed by QueryTokenAuthMiddleware
# (the only layer that sees every /mcp request/response): the
# watcher runs the orphan-Chrome sweep when the LAST active
# session ends. FastMCP exposes no per-session close callback,
# so this is activity-based — see session_activity.py.
session_activity = McpSessionActivity()


# Resident chat watcher (watcher.py): polls chats seen generating
# until they finish — mechanically, in-server, independent of any
# client polling. Started/stopped by the app lifespan above;
# WATCHER=0 disables it. Observations flow in via _notify_watcher.
# The zombie sweep hooks: periodic, plus on last-session-end —
# orphan processes only; running browsers (and the chats being
# watched) are never touched, so watching survives disconnects.
# The idle-close hook rides the same triggers: the registry's
# idle reaper closes browsers with no operation for
# BROWSER_IDLE_CLOSE_MINUTES that are provably idle — never a
# watched account, never the login handover.
async def _idle_close_hook(watched_labels) -> list[str]:
    """The watcher's idle-close pass: registry.close_idle_browsers
    with the watch set's account labels as hard exclusions."""
    return await registry.close_idle_browsers(
        watched_labels=watched_labels)


watcher = ChatWatcher(WatchStore(WATCH_FILE),
                      driver_for=registry.get,
                      state_pass=_watcher_state_pass,
                      enabled=WATCHER_ENABLED,
                      sweep_hook=registry.sweep_orphan_chromes,
                      session_check=session_activity.dropped_to_zero,
                      idle_close_hook=_idle_close_hook)


def _err(exc: Exception) -> dict:
    """The standard tool-error shape, now carrying the shared
    error taxonomy (supervision.ERROR_KINDS): error_kind lets a
    supervisor distinguish a login wall from a browser crash
    from a network stall without parsing the exception text."""
    return {"error": type(exc).__name__, "detail": str(exc),
            "error_kind": error_kind_for_exception(exc)}


def _with_launch_report(label: str, result):
    """Merge the account driver's pending launch report into a
    tool result: when this call's browser launch made the
    MAX_BROWSERS cap close idle browsers of other accounts, the
    result says so via "closed_idle_browsers"; when the launch
    only succeeded after a thread-exhaustion retry, via
    "launch_retried": true. (The old "browser_cap_warning" key is
    still passed through for shape compatibility, but the STRICT
    cap refuses instead of warning, so it no longer occurs.)
    A no-op when the launch closed nothing. Never fails the tool:
    reporting is best-effort."""
    if not isinstance(result, dict):
        return result
    try:
        report = registry.get(label).consume_launch_report()
    except Exception:  # noqa: BLE001
        return result
    if not report:
        return result
    merged = dict(result)
    if report.get("closed_idle_browsers"):
        merged["closed_idle_browsers"] = \
            report["closed_idle_browsers"]
    if report.get("browser_cap_warning"):
        merged["browser_cap_warning"] = report["browser_cap_warning"]
    if report.get("launch_retried"):
        merged["launch_retried"] = True
    return merged


def _notify_watcher(label: str, chat_id: str | None,
                    state) -> None:
    """Feed one send/state observation to the resident watcher:
    "generating" enters the chat into the watch set, "finished"
    takes it out — and records it in the finished-chat sweep set,
    so late approval dialogs keep being re-scanned for the sweep
    window even on chats no poll was watching. Best-effort — the
    watcher never fails the operation it observes."""
    try:
        if state == "generating":
            watcher.add(label, chat_id)
        elif state == "finished":
            watcher.remove(label, chat_id)
            watcher.note_finished(label, chat_id)
    except Exception:  # noqa: BLE001
        pass


def _record_send(label: str, requested_chat_id: str, text: str,
                 task_mode: bool, model: str | None,
                 result: dict | None = None,
                 error: Exception | None = None) -> None:
    """Best-effort jobs-ledger write for one send attempt. A send
    that returned without a chat id is recorded as
    "send_unconfirmed" (retryable); a raised send as "error"."""
    try:
        if error is not None:
            cid = requested_chat_id if requested_chat_id != "new" \
                else None
            ledger.record_send(
                label, cid, text, task_mode, model, "error",
                error=f"{type(error).__name__}: {error}")
            return
        state = (result or {}).get("state") or "unknown"
        if state == "unknown":
            state = "send_unconfirmed"
        ledger.record_send(label, (result or {}).get("chat_id"),
                           text, task_mode, model, state)
        _notify_watcher(label, (result or {}).get("chat_id"), state)
    except Exception:  # noqa: BLE001 - the ledger never fails a send
        pass


def _record_state(label: str, chat_id: str, result: dict) -> None:
    """Best-effort jobs-ledger update from a get_state result."""
    try:
        ledger.update_state(label, chat_id,
                            result.get("state", "unknown"),
                            latest_reply=result.get("latest_reply"))
        _notify_watcher(label, chat_id, result.get("state"))
    except Exception:  # noqa: BLE001
        pass


# Window for the send_prompt double-post guard (P1-8): an
# identical (account, chat, prompt) fingerprint recorded within
# this many seconds triggers verify-before-repost.
SEND_FINGERPRINT_WINDOW_SECONDS = 600.0


def _record_fingerprint(label: str, chat_key: str | None,
                        text: str) -> None:
    """Best-effort: remember a successful send's fingerprint in
    the jobs ledger (see supervision.send_fingerprint)."""
    try:
        if chat_key:
            ledger.record_fingerprint(
                label, chat_key,
                send_fingerprint(label, chat_key, text))
    except Exception:  # noqa: BLE001 - never fail the send
        pass


def _observe_read(label: str, chat_id: str, result: dict,
                  error_kind: str = "ok",
                  model: str | None = None) -> None:
    """Advance the gemini_get_delta cursor from a plain read
    (get_state / batch_status / batch_get_state): the read's
    snapshot becomes the baseline the next delta diffs against.
    Best-effort — the cursor never fails the read. The watcher
    deliberately does NOT advance cursors (its polls are not a
    supervisor read; the completion it records stays visible to
    the next get_delta via the ledger-independent baseline)."""
    try:
        delta_tracker.observe(
            label, chat_id,
            build_snapshot(result, error_kind=error_kind,
                           model=model))
    except Exception:  # noqa: BLE001
        pass


def adopt_generating_chats(led: JobsLedger,
                           watch: ChatWatcher) -> list[tuple[str, str]]:
    """Watcher startup adoption (P1-8): every chat whose latest
    jobs-ledger state is "generating" enters the watch set, so a
    server rebuild/redeploy resumes watching generations that
    were in flight across the restart — not only the chats the
    persisted watch file remembered (a chat sent just before a
    crash may exist only in the ledger). Returns the adopted
    (account, chat_id) pairs. Best-effort per job."""
    adopted: list[tuple[str, str]] = []
    for job in led.list_jobs():
        chat_id = job.get("chat_id")
        if job.get("state") != "generating" or not chat_id:
            continue
        label = job.get("account") or "default"
        try:
            watch.add(label, chat_id)
        except Exception:  # noqa: BLE001 - adoption never blocks
            continue
        adopted.append((label, chat_id))
    return adopted


# ---------------------------------------------------------------------------
# File transfer helpers (feature 4)
#
# Caps, stated in the tool docstrings as well:
#   MAX_UPLOAD_CONTENT_BYTES — decoded size cap for a file passed to
#     gemini_upload_file as base64 content (10 MiB).
#   MAX_DOWNLOAD_RETURN_BYTES — files up to this size are returned
#     inline as content_base64 by gemini_download_latest (5 MiB);
#     larger downloads are saved on the server and reported by
#     path/metadata only.
# ---------------------------------------------------------------------------

MAX_UPLOAD_CONTENT_BYTES = 10 * 1024 * 1024
MAX_DOWNLOAD_RETURN_BYTES = 5 * 1024 * 1024


def _safe_upload_name(filename: str) -> str:
    """Reduce a caller-supplied filename to a bare file name inside
    UPLOAD_DIR: any directory part is stripped (both separators),
    and empty / dot names are rejected. The result can never escape
    UPLOAD_DIR."""
    name = os.path.basename(str(filename).replace("\\", "/").strip())
    if name in ("", ".", ".."):
        raise ValueError(f"invalid filename {filename!r}")
    return name


def _write_upload_content(filename: str, content_base64: str) -> tuple[str, int]:
    """Decode base64 file content and write it into UPLOAD_DIR
    under a jailed name. Returns (absolute path, decoded size).
    Raises ValueError on a bad name, invalid base64, or content
    over MAX_UPLOAD_CONTENT_BYTES."""
    import base64 as _b64

    name = _safe_upload_name(filename)
    try:
        data = _b64.b64decode(content_base64, validate=True)
    except Exception as exc:  # noqa: BLE001 - normalised for the caller
        raise ValueError(f"content_base64 is not valid base64: {exc}") \
            from exc
    if len(data) > MAX_UPLOAD_CONTENT_BYTES:
        raise ValueError(
            f"decoded content is {len(data)} bytes, over the "
            f"{MAX_UPLOAD_CONTENT_BYTES}-byte cap for content uploads")
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    dest = os.path.join(UPLOAD_DIR, name)
    if os.path.dirname(os.path.abspath(dest)) != \
            os.path.abspath(UPLOAD_DIR):
        raise ValueError(f"filename {filename!r} escapes UPLOAD_DIR")
    with open(dest, "wb") as fh:
        fh.write(data)
    return dest, len(data)


def _package_download(path: str) -> dict:
    """Package a downloaded file for the tool result: inline base64
    when it fits MAX_DOWNLOAD_RETURN_BYTES, otherwise metadata +
    the server-side path only (with a note saying why)."""
    import base64 as _b64

    size = os.path.getsize(path)
    result: dict = {"filename": os.path.basename(path), "size": size,
                    "saved_path": path}
    if size <= MAX_DOWNLOAD_RETURN_BYTES:
        with open(path, "rb") as fh:
            result["content_base64"] = _b64.b64encode(
                fh.read()).decode("ascii")
    else:
        result["content_base64"] = None
        result["note"] = (
            f"{size} bytes exceeds the "
            f"{MAX_DOWNLOAD_RETURN_BYTES}-byte inline-return cap; "
            "the file is saved on the server at saved_path.")
    return result


def _normalize_prompt_text(text: str) -> str:
    """Whitespace-normalise a prompt/message for comparison, and
    drop a trailing ellipsis — the UI may render a long message
    truncated with "…", which must not defeat the prefix match."""
    out = " ".join(str(text or "").split())
    while out.endswith("…"):
        out = out[:-1].rstrip()
    if out.endswith("..."):
        out = out[:-3].rstrip()
    return out


def _prompt_already_present(prompt: str, messages: list[str]) -> bool:
    """Double-send guard for gemini_retry: True when the prompt
    already appears among a chat's user messages. Comparison is
    whitespace-normalised; an exact match always counts, and a
    prefix match counts only when the shorter side is at least 20
    chars (Gemini may render a long prompt truncated, but a short
    prompt like 「はい」 must not 'match' every longer message that
    starts with it). Pure — fixture-tested."""
    target = _normalize_prompt_text(prompt)
    if not target:
        return False
    for message in messages:
        seen = _normalize_prompt_text(message)
        if not seen:
            continue
        if seen == target:
            return True
        shorter = min(len(seen), len(target))
        if shorter >= 20 and (seen.startswith(target)
                              or target.startswith(seen)):
            return True
    return False


# ---------------------------------------------------------------------------
# Browser lifecycle
# ---------------------------------------------------------------------------

@mcp.tool
async def browser_status() -> dict:
    """Report browser up/down, Gemini login state, and open chats.

    The top-level fields are the DEFAULT account's status (the
    historical shape of this tool). "accounts" maps every known
    account label to its own status snapshot; accounts whose
    browser is down are reported from disk state only — nothing is
    launched just to build this report. Every account entry also
    carries "pages": every open tab of that account's context as
    {url, region_wall}, and the top level carries "server":
    {pid, headless, tool_count} — session-comparison diagnostics
    so two MCP clients can verify they are connected to the same
    server process and the same browsers, tab for tab. "warp"
    reports the optional WARP egress (warp.py): {enabled,
    connected, egress_loc, proxy_applied} — the last known probe
    state; building this report never probes or launches."""
    try:
        result = await registry.get("default").status()
        accounts = {}
        for label in registry.known_labels():
            if label == "default":
                accounts[label] = result
            else:
                accounts[label] = await registry.snapshot(label)
        try:
            tool_count = len(await mcp.list_tools())
        except Exception:  # noqa: BLE001 - diagnostics only
            tool_count = None
        return {**result, "accounts": accounts,
                "zombies_swept_total": registry.zombies_swept_total,
                "warp": warp.status(),
                "server": {"pid": os.getpid(), "headless": HEADLESS,
                           "tool_count": tool_count}}
    except Exception as exc:  # noqa: BLE001 - surface, don't crash the tool
        return _err(exc)


@mcp.tool
async def accounts_overview() -> dict:
    """One-call dashboard across ALL accounts: for every known
    account, {account, browser: "up"/"down", logged_in:
    true/false/null, open_chats: [{chat_id, state:
    "generating"/"finished"/"unknown"}]} — which accounts are
    logged in, and which chats have finished generating (replies
    waiting), without querying account by account.

    Read-only and RAM-friendly: accounts whose browser is down are
    reported from disk state only (logged_in null, no chat states);
    no browser is launched to build this overview. For running
    accounts each open chat's state is read from its live page."""
    try:
        return await registry.overview()
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def browser_recover(account: str = "default") -> dict:
    """Restart one account's Chromium context (same persistent
    profile) and report its status."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).recover()
        return _with_launch_report(label, {"account": label, **result})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def browser_login_start(account: str = "default") -> dict:
    """Start the Google-login handover for ONE account: stop that
    account's headless browser, start Xvnc (TigerVNC, localhost
    only), and relaunch Chromium HEADED on that account's persistent
    profile, open on the Gemini app.

    Then open /vnc/ on this server (with the MCP token) in a browser
    and log in to Google interactively — automation never types
    Google credentials. Finish with browser_login_done(account).

    Only ONE account can be in login mode at a time (the VNC screen
    is single); starting a second handover is an error."""
    try:
        return await registry.login_start(account)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def browser_login_done(account: str = "default") -> dict:
    """End the login handover for the account that started it: close
    its headed browser, stop the VNC stack, relaunch its normal
    headless browser on the same profile, and return its
    browser_status."""
    try:
        return await registry.login_done(account)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def browser_screenshot(account: str = "default") -> Image | dict:
    """Screenshot of one account's current/main browser page —
    whatever is open right now, no chat required. Launches that
    account's browser if it is down. Returns PNG image content
    (or an error dict)."""
    try:
        png = await registry.get(account).main_screenshot()
        return Image(data=png, format="png")
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def browser_page_info(account: str = "default") -> dict:
    """Describe one account's current/main browser page, for
    selector calibration: {url, title, visible_text_sample (first
    ~2000 chars of visible text), elements (up to ~60 visible
    buttons/links/inputs with text / aria-label / placeholder)}.
    Launches that account's browser if it is down. No chat required
    — works on the logged-out landing page."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).page_info()
        return _with_launch_report(label, {"account": label, **result})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def browser_probe(selector: str = "", text: str = "",
                        contains: bool = False, chat_id: str = "",
                        limit: int = 20,
                        account: str = "default") -> dict:
    """Generic live-DOM diagnostic for selector calibration.

    Finds elements by CSS `selector`, or by visible `text` (exact
    match, or substring when `contains` is true), on the account's
    current main page — or on the page for `chat_id` (in that
    account) when given. Returns each match's tag, role, class,
    aria-label / aria-selected / aria-pressed, text, bounding rect,
    visibility, and an outerHTML snippet. Use this to see what an
    element on the live page really is before trusting a selector."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).probe(
            selector=selector or None, text=text or None,
            contains=contains, chat_id=chat_id or None,
            limit=limit)
        return _with_launch_report(label, {"account": label, **result})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# ---------------------------------------------------------------------------
# Chats
# ---------------------------------------------------------------------------

@mcp.tool
async def gemini_new_chat(account: str = "default") -> dict:
    """Open a fresh Gemini chat in one account. Returns its URL;
    chat_id is assigned by Gemini after the first prompt is sent."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).new_chat()
        return _with_launch_report(label, {"account": label, **result})
    except LoginRequired as exc:
        return _err(exc)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_list_chats(account: str = "default") -> dict:
    """List chats from one account's Gemini side navigation plus its
    locally open chats. Chat ids are per-account: an id from one
    account means nothing in another."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).list_chats()
        return _with_launch_report(label, {"account": label, **result})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_switch_chat(chat_id: str,
                             account: str = "default") -> dict:
    """Open (or focus) the page for an existing chat id in one
    account."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).switch_chat(chat_id)
        return _with_launch_report(label, {"account": label, **result})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_set_task_mode(chat_id: str = "new",
                               account: str = "default") -> dict:
    """Switch a chat to Gemini Task mode WITHOUT sending anything.

    chat_id: an existing chat id in this account, or "new" (the
    default) for the fresh-chat view. Opens the chat, clicks the
    "Task" pill in the Chat/Task toggle under the composer ONLY
    when Task is not already selected, and then VERIFIES Task mode
    is active: the pill verifiably shows Task selected AND the
    composer is positively in its task form (its prompt text
    carries the task marker, or visibly changed when Task was
    selected — the page heading is never used as evidence). No
    message is typed or sent, ever.

    Verified result: {account, chat_id, mode: "task",
    task_mode: true, verified: true, how: {...}, evidence}.
    Unverified result: verified: false with error_kind
    "task_mode_unverified", the observed mode, and the evidence
    (pill signatures, the composer's observed prompt text) — the
    switch is reported as failed, never guessed as done.
    """
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).set_task_mode_for_chat(
            chat_id)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)
    out = _with_launch_report(label, {"account": label, **result})
    if not result.get("verified"):
        out = {**out,
               "error": "TaskModeUnverified",
               "error_kind": "task_mode_unverified",
               "detail": result.get("warning") or
                         "Task mode could not be verified"}
    return out


@mcp.tool
async def gemini_send_prompt(chat_id: str, text: str,
                             task_mode: bool = False,
                             model: str = "Neon",
                             account: str = "default",
                             strict_model: bool = False) -> dict:
    """Send a prompt to a chat in one account.

    chat_id: an existing Gemini chat id (in THIS account), or "new"
    for a fresh chat.
    task_mode: enable Gemini Task mode first — FAIL-CLOSED. The
               driver switches via the Chat/Task toggle when the
               chat is in Chat mode and proceeds ONLY when Task
               mode is positively verified (Task pill selected AND
               the composer in its task form). Any failure aborts
               WITHOUT sending: the result carries error_kind
               "task_mode_unverified" and the verification
               evidence. (Use gemini_set_task_mode to switch and
               verify without sending anything.)
    model: model label to select in the picker (default "Neon";
           pass "" to leave the current selection unchanged).
    strict_model: when true and a model is requested, the send
           only proceeds when the picker POSITIVELY verifies the
           requested model as selected (opening the menu, switching
           if needed, re-reading). Any failure aborts WITHOUT
           sending: the result carries error_kind
           "model_unverified" and the picker's evidence.
    Returns the resolved chat_id and state ("generating" right after send).
    Every attempt (success, unconfirmed, or raised) is recorded in
    the jobs ledger — see gemini_get_jobs / gemini_retry.
    After the send, the driver briefly watches the new generation
    for an approval dialog: with AUTO_APPROVE on (default), an
    in-scope approval is clicked and reported as "auto_approved";
    an excluded dialog (payment/consent/credential/destructive)
    is reported as "pending_dialog" and never clicked.

    Double-post guard: for an EXISTING chat, when an identical
    prompt was recorded as sent within the last 10 minutes, the
    chat's visible user messages are checked first. If the prompt
    is already there, nothing is reposted and the result is
    {already_sent: true}. If it is not visible, the send proceeds
    (with "idempotency_unverified": true when the chat's messages
    could not be read at all, so the check itself was inconclusive).
    """
    try:
        label = sanitize_account_label(account)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)
    drv = registry.get(label)
    idempotency_unverified = False
    if chat_id != "new":
        try:
            hit = ledger.find_fingerprint(
                label, chat_id,
                send_fingerprint(label, chat_id, text),
                SEND_FINGERPRINT_WINDOW_SECONDS)
        except Exception:  # noqa: BLE001 - the guard never blocks
            hit = None
        if hit is not None:
            try:
                messages = await drv.get_user_messages(chat_id)
            except Exception:  # noqa: BLE001
                messages = []
            if messages and _prompt_already_present(text, messages):
                state = None
                try:
                    state = await drv.get_state(chat_id)
                    _record_state(label, chat_id, state)
                except Exception:  # noqa: BLE001 - best-effort
                    state = None
                return _with_launch_report(label, {
                    "account": label, "chat_id": chat_id,
                    "already_sent": True, "sent": False,
                    "state": (state or {}).get("state"),
                    "current_state": state,
                    "note": "an identical prompt was sent to this "
                            "chat within the last 10 minutes and "
                            "is visible in it; nothing was "
                            "reposted"})
            if not messages:
                # A chat we verifiably sent to shows its user
                # messages; an empty read means the page could
                # not be read — the guard is inconclusive, so the
                # send proceeds but says so.
                idempotency_unverified = True
    try:
        result = await drv.send_prompt(
            chat_id, text, task_mode=task_mode, model=model or None,
            strict_model=strict_model)
    except LoginRequired as exc:
        _record_send(label, chat_id, text, task_mode, model or None,
                     error=exc)
        return _err(exc)
    except ModelUnverified as exc:
        _record_send(label, chat_id, text, task_mode, model or None,
                     error=exc)
        return {"account": label,
                "chat_id": chat_id if chat_id != "new" else None,
                "sent": False, **_err(exc),
                "model_verification": exc.verification}
    except TaskModeUnverified as exc:
        _record_send(label, chat_id, text, task_mode, model or None,
                     error=exc)
        return {"account": label,
                "chat_id": chat_id if chat_id != "new" else None,
                "sent": False, **_err(exc),
                "task_mode_verification": exc.verification}
    except Exception as exc:  # noqa: BLE001
        _record_send(label, chat_id, text, task_mode, model or None,
                     error=exc)
        return _err(exc)
    _record_send(label, chat_id, text, task_mode, model or None,
                 result=result)
    if result.get("sent"):
        # Only a confirmed submission arms the double-post guard;
        # an unconfirmed send must stay retryable.
        _record_fingerprint(label, result.get("chat_id"), text)
    out = {"account": label, **result}
    if idempotency_unverified:
        out["idempotency_unverified"] = True
        out["note"] = ("a matching send fingerprint exists but "
                       "the chat's messages could not be read to "
                       "verify; the prompt was sent — check the "
                       "chat if a duplicate would matter")
    return _with_launch_report(label, out)


@mcp.tool
async def gemini_get_state(chat_id: str,
                           account: str = "default") -> dict:
    """Return a chat's state in one account, with Task-mode agent
    separation:

      state / task_state — the OVERALL task state: "generating"
        while the parent is generating OR any Task-mode agent is
        still running (a finished parent with running children
        is NOT finished), else "finished".
      parent_state — the parent conversation's own state alone.
      agents — the agent/step entries the Task UI shows
        ({label, status, activity, result_excerpt,
        completed_at, ...}).
      latest_reply / all_replies / response_count — as before.
      error_kind — "ok" for a successful read (see the shared
        error taxonomy).

    The observation is written to the jobs ledger (see
    gemini_get_history) and advances the gemini_get_delta cursor
    for this chat.

    The result also carries "auto_approved": approval dialogs the
    auto-approve mechanism clicked for this chat since the
    previous get_state call (see gemini_get_approvals for the
    durable log) — and, when a dialog that must NOT be
    auto-approved is on screen (payment/consent/credential/
    destructive wording, or clicking disabled), "pending_dialog"
    describing it. Nothing excluded is ever clicked."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).get_state(chat_id)
        _record_state(label, chat_id, result)
        _observe_read(label, chat_id, result)
        return _with_launch_report(
            label, {"account": label, "error_kind": "ok", **result})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_stop(chat_id: str, account: str = "default") -> dict:
    """Stop an in-progress generation in a chat in one account."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).stop(chat_id)
        return _with_launch_report(label, {"account": label, **result})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_close_browser(account: str = "default") -> dict:
    """Force-close one account's browser and drop its watcher
    entries. The escape hatch when a chat is misread as
    generating forever and the two-browser cap blocks a third
    account (2026-12-13): closing frees the slot immediately.
    The profile/login persists; the browser relaunches on the
    account's next operation. In-progress generation in that
    account is abandoned — use deliberately."""
    try:
        label = sanitize_account_label(account)
        removed = watcher.remove_account(label)
        driver = registry.get(label)
        was_running = driver.is_running
        await driver.close()
        return {"account": label, "closed": was_running,
                "watch_removed": removed}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_upload_file(chat_id: str, path: str = "",
                             account: str = "default",
                             content_base64: str = "",
                             filename: str = "") -> dict:
    """Attach a file to a chat's prompt in one account, two ways:

    (a) CONTENT mode: pass `content_base64` (the file's bytes,
        base64-encoded) plus `filename`. The content is written
        into UPLOAD_DIR under that name — directory parts are
        stripped, the file can never land outside UPLOAD_DIR — and
        then attached. Decoded size cap: 10 MiB
        (MAX_UPLOAD_CONTENT_BYTES); over-cap content is refused.
    (b) PATH mode (original behaviour): pass `path`, relative to
        UPLOAD_DIR on the server (files placed there first, e.g.
        via SFTP/console file manager); absolute paths outside
        UPLOAD_DIR are refused.

    Content mode wins when both are given."""
    try:
        label = sanitize_account_label(account)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)
    if content_base64:
        if not filename:
            return {"error": "MissingFilename",
                    "detail": "content mode requires `filename`"}
        try:
            safe, size = _write_upload_content(filename,
                                               content_base64)
        except ValueError as exc:
            return _err(exc)
        source = {"mode": "content", "written_bytes": size}
    elif path:
        safe = os.path.normpath(os.path.join(UPLOAD_DIR, path))
        if not safe.startswith(os.path.normpath(UPLOAD_DIR) + os.sep):
            return {"error": "PathOutsideUploadDir", "detail": path}
        source = {"mode": "path"}
    else:
        return {"error": "MissingUploadSource",
                "detail": "pass either path or "
                          "content_base64+filename"}
    try:
        result = await registry.get(label).upload_file(chat_id, safe)
        return _with_launch_report(
            label, {"account": label, **source, **result})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_download_latest(chat_id: str,
                                 account: str = "default") -> dict:
    """Download the latest reply's downloadable artifact, for real:
    the driver clicks the download control in the latest response
    (Playwright download event) and saves the file into UPLOAD_DIR.

    Returns {downloaded: true, filename, size, saved_path,
    content_base64} — content_base64 is inline only up to 5 MiB
    (MAX_DOWNLOAD_RETURN_BYTES); larger files return
    content_base64: null plus the server-side saved_path. When the
    latest reply offers nothing downloadable, returns
    {downloaded: false, note} — never a fake success."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).download_latest(
            chat_id, UPLOAD_DIR)
        if not result.get("downloaded"):
            return _with_launch_report(
                label, {"account": label, "chat_id": chat_id, **result})
        packaged = _package_download(result["path"])
        return _with_launch_report(
            label, {"account": label, "chat_id": chat_id,
                    "downloaded": True, **packaged})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_screenshot(chat_id: str,
                            account: str = "default") -> dict:
    """Screenshot a chat page in one account. Returns base64 PNG
    (data field) — note some MCP clients prefer image content
    blocks; this JSON form is the portable skeleton version."""
    try:
        label = sanitize_account_label(account)
        png = await registry.get(label).screenshot(chat_id)
        return _with_launch_report(
            label, {"account": label, "chat_id": chat_id,
                    "mime": "image/png",
                    "data_base64": base64.b64encode(png).decode("ascii")})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# ---------------------------------------------------------------------------
# Jobs ledger (send/state history, read from disk)
# ---------------------------------------------------------------------------

@mcp.tool
async def gemini_get_jobs(account: str = "") -> dict:
    """List recorded jobs from the jobs ledger (newest activity
    first): every send this server attempted, with its account,
    chat_id, prompt (truncated), task_mode, model, latest known
    state, latest reply (truncated), and error if it failed.

    Reads DISK only — it works while every browser is down. Pass
    account="" (default) for all accounts, or one account label."""
    try:
        label = sanitize_account_label(account) if account else None
        jobs = ledger.list_jobs(label)
        return {"count": len(jobs), "jobs": jobs}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_get_history(account: str = "default",
                             chat_id: str = "") -> dict:
    """The recorded history for ONE chat from the jobs ledger: the
    job record including its event list (state transitions with
    timestamps). Reads DISK only. Returns {"found": false} when
    this server never recorded anything for that chat — it does not
    scrape the live UI."""
    try:
        label = sanitize_account_label(account)
        job = ledger.get_history(label, chat_id)
        if job is None:
            return {"account": label, "chat_id": chat_id,
                    "found": False,
                    "note": "no ledger record for this chat"}
        return {"account": label, "found": True, "job": job}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_get_approvals(account: str = "",
                               chat_id: str = "") -> dict:
    """List approved dialogs from the approvals log (newest
    first): every approval button clicked through this server,
    as {account, chat_id, button_text, dialog_text,
    matched_actions, actor, at}. matched_actions records which
    whitelisted action words the dialog named (empty for a
    generic ask). actor says WHO approved: "auto" — the
    auto-approve mechanism clicked it; "manual" — a human
    approved a pending dialog via gemini_approve (the entry then
    also carries approval_id, the pending entry it came from).

    This is the audit trail for approvals — if a button was
    clicked through this server, it is recorded here. Reads DISK
    only — it works while every browser is down. Pass account=""
    (default) for all accounts, or one account label; chat_id
    narrows to one chat. Dialogs that were detected but NOT
    approved (payment / consent / credential / destructive, or
    clicking disabled) are not logged here — they are recorded
    in the pending-approvals store instead (see
    gemini_get_pending_approvals)."""
    try:
        label = sanitize_account_label(account) if account else None
        entries = approvals_log.list_entries(label, chat_id or None)
        return {"count": len(entries), "approvals": entries}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_get_pending_approvals(account: str = "",
                                       chat_id: str = "") -> dict:
    """List dialogs that are waiting for a HUMAN approval
    decision (newest blockers last — longest-waiting first).

    Every state pass (gemini_get_state, a send's observation, a
    watcher poll) that surfaces a dialog it must NOT auto-approve
    records it in the pending-approvals store: {id, account,
    chat_id, dialog_text, button_labels, reason, first_seen,
    last_seen, seen_count, age_seconds}. reason is why the
    auto-approver refused: "payment", "account_consent",
    "destructive", "action_not_whitelisted",
    "auto_approve_disabled", "auto_approve_pass_cap", ...

    Reads DISK only — no browser is launched; presence is as of
    each entry's last_seen (a dialog leaves the list when a later
    state pass on its chat finds it gone, or when it is approved
    via gemini_approve). Pass account="" (default) for all
    accounts, or one account label; chat_id narrows to one
    chat. Approve one with gemini_approve(approval_id=<id>)."""
    try:
        label = sanitize_account_label(account) if account else None
        entries = pending_store.list_pending(label, chat_id or None)
        return {"count": len(entries), "pending": entries,
                "note": "presence is as of each entry's last_seen; "
                        "entries are recorded when a state pass "
                        "(get_state, a send, or a watcher poll) "
                        "observes the dialog, and cleared when a "
                        "later pass on that chat finds no pending "
                        "dialog"}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_approve(approval_id: str) -> dict:
    """Approve ONE pending approval dialog, as a human decision.

    approval_id comes from gemini_get_pending_approvals. The
    chat is reopened on the entry's account and its dialogs are
    rescanned: if the recorded dialog is still there, its
    approve button is clicked and the click is recorded in the
    approvals log (see gemini_get_approvals) with actor "manual"
    and this approval_id; the pending entry is marked approved.

    HARD exclusions still refuse — even for a human approving
    through this tool: an auth page (accounts.google.com), a
    visible password/OTP input, or a dialog carrying payment /
    account-consent / destructive wording returns
    error_kind "hard_excluded" with the classifier's reason and
    clicks NOTHING (the entry stays pending; resolve those in
    the Gemini UI itself). If the dialog is no longer present,
    the entry is marked gone and the result is
    {approved: false, reason: "dialog_gone"}. If the chat cannot
    be opened, the result carries the taxonomy error_kind and
    the entry stays pending."""
    try:
        entry = pending_store.get(approval_id)
        if entry is None:
            return {"approved": False,
                    "error": "ApprovalNotFound",
                    "detail": f"no pending-approvals entry with "
                              f"id {approval_id!r}",
                    "error_kind": "unknown"}
        if entry.get("status") != "pending":
            return {"approved": False,
                    "approval_id": approval_id,
                    "reason": f"entry_{entry.get('status')}",
                    "entry": entry}
        label = entry.get("account") or "default"
        chat_id = entry.get("chat_id")
        try:
            result = await registry.get(label) \
                .approve_pending_dialog(chat_id, entry)
        except LoginRequired as exc:
            return _err(exc)
        except Exception as exc:  # noqa: BLE001
            # The chat could not be opened / scanned: the entry
            # stays pending for a later attempt.
            return {"approved": False, "approval_id": approval_id,
                    **_err(exc)}
        if result.get("approved"):
            pending_store.set_status(approval_id, "approved")
        elif result.get("reason") == "dialog_gone":
            pending_store.set_status(approval_id, "gone")
        return _with_launch_report(label, result)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_get_watch() -> dict:
    """Report the resident chat watcher (watcher.py): {enabled,
    running, poll_interval_seconds, chats: [{account, chat_id,
    watching_since, last_state, polls}], recently_finished:
    [{account, chat_id, finished_at}]}.

    The watcher is a background task inside this server: every
    chat observed generating (by gemini_send_prompt /
    gemini_get_state) is polled with the same state pass
    gemini_get_state runs — auto-approve included — until it
    finishes, independent of any client polling. Finished chats
    move to the recently_finished sweep set and keep being
    re-scanned for late approval dialogs until the sweep window
    (2h) elapses; a chat that finishes WITH a dialog open stays
    in the watch set instead. Both sets persist across restarts
    (WATCH_FILE). Enabled unless WATCHER=0. This tool only
    reports; it starts/stops nothing."""
    try:
        return watcher.status()
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# ---------------------------------------------------------------------------
# Server disk (data-folder usage + Chrome cache cleanup)
#
# The data folder is 15 GiB and read 14.26 GiB used on 2026-12-08,
# almost all of it Chrome profile caches across the accounts. The
# two tools below are the see-it / reclaim-it pair; both are pure
# disk operations (disk_tools.py) — neither launches a browser.
# ---------------------------------------------------------------------------

def _known_profiles() -> list[tuple[str, str]]:
    """(account label, profile dir) for every known account, as
    resolved (and pinned) by the registry. Resolving a profile dir
    never launches a browser."""
    return [(label, registry.profile_dir_for(label))
            for label in registry.known_labels()]


@mcp.tool
async def server_disk_usage() -> dict:
    """Report what occupies the data folder (the Altare /data
    disk, 15 GiB): {data_dir, filesystem: {total, used, free},
    total_bytes, entries (bytes per top-level entry), profiles:
    {account: {total_bytes, entries (top-10 breakdown by subdir
    name)}}}. Read-only — launches no browser. Pair with
    server_cleanup_caches to reclaim the cache share."""
    try:
        data_dir = resolve_data_dir(PROFILE_DIR, ACCOUNTS_DIR,
                                    os.environ)
        return build_usage_report(data_dir, _known_profiles())
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def server_cleanup_caches() -> dict:
    """Delete Chrome CACHE data from every account profile whose
    browser is currently DOWN, and report the freed bytes.

    Only a fixed whitelist of cache locations is ever removed
    (Cache, Code Cache, GPUCache, ShaderCache, GrShaderCache,
    DawnCache, blob_storage, Service Worker/CacheStorage,
    Crashpad/reports, stale BrowserMetrics temp files — at the
    profile root and under Default/). Login state is never
    touched: Cookies, Login Data, Local Storage, IndexedDB,
    Preferences and friends are not on the list, so nobody is
    logged out. Profiles whose browser is RUNNING are skipped
    (listed under "skipped") — files are never pulled from under
    a live Chrome. Every target is resolved and refused if it
    would escape its profile dir."""
    try:
        running = set(registry.running_labels())
        return cleanup_profiles(_known_profiles(), running)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# ---------------------------------------------------------------------------
# Health + safe retry (feature 5)
# ---------------------------------------------------------------------------

@mcp.tool
async def gemini_health(account: str = "default") -> dict:
    """Classify one account's health from its live page:
    "ok" / "logged_out" / "browser_down" / "browser_crash" /
    "region_restricted" / "generating" / "usage_limit" /
    "disk_full" / "unknown", plus
    the facts the classification used (logged_in, generating,
    usage_limit_detected) and "error_kind" from the shared error
    taxonomy (supervision.ERROR_KINDS) — the same vocabulary
    every tool result uses. "disk_full" is the server-level
    class: the data filesystem at >= 95% used (disk_full /
    disk_used_fraction report the measurement; it overrides only
    the soft ok/unknown classes — an account-level failure stays
    the headline). "resources" carries the container's cgroup
    PID/memory readings (disk_tools.read_cgroup_resources) so a
    launch failure can be attributed to the PID budget vs memory
    from data. NEVER launches a browser — a down browser is
    reported as browser_down. "region_restricted" is the class
    for Gemini's region wall ("not available in your country"):
    the page is up but Google refuses service for the server's
    egress region; the result's region_restricted fact is true
    and logged_in stays null — the wall proves nothing about
    login."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).health()
        data_dir = resolve_data_dir(PROFILE_DIR, ACCOUNTS_DIR,
                                    os.environ)
        fraction = disk_usage_fraction(data_dir)
        disk_full = fraction is not None and fraction >= 0.95
        error_kind = error_kind_for_health(result.get("health"),
                                           disk_full=disk_full)
        out = {"account": label, **result,
               "disk_full": disk_full,
               "disk_used_fraction": (round(fraction, 4)
                                      if fraction is not None
                                      else None),
               "resources": {**read_cgroup_resources(),
                             "process_census": process_census()},
               "error_kind": error_kind}
        if error_kind == "disk_full" \
                and result.get("health") != "disk_full":
            out["health"] = "disk_full"
        return out
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_retry(account: str = "default",
                       chat_id: str = "") -> dict:
    """Retry the last FAILED send for an account, from the jobs
    ledger (state "error" or "send_unconfirmed" — see
    gemini_get_jobs). Pass chat_id to target one chat's failed job;
    without it, the account's most recent failed send is used.

    Double-send prevention: when the failed job has a known chat,
    that chat's user messages are read from the live page first.
    If the prompt already appears there, NOTHING is resent — the
    result is {retried: false, reason: "already_present"} plus the
    chat's current state. If the failed send never produced a chat
    id, there is no chat to verify against, so retry refuses
    ({reason: "cannot_verify"}) rather than risk a duplicate.

    Note: the ledger stores prompts truncated to 500 chars, so a
    retried send resends the RECORDED text — for an originally
    longer prompt that is the truncated text, and the result says
    so (prompt_may_be_truncated)."""
    try:
        label = sanitize_account_label(account)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)
    job = ledger.latest_failed(label, chat_id or None)
    if job is None:
        return {"account": label, "retried": False,
                "reason": "nothing_to_retry",
                "note": "no failed send recorded for this "
                        "account/chat in the jobs ledger"}
    target_chat = job.get("chat_id")
    prompt = job.get("prompt") or ""
    truncated = len(prompt) >= 500
    if not target_chat:
        return {"account": label, "retried": False,
                "reason": "cannot_verify", "job": job,
                "note": "the failed send never produced a chat id, "
                        "so there is no chat to check for a "
                        "duplicate; refusing to resend blind"}
    drv = registry.get(label)
    try:
        messages = await drv.get_user_messages(target_chat)
    except Exception as exc:  # noqa: BLE001
        return {"account": label, "retried": False,
                "reason": "cannot_verify", "job": job,
                "note": f"could not read the chat's messages to "
                        f"verify: {exc!r}"}
    if _prompt_already_present(prompt, messages):
        state = None
        try:
            state = await drv.get_state(target_chat)
            _record_state(label, target_chat, state)
        except Exception:  # noqa: BLE001 - state is best-effort here
            state = None
        return _with_launch_report(
            label, {"account": label, "retried": False,
                    "reason": "already_present", "job": job,
                    "current_state": state,
                    "note": "the prompt is already in the chat; "
                            "nothing was resent"})
    try:
        result = await drv.send_prompt(
            target_chat, prompt,
            task_mode=bool(job.get("task_mode")),
            model=job.get("model"))
    except Exception as exc:  # noqa: BLE001
        _record_send(label, target_chat, prompt,
                     bool(job.get("task_mode")), job.get("model"),
                     error=exc)
        return {"account": label, "retried": False,
                "reason": "resend_failed", **_err(exc)}
    _record_send(label, target_chat, prompt,
                 bool(job.get("task_mode")), job.get("model"),
                 result=result)
    return _with_launch_report(
        label, {"account": label, "retried": True, "job": job,
                "prompt_may_be_truncated": truncated, **result})


# ---------------------------------------------------------------------------
# Models + limits (feature 6)
# ---------------------------------------------------------------------------

@mcp.tool
async def gemini_get_models(account: str = "default") -> dict:
    """Open the model picker on one account's new-chat view and
    report what it shows: {models: [{label, selected}], selected,
    task_toggle: {present, selected}, logged_in}. Launches the
    account's browser if needed. An unopenable picker returns an
    empty model list with a note — labels are never invented."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).get_models()
        return _with_launch_report(label, {"account": label, **result})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_get_limits(account: str = "default") -> dict:
    """Report whatever usage-limit info one account's UI actually
    displays: {usage_limit_text, reset_time_text} — the UI's own
    lines from the app page and the model-picker menu, or null for
    each field the UI does not show. Numbers are never invented."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).get_limits()
        return _with_launch_report(label, {"account": label, **result})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# ---------------------------------------------------------------------------
# Batch send + completion watching (features 1-2)
#
# Concurrency: MAX_BATCH_CONCURRENCY sends in flight at once across
# ALL accounts. Each running Chromium costs ~0.5-1 GiB of the
# container's 4 GiB, and sends to the SAME account additionally
# serialise on that driver's lock (its pages share one context) —
# so the batch parallelises across accounts and queues politely
# within one. MAX_WAIT_SECONDS caps a gemini_wait_any call
# server-side at 600s regardless of the requested timeout.
# ---------------------------------------------------------------------------

MAX_BATCH_ITEMS = 25
MAX_BATCH_CONCURRENCY = 3
MAX_WAIT_SECONDS = 600
WAIT_POLL_SECONDS = 5.0


async def _batch_send_one(index: int, item) -> dict:
    """One gemini_batch_send item, fully isolated: any problem
    becomes this item's {ok: false, error} entry, never an
    exception. Successful AND failed attempts are recorded in the
    jobs ledger."""
    if not isinstance(item, dict):
        return {"index": index, "ok": False, "error": "BadItem",
                "detail": f"item must be an object, got "
                          f"{type(item).__name__}"}
    account = item.get("account") or "default"
    chat_id = item.get("chat_id") or ""
    text = item.get("text") or ""
    task_mode = bool(item.get("task_mode", False))
    model = item.get("model", "Neon")
    if not chat_id or not text:
        return {"index": index, "account": account, "ok": False,
                "error": "MissingField",
                "detail": "each item needs chat_id and text"}
    try:
        label = sanitize_account_label(account)
    except Exception as exc:  # noqa: BLE001
        return {"index": index, "account": account, "ok": False,
                **_err(exc)}
    try:
        result = await registry.get(label).send_prompt(
            chat_id, text, task_mode=task_mode, model=model or None)
    except TaskModeUnverified as exc:  # noqa: BLE001 - isolated per item
        _record_send(label, chat_id, text, task_mode, model or None,
                     error=exc)
        return {"index": index, "account": label, "ok": False,
                "sent": False, **_err(exc),
                "task_mode_verification": exc.verification}
    except Exception as exc:  # noqa: BLE001 - isolated per item
        _record_send(label, chat_id, text, task_mode, model or None,
                     error=exc)
        return {"index": index, "account": label, "ok": False,
                **_err(exc)}
    _record_send(label, chat_id, text, task_mode, model or None,
                 result=result)
    if result.get("sent"):
        _record_fingerprint(label, result.get("chat_id"), text)
    return _with_launch_report(
        label, {"index": index, "account": label,
                "ok": bool(result.get("sent")),
                "chat_id": result.get("chat_id"),
                "state": result.get("state"), "result": result})


async def _run_batch(items: list, send_one) -> list[dict]:
    """Run items through send_one(index, item) with at most
    MAX_BATCH_CONCURRENCY in flight; results come back in REQUEST
    ORDER. send_one must convert its own failures to result dicts
    (the real _batch_send_one does); gather() preserves order."""
    semaphore = asyncio.Semaphore(MAX_BATCH_CONCURRENCY)

    async def guarded(index: int, item) -> dict:
        async with semaphore:
            return await send_one(index, item)

    return list(await asyncio.gather(
        *(guarded(i, item) for i, item in enumerate(items))))


@mcp.tool
async def gemini_batch_send(items: list) -> dict:
    """Send different prompts to many chats in ONE call.

    items: [{account?, chat_id ("new" or an existing id), text,
             task_mode?, model?}, ...] — account defaults to
    "default", model to "Neon", task_mode to false. An item with
    task_mode: true is fail-closed like gemini_send_prompt: it is
    sent only when Task mode verifies, else that item returns
    ok: false with error_kind "task_mode_unverified" and nothing
    is posted to it. At most 25
    items per call (extras return per-item errors); at most 3
    sends run concurrently (RAM: each account browser costs
    ~0.5-1 GiB of 4 GiB), and sends to the same account serialise
    on that account's driver. Returns {count, results} with one
    entry per item IN REQUEST ORDER: {index, account, chat_id,
    ok, state} or {index, account, ok: false, error, detail} —
    one item's failure never fails the others. Every attempt is
    recorded in the jobs ledger."""
    items = items or []
    results = await _run_batch(items[:MAX_BATCH_ITEMS],
                               _batch_send_one)
    for i in range(MAX_BATCH_ITEMS, len(items)):
        results.append({
            "index": i, "ok": False, "error": "BatchTooLarge",
            "detail": f"over the {MAX_BATCH_ITEMS}-item per-call "
                      "cap; not attempted"})
    return {"count": len(results), "results": results}


async def _state_for(label: str, chat_id: str) -> dict:
    """get_state through the registry, with the ledger update —
    the state source for wait_any / batch_get_state. The read
    also advances the gemini_get_delta cursor."""
    result = await registry.get(label).get_state(chat_id)
    _record_state(label, chat_id, result)
    _observe_read(label, chat_id, result)
    return _with_launch_report(label, result)


async def _wait_any(state_fn, targets: list, timeout_seconds,
                    poll_seconds: float = WAIT_POLL_SECONDS,
                    cap_seconds: float = MAX_WAIT_SECONDS,
                    sleep=None, clock=None) -> dict:
    """Poll state_fn(label, chat_id) for every target until one
    reports state "finished" or the timeout expires. The timeout
    is clamped to cap_seconds (cap_applied reports the clamp).
    state_fn/sleep/clock are injectable for tests. A target whose
    state read raises is carried as state "unknown" — it can never
    be the finisher, and it never breaks the wait."""
    import time as _time

    sleep = sleep or asyncio.sleep
    clock = clock or _time.monotonic
    requested = max(0.0, float(timeout_seconds))
    effective = min(requested, float(cap_seconds))
    started = clock()
    deadline = started + effective
    states: list[dict] = []
    while True:
        states = []
        finished = None
        for target in targets:
            account = target.get("account") or "default"
            chat_id = target.get("chat_id") or ""
            try:
                label = sanitize_account_label(account)
                payload = await state_fn(label, chat_id)
                entry = {"account": label, "chat_id": chat_id,
                         **payload}
            except Exception as exc:  # noqa: BLE001 - isolated
                entry = {"account": account, "chat_id": chat_id,
                         "state": "unknown", **_err(exc)}
            states.append(entry)
            if finished is None and entry.get("state") == "finished":
                finished = entry
        waited = clock() - started
        if finished is not None:
            return {"finished": finished, "states": states,
                    "timed_out": False, "waited_seconds": waited,
                    "cap_applied": requested > effective,
                    "effective_timeout_seconds": effective}
        remaining = deadline - clock()
        if remaining <= 0:
            return {"finished": None, "states": states,
                    "timed_out": True, "waited_seconds": waited,
                    "cap_applied": requested > effective,
                    "effective_timeout_seconds": effective}
        await sleep(min(poll_seconds, remaining))


@mcp.tool
async def gemini_wait_any(targets: list,
                          timeout_seconds: float = 120) -> dict:
    """Watch several chats (any accounts) until at least one
    finishes generating. Polls every ~5s and returns AS SOON AS
    one target's state is "finished": {finished: {account,
    chat_id, ...full get_state payload incl. latest_reply},
    states: [every target's current state], timed_out: false}.
    On timeout: {finished: null, states, timed_out: true}.
    Server-side cap: 600s — a larger timeout_seconds is clamped
    (see cap_applied / effective_timeout_seconds in the result)."""
    normalised = [t if isinstance(t, dict) else {}
                  for t in (targets or [])]
    if not normalised:
        return {"error": "NoTargets",
                "detail": "targets must be a non-empty list"}
    return await _wait_any(_state_for, normalised, timeout_seconds)


async def _batch_get_state_one(index: int, target) -> dict:
    """One gemini_batch_get_state entry, failure-isolated."""
    if not isinstance(target, dict):
        return {"index": index, "ok": False, "error": "BadTarget",
                "detail": "target must be an object"}
    account = target.get("account") or "default"
    chat_id = target.get("chat_id") or ""
    if not chat_id:
        return {"index": index, "account": account, "ok": False,
                "error": "MissingField",
                "detail": "each target needs a chat_id"}
    try:
        label = sanitize_account_label(account)
        payload = await _state_for(label, chat_id)
        return {"index": index, "account": label, "ok": True,
                **payload}
    except Exception as exc:  # noqa: BLE001 - isolated per target
        return {"index": index, "account": account,
                "chat_id": chat_id, "ok": False, **_err(exc)}


@mcp.tool
async def gemini_batch_get_state(targets: list) -> dict:
    """One-call get_state snapshot for many chats: targets are
    [{account?, chat_id}, ...]; returns {count, results} in
    request order, each entry the full get_state payload (or an
    isolated per-item error). Observations are written to the
    jobs ledger like individual get_state calls."""
    targets = targets or []
    results = list(await asyncio.gather(
        *(_batch_get_state_one(i, t)
          for i, t in enumerate(targets))))
    return {"count": len(results), "results": results}


@mcp.tool
async def gemini_get_agents(account: str = "default",
                            chat_id: str = "") -> dict:
    """What the Task-mode UI's agent PANEL shows about its
    internal agents/steps for one chat: {agents: [{label,
    status, activity, result_excerpt, completed_at, text,
    source}], raw_texts, panel_found, panel, capture_reason,
    parent_state, task_state, note}. Extraction is STRUCTURAL:
    entries are read only from inside a positively identified
    agent panel (AGENT_PANEL_SELECTORS in gemini_driver.py) and
    each status comes from the step's own status element —
    never from transcript prose, so a reply mentioning a
    failure or a running task cannot fabricate an agent or a
    state. Status is read from the UI's own status display
    (running / done / stopped / error / unknown); activity is
    the latest work line the entry shows, result_excerpt the
    result text it shows once finished, completed_at a
    timestamp the entry itself displays verbatim — fields the
    UI does not show are null, never invented. task_state
    follows the supervision rule: "generating" while the
    parent OR any agent is still running. When no panel is
    present, agents is empty and capture_reason says WHY
    (panel_not_found / page_loading / region_restricted /
    browser_down / driver_busy / chat_unverified); counts are
    never invented. The returned raw_texts are the calibration
    data for tightening the panel selectors against a live
    running Task chat."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).get_agents(chat_id)
        return _with_launch_report(
            label, {"account": label, "chat_id": chat_id, **result})
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# ---------------------------------------------------------------------------
# Supervision: batch status, event waiting, delta reads, model read
#
# The tools a ChatGPT supervisor drives a fleet of Task chats
# with. All of them share _status_for (the supervision read:
# driver get_state + jobs-ledger recording + delta-cursor
# advance, optionally with the picker's selected model) and the
# _status_entry shape, so one target looks the same in every
# result. task_state everywhere follows the P0-1 rule (see
# supervision.compute_task_state): generating while the parent
# OR any agent runs.
# ---------------------------------------------------------------------------

async def _status_for(label: str, chat_id: str,
                      include_model: bool = False) -> dict:
    """The supervision read for one chat. With include_model, the
    picker's currently selected model is read too (best-effort:
    any failure leaves model None — the status itself never
    fails over a picker read)."""
    drv = registry.get(label)
    result = await drv.get_state(chat_id)
    _record_state(label, chat_id, result)
    model = None
    if include_model:
        try:
            info = await drv.get_current_model(chat_id)
            model = info.get("selected_model")
        except Exception:  # noqa: BLE001 - model is best-effort
            model = None
    _observe_read(label, chat_id, result, model=model)
    return _with_launch_report(label, {**result, "model": model})


def _status_entry(label: str, chat_id: str, payload: dict,
                  index: int | None = None) -> dict:
    """The per-target supervision shape shared by
    gemini_batch_status and gemini_wait_event snapshots:
    {account, chat_id, ok, parent_state, task_state, state,
    agents: {total, running, completed, list}, model,
    latest_reply_excerpt (<=500 chars), pending_dialog (bool),
    error_kind}. "state" mirrors task_state for consumers that
    only know the old field."""
    entry: dict = {}
    if index is not None:
        entry["index"] = index
    task_state = payload.get("task_state") or payload.get("state")
    entry.update({
        "account": label,
        "chat_id": chat_id,
        "ok": True,
        "parent_state": payload.get("parent_state")
        or payload.get("state"),
        "task_state": task_state,
        "state": task_state,
        "agents": agent_summary(payload.get("agents")),
        "model": payload.get("model"),
        "latest_reply_excerpt":
            (payload.get("latest_reply") or "")[:500],
        "response_count": payload.get("response_count"),
        "pending_dialog": payload.get("pending_dialog") is not None,
        "error_kind": payload.get("error_kind", "ok"),
    })
    if payload.get("pending_dialog") is not None:
        entry["pending_dialog_detail"] = payload["pending_dialog"]
    return entry


async def _batch_status_one(index: int, target) -> dict:
    """One gemini_batch_status entry, failure-isolated like the
    other batch readers — a dead target reports its error_kind
    and never fails the rest."""
    if not isinstance(target, dict):
        return {"index": index, "ok": False, "error": "BadTarget",
                "error_kind": "unknown",
                "detail": "target must be an object"}
    account = target.get("account") or "default"
    chat_id = target.get("chat_id") or ""
    if not chat_id:
        return {"index": index, "account": account, "ok": False,
                "error": "MissingField", "error_kind": "unknown",
                "detail": "each target needs a chat_id"}
    try:
        label = sanitize_account_label(account)
        payload = await _status_for(label, chat_id,
                                    include_model=True)
        return _status_entry(label, chat_id, payload, index=index)
    except Exception as exc:  # noqa: BLE001 - isolated per target
        return {"index": index, "account": account,
                "chat_id": chat_id, "ok": False, **_err(exc)}


@mcp.tool
async def gemini_batch_status(targets: list) -> dict:
    """One-call supervision snapshot for many chats, across
    accounts: targets are [{account?, chat_id}, ...] (cap 25,
    same as gemini_batch_send). Returns {count, results} in
    request order; each entry: {account, chat_id, ok,
    parent_state, task_state, agents: {total, running,
    completed, list}, model (the picker's selected label, when
    readable), latest_reply_excerpt (<=500 chars), pending_dialog
    (bool), error_kind}. task_state is "generating" while the
    parent OR any agent is still running. One target's failure is
    isolated into its own entry (ok: false + error_kind) and
    never fails the others. Observations are recorded in the
    jobs ledger and advance the gemini_get_delta cursors, like
    individual get_state calls."""
    targets = targets or []
    results = await _run_batch(targets[:MAX_BATCH_ITEMS],
                               _batch_status_one)
    for i in range(MAX_BATCH_ITEMS, len(targets)):
        results.append({
            "index": i, "ok": False, "error": "BatchTooLarge",
            "error_kind": "unknown",
            "detail": f"over the {MAX_BATCH_ITEMS}-target "
                      "per-call cap; not attempted"})
    return {"count": len(results), "results": results}


# Event kinds gemini_wait_event can fire on (the supervision
# diff vocabulary + the baseline-observable "finished").
EVENT_KINDS = ("agent_completed", "new_reply", "approval_pending",
               "error", "finished")
WAIT_EVENT_POLL_SECONDS = 3.0


async def _wait_event(state_fn, targets: list, event_kinds,
                      timeout_seconds,
                      poll_seconds: float = WAIT_EVENT_POLL_SECONDS,
                      cap_seconds: float = MAX_WAIT_SECONDS,
                      sleep=None, clock=None) -> dict:
    """Poll state_fn(label, chat_id) for every target until a
    watched event fires on ANY target, or the timeout expires.

    Events are snapshot TRANSITIONS (supervision.diff_snapshots):
    an agent completing, a new reply, an approval dialog
    appearing, an error classification, the task finishing. The
    first poll establishes each target's baseline — except for
    the state-like conditions observable without history
    (already finished / approval already pending / the read
    itself failing), which fire from the baseline directly.
    Returns {fired: [{account, chat_id, event, detail}],
    snapshot: [per-target _status_entry], timed_out,
    waited_seconds, cap_applied, effective_timeout_seconds}.
    state_fn/sleep/clock are injectable for tests. A target whose
    read raises rides along with its error_kind — it can still
    fire "error", and it never breaks the wait."""
    import time as _time

    sleep = sleep or asyncio.sleep
    clock = clock or _time.monotonic
    kinds = [k for k in (event_kinds or EVENT_KINDS)
             if k in EVENT_KINDS] or list(EVENT_KINDS)
    requested = max(0.0, float(timeout_seconds))
    effective = min(requested, float(cap_seconds))
    started = clock()
    deadline = started + effective
    prev: dict[tuple[str, str], dict] = {}
    entries: list[dict] = []
    while True:
        entries = []
        fired: list[dict] = []
        for target in targets:
            account = target.get("account") or "default"
            chat_id = target.get("chat_id") or ""
            try:
                label = sanitize_account_label(account)
                payload = await state_fn(label, chat_id)
                kind = payload.get("error_kind", "ok")
                entry = _status_entry(label, chat_id, payload)
            except Exception as exc:  # noqa: BLE001 - isolated
                label = account
                kind = error_kind_for_exception(exc)
                payload = {"state": "unknown", "error_kind": kind}
                entry = {"account": account, "chat_id": chat_id,
                         "ok": False, "parent_state": "unknown",
                         "task_state": "unknown",
                         "state": "unknown", "error_kind": kind,
                         **_err(exc)}
            entries.append(entry)
            snap = build_snapshot(payload, error_kind=kind)
            key = (label, chat_id)
            baseline = prev.get(key)
            if baseline is None:
                if "finished" in kinds \
                        and snap["task_state"] == "finished":
                    fired.append({"account": label,
                                  "chat_id": chat_id,
                                  "event": "finished",
                                  "detail": {"from": None}})
                if "approval_pending" in kinds \
                        and snap["pending_dialog"]:
                    fired.append({"account": label,
                                  "chat_id": chat_id,
                                  "event": "approval_pending",
                                  "detail": {}})
                if "error" in kinds \
                        and kind not in ("ok", "unknown"):
                    fired.append({"account": label,
                                  "chat_id": chat_id,
                                  "event": "error",
                                  "detail": {"error_kind": kind}})
            else:
                delta = diff_snapshots(baseline, snap)
                for event in delta["events"]:
                    if event["event"] in kinds:
                        fired.append({"account": label,
                                      "chat_id": chat_id, **event})
            prev[key] = snap
        waited = clock() - started
        if fired:
            return {"fired": fired, "snapshot": entries,
                    "timed_out": False, "waited_seconds": waited,
                    "cap_applied": requested > effective,
                    "effective_timeout_seconds": effective}
        remaining = deadline - clock()
        if remaining <= 0:
            return {"fired": [], "snapshot": entries,
                    "timed_out": True, "waited_seconds": waited,
                    "cap_applied": requested > effective,
                    "effective_timeout_seconds": effective}
        await sleep(min(poll_seconds, remaining))


@mcp.tool
async def gemini_wait_event(targets: list, events: list = None,
                            timeout_seconds: float = 20) -> dict:
    """Wait until something CHANGES on any of the target chats,
    instead of polling them one by one.

    targets: [{account?, chat_id}, ...]. events: the subset of
    ["agent_completed", "new_reply", "approval_pending",
    "error", "finished"] to watch (default: all). Polls every
    ~3s with the same state pass as gemini_get_state (auto-
    approve applies; observations land in the jobs ledger) and
    returns AS SOON AS any watched event fires on any target:
    {fired: [{account, chat_id, event, detail}], snapshot:
    [every target's current status], timed_out: false}. On
    timeout: {fired: [], snapshot, timed_out: true}. The first
    poll is a baseline: transitions are detected from the
    second poll on, except already-finished / approval-already-
    pending / read-error, which fire immediately. Server-side
    cap: 600s (a larger timeout is clamped — see cap_applied)."""
    normalised = [t if isinstance(t, dict) else {}
                  for t in (targets or [])]
    if not normalised:
        return {"error": "NoTargets", "error_kind": "unknown",
                "detail": "targets must be a non-empty list"}

    async def state_fn(label: str, chat_id: str) -> dict:
        return await _status_for(label, chat_id)

    return await _wait_event(state_fn, normalised, events,
                             timeout_seconds)


async def _delta_for(label: str, chat_id: str) -> dict:
    """One gemini_get_delta read: a fresh supervision snapshot
    diffed against the chat's cursor. Deliberately does NOT go
    through _observe_read — the tracker diff IS the cursor
    update for this path."""
    result = await registry.get(label).get_state(chat_id)
    _record_state(label, chat_id, result)
    snapshot = build_snapshot(result, error_kind="ok")
    delta = delta_tracker.diff(label, chat_id, snapshot)
    return {"account": label, "chat_id": chat_id,
            "parent_state": snapshot["parent_state"],
            "task_state": snapshot["task_state"],
            "response_count": snapshot["response_count"],
            "pending_dialog": snapshot["pending_dialog"],
            "error_kind": "ok", **delta}


@mcp.tool
async def gemini_get_delta(account: str = "default",
                           chat_id: str = "") -> dict:
    """What changed in one chat since the last read of it
    (gemini_get_state / gemini_batch_status / gemini_batch_
    get_state / gemini_get_delta — whichever was most recent):
    {new_replies (full texts of replies that are new or still
    being written), completed_agents (agents that finished
    since), state_transition ({from, to} or null),
    pending_dialog_appeared, events, parent_state, task_state,
    response_count, initial, cursor_reset}.

    The cursor lives server-side per (account, chat) and is
    persisted in the jobs ledger, so it survives server
    restarts. The FIRST read of a chat returns its full current
    picture with initial: true. cursor_reset: true means the
    stored baseline contradicted the page (the reply count
    shrank) and the delta re-reports the full picture — nothing
    is silently dropped either way."""
    try:
        label = sanitize_account_label(account)
        if not chat_id:
            return {"account": label, "error": "MissingField",
                    "error_kind": "unknown",
                    "detail": "chat_id is required"}
        result = await _delta_for(label, chat_id)
        return _with_launch_report(label, result)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool
async def gemini_get_model(account: str = "default",
                           chat_id: str = "") -> dict:
    """Read the model picker's CURRENT selection for one account
    (on the given chat's page, or the account's app page):
    {selected_model, options_visible, verified}. The primary
    source is the closed picker's own label (the
    picker-primary-text span showing the selected model);
    verified means that label — or the opened menu's checked
    item — positively identified the selection. An unreadable
    picker returns selected_model null and verified false;
    labels are never invented. Pair with gemini_send_prompt's
    strict_model when a send must not go out under an
    unverified model."""
    try:
        label = sanitize_account_label(account)
        result = await registry.get(label).get_current_model(
            chat_id or None)
        return _with_launch_report(
            label, {"account": label,
                    "chat_id": chat_id or None,
                    "error_kind": "ok", **result})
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

    It also feeds the MCP session-activity tracker (when one is
    given): /mcp request `mcp-session-id` headers touch the
    session (a DELETE ends it), and the initialize response's
    session header registers the new session. FastMCP exposes no
    per-session close callback to the app, so this observation at
    the server's own edge is what the watcher's session-end
    zombie sweep keys on (see session_activity.py).
    """

    def __init__(self, app, session_activity=None):
        self.app = app
        self._sessions = session_activity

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
            if self._sessions is not None \
                    and scope.get("path") == "/mcp":
                send = self._track_session(scope, send)
        await self.app(scope, receive, send)

    def _track_session(self, scope, send):
        """Observe one /mcp request/response for the session
        tracker; returns the (possibly wrapped) send callable."""
        tracker = self._sessions
        request_sid = None
        for name, value in scope.get("headers", []):
            if name.lower() == b"mcp-session-id":
                request_sid = value.decode("latin-1")
                break
        if scope.get("method") == "DELETE":
            # Explicit termination wins: the DELETE response may
            # still carry the session header, and it must not
            # resurrect the session it just ended.
            if request_sid:
                tracker.end(request_sid)
            return send
        if request_sid:
            tracker.touch(request_sid)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                for name, value in message.get("headers", []):
                    if name.lower() == b"mcp-session-id":
                        tracker.touch(value.decode("latin-1"))
                        break
            await send(message)

        return send_wrapper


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
    return QueryTokenAuthMiddleware(app,
                                     session_activity=session_activity)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(build_app(), host="0.0.0.0", port=PORT)
