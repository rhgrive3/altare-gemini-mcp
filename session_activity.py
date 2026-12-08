"""MCP client-session activity tracking (for the session-end
zombie sweep).

Why this exists: orphaned Chrome processes should also be swept
when the last MCP client goes away — that is when the container
is most likely to be left holding crashed-launch leftovers with
nobody watching. The honest constraint: the FastMCP streamable-
HTTP stack exposes NO per-session close callback to the app, so
this module tracks sessions at the one layer the server itself
owns — the auth middleware (server.QueryTokenAuthMiddleware),
which sees every /mcp request and response:

  - a session becomes known when its id appears (the
    `mcp-session-id` response header of the initialize call, or
    the request header of any later call) — touch();
  - an explicit session termination (HTTP DELETE with the
    session header, per the streamable-HTTP spec) removes it —
    end();
  - a session that simply walks away (the common case: clients
    rarely send DELETE) expires after IDLE_TIMEOUT seconds
    without a request.

"Last session ended" is therefore: the active count was > 0 and
is now 0 — by DELETE or by inactivity expiry, whichever comes
first. dropped_to_zero() is a CONSUMING check (the watcher polls
it once per tick): each drop is reported exactly once, and a new
session re-arms it. This is an activity-based equivalent of a
session-close hook, not the hook itself — README says so too.

Thread-safe (the middleware runs on the server loop, the
watcher's check too, but the lock costs nothing and keeps the
tracker safe under any caller).
"""

from __future__ import annotations

import threading
import time

# A session with no request for this long counts as gone.
IDLE_TIMEOUT_SECONDS = 600.0


class McpSessionActivity:
    """Active MCP session ids by last-seen time."""

    def __init__(self, clock=time.time,
                 idle_timeout: float = IDLE_TIMEOUT_SECONDS) -> None:
        self._clock = clock
        self._idle_timeout = float(idle_timeout)
        self._seen: dict[str, float] = {}
        self._had_active = False
        self._lock = threading.Lock()

    # -- observation -------------------------------------------------

    def touch(self, session_id: str | None) -> None:
        """Record activity for a session (id from a request or
        response `mcp-session-id` header). Empty ids are ignored."""
        if not session_id:
            return
        with self._lock:
            self._seen[str(session_id)] = self._clock()
            self._had_active = True

    def end(self, session_id: str | None) -> None:
        """Forget a session now (explicit DELETE termination)."""
        if not session_id:
            return
        with self._lock:
            self._seen.pop(str(session_id), None)

    # -- queries -------------------------------------------------------

    def _prune(self, now: float) -> None:
        stale = [sid for sid, seen in self._seen.items()
                 if now - seen > self._idle_timeout]
        for sid in stale:
            del self._seen[sid]

    def active_count(self) -> int:
        """Sessions seen within the idle window."""
        with self._lock:
            self._prune(self._clock())
            if self._seen:
                self._had_active = True
            return len(self._seen)

    def dropped_to_zero(self) -> bool:
        """Consuming check: True exactly once per transition from
        >= 1 active session to 0 (by DELETE or idle expiry). The
        watcher calls this once per tick and runs the zombie
        sweep when it fires."""
        with self._lock:
            self._prune(self._clock())
            active = len(self._seen)
            dropped = self._had_active and active == 0
            self._had_active = active > 0
            return dropped
