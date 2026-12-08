"""Playwright driver for the Gemini web app (gemini.google.com).

One persistent Chromium context (user_data_dir = PROFILE_DIR) holds the
Google login state across restarts. Each Gemini chat maps to one page in
that context; chat_id is the id from the chat URL (/app/<chat_id>).

Multi-account: a GeminiDriver serves ONE account. DriverRegistry (at
the bottom of this module) owns one lazily-created driver per account
label, each rooted at its own profile dir (see the account-label
section below), so several Google accounts can be operated from one
server, selectable per tool call.

IMPORTANT — selector status:
  Every selector below is marked VERIFIED or UNVERIFIED.
  UNVERIFIED means it was written from knowledge of the Gemini web UI's
  general structure but has NOT been confirmed against the live DOM in this
  environment. Do not treat any UNVERIFIED selector as working until it has
  been checked on the live page (see README "First-run checks").
  Gemini's DOM changes frequently; expect to adjust.

Nothing in this module types Google credentials. If the browser is not
logged in, functions raise LoginRequired so the caller can ask the user to
complete login through the headed/noVNC handover (see README).
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from dataclasses import dataclass, field

from playwright.async_api import (
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

GEMINI_BASE = "https://gemini.google.com"
GEMINI_APP = GEMINI_BASE + "/app"

# ---------------------------------------------------------------------------
# Selectors. Most are UNVERIFIED against the live DOM; the sign-in
# affordances and the Chat/Task toggle were CALIBRATED against the live
# logged-out DOM on 2026-12-08 (see their comments) and still need
# post-login confirmation.
# ---------------------------------------------------------------------------

# The prompt input is a contenteditable rich-textarea in the Gemini app.
# UNVERIFIED
SEL_PROMPT_INPUT = 'rich-textarea div[contenteditable="true"], div[role="textbox"][aria-label]'
# Send button next to the input. The live UI is Japanese, so the aria
# label is 送信; the English "Send" is kept for other locales.
SEL_SEND_BUTTON = ('button[aria-label*="Send"], button[aria-label*="送信"], '
                   'button.send-button')
# Stop button shown while a response is generating. UNVERIFIED
SEL_STOP_BUTTON = 'button[aria-label*="Stop"], button[aria-label*="停止"]'
# Model picker (opens the model menu; "Neon" is a model codename used by
# the user's workflow — the label shown in the picker must be confirmed on
# the live page). UNVERIFIED
SEL_MODEL_PICKER = 'button[aria-label*="model"], [data-test-id="bard-mode-menu-button"]'
# "New chat" entry in the side navigation. UNVERIFIED
SEL_NEW_CHAT = 'a[aria-label*="New chat"], button[aria-label*="New chat"]'
# Side-nav chat list entries (links to /app/<id>). UNVERIFIED
SEL_CHAT_LIST_LINKS = 'nav a[href*="/app/"]'
# Response containers. get_state() extracts replies with _RESPONSES_JS
# (top-level <model-response> elements preferred, nested matches
# dropped) rather than a bare locator over this union, which
# double-counted nested nodes (model-response > message-content).
SEL_RESPONSE = 'model-response, .model-response-text, message-content'
# Sign-in affordances shown when logged out. Only VISIBLE matches count
# — signed-in pages also contain hidden accounts.google.com links
# (account menu), so raw presence in the DOM proves nothing.
# CALIBRATED 2026-12-08 against the live logged-out DOM of
# https://gemini.google.com/app: the page renders an <a> "Sign in"
# (href="#"), two <button> "Sign in", and the hint text "Sign in to save
# activity". (The previous aria-label-based selector missed all of
# these, so a logged-out page could report logged_in=None.)
# Playwright's :text-is() matches elements whose whitespace-normalised
# visible text is EXACTLY the given string — "Sign in", not longer
# labels that merely contain it.
SEL_SIGN_IN_BUTTONS = (
    'a:text-is("Sign in"), button:text-is("Sign in"), '
    'a:text-is("ログイン"), button:text-is("ログイン")'
)
# Any visible element containing this hint text. :text() matches the
# smallest element containing the substring.
SEL_SIGN_IN_HINT = ':text("Sign in to save activity")'
# Legacy fallback: a visible ServiceLogin link also proves logged-out.
SEL_SIGN_IN_LINK = 'a[href*="ServiceLogin"]'
# _detect_login() checks each of these in turn.
SIGN_IN_SELECTORS = (SEL_SIGN_IN_BUTTONS, SEL_SIGN_IN_HINT, SEL_SIGN_IN_LINK)
# Google account avatar / account button in the top bar — only rendered
# for a signed-in session. This is the positive evidence that login
# detection requires before it may report logged_in=True. UNVERIFIED
SEL_ACCOUNT_AVATAR = (
    'button[aria-label*="Google Account"], a[aria-label*="Google Account"], '
    'button[aria-label*="Google アカウント"], '
    'a[aria-label*="Google アカウント"]'
)
# File upload: the "+" / attach button and the hidden file input. UNVERIFIED
SEL_ATTACH_BUTTON = 'button[aria-label*="Upload"], button[aria-label*="Attach"]'
SEL_FILE_INPUT = 'input[type="file"]'
# Task-mode toggle. CALIBRATED (logged-out DOM, 2026-12-08): the Gemini
# landing page renders separate buttons whose exact visible text is
# "Chat" and "Task" (the Chat/Task toggle), plus a mode picker button
# whose aria-label starts with "Open mode picker" (observed:
# "Open mode picker, currently Auto").
# SUPERSEDED for the logged-in UI (2026-12-08, live test): on the
# signed-in new-chat page the toggle sits UNDER the composer as two
# pill labels — "Chat" as the selected pill, "Task" plain — and
# `button:text-is("Task")` does NOT match them (they are not <button>
# elements with that exact text). set_task_mode() therefore no longer
# relies on these selectors: it finds the pills by exact visible text
# via _TOGGLE_JS, reads a selection signature from both, clicks, and
# only reports success when the signature afterwards shows the target
# selected. These constants remain as documentation of the old guess.
# VERIFIED live (2026-12-08, self-test on digest a4881167): the pills
# are `gem-segmented-button` custom elements and the selection signal
# is a class token ending in `-selected` on the pill itself
# (`gem-segmented-button-selected`); aria/data/bg carry nothing.
SEL_TASK_BUTTON = 'button:text-is("Task")'
SEL_CHAT_BUTTON = 'button:text-is("Chat")'
# The mode picker is NOT the model picker (see SEL_MODEL_PICKER): it
# switches interaction mode (Auto/...). Recorded from the logged-out
# DOM; not used for model selection.
SEL_MODE_PICKER = 'button[aria-label^="Open mode picker"]'

CHAT_URL_RE = re.compile(r"/app/([0-9a-f]{8,})")

# ---------------------------------------------------------------------------
# Account labels and profile resolution (multi-account support)
#
# One GeminiDriver instance serves ONE Google account, rooted at one
# persistent profile dir. Accounts are addressed by short labels:
# "default" plus operator-chosen names like "work" or "alt-2". Labels
# become directory names under ACCOUNTS_DIR, so they are restricted
# to [a-z0-9_-] (lowercased); anything else — path separators, "..",
# spaces — is rejected outright, so a label can never escape the
# accounts dir.
# ---------------------------------------------------------------------------

DEFAULT_ACCOUNT = "default"
_ACCOUNT_LABEL_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")


def sanitize_account_label(label: str | None) -> str:
    """Normalise an account label, or raise ValueError.

    None / empty mean the default account. Anything else is stripped
    and lowercased and must then fullmatch [a-z0-9][a-z0-9_-]* —
    path traversal ("..", "/", "\\") can never survive that.
    """
    if label is None:
        return DEFAULT_ACCOUNT
    cleaned = str(label).strip().lower()
    if not cleaned:
        return DEFAULT_ACCOUNT
    if not _ACCOUNT_LABEL_RE.fullmatch(cleaned):
        raise ValueError(
            f"invalid account label {label!r}: labels are lowercased "
            "and may contain only [a-z0-9_-], starting with a letter "
            "or digit")
    return cleaned


def resolve_profile_dir(label: str, accounts_dir: str,
                        legacy_profile_dir: str) -> str:
    """Map an account label to its persistent profile directory.

    Named accounts live at <accounts_dir>/<label>. The DEFAULT
    account resolves to the LEGACY profile dir (PROFILE_DIR,
    /data/profile — where the original single-account login lives)
    whenever that dir exists and no <accounts_dir>/default has been
    created yet: the existing login is adopted in place, never
    copied. Once <accounts_dir>/default exists it wins, so the
    migration is one-way and stable.
    """
    label = sanitize_account_label(label)
    if label != DEFAULT_ACCOUNT:
        return os.path.join(accounts_dir, label)
    new_default = os.path.join(accounts_dir, DEFAULT_ACCOUNT)
    if os.path.isdir(new_default):
        return new_default
    if legacy_profile_dir and os.path.isdir(legacy_profile_dir):
        return legacy_profile_dir
    return new_default


def discover_account_labels(accounts_dir: str) -> list[str]:
    """All account labels known on disk: "default" (always — it
    resolves to the legacy dir or a fresh dir) plus every validly
    named subdirectory of accounts_dir. Sorted, default first."""
    labels = {DEFAULT_ACCOUNT}
    if accounts_dir and os.path.isdir(accounts_dir):
        for entry in os.listdir(accounts_dir):
            if not _ACCOUNT_LABEL_RE.fullmatch(entry):
                continue
            if os.path.isdir(os.path.join(accounts_dir, entry)):
                labels.add(entry)
    return sorted(labels,
                  key=lambda name: (name != DEFAULT_ACCOUNT, name))

# JS used by page_info(): collect a visible-text sample and the visible
# interactive elements (for calibrating the UNVERIFIED selectors above
# against the live DOM). Runs in the page; returns plain JSON data.
_PAGE_INFO_JS = """() => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  const text = (document.body && document.body.innerText) || '';
  const elements = [];
  const nodes = document.querySelectorAll(
    'button, a, input, textarea, select, ' +
    '[role="button"], [role="link"], [contenteditable="true"]');
  for (const el of nodes) {
    if (elements.length >= 60) break;
    if (!isVisible(el)) continue;
    elements.push({
      tag: el.tagName.toLowerCase(),
      text: ((el.innerText || el.value || '') + '').trim().slice(0, 120),
      aria_label: el.getAttribute('aria-label'),
      placeholder: el.getAttribute('placeholder'),
      type: el.getAttribute('type'),
      href: el.tagName === 'A' ? el.getAttribute('href') : null,
      disabled: !!el.disabled ||
                el.getAttribute('aria-disabled') === 'true',
    });
  }
  return { text_sample: text.slice(0, 2000), elements };
}"""


# JS used by _measure_window_size(): the headed window's REAL size as
# the page sees it. window.outerWidth/outerHeight describe the whole
# browser window on the X display (what the VNC view shows), unlike a
# Playwright screenshot, which captures only the emulated viewport.
_WINDOW_SIZE_JS = """() => ({
  outer_width: window.outerWidth,
  outer_height: window.outerHeight,
  screen_width: window.screen.width,
  screen_height: window.screen.height,
})"""


# JS used by probe(): generic live-DOM diagnostic. Finds elements by
# CSS selector, or by exact visible text (smallest elements only —
# ancestors whose text merely aggregates a child's are dropped), and
# returns structure for each match: tag, role, class, aria state, text,
# bounding rect, visibility, and an outerHTML snippet. This is how the
# UNVERIFIED selectors above get calibrated against the real DOM.
_PROBE_JS = """({selector, text, contains, limit}) => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  let nodes = [];
  if (selector) {
    try {
      nodes = Array.from(document.querySelectorAll(selector));
    } catch (e) {
      return {error: 'bad selector: ' + e.message, matches: []};
    }
  } else if (text !== null && text !== undefined) {
    for (const el of document.querySelectorAll('body *')) {
      const t = ((el.innerText || '') + '').trim();
      if (contains ? t.includes(text) : t === text) nodes.push(el);
    }
    nodes = nodes.filter(
      n => !nodes.some(m => m !== n && n.contains(m)));
  }
  return {error: null, matches: nodes.slice(0, limit).map(el => {
    const r = el.getBoundingClientRect();
    return {
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role'),
      class: (el.getAttribute('class') || '').slice(0, 200),
      aria_label: el.getAttribute('aria-label'),
      aria_selected: el.getAttribute('aria-selected'),
      aria_pressed: el.getAttribute('aria-pressed'),
      text: ((el.innerText || '') + '').trim().slice(0, 120),
      rect: {x: Math.round(r.x), y: Math.round(r.y),
             width: Math.round(r.width), height: Math.round(r.height)},
      visible: isVisible(el),
      outer_html: (el.outerHTML || '').slice(0, 500),
    };
  })};
}"""


# JS used by get_state(): the texts of all model responses on the page,
# in DOM order. Prefers top-level <model-response> elements; nested
# matches (a message-content inside a model-response) are dropped so
# one reply is never counted twice.
_RESPONSES_JS = """() => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  let nodes = Array.from(document.querySelectorAll('model-response'));
  if (!nodes.length)
    nodes = Array.from(document.querySelectorAll('.model-response-text'));
  if (!nodes.length)
    nodes = Array.from(document.querySelectorAll('message-content'));
  nodes = nodes.filter(
    n => !nodes.some(m => m !== n && m.contains(n)));
  return nodes.filter(isVisible)
              .map(n => ((n.innerText || '') + '').trim());
}"""


# JS used by set_task_mode(): find the Chat/Task toggle pill by its
# exact visible text. The signed-in UI renders the toggle under the
# composer as pill labels that are NOT <button> elements, so this
# works structurally: take the smallest visible element whose text is
# exactly the label, climb to the pill root (the outermost ancestor
# whose text is still exactly the label — the next ancestor up is the
# segmented container holding BOTH pills), tag the pill root with
# data-gemini-toggle="<label>" so Playwright can click it, and return
# a selection signature read from the pill root (aria state, data
# state, computed background/font) for before/after verification.
_TOGGLE_JS = """(label) => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  const area = (el) => {
    const r = el.getBoundingClientRect();
    return r.width * r.height;
  };
  const matches = [];
  for (const el of document.querySelectorAll('body *')) {
    if (!isVisible(el)) continue;
    if (((el.innerText || '') + '').trim() === label) matches.push(el);
  }
  if (!matches.length) return null;
  matches.sort((a, b) => area(a) - area(b));
  let root = matches[0];
  while (root.parentElement &&
         ((root.parentElement.innerText || '') + '').trim() === label &&
         isVisible(root.parentElement)) {
    root = root.parentElement;
  }
  for (const el of document.querySelectorAll('[data-gemini-toggle]'))
    el.removeAttribute('data-gemini-toggle');
  root.setAttribute('data-gemini-toggle', label);
  const s = window.getComputedStyle(root);
  return {
    tag: root.tagName.toLowerCase(),
    role: root.getAttribute('role'),
    class: (root.getAttribute('class') || '').slice(0, 200),
    aria_selected: root.getAttribute('aria-selected'),
    aria_pressed: root.getAttribute('aria-pressed'),
    aria_checked: root.getAttribute('aria-checked'),
    data_state: root.getAttribute('data-state'),
    bg: s.backgroundColor,
    color: s.color,
    font_weight: s.fontWeight,
  };
}"""


class LoginRequired(RuntimeError):
    """Raised when the persistent profile is not logged in to Google."""


class GeminiTimeout(RuntimeError):
    """Raised when an operation exceeds its deadline."""


class LoginInProgress(RuntimeError):
    """Raised when a login handover is requested while another
    account's handover is already running (the VNC stack is single),
    or login_done does not match the handover in progress."""


@dataclass
class ChatSession:
    chat_id: str
    page: Page
    created_at: float = field(default_factory=time.time)


class GeminiDriver:
    """Owns the Playwright persistent context and one Page per chat."""

    # X display / VNC endpoint used by the noVNC login handover.
    # The VNC server is TigerVNC's Xvnc: a single process that is both
    # the X server and the VNC server, so there is no separate
    # display-attach step. It binds localhost only; the outside world
    # reaches it solely through the token-gated WebSocket relay in
    # server.py.
    # Display :100 / port 5901 are DEDICATED to us: Altare's own app
    # wrapper (./.altare/startup, outside this image) already runs an
    # Xvfb on :99 and a password-protected x11vnc on 5900 at container
    # boot, and sharing those numbers killed the handover (the :99 X
    # server died, the relay connected but no RFB bytes ever flowed).
    # Never use :99/5900 here, and never kill them either.
    # Xvnc replaced the Xvfb + x11vnc pair after BOTH x11vnc instances
    # in this container (ours on 5901, the platform's on 5900) accepted
    # TCP connections but never sent the RFB greeting — x11vnc stalls
    # here, so it is not used at all anymore.
    VNC_DISPLAY = ":100"
    VNC_PORT = 5901
    # Display geometry for the handover. 854x563 keeps the iPad
    # landscape aspect (~1.52) the user views noVNC on, but with far
    # fewer desktop pixels: stretched over the same tablet screen,
    # every UI element is proportionally bigger than it was at
    # 1280x844, and at ~854 CSS px wide Gemini switches to its
    # compact layout, where the prompt spans most of the width. This
    # replaced a --force-device-scale-factor attempt that pixel
    # measurement proved did not change the rendered layout at all.
    VNC_WIDTH = 854
    VNC_HEIGHT = 563
    # Page viewport of the normal headless browser. Deliberately NOT
    # derived from the VNC geometry: headless launches are unchanged
    # by the handover sizing below.
    BASE_VIEWPORT_WIDTH = 1280
    BASE_VIEWPORT_HEIGHT = 900
    # Xvnc's stdout/stderr land here; the tail is quoted in
    # login_start's step errors so a failed start is diagnosable from
    # the tool result alone.
    VNC_LOG_PATH = "/tmp/xvnc-100.log"

    def __init__(self, profile_dir: str, headless: bool = True,
                 browser_channel: str | None = None) -> None:
        self.profile_dir = profile_dir
        self.headless = headless  # base mode (env HEADLESS)
        # Browser binary: real Google Chrome by default. Google's
        # sign-in refuses Playwright's bundled Chromium ("this browser
        # or app may not be secure"), so the Dockerfile installs
        # google-chrome-stable and the context launches it via
        # channel="chrome". BROWSER_CHANNEL overrides the constructor
        # argument; the value "chromium" (or empty) means the bundled
        # Chromium with no channel — for environments without Chrome.
        # The SAME binary serves headed and headless launches:
        # Chrome and Chromium must never share one profile dir.
        if browser_channel is None:
            browser_channel = os.environ.get("BROWSER_CHANNEL", "chrome")
        self.browser_channel = browser_channel
        self._pw: Playwright | None = None
        self._ctx: BrowserContext | None = None
        self._chats: dict[str, ChatSession] = {}
        self._lock = asyncio.Lock()
        self._login_mode = False
        self._xvnc_proc: asyncio.subprocess.Process | None = None

    @property
    def is_running(self) -> bool:
        """True when this account's browser context is launched.
        Checking this never launches anything."""
        return self._ctx is not None

    # -- lifecycle ---------------------------------------------------------

    async def start(self, headless: bool | None = None) -> None:
        """Launch the persistent context if not already running.

        `headless=None` uses the base mode from construction; the login
        handover passes False explicitly (headed, under Xvnc).
        """
        if self._ctx is not None:
            return
        if headless is None:
            headless = self.headless
        os.makedirs(self.profile_dir, exist_ok=True)
        self._pw = await async_playwright().start()
        launch_kwargs: dict = {}
        args = [
            "--no-sandbox",  # containers on Altare run without userns
            "--disable-dev-shm-usage",  # /dev/shm is tiny in containers
            "--disable-gpu",
            # Anti-automation-fingerprint: Google sign-in is the whole
            # point of the handover, and it blocks browsers that smell
            # automated. Together with channel="chrome" below and the
            # ignore_default_args drop of --enable-automation, this
            # removes the standard automation tells (the
            # AutomationControlled blink feature / navigator.webdriver).
            "--disable-blink-features=AutomationControlled",
        ]
        if headless:
            viewport = {"width": self.BASE_VIEWPORT_WIDTH,
                        "height": self.BASE_VIEWPORT_HEIGHT}
        else:
            # Headed launch needs the Xvnc display started by
            # login_start(); pass it explicitly so it does not depend
            # on this process's inherited environment.
            launch_kwargs["env"] = {
                **os.environ, "DISPLAY": self.VNC_DISPLAY}
            # Pin the real browser window to the display rect. The
            # persistent profile restores whatever window bounds it
            # last had, and an oversized restored window spills past
            # the framebuffer edges in the VNC view — the page's
            # centered content looks shifted and top-right UI (e.g.
            # Chromium's "Restore pages" bubble) is clipped
            # off-screen. Playwright screenshots cannot show this:
            # they capture the emulated viewport, not the X window.
            # login_start() additionally verifies the live window
            # size and corrects it via CDP if it still exceeds the
            # display (see _verify_window_size).
            args += [
                f"--window-size={self.VNC_WIDTH},{self.VNC_HEIGHT}",
                "--window-position=0,0",
                "--start-maximized",
            ]
            viewport = {"width": self.VNC_WIDTH,
                        "height": self.VNC_HEIGHT}
        ctx_kwargs: dict = {}
        if self.browser_channel and self.browser_channel != "chromium":
            ctx_kwargs["channel"] = self.browser_channel
        self._ctx = await self._pw.chromium.launch_persistent_context(
            self.profile_dir,
            headless=headless,
            args=args,
            viewport=viewport,
            # --enable-automation is a Playwright default arg and one
            # of the fingerprints Google sign-in screens for; drop it.
            ignore_default_args=["--enable-automation"],
            **ctx_kwargs,
            **launch_kwargs,
        )

    async def close(self) -> None:
        if self._ctx is not None:
            await self._ctx.close()
            self._ctx = None
        if self._pw is not None:
            await self._pw.stop()
            self._pw = None
        self._chats.clear()

    async def recover(self) -> dict:
        """Restart the browser context, keeping the same profile dir."""
        await self.close()
        await self.start()
        return await self.status()

    # -- noVNC login handover ----------------------------------------------
    #
    # The persistent profile starts logged out and automation never types
    # Google credentials. For the first login (or any re-login), the user
    # drives a HEADED Chromium themselves through noVNC:
    #   login_start() -> headless browser stops (profile lock released),
    #     Xvnc starts, headed Chromium opens on the same profile.
    #   The user connects to /vnc/ (token-gated, see server.py) and logs
    #     in to Google interactively.
    #   login_done()  -> headed browser and VNC server stop, the normal
    #     headless browser relaunches on the same (now logged-in) profile.

    # -- our-process hygiene -------------------------------------------------
    #
    # Our Xvnc is identified by its unique arguments (display :100 /
    # RFB port 5901) so cleanup can never touch the platform's :99/5900
    # stack. Matching by /proc cmdline also finds orphans left behind
    # if this server process was restarted inside the container.

    @classmethod
    def _our_vnc_pids(cls) -> list[int]:
        pids: list[int] = []
        try:
            entries = os.listdir("/proc")
        except OSError:
            return pids
        display_num = cls.VNC_DISPLAY.lstrip(":")
        for entry in entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == os.getpid():
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    argv = [a.decode("utf-8", "replace")
                            for a in fh.read().split(b"\0") if a]
            except OSError:
                continue
            if not argv:
                continue
            prog = os.path.basename(argv[0])
            if prog == "Xvnc" and f":{display_num}" in argv[1:]:
                pids.append(pid)
        return pids

    async def _kill_our_vnc_processes(self) -> None:
        """SIGTERM (then SIGKILL) every Xvnc :100 process — ours only,
        including orphans from a previous server run."""
        import signal as _signal

        pids = self._our_vnc_pids()
        for pid in pids:
            try:
                os.kill(pid, _signal.SIGTERM)
            except OSError:
                pass
        for _ in range(25):
            if not self._our_vnc_pids():
                break
            await asyncio.sleep(0.2)
        for pid in self._our_vnc_pids():
            try:
                os.kill(pid, _signal.SIGKILL)
            except OSError:
                pass
        # A dead Xvnc can leave its socket/lock behind; a stale lock
        # makes the next Xvnc refuse to start. They are ours (:100).
        display_num = self.VNC_DISPLAY.lstrip(":")
        for path in (f"/tmp/.X11-unix/X{display_num}",
                     f"/tmp/.X{display_num}-lock"):
            try:
                os.unlink(path)
            except OSError:
                pass

    @classmethod
    def _step_error(cls, step: str, detail: str) -> RuntimeError:
        # Every step failure quotes the tail of Xvnc's own log: the
        # step name says WHERE it died, the log says WHY.
        tail = cls._vnc_log_tail()
        if tail:
            detail = f"{detail} | Xvnc log ({cls.VNC_LOG_PATH}) tail: {tail}"
        return RuntimeError(
            f"login_start failed at step {step!r}: {detail}")

    @classmethod
    def _vnc_log_tail(cls, lines: int = 20) -> str:
        try:
            with open(cls.VNC_LOG_PATH, "r", encoding="utf-8",
                      errors="replace") as fh:
                tail = fh.read().splitlines()[-lines:]
        except OSError:
            return ""
        return " ⏎ ".join(tail)

    async def _start_vnc_stack(self) -> None:
        """Start Xvnc :100 (RFB on :5901), verifying each step and
        failing loudly (naming the step, quoting the Xvnc log tail)
        instead of reporting a login mode whose VNC stream carries
        no bytes."""
        xvnc = shutil.which("Xvnc")
        if not xvnc:
            raise self._step_error(
                "binaries",
                "Xvnc not found in this image — the login handover "
                "needs the tigervnc-standalone-server package "
                "installed (see Dockerfile).")
        try:
            # (a) No stale process of ours may hold :100/5901.
            await self._kill_our_vnc_processes()
            self._xvnc_proc = None

            # (b) Xvnc: one process, X server + VNC server. Its
            # output goes to a log file (not DEVNULL) so step errors
            # can quote it. -SecurityTypes None = no VNC password;
            # Xvnc binds all interfaces by default, so -localhost
            # keeps it loopback-only — the token-gated relay in
            # server.py is the single entry point.
            log_fh = open(self.VNC_LOG_PATH, "wb")  # noqa: SIM115 - handed to the child
            try:
                self._xvnc_proc = await asyncio.create_subprocess_exec(
                    xvnc, self.VNC_DISPLAY,
                    "-rfbport", str(self.VNC_PORT),
                    "-SecurityTypes", "None",
                    "-PasswordFile", "/dev/null",
                    "-geometry", f"{self.VNC_WIDTH}x{self.VNC_HEIGHT}",
                    "-depth", "24",
                    "-localhost",
                    stdout=log_fh,
                    stderr=asyncio.subprocess.STDOUT,
                )
            finally:
                log_fh.close()

            # (c) Wait for the X socket.
            socket_path = (f"/tmp/.X11-unix/X"
                           f"{self.VNC_DISPLAY.lstrip(':')}")
            for _ in range(50):
                if os.path.exists(socket_path):
                    break
                if self._xvnc_proc.returncode is not None:
                    raise self._step_error(
                        "xvnc",
                        f"Xvnc {self.VNC_DISPLAY} exited during startup "
                        f"(rc={self._xvnc_proc.returncode})")
                await asyncio.sleep(0.2)
            else:
                raise self._step_error(
                    "xvnc",
                    f"X socket {socket_path} did not appear")

            # (d) Wait until the RFB port accepts TCP.
            for _ in range(50):
                try:
                    reader, writer = await asyncio.open_connection(
                        "127.0.0.1", self.VNC_PORT)
                except OSError:
                    if self._xvnc_proc.returncode is not None:
                        raise self._step_error(
                            "xvnc-listen",
                            f"Xvnc exited during startup "
                            f"(rc={self._xvnc_proc.returncode})")
                    await asyncio.sleep(0.2)
                    continue
                writer.close()
                break
            else:
                raise self._step_error(
                    "xvnc-listen",
                    f"nothing accepted TCP on 127.0.0.1:{self.VNC_PORT}")

            # (e) The listener must actually speak RFB: read the
            # greeting on a fresh connection. (A bare TCP accept proves
            # nothing — x11vnc accepted and then stalled forever at
            # exactly this step, which is why it was replaced.)
            try:
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", self.VNC_PORT)
                try:
                    greeting = await asyncio.wait_for(
                        reader.readexactly(12), timeout=15)
                finally:
                    writer.close()
            except Exception as exc:  # noqa: BLE001 - reported as the step
                raise self._step_error(
                    "xvnc-greeting",
                    f"could not read the RFB greeting from "
                    f"127.0.0.1:{self.VNC_PORT}: {exc!r}") from exc
            if not greeting.startswith(b"RFB "):
                raise self._step_error(
                    "xvnc-greeting",
                    f"unexpected greeting from 127.0.0.1:{self.VNC_PORT}: "
                    f"{greeting!r} (expected b'RFB ...')")
        except Exception:
            # Leave nothing half-started behind on failure.
            await self._stop_vnc_stack()
            raise

    async def _stop_vnc_stack(self) -> None:
        if self._xvnc_proc is not None and self._xvnc_proc.returncode is None:
            self._xvnc_proc.terminate()
            try:
                await asyncio.wait_for(self._xvnc_proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                self._xvnc_proc.kill()
        self._xvnc_proc = None
        # Orphans from a previous server process share our unique
        # args; sweep them too. :99/5900 (the platform's) never match.
        await self._kill_our_vnc_processes()

    async def _measure_window_size(self, page: Page) -> dict:
        """The headed window's real size per the page itself
        (outerWidth/outerHeight + screen size); {} if it cannot be
        measured. Never raises — a failed measurement must not break
        the login handover it merely reports on."""
        try:
            return await page.evaluate(_WINDOW_SIZE_JS)
        except Exception:  # noqa: BLE001 - report, don't fail
            return {}

    async def _verify_window_size(self, page: Page) -> dict:
        """Measure the headed window and, if it exceeds the Xvnc
        display, correct it once via CDP (Browser.setWindowBounds to
        exactly the display rect) and re-measure. Returns the final
        measured values either way, plus "corrected": whether the CDP
        correction was applied. Never raises.

        Units: window.outerWidth/outerHeight and screen.width/height
        are both in DIPs (CSS pixels), so "exceeds the display"
        compares outer against screen — NOT against the
        VNC_WIDTH/VNC_HEIGHT constants. The CDP correction, however,
        takes window bounds in PHYSICAL display pixels, so it still
        uses those constants verbatim.
        """
        size = await self._measure_window_size(page)
        corrected = False
        outer_w = size.get("outer_width") or 0
        outer_h = size.get("outer_height") or 0
        screen_w = size.get("screen_width") or 0
        screen_h = size.get("screen_height") or 0
        exceeds = ((screen_w > 0 and outer_w > screen_w)
                   or (screen_h > 0 and outer_h > screen_h))
        if exceeds:
            try:
                assert self._ctx is not None
                session = await self._ctx.new_cdp_session(page)
                try:
                    info = await session.send("Browser.getWindowForTarget")
                    # Bounds are physical display pixels (see the
                    # docstring's units note): the full Xvnc geometry.
                    await session.send(
                        "Browser.setWindowBounds",
                        {"windowId": info["windowId"],
                         "bounds": {"left": 0, "top": 0,
                                    "width": self.VNC_WIDTH,
                                    "height": self.VNC_HEIGHT,
                                    "windowState": "normal"}})
                    corrected = True
                finally:
                    await session.detach()
            except Exception:  # noqa: BLE001 - report final size anyway
                pass
            size = await self._measure_window_size(page)
        return {**size, "corrected": corrected}

    async def login_start(self) -> dict:
        """Enter login-handover mode: headed Chromium under Xvnc on
        the same persistent profile, opened on the Gemini app. The
        caller (server.py) exposes it at /vnc/ behind the MCP token."""
        async with self._lock:
            # Closing the headless context releases the profile lock so
            # the headed instance can use the same profile dir.
            await self.close()
            await self._start_vnc_stack()
            self._login_mode = True
            try:
                await self.start(headless=False)
                page = await self._any_page()
                await page.goto(GEMINI_APP, wait_until="domcontentloaded",
                                timeout=60_000)
                window_size = await self._verify_window_size(page)
            except Exception:
                self._login_mode = False
                await self.close()
                await self._stop_vnc_stack()
                raise
            return {
                "status": "login_mode",
                "vnc_ready": True,
                "vnc_display": self.VNC_DISPLAY,
                "vnc_port": self.VNC_PORT,
                "vnc_log": self.VNC_LOG_PATH,
                "vnc_path": "/vnc/",
                "window_size": window_size,
                "url": page.url,
                "note": "Headed Chromium is open on the Gemini app. "
                        "Connect to /vnc/ with the MCP token, log in to "
                        "Google interactively, then call "
                        "browser_login_done.",
            }

    async def login_done(self) -> dict:
        """Leave login-handover mode: stop the headed browser and the
        VNC stack, relaunch the normal headless browser on the same
        profile, and report the resulting status."""
        async with self._lock:
            await self.close()
            self._login_mode = False
            await self._stop_vnc_stack()
            await self.start()
            return await self.status()

    async def status(self) -> dict:
        if self._ctx is None:
            return {"browser": "down", "logged_in": None,
                    "login_mode": self._login_mode, "open_chats": []}
        page = await self._any_page()
        logged_in: bool | None = None
        try:
            await page.goto(GEMINI_APP, wait_until="domcontentloaded",
                            timeout=30_000)
            logged_in = await self._detect_login(page)
        except Exception:
            logged_in = None
        return {
            "browser": "up",
            "logged_in": logged_in,
            "login_mode": self._login_mode,
            "profile_dir": self.profile_dir,
            "open_chats": sorted(self._chats.keys()),
        }

    async def _login_state_on_current_page(self) -> bool | None:
        """Login detection on whatever page is currently open,
        WITHOUT navigating (unlike status(), which loads the app
        page first). None when the page offers no evidence."""
        try:
            page = await self._any_page()
            return await self._detect_login(page)
        except Exception:  # noqa: BLE001 - unknown is a valid answer
            return None

    async def snapshot(self) -> dict:
        """status()-shaped summary WITHOUT navigating anywhere: the
        current page is inspected as-is. Used for the non-default
        accounts in browser_status, where hijacking a chat page just
        to check login would be rude. A down browser reports down;
        nothing is launched."""
        if self._ctx is None:
            return {"browser": "down", "logged_in": None,
                    "login_mode": self._login_mode,
                    "profile_dir": self.profile_dir, "open_chats": []}
        return {"browser": "up",
                "logged_in": await self._login_state_on_current_page(),
                "login_mode": self._login_mode,
                "profile_dir": self.profile_dir,
                "open_chats": sorted(self._chats.keys())}

    async def overview(self) -> dict:
        """This account's slice of accounts_overview: login state
        (inspected on the current page, never navigated) and each
        open chat's generation state read from its live page via the
        same cheap Stop-button check get_state uses. A chat whose
        page is gone (or errors) reports "unknown". Read-only:
        launches nothing, navigates nothing."""
        if self._ctx is None:
            return {"browser": "down", "logged_in": None,
                    "open_chats": []}
        chats = []
        for chat_id in sorted(self._chats.keys()):
            state = "unknown"
            page = self._chats[chat_id].page
            try:
                if not page.is_closed():
                    state = ("generating"
                             if await self._is_generating(page)
                             else "finished")
            except Exception:  # noqa: BLE001 - a dead page is "unknown"
                state = "unknown"
            chats.append({"chat_id": chat_id, "state": state})
        return {"browser": "up",
                "logged_in": await self._login_state_on_current_page(),
                "open_chats": chats}

    # -- helpers -----------------------------------------------------------

    async def _any_page(self) -> Page:
        assert self._ctx is not None
        if self._ctx.pages:
            return self._ctx.pages[0]
        return await self._ctx.new_page()

    async def _any_visible(self, page: Page, selector: str) -> bool:
        """True only if at least one match of `selector` is visible.

        Raw DOM presence is not evidence: signed-in pages carry hidden
        sign-in/account links, and logged-out pages carry hidden app
        chrome. Visibility is the minimum bar for using an element as
        login evidence.
        """
        loc = page.locator(selector)
        try:
            n = await loc.count()
        except Exception:  # noqa: BLE001 - a broken selector is no evidence
            return False
        for i in range(min(n, 5)):
            try:
                if await loc.nth(i).is_visible():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    async def _detect_login(self, page: Page) -> bool | None:
        """Tri-state login detection — conservative and evidence-based.

        True  : positive evidence of a signed-in UI — a visible Google
                account avatar/button AND no sign-in affordance.
        False : the page is a Google sign-in page (accounts.google.com),
                or a visible "Sign in" affordance is shown.
        None  : neither kind of evidence — unknown. Absence of evidence
                is never treated as proof either way. (The previous
                heuristic inferred state from a missing prompt input /
                the URL and reported logged_in=True for a fresh empty
                profile; that failure mode is why this is tri-state.)
        """
        if "accounts.google.com" in (page.url or ""):
            return False
        for selector in SIGN_IN_SELECTORS:
            if await self._any_visible(page, selector):
                return False
        if await self._any_visible(page, SEL_ACCOUNT_AVATAR):
            return True
        return None

    async def _require_login(self, page: Page) -> None:
        state = await self._detect_login(page)
        if state is True:
            return
        if state is False:
            raise LoginRequired(
                "Gemini profile is not logged in (Google sign-in page or "
                "a visible Sign in button was detected). Ask the user to "
                "complete Google login via the headed/noVNC handover, "
                "then retry."
            )
        raise LoginRequired(
            "Gemini login state is unknown: no positive evidence of a "
            "signed-in UI (no visible account avatar). Refusing to "
            "proceed on a guess — complete login via the headed/noVNC "
            "handover, or inspect the page with browser_page_info first."
        )

    async def _page_for(self, chat_id: str) -> Page:
        """Return the page for chat_id, navigating it into existence."""
        await self.start()
        assert self._ctx is not None
        if chat_id != "new" and chat_id in self._chats:
            return self._chats[chat_id].page
        page = await self._ctx.new_page()
        if chat_id == "new":
            await page.goto(GEMINI_APP, wait_until="domcontentloaded",
                            timeout=60_000)
        else:
            await page.goto(f"{GEMINI_APP}/{chat_id}",
                            wait_until="domcontentloaded", timeout=60_000)
            self._chats[chat_id] = ChatSession(chat_id=chat_id, page=page)
        return page

    async def _current_chat_id(self, page: Page) -> str | None:
        m = CHAT_URL_RE.search(page.url)
        return m.group(1) if m else None

    # -- whole-browser inspection (no chat required) -----------------------

    async def main_screenshot(self) -> bytes:
        """PNG screenshot of the driver's current/main page — whatever is
        open right now. Launches the browser first if it is down. Does
        not navigate anywhere and does not require a chat to exist, so it
        works on the logged-out landing page too."""
        await self.start()
        page = await self._any_page()
        return await page.screenshot(full_page=False)

    async def page_info(self) -> dict:
        """Describe the current/main page for selector calibration:
        {url, title, visible_text_sample, elements[]}. Launches the
        browser first if it is down. No chat required."""
        await self.start()
        page = await self._any_page()
        data = await page.evaluate(_PAGE_INFO_JS)
        return {
            "url": page.url,
            "title": await page.title(),
            "visible_text_sample": data.get("text_sample", ""),
            "elements": data.get("elements", []),
        }

    async def probe(self, selector: str | None = None,
                    text: str | None = None, contains: bool = False,
                    chat_id: str | None = None,
                    limit: int = 20) -> dict:
        """Generic live-DOM diagnostic for selector calibration.

        Finds elements by CSS `selector`, or by exact visible `text`
        (substring when `contains` is true), on the current main page —
        or on the page for `chat_id` when given — and returns each
        match's tag, role, class, aria state, text, bounding rect,
        visibility, and an outerHTML snippet.
        """
        if chat_id:
            page = await self._page_for(chat_id)
        else:
            await self.start()
            page = await self._any_page()
        data = await page.evaluate(
            _PROBE_JS,
            {"selector": selector, "text": text,
             "contains": contains, "limit": limit})
        return {"url": page.url, "error": data.get("error"),
                "matches": data.get("matches", [])}

    # -- chat operations ---------------------------------------------------

    async def new_chat(self) -> dict:
        async with self._lock:
            page = await self._page_for("new")
            await self._require_login(page)
            # Clicking "New chat" resets to a fresh conversation; the URL
            # gains a chat id only after the first prompt is sent.
            new_btn = page.locator(SEL_NEW_CHAT)  # UNVERIFIED
            if await new_btn.count() == 0:
                return {"chat_id": None, "url": page.url,
                        "note": "chat_id is assigned by Gemini after first send"}
            btn = new_btn.first
            # The logged-out landing page renders nav entries disabled;
            # clicking one only burns a long Playwright timeout and
            # surfaces a raw error dump. Detect that up front and fail
            # with a structured LoginRequired instead.
            try:
                disabled = await btn.evaluate(
                    "el => !!el.disabled || "
                    "el.getAttribute('aria-disabled') === 'true' || "
                    "el.classList.contains('disabled')"
                )
            except Exception:  # noqa: BLE001 - can't tell; try the click
                disabled = False
            if disabled:
                raise LoginRequired(
                    "The 'New chat' control is disabled — this is the "
                    "logged-out landing page, not a signed-in session. "
                    "Complete Google login via the headed/noVNC handover, "
                    "then retry."
                )
            try:
                await btn.click(timeout=10_000)
            except PlaywrightTimeoutError:
                # A timeout here on a page that is not positively logged
                # in is a login problem, not a slow click — report it as
                # such instead of leaking the raw Playwright dump.
                if await self._detect_login(page) is not True:
                    raise LoginRequired(
                        "'New chat' click timed out and the page shows "
                        "no signed-in UI. Complete Google login via the "
                        "headed/noVNC handover, then retry."
                    ) from None
                raise GeminiTimeout(
                    "'New chat' click timed out after 10s on a page that "
                    "appears logged in; the UNVERIFIED new-chat selector "
                    "may not match the live DOM."
                ) from None
            await page.wait_for_load_state("domcontentloaded")
            return {"chat_id": None, "url": page.url,
                    "note": "chat_id is assigned by Gemini after first send"}

    async def list_chats(self) -> dict:
        page = await self._any_page()
        await page.goto(GEMINI_APP, wait_until="domcontentloaded",
                        timeout=60_000)
        links = page.locator(SEL_CHAT_LIST_LINKS)  # UNVERIFIED
        chats = []
        for i in range(await links.count()):
            href = await links.nth(i).get_attribute("href") or ""
            m = CHAT_URL_RE.search(href)
            if not m:
                continue
            title = (await links.nth(i).inner_text()).strip()
            chats.append({"chat_id": m.group(1), "title": title})
        return {"chats": chats,
                "open_chat_ids": sorted(self._chats.keys())}

    async def switch_chat(self, chat_id: str) -> dict:
        page = await self._page_for(chat_id)
        return {"chat_id": chat_id, "url": page.url,
                "title": await page.title()}

    async def _toggle_signature(self, page: Page,
                                label: str) -> dict | None:
        """Find the Chat/Task pill by exact visible text (tagging it
        with data-gemini-toggle for clicking) and return its selection
        signature, or None when no such pill is on the page."""
        try:
            return await page.evaluate(_TOGGLE_JS, label)
        except Exception:  # noqa: BLE001 - no evidence is a result too
            return None

    @staticmethod
    def _signature_selected(sig: dict | None) -> bool | None:
        """Interpret one pill signature: True/False when an explicit
        state signal says so, else None (fall back to comparing the
        pair's computed styles). Signals, in order: aria-selected /
        aria-pressed / aria-checked, data-state, then the class list —
        the live toggle is a `gem-segmented-button` custom element
        whose selected pill carries a class token ending in
        `-selected` (e.g. `gem-segmented-button-selected`); a pill
        with class tokens but no such token is not selected."""
        if not sig:
            return None
        for key in ("aria_selected", "aria_pressed", "aria_checked"):
            value = sig.get(key)
            if value is not None:
                return value == "true"
        data_state = (sig.get("data_state") or "").lower()
        if data_state:
            return data_state in ("active", "selected", "checked",
                                  "on", "true")
        tokens = (sig.get("class") or "").split()
        if any(tok.endswith("-selected") for tok in tokens):
            return True
        if tokens:
            return False
        return None

    @classmethod
    def _selected_label(cls, sigs: dict) -> str | None:
        """Which of {"Chat", "Task"} is currently selected, from both
        pills' signatures. Explicit state signals win (aria/data, then
        the `-selected` class token — see _signature_selected);
        otherwise the selected pill is the one with a non-transparent
        background (the unselected pill renders as plain text). None
        when the evidence does not decide."""
        states = {label: cls._signature_selected(sig)
                  for label, sig in sigs.items()}
        decided = [label for label, state in states.items() if state]
        if len(decided) == 1:
            return decided[0]
        if all(state is None for state in states.values()):
            def solid(sig: dict | None) -> bool:
                bg = (sig or {}).get("bg") or ""
                return bg not in ("", "transparent",
                                  "rgba(0, 0, 0, 0)")
            solids = [label for label, sig in sigs.items() if solid(sig)]
            if len(solids) == 1:
                return solids[0]
        return None

    async def set_task_mode(self, page: Page, enabled: bool) -> dict:
        """Switch Gemini between Chat and Task mode on a chat page.

        The signed-in toggle is a pair of pill labels under the
        composer (NOT <button> elements — the old button:text-is
        selector never matched). This finds both pills by exact
        visible text, reads their selection signatures, clicks the
        target only when it is not already selected, then re-reads
        the signatures and reports task_mode ONLY when the after-state
        verifiably shows the target selected. Anything less returns
        task_mode=None with the evidence attached — never a guess.
        """
        target = "Task" if enabled else "Chat"
        sigs_before = {label: await self._toggle_signature(page, label)
                       for label in ("Chat", "Task")}
        if sigs_before["Chat"] is None or sigs_before["Task"] is None:
            return {"task_mode": None, "verified": False,
                    "warning": "Chat/Task toggle pills not found by "
                               "exact visible text on this page.",
                    "evidence": {"before": sigs_before}}
        selected_before = self._selected_label(sigs_before)
        if selected_before == target:
            return {"task_mode": enabled, "verified": True,
                    "note": f"{target} was already selected; no click.",
                    "evidence": {"before": sigs_before,
                                 "selected_before": selected_before}}
        # _toggle_signature tagged the target pill root; click it.
        await self._toggle_signature(page, target)
        pill = page.locator(f'[data-gemini-toggle="{target}"]')
        if await pill.count() == 0:
            return {"task_mode": None, "verified": False,
                    "warning": "Toggle pill found by probe but its "
                               "tagged locator vanished before click.",
                    "evidence": {"before": sigs_before,
                                 "selected_before": selected_before}}
        await pill.first.click()
        sigs_after = sigs_before
        selected_after = selected_before
        for _ in range(12):
            await asyncio.sleep(0.5)
            sigs_after = {label: await self._toggle_signature(page, label)
                          for label in ("Chat", "Task")}
            selected_after = self._selected_label(sigs_after)
            if selected_after == target:
                break
        verified = selected_after == target
        result: dict = {
            "task_mode": enabled if verified else None,
            "verified": verified,
            "evidence": {"before": sigs_before, "after": sigs_after,
                         "selected_before": selected_before,
                         "selected_after": selected_after},
        }
        if not verified:
            result["warning"] = (
                "Clicked the toggle pill but the selection state did "
                "not verifiably change to " + target + " (selected "
                f"before={selected_before!r}, after={selected_after!r}).")
        if await page.locator(SEL_MODE_PICKER).count() > 0:
            result["mode_picker_seen"] = True
        return result

    async def set_model(self, page: Page, model: str) -> dict:
        """Select a model in the picker by visible label (e.g. 'Neon').

        UNVERIFIED: menu structure and labels must be confirmed live.
        """
        picker = page.locator(SEL_MODEL_PICKER)
        if await picker.count() == 0:
            return {"model": None,
                    "warning": "Model picker not found (UNVERIFIED selector)."}
        await picker.first.click()
        option = page.get_by_text(model, exact=False)
        if await option.count() == 0:
            return {"model": None,
                    "warning": f"No menu entry matching {model!r} (UNVERIFIED)."}
        await option.first.click()
        return {"model": model}

    async def send_prompt(self, chat_id: str, text: str,
                          task_mode: bool = False,
                          model: str | None = None) -> dict:
        async with self._lock:
            page = await self._page_for(chat_id)
            await self._require_login(page)
            notes: dict = {}
            if task_mode:
                notes["task_mode"] = await self.set_task_mode(page, True)
            if model:
                notes["model"] = await self.set_model(page, model)
            box = page.locator(SEL_PROMPT_INPUT).first  # UNVERIFIED
            # Wait for the composer to be really usable, then let the
            # app settle. Sending into a not-yet-hydrated editor is a
            # prime suspect for Gemini answering with its canned
            # "as an LLM I can't help with that" fallback (observed
            # live 2026-12-08: a trivial 1+1 prompt in a fresh chat got
            # exactly that reply, and the chat was auto-titled
            # 「接続テストのエラー」): the user bubble showed the right
            # text, so the text arrived — the request itself raced
            # page initialisation.
            await box.wait_for(state="visible", timeout=30_000)
            await asyncio.sleep(0.8)
            await box.click()
            # Make sure the editor actually holds the prompt before
            # sending: type via the keyboard (registers with the
            # rich-text editor's own input handling), verify by
            # reading the editor back, and fall back to fill().
            await page.keyboard.press("Control+A")
            await page.keyboard.press("Backspace")
            await page.keyboard.insert_text(text)
            probe_text = text.split("\n")[0][:20]
            actual = ""
            try:
                actual = (await box.inner_text()).strip()
            except Exception:  # noqa: BLE001 - fall through to fill()
                actual = ""
            if probe_text and probe_text not in actual:
                await box.fill(text)
            send = page.locator(SEL_SEND_BUTTON)
            try:
                await send.first.wait_for(state="visible",
                                          timeout=5_000)
                await send.first.click()
            except Exception:  # noqa: BLE001 - no button: Enter sends
                await page.keyboard.press("Enter")
            # After the first send in a new chat, the URL gains the id.
            for _ in range(30):
                cid = await self._current_chat_id(page)
                if cid:
                    self._chats[cid] = ChatSession(chat_id=cid, page=page)
                    return {"chat_id": cid, "state": "generating", **notes}
                await asyncio.sleep(1)
            return {"chat_id": await self._current_chat_id(page),
                    "state": "unknown",
                    "warning": "No chat id appeared in URL after send.",
                    **notes}

    async def _is_generating(self, page: Page) -> bool:
        """Cheap generation check shared by get_state() and the
        accounts overview: the Stop button is present while Gemini
        is generating. UNVERIFIED selector, as before."""
        return await page.locator(SEL_STOP_BUTTON).count() > 0

    async def get_state(self, chat_id: str) -> dict:
        page = await self._page_for(chat_id)
        generating = await self._is_generating(page)
        # Extract via JS: top-level response containers only, in DOM
        # order. The old locator over the SEL_RESPONSE union matched
        # nested nodes (a model-response AND the message-content
        # inside it), inflating response_count and risking an inner
        # fragment as "the reply". all_replies is included so a wrong
        # extraction is diagnosable from the tool result alone.
        replies: list[str] = []
        try:
            replies = await page.evaluate(_RESPONSES_JS)
        except Exception:  # noqa: BLE001 - report empty, not a crash
            replies = []
        latest = replies[-1] if replies else ""
        return {
            "chat_id": chat_id,
            "state": "generating" if generating else "finished",
            "latest_reply": latest,
            "all_replies": replies,
            "response_count": len(replies),
            "url": page.url,
        }

    async def stop(self, chat_id: str) -> dict:
        page = await self._page_for(chat_id)
        btn = page.locator(SEL_STOP_BUTTON)  # UNVERIFIED
        if await btn.count() == 0:
            return {"chat_id": chat_id, "stopped": False,
                    "note": "No stop button visible (not generating?)."}
        await btn.first.click()
        return {"chat_id": chat_id, "stopped": True}

    async def upload_file(self, chat_id: str, path: str) -> dict:
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        page = await self._page_for(chat_id)
        await self._require_login(page)
        file_input = page.locator(SEL_FILE_INPUT)  # UNVERIFIED
        if await file_input.count() > 0:
            await file_input.first.set_input_files(path)
            return {"chat_id": chat_id, "uploaded": os.path.basename(path)}
        attach = page.locator(SEL_ATTACH_BUTTON)  # UNVERIFIED
        if await attach.count() == 0:
            return {"chat_id": chat_id, "uploaded": None,
                    "warning": "No file input or attach button found "
                               "(UNVERIFIED selectors)."}
        async with page.expect_file_chooser() as fc_info:
            await attach.first.click()
        chooser = await fc_info.value
        await chooser.set_files(path)
        return {"chat_id": chat_id, "uploaded": os.path.basename(path)}

    async def screenshot(self, chat_id: str) -> bytes:
        page = await self._page_for(chat_id)
        return await page.screenshot(full_page=False)

    async def download_latest_info(self, chat_id: str) -> dict:
        """STUB: report downloadable-looking links in the latest reply.

        Actually downloading Gemini-generated files needs live-DOM work
        (download buttons inside responses); not implemented yet.
        """
        page = await self._page_for(chat_id)
        links = await page.eval_on_selector_all(
            "a[href]", "els => els.map(e => ({href: e.href, text: e.innerText}))"
        )
        return {"chat_id": chat_id, "stub": True,
                "note": "Listing only; real download not implemented.",
                "links": links[-20:]}


class DriverRegistry:
    """Owns one GeminiDriver per Google account, created lazily.

    Constructing a driver does NOT launch a browser — a driver's
    Chromium starts on its first real operation and stays up after
    that. The container has 4 GiB RAM total and each running
    Chromium costs roughly 0.5-1 GiB, so accounts are launched only
    on first use, never all at once.

    Chat state is per driver, hence per account: a chat_id only
    exists inside its own account's driver registry, so ids can
    never be used across accounts.

    The noVNC login handover is a SINGLE shared stack (one Xvnc on
    display :100 / port 5901), so at most one account may be in
    login mode at a time; login_start/login_done here enforce that
    with a clear LoginInProgress error instead of letting two
    handovers fight over the display.
    """

    def __init__(self, accounts_dir: str, legacy_profile_dir: str,
                 headless: bool = True,
                 browser_channel: str | None = None) -> None:
        self.accounts_dir = accounts_dir
        self.legacy_profile_dir = legacy_profile_dir
        self.headless = headless
        self.browser_channel = browser_channel
        self._drivers: dict[str, GeminiDriver] = {}
        self._profile_dirs: dict[str, str] = {}
        self._login_account: str | None = None
        self._login_lock = asyncio.Lock()

    # -- lookup --------------------------------------------------------

    def profile_dir_for(self, label: str | None) -> str:
        """The profile dir for a label, resolved once and pinned.
        Re-resolving on every call could flip the default account
        between the legacy dir and <accounts_dir>/default if the
        latter appeared mid-run, stranding the existing login."""
        label = sanitize_account_label(label)
        if label not in self._profile_dirs:
            self._profile_dirs[label] = resolve_profile_dir(
                label, self.accounts_dir, self.legacy_profile_dir)
        return self._profile_dirs[label]

    def get(self, label: str | None = None) -> GeminiDriver:
        """The driver for an account — created on first use, but its
        browser is NOT launched until an operation needs it."""
        label = sanitize_account_label(label)
        driver = self._drivers.get(label)
        if driver is None:
            driver = GeminiDriver(
                profile_dir=self.profile_dir_for(label),
                headless=self.headless,
                browser_channel=self.browser_channel)
            driver.account_label = label  # for logs/debugging
            self._drivers[label] = driver
        return driver

    def known_labels(self) -> list[str]:
        """Labels discovered on disk (profiles dir) plus every label
        a driver was created for this run. Default first, then
        alphabetical."""
        labels = set(discover_account_labels(self.accounts_dir))
        labels.update(self._drivers.keys())
        return sorted(labels,
                      key=lambda name: (name != DEFAULT_ACCOUNT, name))

    def running_labels(self) -> list[str]:
        """Labels whose browser is currently launched."""
        return [label for label, driver in self._drivers.items()
                if driver.is_running]

    @property
    def login_account(self) -> str | None:
        """Label currently in login-handover mode, or None."""
        return self._login_account

    # -- per-account snapshots (never launch anything) -----------------

    async def snapshot(self, label: str | None = None) -> dict:
        """browser_status-shaped snapshot of one account. An account
        with no driver yet reports from disk state only — this never
        launches a browser."""
        label = sanitize_account_label(label)
        driver = self._drivers.get(label)
        if driver is None:
            return {"browser": "down", "logged_in": None,
                    "login_mode": False,
                    "profile_dir": self.profile_dir_for(label),
                    "open_chats": []}
        return await driver.snapshot()

    async def overview(self) -> dict:
        """accounts_overview payload: one entry per known account.
        Down accounts are reported from disk only (no launch — RAM);
        running accounts report live per-chat generation states."""
        entries = []
        for label in self.known_labels():
            driver = self._drivers.get(label)
            if driver is None or not driver.is_running:
                entries.append({"account": label, "browser": "down",
                                "logged_in": None, "open_chats": []})
            else:
                entries.append({"account": label,
                                **await driver.overview()})
        return {"accounts": entries}

    # -- login handover (single shared VNC stack) ----------------------

    async def login_start(self, label: str | None = None) -> dict:
        """Enter login-handover mode for ONE account. Raises
        LoginInProgress when any account (including this one) is
        already in login mode."""
        label = sanitize_account_label(label)
        async with self._login_lock:
            if self._login_account is not None:
                raise LoginInProgress(
                    f"account {self._login_account!r} is already in "
                    "login mode — finish it with browser_login_done "
                    f"before starting a handover for {label!r} (the "
                    "VNC login screen is single).")
            result = await self.get(label).login_start()
            self._login_account = label
            return {"account": label, **result}

    async def login_done(self, label: str | None = None) -> dict:
        """Leave login-handover mode. The label must match the
        account whose handover is in progress."""
        label = sanitize_account_label(label)
        async with self._login_lock:
            if self._login_account is None:
                raise LoginInProgress(
                    "no login handover is in progress — call "
                    "browser_login_start first.")
            if self._login_account != label:
                raise LoginInProgress(
                    f"the login handover in progress is for account "
                    f"{self._login_account!r}, not {label!r}; finish "
                    "that one first.")
            result = await self.get(label).login_done()
            self._login_account = None
            return {"account": label, **result}
