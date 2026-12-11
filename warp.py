"""Optional Cloudflare WARP egress for the server's Chrome browsers.

Why this exists (2026-12-09): the Altare node's direct egress IP
is intermittently classified by Google as an unsupported region —
Gemini serves its region wall ("Gemini isn't currently supported
in your country" / 「お住まいの国では…」) to MOST accounts, most
of the time, and the flapping got worse over the morning. The
browsers are fine; the egress is the problem. Routing Chrome's
traffic through Cloudflare WARP gives it a different egress to
test against the wall.

Shape:
  - OFF by default. Only WARP_ENABLED=1/true turns any of this on.
    Disabled means: no subprocess, no probe, no proxy — launches
    behave exactly as before (modulo a static PROXY_SERVER, below).
  - The tunnel client is `usque` (unofficial WARP client using
    the MASQUE protocol), baked into the image at build time
    (Dockerfile, version + sha256 pinned). It exposes the tunnel
    as a SOCKS5 proxy on 127.0.0.1:11080; Chrome points at it via
    Playwright's `proxy` launch kwarg.
  - The WARP account is a free throwaway registration created AT
    RUNTIME on first use and stored at /data/warp/config.json —
    the data folder, so it survives redeploys. No account is ever
    baked into the image or committed to the repo.
  - Readiness gate: a browser only gets the proxy after a probe
    THROUGH the tunnel (GET https://www.cloudflare.com/cdn-cgi/trace
    over the SOCKS proxy) reports warp=on/plus. A failed probe
    means launches go DIRECT — Chrome is never sent into a dead
    proxy, which would be strictly worse than the wall.
  - Transport fallback: usque's default MASQUE transport is
    HTTP/3 over QUIC (UDP). Where outbound UDP is blocked the
    tunnel process stays alive but never connects — only the
    probe can tell. After a start whose probe fails, the
    supervisor restarts usque once with --http2 (MASQUE over
    TCP+TLS) and keeps that transport.

Precedence (effective_proxy(), consulted by gemini_driver on
EVERY launch, headed login handover included):
  WARP_ENABLED and probe ok  -> socks5://127.0.0.1:11080
  WARP_ENABLED and probe bad -> None (direct; PROXY_SERVER is
                                NOT used as a fallback — the
                                operator asked for WARP or direct)
  WARP disabled              -> PROXY_SERVER env, else None
"""

from __future__ import annotations

import asyncio
import os
import socket
import ssl
import time

SOCKS_HOST = "127.0.0.1"
SOCKS_PORT = 11080
SOCKS_URL = f"socks5://{SOCKS_HOST}:{SOCKS_PORT}"
USQUE_BIN = "/usr/local/bin/usque"
PROBE_HOST = "www.cloudflare.com"
PROBE_PATH = "/cdn-cgi/trace"
PROBE_TIMEOUT = 10.0
# Probe results are cached this long: a launch burst (registry
# relaunching several accounts) pays one probe, not one per
# browser, while a tunnel that dies is re-detected within half a
# minute.
PROBE_CACHE_SECONDS = 30.0
# Delay between usque start and the post-start verification probe:
# long enough for the MASQUE handshake on a healthy path.
POST_START_PROBE_DELAY = 3.0
RESTART_BACKOFF_SECONDS = 5.0
# Tunnel health watch: usque can stay alive while its tunnel
# silently dies (observed live 2026-12-11: enabled but not
# connected, launches going direct into the region wall, no
# self-recovery). Probe periodically; after this many
# consecutive failures, bounce the process (flipping transport)
# so the supervisor restarts it.
HEALTH_INTERVAL_SECONDS = 60.0
HEALTH_FAILURES_TO_BOUNCE = 2


def parse_warp_enabled(raw: str | None) -> bool:
    """WARP_ENABLED env value -> bool. Default OFF (unlike the
    watcher/auto-approve switches): only an explicit 1/true
    enables the WARP egress — it changes where ALL browser
    traffic leaves from, so it must be opted into."""
    if raw is None:
        return False
    return str(raw).strip().lower() in ("1", "true")


def default_config_dir() -> str:
    """Where the runtime WARP registration lives. /data/warp by
    default (the Altare data folder — survives redeploys);
    WARP_DIR overrides for non-standard layouts/tests."""
    return os.environ.get("WARP_DIR", "/data/warp")


