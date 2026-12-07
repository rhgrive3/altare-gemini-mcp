"""Playwright driver for the Gemini web app (gemini.google.com).

One persistent Chromium context (user_data_dir = PROFILE_DIR) holds the
Google login state across restarts. Each Gemini chat maps to one page in
that context; chat_id is the id from the chat URL (/app/<chat_id>).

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
# Selectors. ALL UNVERIFIED against the live DOM as of 2026-12-07.
# ---------------------------------------------------------------------------

# The prompt input is a contenteditable rich-textarea in the Gemini app.
# UNVERIFIED
SEL_PROMPT_INPUT = 'rich-textarea div[contenteditable="true"], div[role="textbox"][aria-label]'
# Send button next to the input. UNVERIFIED
SEL_SEND_BUTTON = 'button[aria-label*="Send"], button.send-button'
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
# Response containers; the last one is the latest reply. UNVERIFIED
SEL_RESPONSE = 'model-response, .model-response-text, message-content'
# Sign-in affordance shown when logged out: a visible "Sign in" button /
# link, or a ServiceLogin link. Only VISIBLE matches count — signed-in
# pages also contain hidden accounts.google.com links (account menu), so
# raw presence in the DOM proves nothing. UNVERIFIED
SEL_SIGN_IN = (
    'a[aria-label*="Sign in"], button[aria-label*="Sign in"], '
    'a[href*="ServiceLogin"], '
    'a[aria-label*="ログイン"], button[aria-label*="ログイン"]'
)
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
# Task-mode toggle: in the user's Gemini UI, new chats can be switched to
# "Task" mode via a Chat/Task toggle near the input. Exact control and label
# are UNVERIFIED — this is the single most fragile part of the automation.
SEL_TASK_TOGGLE = 'button[aria-label*="Task"], [data-test-id*="task"]'  # UNVERIFIED

CHAT_URL_RE = re.compile(r"/app/([0-9a-f]{8,})")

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


class LoginRequired(RuntimeError):
    """Raised when the persistent profile is not logged in to Google."""


class GeminiTimeout(RuntimeError):
    """Raised when an operation exceeds its deadline."""


@dataclass
class ChatSession:
    chat_id: str
    page: Page
    created_at: float = field(default_factory=time.time)


class GeminiDriver:
    """Owns the Playwright persistent context and one Page per chat."""

    def __init__(self, profile_dir: str, headless: bool = True) -> None:
        self.profile_dir = profile_dir
        self.headless = headless
        self._pw: Playwright | None = None
        self._ctx: BrowserContext | None = None
        self._chats: dict[str, ChatSession] = {}
        self._lock = asyncio.Lock()

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        if self._ctx is not None:
            return
        os.makedirs(self.profile_dir, exist_ok=True)
        self._pw = await async_playwright().start()
        self._ctx = await self._pw.chromium.launch_persistent_context(
            self.profile_dir,
            headless=self.headless,
            args=[
                "--no-sandbox",  # containers on Altare run without userns
                "--disable-dev-shm-usage",  # /dev/shm is tiny in containers
                "--disable-gpu",
            ],
            viewport={"width": 1280, "height": 900},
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

    async def status(self) -> dict:
        if self._ctx is None:
            return {"browser": "down", "logged_in": None, "open_chats": []}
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
            "profile_dir": self.profile_dir,
            "open_chats": sorted(self._chats.keys()),
        }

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
        if await self._any_visible(page, SEL_SIGN_IN):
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

    async def set_task_mode(self, page: Page, enabled: bool) -> dict:
        """Toggle Gemini Task mode on a fresh chat page.

        UNVERIFIED: the exact control differs between Gemini UI variants
        (a Chat/Task pill toggle under the input in the user's UI). This
        tries the toggle selector and reports what it found instead of
        pretending success.
        """
        toggle = page.locator(SEL_TASK_TOGGLE)
        if await toggle.count() == 0:
            return {"task_mode": None,
                    "warning": "Task toggle not found (UNVERIFIED selector); "
                               "confirm the live DOM before relying on this."}
        # TODO(live-dom): read the toggle's selected state and only click
        # when it differs from `enabled`.
        await toggle.first.click()
        return {"task_mode": enabled, "warning": "toggled via UNVERIFIED selector"}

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
            await box.click()
            await box.fill(text)  # contenteditable: fill may need type()
            send = page.locator(SEL_SEND_BUTTON)  # UNVERIFIED
            if await send.count() > 0:
                await send.first.click()
            else:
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

    async def get_state(self, chat_id: str) -> dict:
        page = await self._page_for(chat_id)
        generating = await page.locator(SEL_STOP_BUTTON).count() > 0  # UNVERIFIED
        responses = page.locator(SEL_RESPONSE)  # UNVERIFIED
        latest = ""
        n = await responses.count()
        if n > 0:
            latest = (await responses.nth(n - 1).inner_text()).strip()
        return {
            "chat_id": chat_id,
            "state": "generating" if generating else "finished",
            "latest_reply": latest,
            "response_count": n,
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