def parse_trace(text: str) -> dict:
    """Parse a cloudflare /cdn-cgi/trace body (key=value lines)."""
    fields: dict[str, str] = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip()
    return fields


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ConnectionError("socket closed mid-read")
        data += chunk
    return data


def probe_egress_sync(proxy_host: str = SOCKS_HOST,
                      proxy_port: int = SOCKS_PORT,
                      timeout: float = PROBE_TIMEOUT,
                      dest_host: str = PROBE_HOST,
                      dest_port: int = 443) -> dict | None:
    """One egress probe THROUGH the SOCKS5 proxy: SOCKS CONNECT
    to the trace endpoint, TLS over the tunnel, GET the trace,
    parse it. Returns the trace fields ({"warp": ..., "loc": ...,
    "ip": ...}) or None on ANY failure — a probe that cannot
    complete proves nothing about the egress, and the caller
    treats it as "not connected". Blocking stdlib only; callers
    run it via asyncio.to_thread."""
    try:
        with socket.create_connection((proxy_host, proxy_port),
                                      timeout=timeout) as raw:
            raw.settimeout(timeout)
            # SOCKS5 greeting: version 5, one method, no-auth.
            raw.sendall(b"\x05\x01\x00")
            if _recv_exact(raw, 2) != b"\x05\x00":
                return None
            # CONNECT with a domain-name address (ATYP=3): name
            # resolution happens on the far side of the tunnel.
            host_b = dest_host.encode("idna")
            raw.sendall(b"\x05\x01\x00\x03" + bytes([len(host_b)])
                        + host_b + dest_port.to_bytes(2, "big"))
            head = _recv_exact(raw, 4)
            if head[0] != 5 or head[1] != 0:
                return None
            atyp = head[3]
            if atyp == 1:
                _recv_exact(raw, 4)
            elif atyp == 3:
                _recv_exact(raw, _recv_exact(raw, 1)[0])
            elif atyp == 4:
                _recv_exact(raw, 16)
            else:
                return None
            _recv_exact(raw, 2)  # bound port
            ctx = ssl.create_default_context()
            with ctx.wrap_socket(raw, server_hostname=dest_host) as tls:
                tls.sendall(
                    f"GET {PROBE_PATH} HTTP/1.1\r\n"
                    f"Host: {dest_host}\r\n"
                    "User-Agent: altare-gemini-mcp warp probe\r\n"
                    "Connection: close\r\n\r\n".encode())
                data = b""
                while len(data) < 65536:
                    chunk = tls.recv(8192)
                    if not chunk:
                        break
                    data += chunk
    except (OSError, ssl.SSLError, ConnectionError):
        return None
    body = data.decode("utf-8", "replace").split("\r\n\r\n", 1)[-1]
    fields = parse_trace(body)
    if "warp" not in fields:
        return None
    return fields


async def _default_prober() -> dict | None:
    return await asyncio.to_thread(probe_egress_sync)


async def _default_runner(argv: list[str]):
    """Start usque as a managed subprocess. Its output goes to
    the server log (stdout/stderr inherited prints would tangle
    with asyncio's pipes; DEVNULL keeps the supervisor's own
    [warp] lines as the record)."""
    return await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL)


async def _default_register_runner(usque_bin: str,
                                   config_path: str) -> int:
    """Register a fresh free WARP account into `config_path`.
    -a accepts the Cloudflare ToS non-interactively; a "y" line
    is ALSO fed on stdin in case a build ever prompts anyway.
    Returns the exit code."""
    proc = await asyncio.create_subprocess_exec(
        usque_bin, "-c", config_path, "register", "-a",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate(b"y\n")
    tail = (out or b"").decode("utf-8", "replace").strip().splitlines()
    for line in tail[-3:]:
        print(f"[warp] register: {line}", flush=True)
    return proc.returncode if proc.returncode is not None else 1


class WarpManager:
    """Owns the usque subprocess and the readiness gate.

    Everything external is injectable for tests: `runner`
    (subprocess starter), `register_runner`, `prober` (async,
    returns trace fields or None), and `clock` (monotonic)."""

    def __init__(self, *, enabled: bool | None = None,
                 config_dir: str | None = None,
                 usque_bin: str = USQUE_BIN,
                 runner=None, register_runner=None, prober=None,
                 clock=None) -> None:
        if enabled is None:
            enabled = parse_warp_enabled(os.environ.get("WARP_ENABLED"))
        self.enabled = enabled
        self.config_dir = config_dir or default_config_dir()
        self.usque_bin = usque_bin
        self._runner = runner or _default_runner
        self._register_runner = register_runner or _default_register_runner
        self._prober = prober or _default_prober
        self._clock = clock or time.monotonic
        self._proc = None
        self._supervisor_task: asyncio.Task | None = None
        self._stopping = False
        self._http2 = False
        # Probe cache: (monotonic ts, fields-or-None). _last_connected
        # / _egress_loc are the durable record status() reports —
        # status never probes on its own.
        self._probe_cache: tuple[float, dict | None] | None = None
        self._last_connected = False
        self._egress_loc: str | None = None
        self._proxy_applied = False

    @property
    def config_path(self) -> str:
        return os.path.join(self.config_dir, "config.json")

    # -- lifecycle -------------------------------------------------

    async def start(self) -> None:
        """Begin supervising usque. A no-op when disabled (no
        subprocess, no task) or already started."""
        if not self.enabled or self._supervisor_task is not None:
            return
        self._stopping = False
        self._supervisor_task = asyncio.ensure_future(self._supervise())
        print("[warp] enabled — supervisor started "
              f"(config {self.config_path})", flush=True)

    async def stop(self) -> None:
        self._stopping = True
        task, self._supervisor_task = self._supervisor_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self._terminate_proc()

    async def _terminate_proc(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass

    def _socks_argv(self) -> list[str]:
        argv = [self.usque_bin, "-c", self.config_path, "socks",
                "-b", SOCKS_HOST, "-p", str(SOCKS_PORT)]
        if self._http2:
            argv.append("--http2")
        return argv

    async def _ensure_config(self) -> bool:
        """Register a WARP account iff none is stored yet.
        Returns True when a config exists afterwards."""
        if os.path.exists(self.config_path):
            return True
        os.makedirs(self.config_dir, exist_ok=True)
        print(f"[warp] no account at {self.config_path} — "
              "registering a free WARP account", flush=True)
        try:
            rc = await self._register_runner(self.usque_bin,
                                             self.config_path)
        except Exception as exc:  # noqa: BLE001
            print(f"[warp] registration failed: {exc!r}", flush=True)
            return False
        if rc != 0 or not os.path.exists(self.config_path):
            print(f"[warp] registration failed (exit {rc})",
                  flush=True)
            return False
        print("[warp] WARP account registered", flush=True)
        return True

    async def _supervise(self) -> None:
        """Keep usque running: (re)start it whenever it exits,
        with a small backoff. After each start, verify the tunnel
        with a real probe; a failed probe on the default QUIC
        transport flips the next start to --http2 (UDP egress is
        commonly blocked, and usque idles instead of exiting
        when its tunnel never connects, so process liveness
        proves nothing)."""
        while not self._stopping:
            try:
                if not await self._ensure_config():
                    await asyncio.sleep(RESTART_BACKOFF_SECONDS)
                    continue
                self._proc = await self._runner(self._socks_argv())
                self._probe_cache = None
                print(f"[warp] usque started "
                      f"({'http2' if self._http2 else 'quic'} "
                      f"transport, socks {SOCKS_URL})", flush=True)
                probe_task = asyncio.ensure_future(
                    self._health_watch())
                try:
                    rc = await self._proc.wait()
                finally:
                    probe_task.cancel()
                self._last_connected = False
                if not self._stopping:
                    print(f"[warp] usque exited (rc={rc}); "
                          "restarting", flush=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                print(f"[warp] supervisor error: {exc!r}", flush=True)
            if not self._stopping:
                await asyncio.sleep(RESTART_BACKOFF_SECONDS)

    @staticmethod
    def _fields_connected(fields) -> bool:
        return bool(fields
                    and fields.get("warp") in ("on", "plus"))

    async def _health_watch(self) -> None:
        """Probe the tunnel after start, then periodically.

        First probe (post-start): a failure on the default QUIC
        transport flips to --http2 and bounces at once (blocked
        UDP shape). After that, probe every health_interval; a
        tunnel that dies while usque stays alive is bounced
        (transport flipped) after health_failures_to_bounce
        consecutive failures, so the supervisor restarts it
        instead of launches silently going direct forever."""
        await asyncio.sleep(POST_START_PROBE_DELAY)
        fields = await self._probe(force=True)
        failures = 0
        if not self._fields_connected(fields) \
                and not self._http2 \
                and not self._stopping:
            # QUIC never connected (the classic blocked-UDP
            # shape): flip transport and bounce the process; the
            # supervisor loop restarts it with --http2.
            self._http2 = True
            print("[warp] probe failed on quic transport — "
                  "restarting usque with --http2", flush=True)
            await self._terminate_proc()
            return
        if not self._fields_connected(fields):
            failures = 1
        while not self._stopping:
            await asyncio.sleep(HEALTH_INTERVAL_SECONDS)
            if self._stopping:
                return
            fields = await self._probe(force=True)
            if self._fields_connected(fields):
                failures = 0
                continue
            failures += 1
            print(f"[warp] health probe failed "
                  f"({failures}/"
                  f"{HEALTH_FAILURES_TO_BOUNCE})",
                  flush=True)
            if failures >= HEALTH_FAILURES_TO_BOUNCE:
                self._http2 = not self._http2
                print("[warp] tunnel dead while usque alive — "
                      "bouncing with "
                      f"{'http2' if self._http2 else 'quic'} "
                      "transport", flush=True)
                await self._terminate_proc()
                return

    # -- readiness gate ---------------------------------------------

    async def _probe(self, *, force: bool = False) -> dict | None:
        now = self._clock()
        if not force and self._probe_cache is not None:
            ts, fields = self._probe_cache
            if now - ts < PROBE_CACHE_SECONDS:
                return fields
        try:
            fields = await self._prober()
        except Exception:  # noqa: BLE001 - a probe error is a failed probe
            fields = None
        self._probe_cache = (self._clock(), fields)
        self._last_connected = bool(
            fields and fields.get("warp") in ("on", "plus"))
        if fields and fields.get("loc"):
            self._egress_loc = fields["loc"]
        return fields

    async def connected(self) -> bool:
        """True iff a (cached ~30 s) probe through the tunnel
        reports WARP egress. Always False when disabled."""
        if not self.enabled:
            return False
        fields = await self._probe()
        return bool(fields and fields.get("warp") in ("on", "plus"))

    async def effective_proxy(self) -> str | None:
        """The proxy ONE browser launch should use, with the
        decision logged. Only called when WARP is enabled (the
        module-level effective_proxy handles the disabled case):
        the SOCKS URL when the tunnel probes connected, else
        None — launches go direct rather than into a dead proxy."""
        if await self.connected():
            self._proxy_applied = True
            print(f"[warp] connected loc={self._egress_loc} — "
                  f"launch via {SOCKS_URL}", flush=True)
            return SOCKS_URL
        self._proxy_applied = False
        print("[warp] probe failed — launch direct (no proxy)",
              flush=True)
        return None

    def status(self) -> dict:
        """browser_status block: {enabled, connected, egress_loc,
        proxy_applied}. Reports the last known probe state —
        status() never probes or launches anything itself."""
        return {"enabled": self.enabled,
                "connected": self._last_connected if self.enabled
                else False,
                "egress_loc": self._egress_loc if self.enabled
                else None,
                "proxy_applied": self._proxy_applied if self.enabled
                else False}


# ---------------------------------------------------------------------------
# Module-level singleton + the driver's one-call API
# ---------------------------------------------------------------------------

_manager: WarpManager | None = None


def get_manager() -> WarpManager:
    global _manager
    if _manager is None:
        _manager = WarpManager()
    return _manager


def set_manager(manager: WarpManager | None) -> None:
    """Replace the singleton (tests; None restores lazy default)."""
    global _manager
    _manager = manager


async def start() -> None:
    await get_manager().start()


async def stop() -> None:
    await get_manager().stop()


def status() -> dict:
    return get_manager().status()


async def effective_proxy() -> str | None:
    """Resolve the proxy for one browser launch (see the module
    docstring for the precedence). Consulted by gemini_driver on
    every launch — headless and the headed login handover alike,
    since both go through GeminiDriver._launch_once."""
    manager = get_manager()
    if manager.enabled:
        return await manager.effective_proxy()
    proxy = os.environ.get("PROXY_SERVER") or None
    if proxy:
        print(f"[proxy] launch via PROXY_SERVER {proxy}", flush=True)
    return proxy
