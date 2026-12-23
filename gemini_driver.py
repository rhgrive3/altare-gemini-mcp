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
import contextlib
import contextvars
import functools
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from playwright.async_api import (
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from supervision import compute_task_state
import warp

GEMINI_BASE = "https://gemini.google.com"
GEMINI_APP = GEMINI_BASE + "/app"

# ---------------------------------------------------------------------------
# Selectors. Most are UNVERIFIED against the live DOM; the sign-in
# affordances and the Chat/Task toggle were CALIBRATED against the live
# logged-out DOM on 2026-12-08 (see their comments) and still need
# post-login confirmation. The model picker's selection label
# (picker-primary-text) was CALIBRATED against the live signed-in DOM
# on 2026-12-08.
# ---------------------------------------------------------------------------

# The prompt input is a contenteditable rich-textarea in the Gemini app.
# UNVERIFIED
SEL_PROMPT_INPUT = 'rich-textarea div[contenteditable="true"], div[role="textbox"][aria-label]'
# Send button next to the input. The live UI is Japanese, so the aria
# label is 送信; the English "Send" is kept for other locales.
SEL_SEND_BUTTON = ('button[aria-label*="Send"], button[aria-label*="送信"], '
                   'button.send-button')
# Stop button shown while a response is generating. UNVERIFIED
# Exact labels only: the substring form matched unrelated
# buttons containing 停止 and read a finished chat as
# generating forever (2026-12-13, swarm chat Complete chip +
# mic icon, parent_state stuck at generating, which also
# blocked the browser cap for a third account).
SEL_STOP_BUTTON = (
    'button[aria-label="Stop response"], '
    'button[aria-label="回答を停止"], '
    'button[aria-label="Stop"], '
    'button[aria-label="停止"]'
)
# Model picker. CALIBRATED 2026-12-08 against the live signed-in
# UI: the picker's CLOSED button already displays the selected
# model in a <span class="picker-primary-text"> (probed live:
# <span class="gds-body-m picker-primary-text ng-star-inserted">
# Neon</span>), so the selection is read from that span
# (SEL_MODEL_PICKER_TEXT + _MODEL_PICKER_TEXT_JS) without opening
# anything, and the menu is opened by clicking the span's
# clickable ancestor (tagged data-gemini-model-picker,
# SEL_MODEL_PICKER_TAGGED). The aria-label selector below never
# matched the live UI; it remains only as a fallback for opening
# the menu.
SEL_MODEL_PICKER_TEXT = '.picker-primary-text'
SEL_MODEL_PICKER_TAGGED = '[data-gemini-model-picker]'
SEL_MODEL_PICKER = 'button[aria-label*="model"], [data-test-id="bard-mode-menu-button"]'
# "New chat" entry in the side navigation. UNVERIFIED
SEL_NEW_CHAT = 'a[aria-label*="New chat"], button[aria-label*="New chat"]'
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
# Second positive signal, added after a live miss (2026-12-08): the
# signed-in Gemini UI ALSO renders an account chip in the sidebar
# FOOTER (bottom-left: avatar img + display name + plan, e.g. "Pro").
# hataritu77's page showed exactly that chip in a screenshot while
# _detect_login returned null — the top-bar avatar selector did not
# match there (different markup, or detection raced the page load;
# the default account's identical-looking chip WAS detected, so both
# failure modes are plausible). _ACCOUNT_CHIP_JS below looks for a
# visible Google-account avatar image inside that footer region and
# reports structured facts; _interpret_chip_facts() decides. A
# logged-out page puts a "Sign in" button in the same region instead
# (already caught by SIGN_IN_SELECTORS before this runs).
# File upload/download controls. CALIBRATED against the live UI
# 2026-12-11 (Japanese UI; English equivalents kept for other
# locales): the composer's "+" attach button is
# button[aria-label="アップロードとツール"] ("Upload and tools");
# clicking it opens a menu whose upload entry is a menuitem
# "ファイルをアップロード" (desktop) or a "ファイル" button in a
# bottom sheet (narrow layout); no <input type="file"> is in the
# accessibility tree before that. Generated files surface as a
# file card (button "<name>を開く", no download control) or an
# embedded preview whose header carries a button "エクスポート"
# (Export, haspopup) — the download item lives in that menu
# (its exact label was not yet confirmed when this was written,
# so download_latest reports the menu items it saw on failure).
ATTACH_BUTTON_LABELS = ("アップロードとツール", "Upload and tools")
UPLOAD_MENU_LABELS = ("ファイルをアップロード", "Upload files")
UPLOAD_SHEET_LABELS = ("ファイル", "Files")
EXPORT_BUTTON_LABELS = ("エクスポート", "Export")
DOWNLOAD_LABELS = ("ダウンロード", "Download")
SEL_FILE_INPUT = 'input[type="file"]'
# Visible-text markers of Gemini's usage-limit state, matched
# case-insensitively against the page's innerText (Japanese markers
# are unaffected by lowercasing). Deliberately specific phrases —
# a bare "limit" would false-positive on help/settings text.
USAGE_LIMIT_MARKERS = (
    "reached your usage limit",
    "reached your limit",
    "you've reached your limit",
    "you have reached your limit",
    "usage limit reached",
    "上限に達しました",
    "利用上限に達し",
    "使用上限に達し",
)
# Visible-text markers of Gemini's region-restriction wall
# ("Gemini is not available in your country"). The wall is served
# on the Gemini app URL itself when Google judges the server's
# egress region unsupported, and it fools every other detector on
# the page: it is not a sign-in page (no account evidence either
# way), not a usage limit, and not a dialog — yet fallback reads
# that land on it report "unknown" forever. Detection is
# deliberately conservative (fixture-calibrated to the real wall
# copy): the JP wall sentence's country phrase — 「お住まいの国
# では」 — plus one of its refusal phrases, plus a "Gemini"
# mention must all appear together, and the EN country phrasing
# likewise requires a "Gemini" mention on the same page — a chat
# merely DISCUSSING countries or availability matches neither.
#
# The EN copy comes in two verb families. The in-app wall says
# "available" ("Gemini is not available in your country"); the
# signed-out landing page says "supported" — observed live
# 2026-12-09 on the rhgrive account: "Gemini isn't currently
# supported in your country. Stay tuned!" under the "Supercharge
# your creativity and productivity" landing headline, while
# gemini_health still reported region_restricted false because
# only the "available" family was matched. The literal phrase
# list covers both families, and _REGION_WALL_EN_RE generalises
# the shape — negation + optional "currently" + supported/
# available + "in your country" — with both gaps kept tight so
# prose like "Gemini is not the only AI available in your
# country" (negation far from the verb) matches neither.
REGION_WALL_JP_COUNTRY = "お住まいの国では"
REGION_WALL_JP_REFUSALS = (
    "ご利用いただけません",
    "ご利用になれません",
    "サポートされていません",
)
REGION_WALL_EN_PHRASES = (
    "isn't available in your country",
    "is not available in your country",
    "not available in your country",
    "isn't currently available in your country",
    "is not currently available in your country",
    "isn't supported in your country",
    "is not supported in your country",
    "not supported in your country",
    "isn't currently supported in your country",
    "is not currently supported in your country",
)
_REGION_WALL_EN_RE = re.compile(
    r"\b(?:isn't|is not|not|never)\s+"
    r"(?:currently\s+)?"
    r"(?:supported|available)\s+in your country\b")
# ---------------------------------------------------------------------------
# Auto-approval of Gemini in-app approval prompts (AUTO_APPROVE).
#
# While a chat generates, Gemini (especially Task mode) can stop
# and ask for approval — run this command? use this tool? — with an
# inline card or modal carrying an approve button. Left alone, the
# generation just waits. When AUTO_APPROVE is on (the default),
# the driver clicks such buttons itself: get_state() and the
# post-send observation in send_prompt() scan the page with
# _DIALOGS_JS, _classify_dialog() decides from the gathered facts,
# and every click is recorded in the approvals log (see
# approvals_log.py) and reported in the tool result.
#
# The safety shape is deliberately narrow:
#   - The button's visible text must EXACTLY match one of
#     APPROVE_BUTTON_TEXTS (normalised) — "許可しない" (don't
#     allow) can never match "許可", a "Continue" link in prose
#     is not a button in a dialog, and so on.
#   - The button must sit inside a visible confirmation container
#     (dialog / modal / approval card) whose text reads like a
#     permission/confirmation REQUEST (APPROVAL_REQUEST_CUES).
#   - HARD EXCLUSIONS always win and are surfaced as
#     pending_dialog instead of being clicked: auth pages
#     (accounts.google.com), any page showing a password/OTP
#     input, payment/purchase wording, Google-account consent
#     wording, destructive wording. When in doubt: no click.
#   - ACTION WHITELIST: a dialog that describes a specific
#     action (not just a generic ask) must name a whitelisted
#     action (ACTION_WORDS_JP / ACTION_WORDS_EN) in its text, or
#     it too surfaces as pending_dialog
#     (reason "action_not_whitelisted").
# Surfaced dialogs are also recorded in the pending-approvals
# store (pending_approvals.py) when one is attached, so a human
# can review them later (gemini_get_pending_approvals) and
# approve one explicitly (gemini_approve ->
# approve_pending_dialog) — manual approval re-runs the same
# hard exclusions before clicking; only the whitelist/clicking
# gates are the human's to override.
# The container selectors are UNVERIFIED against the live DOM
# (the approval-card markup has not been calibrated yet); the
# classifier + cue requirement are the real gate, and a scan that
# finds nothing plausible is a silent no-op.
APPROVE_BUTTON_TEXTS = (
    "許可する", "許可", "Allow", "Approve",
    "続行する", "Continue", "はい", "Yes", "実行", "Run",
)
_APPROVE_BUTTON_SET = frozenset(
    text.casefold() for text in APPROVE_BUTTON_TEXTS)
# A container reads like a permission/confirmation request when
# its text carries at least one of these cues (EN matched
# case-insensitively; the question marks count because a request
# is phrased as a question in both languages).
APPROVAL_REQUEST_CUES = (
    "許可", "しますか", "してよい", "よろしい", "確認", "ますか",
    "allow", "permission", "approve", "approval", "confirm",
    "would you like", "?", "？",
)
# Action whitelist — a second layer over the dialog's own
# description of WHAT is about to happen. A dialog that
# describes a specific action must name at least one whitelisted
# action word, or it is NOT clicked: it surfaces as
# pending_dialog with reason "action_not_whitelisted". A dialog
# that is only a generic permission ask ("許可しますか？",
# "Allow this?") describes no specific action and stays
# approve-eligible as before. "Describes a specific action" is
# measured by RESIDUE (see _dialog_residue): what remains of the
# text after permission-ask scaffolding (cue phrases, approve
# labels, filler words, particles) is stripped — "メールを送信
# しますか" leaves "メール送信" (specific), "許可しますか？"
# leaves nothing (generic). Matched words are recorded in the
# approvals log entry (matched_actions), in order of
# appearance.
# JP words match as substrings (Japanese has no word boundaries
# to respect). EN words match case-insensitively on word
# boundaries — "test" must not fire inside "latest", "read"
# inside "already", "get" inside "target", "PR" inside
# "practical". 読む/読み取り are separate entries (neither is a
# substring of the other).
ACTION_WORDS_JP = (
    "マージ", "テスト", "プッシュ", "同期", "レビュー", "返信",
    "解決", "確認", "分析", "取得", "読む", "読み取り", "検索",
    "表示", "一覧", "実行", "ビルド", "コンパイル", "作成", "生成",
    "編集", "更新", "コミット", "ブランチ", "チェックアウト",
    "クローン", "フェッチ", "プル",
)
ACTION_WORDS_EN = (
    "merge", "test", "push", "sync", "review", "reply", "resolve",
    "confirm", "PR", "CI", "analyze", "get", "fetch", "read",
    "search", "list", "view", "run", "build", "compile", "create",
    "edit", "update", "commit", "branch", "checkout", "clone",
    "pull",
)
_ACTION_WORD_EN_RE = re.compile(
    r"\b(?:" + "|".join(
        re.escape(word) for word in ACTION_WORDS_EN) + r")\b",
    re.IGNORECASE)
# Matched EN words are recorded in their canonical whitelist
# spelling ("pr" in the text records as "PR").
_ACTION_EN_CANONICAL = {word.casefold(): word
                        for word in ACTION_WORDS_EN}
# 送信 / send is a CONDITIONAL whitelist entry: sending a chat
# message, an instruction, or a prompt is fine, but sending
# anything else (mail, external posts) stays unlisted. It counts
# only when the same dialog text also carries a context word,
# and is recorded as "送信+<context>" / "send+<context>".
SEND_CONTEXT_WORDS_JP = ("チャット", "指示", "プロンプト")
SEND_CONTEXT_WORDS_EN = ("chat", "instruction", "prompt")
_SEND_EN_RE = re.compile(r"\bsend\b", re.IGNORECASE)
_SEND_CONTEXT_EN_RE = re.compile(
    r"\b(?:" + "|".join(SEND_CONTEXT_WORDS_EN) + r")\b",
    re.IGNORECASE)
# Residue at/above this length (chars) means the dialog
# describes something specific (see _dialog_residue).
SPECIFIC_ACTION_MIN_RESIDUE_CHARS = 3
# Filler that carries no action content, stripped by
# _dialog_residue on top of the cue phrases / approve labels:
# JP deictic phrases, and EN function/scaffolding words (matched
# per token). "gemini" is the asker, not an action; "proceed" /
# "continue" are the ask, not the action.
_GENERIC_FILLER_JP = (
    "この操作", "その操作", "このアクション", "そのアクション",
    "操作", "アクション",
)
_GENERIC_WORDS_EN = frozenset({
    "the", "a", "an", "to", "of", "for", "with", "on", "in",
    "at", "by", "from", "it", "this", "that", "you", "i", "we",
    "he", "she", "they", "me", "him", "them", "us", "your",
    "my", "his", "her", "their", "our", "do", "does", "did",
    "want", "wants", "would", "may", "can", "could", "should",
    "will", "shall", "is", "are", "was", "were", "be", "been",
    "if", "so", "just", "really", "now", "ok", "okay", "gemini",
    "proceed", "continue", "action", "operation", "step",
})
# Payment/purchase wording — never auto-approved (spec list:
# 購入, 支払い, Pay, Buy, ¥, $, checkout). The Japanese markers
# are plain substrings; the English words are matched on word
# boundaries so unrelated words containing them as letters
# don't trip the block. The currency symbols count only as an
# AMOUNT (symbol + digits): a bare "$" is code, not commerce —
# GraphQL variables ($threadId, $body), shell expansions
# ($HOME) and the like carry one without any purchase being
# involved (field report 2026-12-09: every gh api graphql
# command approval was hard-blocked as "payment").
PAYMENT_TEXT_MARKERS = ("購入", "支払い", "お支払い")
PAYMENT_WORD_RE = re.compile(r"\b(pay|buy|payment|purchase)\b")
PAYMENT_AMOUNT_RE = re.compile(r"[$¥]\s*\d")
# Google-account third-party consent wording — full-page scope
# grants are the user's decision, never the driver's.
CONSENT_MARKERS = (
    "access to your google account",
    "アカウントへのアクセス",
    "へのアクセスを許可",
    "grant access",
)
# Destructive-action wording (spec list: 削除, Delete account,
# アカウントを削除 — the bare 削除 covers the Japanese forms).
DESTRUCTIVE_MARKERS = (
    "削除",
    "delete account", "delete your account", "delete this account",
)
# Chained approvals (approve -> next step asks again) are followed
# within one scan pass, but only this far — a page that keeps
# minting dialogs is surfaced, not clicked forever.
MAX_AUTO_CLICKS_PER_PASS = 3
# ---------------------------------------------------------------------------
# Structural extraction config (Task-mode agents + replies)
#
# Extraction is STRUCTURAL, never keyword-based (live field reports,
# 2026-12-09): the previous scraper ran a status-keyword text pass
# over `body *`, so a reply merely SAYING 「テスト失敗1件」 was
# classified as a sub-agent error, and a finished chat whose work
# report contained 「実行中」 read as still generating. The rules
# below are the fix, and EVERY selector/marker list lives in this
# one block so calibrating against the live Task UI is a one-place
# edit:
#
#   * Agents are read ONLY from inside a positively identified
#     agent PANEL (AGENT_PANEL_SELECTORS). No panel -> no agents,
#     with an explicit panel_not_found capture reason. The
#     conversation transcript is never scanned for agents.
#   * An agent's status comes from the step's OWN status element:
#     a data-status/data-state attribute, a status icon, a spinner,
#     or the status element's short label — in that order. The
#     step's body text NEVER decides its status.
#   * Replies come from response containers (REPLY_*_SELECTORS),
#     with a second pass inside the task/agent region for Task
#     chats whose responses nest there instead of rendering as
#     top-level <model-response> elements (live case: work content
#     readable, reply bodies extracted as 0).
#
# The exact live Task markup is still only partially calibrated;
# the markers below are the stable kinds (component tags, roles,
# aria-labels, data attributes) rather than prose. When live output
# (gemini_get_agents raw_texts / browser_probe) shows the real
# markup, adjust THESE lists.
# ---------------------------------------------------------------------------

# The Task-mode agent panel container itself: component tags,
# data attributes, complementary landmark + agent aria-labels,
# panel class names — in preference order.
AGENT_PANEL_SELECTORS = (
    "task-agent-panel",
    "agent-panel",
    "task-panel",
    '[data-test-id="agent-panel"]',
    '[data-test-id*="agent-panel"]',
    '[data-test-id*="task-panel"]',
    '[data-component="agent-panel"]',
    "[data-agent-panel]",
    '[role="complementary"][aria-label*="agent"]',
    '[role="complementary"][aria-label*="エージェント"]',
    '[aria-label="Agent activity"]',
    '[aria-label*="エージェント"]',
    '[class*="agent-panel"]',
    '[class*="agents-panel"]',
    '[class*="task-panel"]',
)

# Step entries INSIDE the panel (searched within the panel only).
AGENT_STEP_SELECTORS = (
    '[data-test-id*="task-step"]',
    '[data-test-id*="agent-step"]',
    '[data-test-id*="agent"]',
    "[data-step]",
    "[data-agent-step]",
    '[class*="task-step"]',
    '[class*="agent-step"]',
    '[class*="step-item"]',
    '[class*="progress-step"]',
    '[role="listitem"]',
    "li",
)

# A step's own status element (searched within the step only).
AGENT_STATUS_SELECTORS = (
    "[data-status]",
    "[data-state]",
    "[data-step-status]",
    '[role="status"]',
    '[class*="step-status"]',
    '[class*="status-label"]',
    '[class*="status"]',
)

# Attributes that carry a step's status, in preference order —
# on the step itself first, then on its status element.
AGENT_STATUS_ATTRS = ("data-status", "data-state", "data-step-status")

# data-status / data-state values -> the status vocabulary
# (_agent_status_from_text's). Unlisted values fall through to
# the next status source; they are never guessed.
AGENT_STATUS_ATTR_MAP = {
    "running": "running", "in_progress": "running",
    "in-progress": "running", "inprogress": "running",
    "active": "running", "working": "running",
    "executing": "running", "started": "running",
    "done": "done", "completed": "done", "complete": "done",
    "finished": "done", "success": "done", "succeeded": "done",
    "error": "error", "failed": "error", "failure": "error",
    "errored": "error",
    "stopped": "stopped", "cancelled": "stopped",
    "canceled": "stopped", "aborted": "stopped",
}

# Material-icon names that ARE a step's status display (the icon
# element inside the status element / step). Icon ligature names
# are UI chrome, not transcript prose.
AGENT_STATUS_ICON_MAP = {
    "progress_activity": "running", "autorenew": "running",
    "sync": "running", "hourglass_top": "running",
    "hourglass_bottom": "running",
    "check_circle": "done", "check": "done", "done": "done",
    "task_alt": "done",
    "error": "error", "error_outline": "error",
    "warning": "error", "report_problem": "error",
    "cancel": "stopped", "stop_circle": "stopped",
    "do_not_disturb_on": "stopped",
}
AGENT_STATUS_ICON_SELECTORS = (
    "mat-icon",
    "[data-mat-icon-name]",
    "[data-icon-name]",
    ".material-icons",
    '[class*="status-icon"]',
)

# Progress indicators inside a step: their presence is a
# first-class "still working" UI state.
AGENT_SPINNER_SELECTORS = (
    "mat-progress-spinner",
    "mat-spinner",
    '[role="progressbar"]',
    '[class*="spinner"]',
    '[class*="progress-spinner"]',
)

# App-root markers: any one present means the Gemini app has
# mounted (vs. a page still loading, where extraction must say
# page_loading instead of reporting empty results).
APP_ROOT_SELECTORS = (
    "chat-window",
    "conversation-container",
    '[data-test-id="chat-window"]',
    "main",
    '[role="main"]',
)

# Reply containers, document-wide (plain chats + standard Task
# chats). response-container wraps a turn's model response; when
# it has no recognised child it is itself the reply block.
REPLY_CONTAINER_SELECTORS = (
    "model-response",
    ".model-response-text",
    "message-content",
    "response-container",
)

# Containers of the task/agent region, for the second reply pass:
# Task chats whose responses nest under the task region instead of
# rendering as top-level response containers.
REPLY_TASK_REGION_SELECTORS = AGENT_PANEL_SELECTORS + (
    '[data-test-id*="task-response"]',
    '[data-test-id*="task-result"]',
    '[class*="task-response"]',
    '[class*="task-result"]',
    '[class*="agent-response"]',
)

# Response blocks searched INSIDE a task region (second pass).
REPLY_IN_TASK_SELECTORS = (
    "model-response",
    "message-content",
    '[data-test-id*="response"]',
    '[class*="response-text"]',
    '[class*="result-text"]',
    "structured-content-container",
)

# Capture reasons: WHY an agent/state capture produced what it
# did. One vocabulary for get_state / get_agents results, so a
# supervisor can tell "no panel on this page" from "the page
# never loaded" from "the wall is up" — the failure modes used
# to collapse into one generic unknown/empty.
CAPTURE_OK = "ok"
CAPTURE_BROWSER_DOWN = "browser_down"
CAPTURE_PAGE_LOADING = "page_loading"
CAPTURE_REGION_RESTRICTED = "region_restricted"
CAPTURE_DRIVER_BUSY = "driver_busy"
CAPTURE_PANEL_NOT_FOUND = "panel_not_found"
CAPTURE_CHAT_UNVERIFIED = "chat_unverified"
CAPTURE_REASONS = (
    CAPTURE_OK, CAPTURE_BROWSER_DOWN, CAPTURE_PAGE_LOADING,
    CAPTURE_REGION_RESTRICTED, CAPTURE_DRIVER_BUSY,
    CAPTURE_PANEL_NOT_FOUND, CAPTURE_CHAT_UNVERIFIED,
)

# get_state settle retry: when the first capture says the page is
# mid-load, wait this long and capture ONCE more before reporting
# (the conversation DOM renders asynchronously after navigation —
# the same race _extract_replies_patient waits out for replies).
STATE_SETTLE_WAIT = 1.5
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

# Task-mode composer markers (for ensure_task_mode's input check).
# Pill selection alone does not prove Task mode took effect: the
# composer itself must be in its task form. The composer's prompt
# text (its data-placeholder / aria-label) is the observable
# difference — the EN strings below are the ones the operator's
# convention names ("Describe a task" is the Task input; "Ask
# Gemini" is the Chat input). Matching is substring, case-insensitive.
# The page HEADING varies by UI language/version and is never used.
# Other locales' strings belong here once OBSERVED — the observed
# placeholder rides along verbatim in ensure_task_mode's evidence so
# an unlisted locale fails closed WITH the string to add, never with
# a guess.
TASK_INPUT_MARKERS = ("describe a task",)
CHAT_INPUT_MARKERS = ("ask gemini",)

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


def parse_max_browsers(raw: str | None) -> int:
    """MAX_BROWSERS env value -> concurrent-browser cap.

    Default 2 (the 4 GiB container fits the server plus ~2 account
    browsers; a third concurrent Chrome died live with
    "pthread_create: Resource temporarily unavailable"). Junk or
    missing values fall back to the default; values below 1 clamp
    to 1 — a cap of 0 would make every launch impossible."""
    if raw is None:
        return 2
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return 2
    return max(1, value)


def parse_auto_approve(raw: str | None) -> bool:
    """AUTO_APPROVE env value -> bool.

    Default ON (the user asked for unattended approval of Gemini's
    in-app prompts); only an explicit 0/false/no/off disables
    clicking. Detection still runs when disabled — dialogs are
    surfaced as pending_dialog, never clicked."""
    if raw is None:
        return True
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def parse_auto_approve_model(raw: str | None) -> str:
    """AUTO_APPROVE_MODEL env value -> the model label the
    auto-approve pass requires before clicking ("" = guard off).

    Field report 2026-12-10: while a Neon generation runs, the
    model picker label sometimes flips to Hydrogen (a Gemini UI
    bug); approving an execution dialog in that state locks the
    chat onto Hydrogen from the next turn. So the pass checks
    the picker label before every click and, when it names a
    different model, switches back first — or defers the click
    to a later pass when the picker cannot be operated. All
    lines here run Neon, hence the default; an explicit empty /
    0 / false / no / off / none disables the guard."""
    if raw is None:
        return "Neon"
    value = str(raw).strip()
    if value.lower() in ("", "0", "false", "no", "off", "none"):
        return ""
    return value


def parse_lean_chrome(raw: str | None) -> bool:
    """LEAN_CHROME env value -> bool.

    Default ON (see lean_launch_args: the container's cgroup
    pids_max is 512 and one busy Chrome costs ~200 of them in
    renderer processes and per-process thread pools); only an
    explicit 0/false/no/off restores the stock launch flags."""
    if raw is None:
        return True
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def parse_browser_idle_close_minutes(raw: str | None) -> float:
    """BROWSER_IDLE_CLOSE_MINUTES env value -> the idle-close
    threshold (minutes) for the registry's idle reaper
    (DriverRegistry.close_idle_browsers).

    Default 15. Junk falls back to the default. Zero or negative
    DISABLES the reaper rather than meaning "close immediately":
    a 0-minute threshold would tear browsers down between
    back-to-back operations of the same workflow."""
    if raw is None:
        return 15.0
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return 15.0
    return max(0.0, value)


# ---------------------------------------------------------------------------
# Lean Chrome launch flags (LEAN_CHROME, default on).
#
# Why: the Altare container's cgroup pids_max is 512 and Chrome's
# cost is dominated by process/thread COUNT, not RAM (measured
# live 2026-12-09: idle server ~11 pids; two lightly-used browsers
# plus the server = 423 pids, memory only ~1.5/4.7 GiB). Every
# renderer process and every Chrome service process spawns its
# own thread pools, so a stock launch of one account's browser
# costs ~200 pids. The lean set trims the multipliers:
# renderer-process-limit + process-per-site consolidate page
# renderers, num-raster-threads shrinks the raster pool, and the
# disabled features/switches below remove background subsystems
# the Gemini app never uses. --single-process and --no-zygote
# would cut deeper and are deliberately NOT used: single-process
# Chrome is unstable (one renderer crash kills the whole browser,
# and it is unsupported upstream), and dropping the zygote
# changes the process model Playwright's launch expects.
#
# Dedupe rules (Playwright 1.65.3, pinned in requirements.txt):
# Playwright assembles the final command line as its OWN default
# switches (chromiumSwitches) followed by our args, and Chrome
# keeps the LAST value of a repeated switch. So:
#   - a boolean switch Playwright already passes must not be
#     repeated (it adds nothing): --disable-background-networking,
#     --disable-component-update and --disable-default-apps are
#     unconditional Playwright defaults — they are listed in
#     LEAN_SWITCH_ARGS for completeness and dropped by the
#     builder via _LEAN_ALREADY_DEFAULT;
#   - --disable-features must be MERGED, never repeated: a second
#     --disable-features switch would REPLACE Playwright's whole
#     list, silently re-enabling what it disables for automation
#     sanity (HttpsUpgrades, PaintHolding, ...). The builder
#     emits ONE switch: Playwright's features + the lean ones.
# ---------------------------------------------------------------------------

# Playwright 1.65.3's own --disable-features list (chromiumSwitches
# in the driver bundle; keep in sync with the requirements pin).
PLAYWRIGHT_DISABLED_FEATURES = (
    "AvoidUnnecessaryBeforeUnloadCheckSync",
    "DestroyProfileOnBrowserClose",
    "HttpsUpgrades",
    "HttpsFirstBalancedModeAutoEnable",
    "LensOverlay",
    "MediaRouter",
    "PaintHolding",
    "ThirdPartyStoragePartitioning",
    "AvoidCorsURLLoaderRestartOnRedirect",
    "TcpPortRandomizationWin",
    "OptimizationHints",
    "NetworkTimeServiceQuerying",
    "AimEnabled",
    "PreconnectToSearch",
    "msForceBrowserSignIn",
    "msEdgeUpdateLaunchServicesPreferredVersion",
    "CDPScreenshotNewSurface",
)

# Lean switch candidates, in the order they are considered. The
# three marked below are already unconditional Playwright default
# switches; the builder drops them (they still reach Chrome, via
# Playwright) instead of duplicating them on the command line.
LEAN_SWITCH_ARGS = (
    "--renderer-process-limit=2",
    "--process-per-site",
    "--num-raster-threads=1",
    "--disable-background-networking",  # Playwright default — deduped
    "--disable-sync",
    "--disable-extensions",
    "--mute-audio",
    "--disable-notifications",
    "--no-first-run",
    "--disable-component-update",       # Playwright default — deduped
    "--disable-default-apps",           # Playwright default — deduped
)

# Switch names Playwright already passes on every launch, so the
# lean builder never repeats them.
_LEAN_ALREADY_DEFAULT = frozenset({
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-default-apps",
})

# Features the lean launch adds to --disable-features (merged
# with Playwright's list by the builder; MediaRouter is already
# in Playwright's list and dedupes out).
LEAN_DISABLED_FEATURES = (
    "Translate",
    "MediaRouter",
    "InterestFeedContentSuggestions",
)


def _switch_name(arg: str) -> str:
    """The switch name of a Chrome arg: "--foo=bar" -> "--foo"."""
    return arg.split("=", 1)[0]


def lean_launch_args(existing_args=()) -> list[str]:
    """The extra Chrome switches for a lean launch, deduped
    against `existing_args` (the driver's own base list) and
    against Playwright's defaults (see the block comment above):

      - a candidate whose switch name already appears in
        existing_args, or that Playwright passes unconditionally,
        is dropped — the switch still reaches Chrome exactly once;
      - --disable-features is emitted ONCE, merged from
        Playwright's disabled features + any features an existing
        --disable-features arg carries + the lean additions,
        deduped, order-stable."""
    seen = {_switch_name(arg) for arg in existing_args}
    out: list[str] = []
    for arg in LEAN_SWITCH_ARGS:
        name = _switch_name(arg)
        if name in seen or name in _LEAN_ALREADY_DEFAULT:
            continue
        out.append(arg)
        seen.add(name)
    features: list[str] = list(PLAYWRIGHT_DISABLED_FEATURES)
    for arg in existing_args:
        if _switch_name(arg) == "--disable-features":
            for feat in arg.split("=", 1)[1].split(","):
                feat = feat.strip()
                if feat and feat not in features:
                    features.append(feat)
    for feat in LEAN_DISABLED_FEATURES:
        if feat not in features:
            features.append(feat)
    out.append("--disable-features=" + ",".join(features))
    return out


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


# JS used by get_state(): the texts of all model responses on the
# page, in DOM order. STRUCTURAL (see the extraction config block):
# pass 1 collects response containers document-wide (top-level
# <model-response> preferred; nested matches — a message-content
# inside a model-response, a model-response inside a
# response-container — are dropped so one reply is never counted
# twice). Pass 2 runs ONLY when pass 1 found nothing: Task chats
# whose responses nest under the task/agent region instead of
# rendering as top-level response containers (live case: work
# content readable, reply bodies extracted as 0). Selector lists
# arrive as the argument, from the config block in Python.
_RESPONSES_JS = """(cfg) => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  const leafMost = (nodes) => nodes.filter(
    n => !nodes.some(m => m !== n && m.contains(n)));
  const collect = (roots, selector) => {
    let nodes = [];
    for (const root of roots) {
      try {
        nodes = nodes.concat(
          Array.from(root.querySelectorAll(selector)));
      } catch (e) { /* a bad selector yields nothing, not a crash */ }
    }
    return leafMost(nodes).filter(isVisible)
      .map(n => ((n.innerText || '') + '').trim())
      .filter(t => t);
  };
  const direct = collect([document], cfg.containers);
  if (direct.length) return direct;
  const regions = [];
  try {
    regions.push(...Array.from(
      document.querySelectorAll(cfg.taskRegions)));
  } catch (e) { /* no regions: the empty result stands */ }
  if (!regions.length) return [];
  return collect(leafMost(regions), cfg.inTask);
}"""


# Reply-extraction patience on existing-chat pages. Navigating to
# /app/<id> returns at domcontentloaded, but the conversation DOM
# renders asynchronously afterwards: a single immediate extraction
# races the render and reports a false "finished, 0 replies" for a
# chat that is in fact fully loaded (verified live 2026-12-08: an
# immediate get_state after switch_chat came back empty, the same
# call ~5s later returned the real reply). When the first extraction
# on a chat page finds nothing, _extract_replies_patient re-runs it
# every RESPONSES_WAIT_INTERVAL seconds until a reply appears or
# RESPONSES_WAIT_TIMEOUT elapses; an empty result after the full
# wait is still reported truthfully. The home/new-chat page never
# waits (it legitimately has no replies yet).
RESPONSES_WAIT_TIMEOUT = 12.0
RESPONSES_WAIT_INTERVAL = 1.5


# Selected-model label patience. The closed model picker's label
# (picker-primary-text) renders asynchronously after navigation,
# just like the conversation DOM above: on a WARM page the read
# lands instantly, but on a COLD page (fresh browser launch +
# navigate) a single immediate read finds no label and reports
# the model unverified — while a probe seconds later finds the
# span present and visible (verified live 2026-12-08: cold
# gemini_get_model returned verified:false "no picker-primary-text
# label and the menu did not open"; the same call warm verified
# "Neon"). _read_selected_model_text therefore polls on this
# window before concluding the label is absent; a label already
# present costs exactly one read, and a label still absent after
# the full wait stays honestly unverified (strict mode aborts as
# before).
MODEL_LABEL_WAIT_TIMEOUT = 10.0
MODEL_LABEL_WAIT_INTERVAL = 1.5


# JS used by list_chats(): every anchor pointing at a chat
# (/app/<id>) anywhere in the document, as {href, title} pairs in
# DOM order. The previous implementation scraped the locator
# 'nav a[href*="/app/"]' once, immediately after goto — it found
# nothing on the live logged-in UI (the sidebar conversation links
# are not reliably under a <nav>, and the sidebar itself renders
# asynchronously). Document-wide JS extraction is the pattern that
# works for replies (_RESPONSES_JS); id parsing, title cleanup and
# dedupe happen in Python (_chats_from_anchors) so they are
# fixture-testable. textContent is the title fallback for anchors
# whose sidebar is collapsed (innerText reads empty when the
# element is not rendered). Read-only: nothing is clicked.
_CHAT_LIST_JS = """() => {
  const out = [];
  for (const a of document.querySelectorAll('a[href*="/app/"]')) {
    out.push({
      href: a.getAttribute('href') || '',
      title: ((a.innerText || '') + '').trim()
             || ((a.textContent || '') + '').trim(),
    });
  }
  return out;
}"""


# JS used by the auto-approve scan (_auto_approve_pass): gather
# the facts _classify_dialog() decides from. Finds visible
# confirmation containers (dialogs / modals / approval cards —
# innermost only, so a wrapper around the real dialog is not
# itself scanned), and inside each, its visible buttons. Every
# button is tagged data-gemini-approve-btn="<container>:<button>"
# so the driver can click exactly the button the classifier
# picked; stale tags from an earlier scan are cleared first, so a
# tag can never outlive the DOM it described. Also reports
# page-level credential inputs (a visible password or one-time
# code field anywhere blocks all clicking). Facts only — the
# decision lives in Python so it is unit-testable.
_DIALOGS_JS = """() => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  for (const el of document.querySelectorAll(
      '[data-gemini-approve-btn]'))
    el.removeAttribute('data-gemini-approve-btn');
  const facts = {has_password_input: false, has_otp_input: false,
                 containers: []};
  for (const input of document.querySelectorAll('input')) {
    if (!isVisible(input)) continue;
    if (input.type === 'password') facts.has_password_input = true;
    if ((input.getAttribute('autocomplete') || '') ===
        'one-time-code') facts.has_otp_input = true;
  }
  const containerSel = '[role="dialog"], [role="alertdialog"], ' +
    'mat-dialog-container, .mat-mdc-dialog-container, ' +
    '[class*="dialog"], [class*="modal"], [class*="approval"], ' +
    '[class*="permission"], [class*="confirm"]';
  let containers = [];
  try {
    containers = Array.from(document.querySelectorAll(containerSel));
  } catch (e) { containers = []; }
  containers = containers.filter(isVisible);
  containers = containers.filter(
    n => !containers.some(m => m !== n && n.contains(m)));
  for (const el of containers.slice(0, 5)) {
    const ci = facts.containers.length;
    const buttons = [];
    const btnEls = el.querySelectorAll(
      'button, [role="button"], a[role="button"]');
    for (const btn of btnEls) {
      if (!isVisible(btn)) continue;
      const text = ((btn.innerText ||
                     btn.getAttribute('aria-label') || '') + '')
        .trim();
      const disabled = btn.disabled === true ||
        btn.getAttribute('aria-disabled') === 'true';
      btn.setAttribute('data-gemini-approve-btn',
                       ci + ':' + buttons.length);
      buttons.push({text: text.slice(0, 80), disabled});
    }
    facts.containers.push({
      text: ((el.innerText || '') + '').trim().slice(0, 2000),
      buttons,
    });
  }
  // Inline approval cards (Task-mode command execution) are not
  // dialog/modal/approval-classed elements: they render as a
  // plain card in the transcript with 許可する/許可しない (or
  // Allow/Don't allow) buttons. Find approve-labelled buttons
  // outside the containers above and use the nearest ancestor
  // that also holds the deny button as the container.
  const approveLabels = ['許可する', 'allow', 'approve'];
  const denyLabels = ['許可しない', "don't allow", 'deny'];
  const btnText = (btn) => ((btn.innerText ||
    btn.getAttribute('aria-label') || '') + '').trim();
  for (const btn of document.querySelectorAll(
      'button, [role="button"]')) {
    if (facts.containers.length >= 5) break;
    if (!isVisible(btn)) continue;
    if (btn.hasAttribute('data-gemini-approve-btn')) continue;
    if (!approveLabels.includes(btnText(btn).toLowerCase()))
      continue;
    let anc = btn.parentElement;
    for (let depth = 0; anc && depth < 10; depth++) {
      const sibs = Array.from(anc.querySelectorAll(
        'button, [role="button"]')).filter(isVisible);
      if (sibs.some(b => denyLabels.includes(
          btnText(b).toLowerCase()))) {
        const ci = facts.containers.length;
        const buttons = [];
        for (const b of sibs) {
          const disabled = b.disabled === true ||
            b.getAttribute('aria-disabled') === 'true';
          b.setAttribute('data-gemini-approve-btn',
                         ci + ':' + buttons.length);
          buttons.push({text: btnText(b).slice(0, 80),
                        disabled});
        }
        facts.containers.push({
          text: ((anc.innerText || '') + '').trim()
            .slice(0, 2000),
          buttons,
        });
        break;
      }
      anc = anc.parentElement;
    }
  }
  return facts;
}"""


# JS used by get_agents() / get_state(): the Task-mode agent
# panel, read STRUCTURALLY (see the extraction config block).
# Finds the agent PANEL by its structural markers, then reads
# step entries from INSIDE the panel only — the conversation
# transcript is never scanned, so prose in a reply can never
# become a phantom agent. Per step it reports the step's text
# plus the step's OWN status evidence (a data-status/data-state
# attribute, a status icon's name, a spinner's presence, and the
# status element's short label); mapping that evidence to a
# status happens in Python (_agent_status_from_structure) so it
# is unit-testable. Also reports the page's readyState and
# whether the app has mounted, so the caller can say WHY a
# capture found nothing (page_loading vs panel_not_found).
_AGENTS_JS = """(cfg) => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  const leafMost = (nodes) => nodes.filter(
    n => !nodes.some(m => m !== n && n.contains(m)));
  const qsa = (root, selector) => {
    try {
      return Array.from(root.querySelectorAll(selector));
    } catch (e) { return []; }
  };
  let appMounted = false;
  try {
    appMounted = document.querySelectorAll(cfg.appRoots).length > 0;
  } catch (e) { appMounted = false; }
  const out = {
    panel_found: false,
    panel: null,
    entries: [],
    subagents_running: 0,
    ready_state: document.readyState || '',
    app_mounted: appMounted,
  };
  // Subagent-running indicator: a standalone line like
  // "1 subagent running" under the latest reply (calibrated
  // live 2026-12-11: parent chip read Complete, no stop
  // button, yet a subagent was still running and the panel
  // rows extracted empty). Anchored full-text match on
  // leaf-most visible elements, so reply prose quoting the
  // phrase inside a sentence cannot fabricate it.
  const subRe = [
    /^(\d+)\s+subagents?\s+running$/i,
    /^(\d+)\s*体のサブエージェントが実行中$/,
    /^サブエージェント\s*(\d+)\s*体が実行中$/,
  ];
  const subCands = leafMost(
    qsa(document, 'div, span, p, li').filter(isVisible));
  for (const el of subCands) {
    const text = ((el.innerText || '') + '').trim();
    if (!text || text.length > 40) continue;
    for (const re of subRe) {
      const m = text.match(re);
      if (m) {
        out.subagents_running = Math.max(
          out.subagents_running, parseInt(m[1], 10) || 0);
      }
    }
  }
  const panels = leafMost(
    qsa(document, cfg.panels).filter(isVisible));
  if (!panels.length) return out;
  out.panel_found = true;
  const p0 = panels[0];
  out.panel = {
    tag: p0.tagName.toLowerCase(),
    class: (p0.getAttribute('class') || '').slice(0, 120),
    aria_label: p0.getAttribute('aria-label'),
  };
  const seen = new Set();
  for (const panel of panels) {
    for (const step of leafMost(qsa(panel, cfg.steps))) {
      if (!isVisible(step)) continue;
      const text = ((step.innerText || '') + '').trim()
        .slice(0, 400);
      if (!text || seen.has(text)) continue;
      seen.add(text);
      let statusEl = null;
      for (const cand of qsa(step, cfg.status)) {
        if (isVisible(cand)) { statusEl = cand; break; }
      }
      let statusAttr = null;
      for (const holder of [step, statusEl]) {
        if (!holder || statusAttr) continue;
        for (const attr of cfg.statusAttrs) {
          const v = holder.getAttribute(attr);
          if (v) { statusAttr = v; break; }
        }
      }
      let statusIcon = null;
      const iconScopes = statusEl ? [statusEl, step] : [step];
      for (const scope of iconScopes) {
        if (statusIcon) break;
        for (const icon of qsa(scope, cfg.icons)) {
          if (!isVisible(icon)) continue;
          statusIcon = icon.getAttribute('data-mat-icon-name')
            || icon.getAttribute('data-icon-name')
            || ((icon.innerText || '') + '').trim()
            || null;
          if (statusIcon) break;
        }
      }
      out.entries.push({
        text,
        tag: step.tagName.toLowerCase(),
        class: (step.getAttribute('class') || '').slice(0, 120),
        status_text: statusEl
          ? ((statusEl.innerText || '') + '').trim().slice(0, 80)
          : null,
        status_attr: statusAttr,
        status_icon: statusIcon,
        spinner: qsa(step, cfg.spinners).some(isVisible),
        source: 'panel',
      });
      if (out.entries.length >= 60) return out;
    }
  }
  return out;
}"""

# The evaluate() argument for _RESPONSES_JS: the reply selector
# lists from the extraction config block, joined for
# querySelectorAll. Built once at import.
_RESPONSES_CFG = {
    "containers": ", ".join(REPLY_CONTAINER_SELECTORS),
    "taskRegions": ", ".join(REPLY_TASK_REGION_SELECTORS),
    "inTask": ", ".join(REPLY_IN_TASK_SELECTORS),
}

# The evaluate() argument for _AGENTS_JS: the agent-panel
# selector lists from the extraction config block.
_AGENTS_CFG = {
    "panels": ", ".join(AGENT_PANEL_SELECTORS),
    "steps": ", ".join(AGENT_STEP_SELECTORS),
    "status": ", ".join(AGENT_STATUS_SELECTORS),
    "statusAttrs": list(AGENT_STATUS_ATTRS),
    "icons": ", ".join(AGENT_STATUS_ICON_SELECTORS),
    "spinners": ", ".join(AGENT_SPINNER_SELECTORS),
    "appRoots": ", ".join(APP_ROOT_SELECTORS),
}


# JS used by get_models(): the entries of the OPEN model-picker
# menu. Looks inside menu/listbox containers for item-ish elements
# and reports each visible item's label plus whether it carries a
# selected marker (aria-checked / aria-selected / a `selected`
# class). Falls back to item-role elements anywhere when no menu
# container matches. Returns [] when no menu is open — the caller
# reports an empty model list rather than inventing labels.
_MODELS_JS = """() => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  const itemSel = '[role="menuitem"], [role="option"], ' +
                  '[role="menuitemradio"], mat-list-item, ' +
                  '[class*="menu-item"]';
  let scopes = Array.from(document.querySelectorAll(
    '[role="menu"], [role="listbox"], .mat-mdc-menu-panel'));
  if (!scopes.length) scopes = [document.body];
  const items = [];
  const seen = new Set();
  for (const scope of scopes) {
    for (const el of scope.querySelectorAll(itemSel)) {
      if (!isVisible(el)) continue;
      const text = ((el.innerText || '') + '').trim()
        .replace(/\\s+/g, ' ');
      if (!text || text.length > 80 || seen.has(text)) continue;
      seen.add(text);
      const selected =
        el.getAttribute('aria-checked') === 'true' ||
        el.getAttribute('aria-selected') === 'true' ||
        (el.getAttribute('class') || '').includes('selected');
      items.push({label: text, selected});
    }
  }
  return items;
}"""


# JS used by _read_selected_model_text() / _click_model_picker():
# facts about every VISIBLE .picker-primary-text element. The
# closed model-picker button renders the selected model's name in
# such a span (CALIBRATED live 2026-12-08: <span class="gds-body-m
# picker-primary-text ng-star-inserted">Neon</span>), so the
# selection can be read without opening the menu. The facts are
# raw ({text, clickable, top} in DOM order, where clickable means
# a button / [role="button"] ancestor exists); WHICH span is the
# picker label is decided in Python (_choose_picker_candidate) so
# the preference is unit-testable without a browser.
_MODEL_PICKER_TEXT_JS = """() => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  const hasClickableAncestor = (el) => {
    let node = el;
    for (let i = 0; i < 8 && node; i++) {
      if (node.tagName === 'BUTTON' ||
          node.getAttribute('role') === 'button') return true;
      node = node.parentElement;
    }
    return false;
  };
  const facts = [];
  for (const el of document.querySelectorAll(
      '.picker-primary-text')) {
    if (!isVisible(el)) continue;
    const text = ((el.innerText || '') + '').trim()
      .replace(/\\s+/g, ' ');
    if (!text) continue;
    facts.push({text, clickable: hasClickableAncestor(el),
                top: el.getBoundingClientRect().top});
  }
  return facts;
}"""


# JS used by _click_model_picker(): tag the clickable ancestor
# (button / [role="button"]) of the index-th visible
# .picker-primary-text span — the same enumeration
# _MODEL_PICKER_TEXT_JS reports — with data-gemini-model-picker
# so Playwright can click it. Tags the span itself when no
# clickable ancestor exists. Returns whether anything was tagged.
_MODEL_PICKER_TAG_JS = """(index) => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  const spans = Array.from(document.querySelectorAll(
      '.picker-primary-text'))
    .filter(el => isVisible(el) &&
            (((el.innerText || '') + '').trim() !== ''));
  const span = spans[index];
  if (!span) return false;
  let target = span;
  let node = span;
  for (let i = 0; i < 8 && node; i++) {
    if (node.tagName === 'BUTTON' ||
        node.getAttribute('role') === 'button') {
      target = node;
      break;
    }
    node = node.parentElement;
  }
  for (const el of document.querySelectorAll(
      '[data-gemini-model-picker]'))
    el.removeAttribute('data-gemini-model-picker');
  target.setAttribute('data-gemini-model-picker', '1');
  return true;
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


# JS used by _composer_facts(): facts about the composer element
# (the same shapes SEL_PROMPT_INPUT matches). The composer's prompt
# text lives in data-placeholder (rich-textarea) or aria-label /
# placeholder depending on the render; all three are reported and
# the first non-empty wins. Visibility uses the same test as
# _TOGGLE_JS. Returns {present: false} when no visible composer
# matches — the interpretation lives in _task_input_state().
_COMPOSER_JS = """() => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  const els = document.querySelectorAll(
    'rich-textarea div[contenteditable="true"], ' +
    'div[role="textbox"][aria-label]');
  for (const el of els) {
    if (!isVisible(el)) continue;
    const placeholder = el.getAttribute('data-placeholder') ||
      el.getAttribute('placeholder') ||
      el.getAttribute('aria-label') || null;
    return {
      present: true,
      placeholder,
      tag: el.tagName.toLowerCase(),
      class: (el.getAttribute('class') || '').slice(0, 200),
    };
  }
  return {present: false, placeholder: null};
}"""


# JS used by _detect_login(): facts about the sidebar-footer account
# chip (see SEL_ACCOUNT_AVATAR's comment). Returns structured facts
# only — the True/None decision lives in _interpret_chip_facts() so
# it is unit-testable without a browser. The "footer region" is the
# bottom-left of the viewport: left strip (the sidenav is ~300px
# wide), lower part of the screen. An avatar image counts only when
# it is a Google account photo (googleusercontent.com) AND visible.
_ACCOUNT_CHIP_JS = """() => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  const W = window.innerWidth || 0;
  const H = window.innerHeight || 0;
  const inFooter = (r) =>
    r.left < Math.min(360, W * 0.45) && r.bottom > H * 0.55 && r.top > H * 0.3;
  let avatarInFooter = false;
  let avatarAnywhere = false;
  let chipText = '';
  for (const img of document.querySelectorAll('img')) {
    const src = img.getAttribute('src') || '';
    if (!src.includes('googleusercontent.com')) continue;
    if (!isVisible(img)) continue;
    avatarAnywhere = true;
    const r = img.getBoundingClientRect();
    if (!inFooter(r)) continue;
    avatarInFooter = true;
    // Climb to the chip container and keep its text (display name /
    // plan) as supporting evidence for the log line.
    let node = img;
    for (let i = 0; i < 5 && node.parentElement; i++) {
      node = node.parentElement;
      const t = ((node.innerText || '') + '').trim();
      if (t) { chipText = t.slice(0, 120); break; }
    }
    break;
  }
  return {avatar_in_footer: avatarInFooter,
          avatar_anywhere: avatarAnywhere,
          chip_text: chipText};
}"""


# JS used by get_user_messages(): the texts of the user's own
# messages in a chat, in DOM order. Gemini renders them as
# <user-query> elements; fallbacks cover class-based markup. Used by
# the retry path's double-send guard — it must see what the chat
# actually contains, not what the ledger believes was sent.
_USER_MESSAGES_JS = """() => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return false;
    const s = window.getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  };
  let nodes = Array.from(document.querySelectorAll('user-query'));
  if (!nodes.length)
    nodes = Array.from(
      document.querySelectorAll('.user-query-text'));
  nodes = nodes.filter(
    n => !nodes.some(m => m !== n && m.contains(n)));
  return nodes.filter(isVisible)
              .map(n => ((n.innerText || '') + '').trim());
}"""


# ---------------------------------------------------------------------------
# /proc process matching (login-stack hygiene)
#
# Pure functions over (pid, argv) entries so the matching rules are
# unit-testable with fake cmdlines — no real processes are consulted
# (or killed) by the matchers themselves. read_proc_cmdlines() is the
# only part that touches /proc.
# ---------------------------------------------------------------------------

def read_proc_cmdlines() -> list[tuple[int, list[str]]]:
    """(pid, argv) for every process readable under /proc, excluding
    this process. Best-effort: unreadable entries are skipped."""
    entries: list[tuple[int, list[str]]] = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return entries
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == os.getpid():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                argv = [a.decode("utf-8", "replace")
                        for a in fh.read().split(b"\0") if a]
        except OSError:
            continue
        if argv:
            entries.append((pid, argv))
    return entries


def match_vnc_pids(entries: list[tuple[int, list[str]]],
                   display: str) -> list[int]:
    """Pids running Xvnc serving exactly `display` (e.g. ":100").
    The display must appear as its own argv token — the platform's
    Xvnc on :99 never matches our :100."""
    pids = []
    for pid, argv in entries:
        if os.path.basename(argv[0]) == "Xvnc" and display in argv[1:]:
            pids.append(pid)
    return pids


def match_chrome_pids_for_profile(
        entries: list[tuple[int, list[str]]],
        profile_dir: str) -> list[int]:
    """Pids of Chrome/Chromium processes whose --user-data-dir is
    EXACTLY `profile_dir`. Conservative by construction: the program
    name must look like a Chrome binary (chrome / google-chrome /
    chromium / headless_shell / crashpad handler — Playwright's node
    driver also mentions the profile path in its argv but is NOT a
    browser process and never matches), and the profile path must
    match byte-for-byte, so another account's browser (different
    profile dir) can never be selected."""
    if not profile_dir:
        return []
    wanted = f"--user-data-dir={profile_dir}"
    pids = []
    for pid, argv in entries:
        prog = os.path.basename(argv[0]).lower()
        if "chrome" not in prog and "chromium" not in prog \
                and "headless_shell" not in prog:
            continue
        if wanted in argv[1:]:
            pids.append(pid)
    return pids


# ---------------------------------------------------------------------------
# Thread-exhaustion launch failures + retry schedule
#
# When the container's thread/pid budget is exhausted (usually by
# orphaned Chrome processes from crashed launches — see the zombie
# sweep), Chrome dies during startup with pthread_create failures
# and Playwright surfaces the browser's own log inside the launch
# exception. Those failures are TRANSIENT in a way other launch
# errors are not: sweep the orphans, wait for the kernel to reap,
# and the same launch can succeed. start() therefore retries a
# thread-exhaustion launch with exponential backoff (sweep before
# every retry); every other launch error — including the strict
# cap's BrowserCapacityReached — propagates immediately.
# ---------------------------------------------------------------------------

THREAD_EXHAUSTION_MARKERS = ("pthread_create",
                             "resource temporarily unavailable")

# Waits (seconds) before retry attempts 1..3 after a
# thread-exhaustion launch failure: 5s -> 15s -> 45s. Module
# constants so tests can shrink the schedule instead of sleeping.
LAUNCH_RETRY_WAITS = (5.0, 15.0, 45.0)


def is_thread_exhaustion_error(exc: BaseException | None) -> bool:
    """True when an exception's text carries the thread/pid
    exhaustion signature (Chrome's stderr, quoted by Playwright
    into the launch error). Case-insensitive substring match —
    the signature has appeared both as pthread_create failing
    directly and as the errno text 'Resource temporarily
    unavailable'. Pure."""
    if exc is None:
        return False
    message = str(exc).lower()
    return any(marker in message
               for marker in THREAD_EXHAUSTION_MARKERS)


# ---------------------------------------------------------------------------
# Page/renderer crash self-healing
#
# Under the container's PID pressure (pids_max 512, ~91% used at
# idle) a Chrome RENDERER can die while the browser process stays
# alive: the account's Gemini page crashes and every later
# operation fails with TargetClosedError / "Page crashed", yet the
# driver still believes the browser is "up" — until now the only
# cure was a manual browser_recover from outside (live incident
# 2026-12-08, account hataritu70: browser_status kept reporting
# "up" with its chats registered while every call hit the corpse).
#
# The healing loop implemented here:
#   - DETECT: an operation raising a page-crash signature (see
#     is_page_crash_error), or the page.on("crash") / context
#     "close" events (wired in _watch_page / _launch_once) setting
#     the driver's crashed flag.
#   - INVALIDATE: the driver tears the corpse down best-effort
#     (_invalidate_after_crash): context/Playwright closed with
#     every error swallowed, chat registrations dropped, the
#     crash recorded in _last_crash (reason + timestamp, surfaced
#     by status/snapshot/health), and _launch_failed set so the
#     next start() sweeps this profile's orphaned Chromes before
#     launching — a crashed renderer can leave the browser
#     process holding pids the container cannot spare.
#   - RELAUNCH: the NEXT operation for the account launches fresh
#     through the normal start() path — registry launch lock,
#     strict cap, backoff, zombie sweep all apply unchanged, and
#     because the crashed driver closed first, its own relaunch
#     never counts as an extra browser toward the cap.
#
# In-flight semantics: the call that HITS the crash still fails
# with the crash error (error_kind browser_crash) — an operation
# is never silently re-executed (a send must not be re-posted on
# a guess; the send idempotency guard / gemini_retry own that
# decision). Healing is lazy: it is the next call that relaunches.
# ---------------------------------------------------------------------------

PAGE_CRASH_MARKERS = ("page crashed",
                      "target closed",
                      "session closed",
                      "targetclosederror",
                      "target page, context or browser has been closed",
                      "browser has been closed",
                      "page has been closed",
                      "context has been closed")


def is_page_crash_error(exc: BaseException | None) -> bool:
    """True when an exception is a page/context crash signature:
    Playwright's TargetClosedError (by type name, so an empty
    message still counts) or any error whose text carries one of
    PAGE_CRASH_MARKERS ("Page crashed", "Target closed",
    "Session closed", "... has been closed"). Case-insensitive.
    Pure — the transient "Execution context was destroyed"
    navigation race deliberately does NOT match: it is not a
    crash and must not tear a live browser down."""
    if exc is None:
        return False
    if type(exc).__name__ == "TargetClosedError":
        return True
    message = str(exc).lower()
    return any(marker in message for marker in PAGE_CRASH_MARKERS)


# Watcher-initiated polls must not count as driver activity:
# the finished-chat sweep re-scans every 5 minutes for 2 hours,
# and each scan resetting the idle clock meant the idle reaper
# (15 min) could never close those browsers — two browsers sat
# at 492/512 pids on 2026-12-12 with every chat finished.
# Generating chats stay protected by the watch-set exclusion,
# not by the activity clock.
_SUPPRESS_ACTIVITY: contextvars.ContextVar[bool] = \
    contextvars.ContextVar("suppress_activity", default=False)


@contextlib.contextmanager
def suppress_activity():
    """Operations inside do not refresh the idle-reaper clock."""
    token = _SUPPRESS_ACTIVITY.set(True)
    try:
        yield
    finally:
        _SUPPRESS_ACTIVITY.reset(token)


def _crash_guarded(fn):
    """Decorator for GeminiDriver operations: when the operation
    raises a page-crash signature, invalidate the driver (tear
    the corpse down, record the crash) and RE-RAISE — the hitting
    call still reports error_kind browser_crash; the next call
    relaunches. Non-crash errors pass through untouched.

    Every guarded call also notes driver activity (see
    GeminiDriver.note_activity): the decorated methods are
    exactly the browser-touching operations, so this one funnel
    is what the idle reaper's "no operation in the last N
    minutes" clock reads. Pure reporting (status / snapshot /
    health) is NOT decorated and never counts as activity."""

    @functools.wraps(fn)
    async def wrapper(self, *args, **kwargs):
        if not _SUPPRESS_ACTIVITY.get():
            self.note_activity()
        try:
            return await fn(self, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - re-raised
            if is_page_crash_error(exc):
                await self._invalidate_after_crash(exc)
            raise

    return wrapper


class LoginRequired(RuntimeError):
    """Raised when the persistent profile is not logged in to Google."""


class RegionRestricted(RuntimeError):
    """Raised when the page is Gemini's region-restriction wall
    (\"Gemini is not available in your country\" — Google judging
    the server's egress region unsupported). The wall proves
    nothing about login, so operations that require a usable
    Gemini page fail with this instead of a misleading
    LoginRequired. Classified as error_kind \"region_restricted\"
    (supervision taxonomy)."""


class ChatUnverified(RuntimeError):
    """The requested existing chat is not positively identified in the UI."""


class BrowserCapacityReached(RuntimeError):
    """Raised by the registry's launch guard when the
    concurrent-browser cap (MAX_BROWSERS) is reached and NO
    running browser is evictable (every one is generating,
    holding a pending approval dialog, in login handover, or
    unverifiable). STRICT cap: the launch does NOT proceed —
    launching anyway is what produced the pthread_create thread
    exhaustion this class exists to prevent. Classified as
    error_kind "browser_capacity_reached" (supervision
    taxonomy); never retried inside start() — it is a clean
    refusal the caller can act on (wait, or close something)."""


class ModelUnverified(RuntimeError):
    """Raised by send_prompt(strict_model=True) when the requested
    model could not be VERIFIED as selected in the picker before
    sending (picker unopenable, requested model not offered, or
    the post-click selection does not show it). Nothing is sent.
    The verification facts ride along on .verification so the
    caller can report exactly what the picker showed."""

    def __init__(self, message: str, verification: dict) -> None:
        super().__init__(message)
        self.verification = verification


class TaskModeUnverified(RuntimeError):
    """Raised by send_prompt(task_mode=True) when Task mode could
    not be VERIFIED as active before sending by ANY of the
    verification paths (toggle pill + composer, or — for existing
    chats, which have no toggle — Task history, the task-form
    composer marker, or the structural agent panel; see
    ensure_task_mode). Nothing is sent: posting into a Chat-Mode
    chat when Task mode was asked for is the failure this class
    exists to prevent. The verification facts ride along on
    .verification so the caller can report exactly what the page
    showed. Classified as error_kind "task_mode_unverified"
    (supervision taxonomy)."""

    def __init__(self, message: str, verification: dict) -> None:
        super().__init__(message)
        self.verification = verification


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
    last_used: float = field(default_factory=time.time)


# Open chat pages per browser cap. Every page is a heavy Task
# transcript DOM plus renderer threads against the 512-pid
# cgroup ceiling (507/512 measured 2026-12-13 with 5 pages on
# one browser). Pages beyond the cap are closed LRU-first,
# skipping any that is generating; a closed chat reopens on
# next use.
MAX_OPEN_CHAT_PAGES = 2



# Send-confirmation polling: how long to wait for the new user
# message to appear after the send click.
SEND_CONFIRM_POLLS = 30
SEND_CONFIRM_INTERVAL = 1.0


def _new_user_message_seen(baseline: list, messages: list,
                           probe: str) -> bool:
    """Send-confirmation evidence: a user message beyond the
    pre-send baseline carries the prompt's probe text. Count
    alone is not enough (a re-render can re-list old messages);
    probe alone is not enough (the same prompt may already be
    in the history from an earlier send)."""
    if len(messages) <= len(baseline):
        return False
    new = messages[len(baseline):]
    if not probe:
        return True
    return any(probe in (m or "") for m in new)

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
    # Chrome cache caps, applied to EVERY launch (headless and
    # headed share start()'s args list). The data folder is 15 GiB
    # and read 14.26 GiB used on 2026-12-08, almost all of it
    # Chrome profile caches across the accounts: uncapped, each
    # profile's disk/media caches grow to hundreds of MiB. 64 MiB
    # each is plenty for the Gemini app and bounds a profile's
    # cache growth; server_cleanup_caches (disk_tools.py) reclaims
    # what accumulated before the caps.
    CACHE_ARGS = (
        "--disk-cache-size=67108864",   # 64 MiB
        "--media-cache-size=67108864",  # 64 MiB
    )

    def __init__(self, profile_dir: str, headless: bool = True,
                 browser_channel: str | None = None,
                 auto_approve: bool | None = None,
                 auto_approve_model: str | None = None,
                 lean_chrome: bool | None = None,
                 approvals_log=None, pending_store=None) -> None:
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
        # The task currently holding _lock through
        # hold_operation_lock() (None while free or while a raw
        # holder has it). Lets a capture tell "the lock is mine"
        # (the watcher's state pass holds it around get_state)
        # from "another operation is in flight" (driver_busy).
        self._lock_owner: asyncio.Task | None = None
        self._login_mode = False
        self._xvnc_proc: asyncio.subprocess.Process | None = None
        # Account label, set by DriverRegistry when it creates the
        # driver (None for a standalone driver).
        self.account_label: str | None = None
        # Optional async launch guard installed by DriverRegistry:
        # start() awaits it immediately before a real launch (never
        # when the browser is already up) so the registry can
        # enforce the concurrent-browser cap (MAX_BROWSERS). It
        # returns a launch-report dict ({"closed_idle_browsers":
        # [...]}) or None; the report is kept for
        # consume_launch_report(). Under the STRICT cap the guard
        # raises BrowserCapacityReached instead of letting the
        # launch proceed into a full house.
        self.launch_guard = None
        # Optional asyncio.Lock installed by DriverRegistry (the
        # SAME lock object on every driver): start() holds it
        # across the cap guard + the launch itself, so two
        # concurrent launches cannot both pass the cap check and
        # overshoot MAX_BROWSERS.
        self.launch_lock: asyncio.Lock | None = None
        self._launch_report: dict | None = None
        # Launch-state flags for the zombie sweep + retry logic:
        # _launching is True while a start() launch sequence is in
        # flight (the registry sweep never touches a launching
        # driver's profile); _launch_failed remembers that the
        # last launch attempt crashed/failed, so the next start()
        # sweeps this profile's orphaned Chromes before launching.
        self._launching = False
        self._launch_failed = False
        # Cumulative count of orphaned Chrome processes this
        # driver's sweeps have killed (surfaced via browser_status
        # as zombies_swept_total).
        self.zombies_swept_total = 0
        # Page-crash self-healing state (see the PAGE_CRASH block
        # above is_page_crash_error): _page_crashed is the flag the
        # page.on("crash") / context-close event handlers set;
        # _last_crash is the durable record {"reason", "at",
        # "detail"} of the most recent crash, surfaced by
        # status()/snapshot()/health() so a supervisor can see
        # THAT the browser went down, and why, after the fact.
        # _closing_intentionally marks our own close() teardown so
        # the context-close handler does not record it as a crash.
        # _watched_pages holds id(page) for pages whose crash
        # handlers are already attached (pages are per-launch;
        # the set is cleared on every launch/invalidation).
        self._page_crashed = False
        self._last_crash: dict | None = None
        self._closing_intentionally = False
        self._watched_pages: set[int] = set()
        # Auto-approval of in-app approval prompts (see the
        # constants block): enabled unless AUTO_APPROVE opts out
        # (a constructor argument wins over the env). Clicks are
        # appended to the approvals log when one is attached
        # (DriverRegistry passes the server's) and queued per chat
        # in _auto_approved_pending until get_state drains them
        # into its result.
        if auto_approve is None:
            auto_approve = parse_auto_approve(
                os.environ.get("AUTO_APPROVE"))
        self.auto_approve = bool(auto_approve)
        # Model guard for the auto-approve pass (see
        # parse_auto_approve_model): the picker label must name
        # this model before a click lands; "" disables the guard.
        if auto_approve_model is None:
            auto_approve_model = parse_auto_approve_model(
                os.environ.get("AUTO_APPROVE_MODEL"))
        self.auto_approve_model = auto_approve_model
        # Lean launch flags (see lean_launch_args): enabled
        # unless LEAN_CHROME opts out (a constructor argument
        # wins over the env). Read once here; _launch_once
        # composes the switches per launch.
        if lean_chrome is None:
            lean_chrome = parse_lean_chrome(
                os.environ.get("LEAN_CHROME"))
        self.lean_chrome = bool(lean_chrome)
        # Last-activity clock for the registry's idle reaper
        # (DriverRegistry.close_idle_browsers): wall-clock time
        # of the last browser-touching operation (every
        # _crash_guarded method, via note_activity) or launch.
        # None until the first one — a driver with no recorded
        # activity is never reaped (unproven is busy, the same
        # rule is_idle follows). Pure reporting (status /
        # snapshot / health / is_idle itself) never updates it,
        # so merely looking at a browser cannot keep it alive.
        self._last_activity: float | None = None
        self._approvals_log = approvals_log
        # Pending-approvals store (pending_approvals.PendingApprovals
        # or None): every auto-approve pass records the dialogs it
        # surfaced but did NOT click here, for human review via
        # gemini_get_pending_approvals / gemini_approve.
        self._pending_store = pending_store
        self._auto_approved_pending: dict[str, list[dict]] = {}

    @property
    def is_running(self) -> bool:
        """True when this account's browser context is launched.
        Checking this never launches anything."""
        return self._ctx is not None

    def note_activity(self, when: float | None = None) -> None:
        """Record a browser-touching operation against this
        driver *now* (or at `when`, for tests). Called by the
        _crash_guarded decorator on every operation and by
        _launch_once on a successful launch; the registry's idle
        reaper reads it via last_activity. Sync and side-effect
        free beyond the timestamp — safe from any caller."""
        self._last_activity = time.time() if when is None else when

    @property
    def last_activity(self) -> float | None:
        """Wall-clock time of this driver's last operation or
        launch, or None when nothing has operated it yet."""
        return self._last_activity

    @property
    def launch_in_progress(self) -> bool:
        """True while a start() launch sequence is in flight for
        this driver. The registry's zombie sweep skips launching
        drivers: a mid-launch Chrome is not an orphan, however
        dead it may look from /proc."""
        return self._launching

    @property
    def operation_lock(self) -> asyncio.Lock:
        """The per-driver operation lock (held by send_prompt for
        the whole send). The resident watcher (watcher.py) takes
        the SAME lock non-blockingly for its state polls: a locked
        driver means a live operation is in flight, so the watcher
        skips that chat this tick instead of racing it."""
        return self._lock

    @contextlib.asynccontextmanager
    async def hold_operation_lock(self):
        """Acquire the operation lock, recording the holding task
        in _lock_owner for the duration. All long driver
        operations (and the watcher, for its state pass) take the
        lock through here so _scrape_agents_detailed can tell a
        lock held by the caller's own call chain (the capture may
        proceed) from one held by another operation
        (driver_busy)."""
        async with self._lock:
            self._lock_owner = asyncio.current_task()
            try:
                yield
            finally:
                self._lock_owner = None

    @property
    def in_login_mode(self) -> bool:
        """True while this account is in the noVNC login handover
        (headed browser up). The watcher never polls — and never
        relaunches — an account mid-handover."""
        return self._login_mode

    # -- lifecycle ---------------------------------------------------------

    async def start(self, headless: bool | None = None,
                    launch_timeout_ms: int | None = None) -> None:
        """Launch the persistent context if not already running.

        `headless=None` uses the base mode from construction; the login
        handover passes False explicitly (headed, under Xvnc).
        `launch_timeout_ms` overrides Playwright's launch deadline
        (default 180s) — the handover passes a shorter one so a hung
        launch fails fast enough for login_start's sweep-and-retry to
        be useful.

        Launch exclusivity: when the registry installed its launch
        lock, the cap guard + the launch itself run under it, so
        concurrent start() calls (any account) serialise and cannot
        both pass the cap check and overshoot MAX_BROWSERS."""
        if self._page_crashed and self._ctx is not None:
            # A renderer crash was flagged by the page/context
            # event handlers since the last operation: tear the
            # corpse down first, then fall through to a fresh
            # launch (self-healing — see the PAGE_CRASH block).
            await self._invalidate_after_crash("page_crash_event")
        if self._ctx is not None:
            return
        if self.launch_lock is not None:
            async with self.launch_lock:
                if self._ctx is not None:
                    return  # launched while we waited for the lock
                await self._start_locked(headless, launch_timeout_ms)
            return
        await self._start_locked(headless, launch_timeout_ms)

    async def _start_locked(self, headless: bool | None,
                            launch_timeout_ms: int | None) -> None:
        """start()'s body, run under the registry launch lock when
        one is installed."""
        if headless is None:
            headless = self.headless
        # Concurrent-browser cap (STRICT): the registry's guard
        # closes LRU idle browsers of OTHER accounts to make room
        # for this launch; when nothing is evictable it raises
        # BrowserCapacityReached and the launch does NOT happen —
        # that refusal propagates (a clean answer a supervisor can
        # act on, not a launch failure, and never retried). Any
        # OTHER guard failure must never block a launch — the cap
        # machinery is resource hygiene, not a gate.
        if self.launch_guard is not None:
            try:
                report = await self.launch_guard(self)
            except BrowserCapacityReached:
                raise
            except Exception as exc:  # noqa: BLE001
                print(f"[browser-cap] launch guard failed for "
                      f"{self.account_label!r}: {exc!r}; launching "
                      "anyway", flush=True)
                report = None
            if report:
                self._note_launch_report(report)
        self._launching = True
        try:
            if self._launch_failed:
                # The previous launch on this profile crashed or
                # failed: its Chrome processes may still be alive
                # as orphans, holding threads/pids (and the
                # profile's singleton lock). Sweep them before
                # launching again.
                self._launch_failed = False
                await self.sweep_zombie_chromes()
            await self._launch_with_retries(headless,
                                            launch_timeout_ms)
        finally:
            self._launching = False

    async def _launch_with_retries(self, headless: bool,
                                   launch_timeout_ms: int | None
                                   ) -> None:
        """Launch, with the thread-exhaustion retry schedule: on
        a pthread_create / 'Resource temporarily unavailable'
        failure, sweep this profile's orphaned Chromes, wait
        (LAUNCH_RETRY_WAITS: 5s -> 15s -> 45s) and retry, up to
        the schedule's length. A launch that succeeds after a
        retry is flagged in the launch report (launch_retried).
        Every other error — and a thread-exhaustion error that
        outlasts the schedule — propagates. A failed attempt's
        Playwright instance is stopped so retries (and later
        launches) leak no driver processes."""
        attempt = 0
        while True:
            try:
                await self._launch_once(headless, launch_timeout_ms)
            except Exception as exc:
                self._launch_failed = True
                if self._pw is not None:
                    try:
                        await self._pw.stop()
                    except Exception:  # noqa: BLE001
                        pass
                    self._pw = None
                if not is_thread_exhaustion_error(exc) \
                        or attempt >= len(LAUNCH_RETRY_WAITS):
                    raise
                wait = LAUNCH_RETRY_WAITS[attempt]
                attempt += 1
                print(f"[launch] thread exhaustion launching "
                      f"{self.account_label!r} (retry {attempt}/"
                      f"{len(LAUNCH_RETRY_WAITS)} after {wait}s): "
                      f"{exc!r}", flush=True)
                await self.sweep_zombie_chromes()
                await asyncio.sleep(wait)
                continue
            self._launch_failed = False
            if attempt:
                self._note_launch_report({"launch_retried": True})
            return

    async def _launch_once(self, headless: bool,
                           launch_timeout_ms: int | None) -> None:
        """A single launch attempt: start Playwright and open the
        persistent context on this driver's profile."""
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
            # Cache caps (see CACHE_ARGS): bound every profile's
            # disk/media cache growth inside the 15 GiB data folder.
            *self.CACHE_ARGS,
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
        if self.lean_chrome:
            # Lean launch flags (LEAN_CHROME, default on — see
            # lean_launch_args): trim renderer processes and
            # per-process thread pools, the dominant pid cost in
            # this 512-pid container. Composed against the final
            # args list so nothing is duplicated; headed launches
            # (the login handover, same method) get them too.
            args += lean_launch_args(args)
        ctx_kwargs: dict = {}
        if self.browser_channel and self.browser_channel != "chromium":
            ctx_kwargs["channel"] = self.browser_channel
        if launch_timeout_ms is not None:
            ctx_kwargs["timeout"] = launch_timeout_ms
        # Egress proxy (warp.py): resolved fresh on EVERY launch —
        # with WARP_ENABLED the proxy applies only while the
        # tunnel probes connected, and a dead tunnel means this
        # launch goes direct rather than into a black hole. This
        # one decision point covers the headed login handover too:
        # it launches through this same method (start(headless=
        # False) via _launch_headed).
        proxy_server = await warp.effective_proxy()
        if proxy_server:
            ctx_kwargs["proxy"] = {"server": proxy_server}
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
        # Page-crash self-healing: a fresh launch is a fresh set
        # of page objects — reset the per-launch crash state and
        # wire the crash/close event handlers (context close +
        # every page the context starts with; pages created later
        # are wired by _page_for/_any_page). _last_crash is NOT
        # reset: it is the record of the most recent crash, kept
        # across relaunches for status/health reporting.
        self._page_crashed = False
        self._watched_pages.clear()
        try:
            self._ctx.on("close", self._on_context_close)
        except Exception:  # noqa: BLE001 - unwatched is safe
            pass
        try:
            pages = list(self._ctx.pages)
        except Exception:  # noqa: BLE001 - unwatched is safe
            pages = []
        for page in pages:
            self._watch_page(page)
        # A launch is activity for the idle reaper: the browser
        # exists because an operation wanted it, and the reaper's
        # clock starts from here even before that operation's own
        # decorator note lands.
        self.note_activity()

    async def close(self) -> None:
        # Our own teardown: mark it so the context-close event
        # handler does not record it as a crash, and clear any
        # pending crash flag — an intentional close resolves the
        # crashed state by definition (the _last_crash RECORD is
        # kept; it is history, not state).
        self._closing_intentionally = True
        try:
            if self._ctx is not None:
                await self._ctx.close()
                self._ctx = None
            if self._pw is not None:
                await self._pw.stop()
                self._pw = None
        finally:
            self._closing_intentionally = False
        self._page_crashed = False
        self._watched_pages.clear()
        self._chats.clear()

    # -- page-crash self-healing ------------------------------------

    def _note_crash(self, reason: str,
                    detail: str | None = None) -> None:
        """Record a page/context crash: set the crashed flag and
        keep the durable record status/health surface. Sync — the
        Playwright event handlers call this directly."""
        self._page_crashed = True
        self._last_crash = {
            "reason": reason,
            "at": time.time(),
            "detail": (detail[:200] if detail else None),
        }

    def _on_page_crash(self, *_args) -> None:
        """page.on("crash") handler: the renderer died. Only the
        flag is set here (event handlers must not do async
        teardown); the next start()/status()/health() performs
        the invalidation."""
        self._note_crash("page_crash_event")
        print(f"[page-crash] renderer crashed on "
              f"{self.account_label or 'default'} (event)",
              flush=True)

    def _on_page_close(self, page=None, *_args) -> None:
        """page.on("close") handler: a page closing is only a
        crash signal when it leaves the context with NO open
        pages and we did not close it ourselves — a single chat
        page going away under a live context is not a driver
        crash."""
        if self._closing_intentionally or self._ctx is None:
            return
        try:
            remaining = [p for p in self._ctx.pages
                         if not p.is_closed()]
        except Exception:  # noqa: BLE001 - unreadable = no evidence
            return
        if not remaining:
            self._note_crash("page_closed")
            print(f"[page-crash] last page closed on "
                  f"{self.account_label or 'default'} (event)",
                  flush=True)

    def _on_context_close(self, *_args) -> None:
        """context.on("close") handler: the browser/context went
        away without our close() — a crash by definition. Our own
        teardown is marked _closing_intentionally and skipped."""
        if self._closing_intentionally:
            return
        self._note_crash("context_closed")
        print(f"[page-crash] browser context closed on "
              f"{self.account_label or 'default'} (event)",
              flush=True)

    def _watch_page(self, page: Page) -> None:
        """Attach the crash/close event handlers to a page, once
        per page object. Handler attachment itself must never
        fail an operation (a page implementation without .on
        just goes unwatched — operation exceptions still heal)."""
        key = id(page)
        if key in self._watched_pages:
            return
        self._watched_pages.add(key)
        for event, handler in (("crash", self._on_page_crash),
                               ("close", self._on_page_close)):
            try:
                page.on(event, handler)
            except Exception:  # noqa: BLE001 - unwatched is safe
                pass

    async def _invalidate_after_crash(self, source) -> bool:
        """Tear down a driver whose page/context crashed.

        `source` is the crash exception or a short reason string
        (event-driven invalidations). The crash is recorded in
        _last_crash; the context/Playwright are closed
        best-effort (a corpse's close() may itself raise — every
        error is swallowed: this method NEVER raises), chat
        registrations are dropped, and _launch_failed is set so
        the next start() sweeps this profile's orphaned Chromes
        before relaunching. Returns True when a live browser was
        actually torn down.

        Login handover is the one exception: while _login_mode
        the headed browser belongs to the user's VNC session,
        whose lifecycle login_start/login_done already own
        (including their own sweep-and-retry) — the crash is
        recorded, nothing is torn down."""
        if isinstance(source, BaseException):
            reason = type(source).__name__
            detail = str(source)
        else:
            reason = str(source)
            detail = None
        self._note_crash(reason, detail)
        # Consumed: this invalidation IS the handling of the
        # flagged crash; leaving the flag set would make every
        # later start() re-run a no-op invalidation.
        self._page_crashed = False
        if self._ctx is None:
            return False
        label = self.account_label or "default"
        if self._login_mode:
            print(f"[page-crash] {label}: {reason} during login "
                  "handover — recorded only; the handover owns "
                  "the browser", flush=True)
            return False
        ctx, pw = self._ctx, self._pw
        # Down FIRST: status/health report the truth immediately
        # and a following start() relaunches instead of finding
        # a half-dead context. The teardown below is best-effort
        # cleanup of what may be a wedged process; the zombie
        # sweep on the next start() (via _launch_failed) reaps
        # whatever it leaves behind.
        self._ctx = None
        self._pw = None
        self._chats.clear()
        self._watched_pages.clear()
        self._launch_failed = True
        self._closing_intentionally = True
        try:
            if ctx is not None:
                try:
                    await ctx.close()
                except Exception:  # noqa: BLE001 - corpse teardown
                    pass
            if pw is not None:
                try:
                    await pw.stop()
                except Exception:  # noqa: BLE001 - corpse teardown
                    pass
        finally:
            self._closing_intentionally = False
        print(f"[page-crash] {label}: {reason} — browser "
              "invalidated; the next call relaunches", flush=True)
        return True

    # -- launch reports (browser-cap enforcement) ----------------------

    def _note_launch_report(self, report: dict) -> None:
        """Merge a launch report into the pending one. Reports
        accumulate across the several launches a single tool call
        can trigger (e.g. login_start's sweep-and-retry): closed
        labels append, deduplicated, in order; the newest cap
        warning wins; a thread-exhaustion retry that eventually
        launched is flagged launch_retried."""
        if self._launch_report is None:
            self._launch_report = {"closed_idle_browsers": []}
        closed = self._launch_report["closed_idle_browsers"]
        for name in report.get("closed_idle_browsers") or []:
            if name not in closed:
                closed.append(name)
        if report.get("browser_cap_warning"):
            self._launch_report["browser_cap_warning"] = \
                report["browser_cap_warning"]
        if report.get("launch_retried"):
            self._launch_report["launch_retried"] = True

    def consume_launch_report(self) -> dict | None:
        """Return (and clear) the pending launch report, or None
        when no launch since the last consume closed anything,
        raised a cap warning, or needed a thread-exhaustion retry.
        Reports with none of those are dropped."""
        report, self._launch_report = self._launch_report, None
        if not report:
            return None
        if not report.get("closed_idle_browsers") \
                and not report.get("browser_cap_warning") \
                and not report.get("launch_retried"):
            return None
        return report

    # Agent statuses that prove an agent has finished its work.
    # Anything else ("running", "unknown", an unparseable entry)
    # leaves the chat unproven — and unproven is busy.
    _AGENT_TERMINAL_STATUSES = ("done", "stopped", "error")

    async def is_idle(self) -> bool:
        """True when the registry's cap enforcement may close this
        browser: it is running, NOT in login mode, and EVERY open
        chat is provably finished —

          - the chat's task_state is finished: the parent is not
            generating AND no Task-mode sub-agent is still running
            (a finished parent with running children is busy);
          - no approval dialog is pending on any open chat (a
            dialog waiting for a human must not be evicted from
            under them);
          - nothing about the chat is unknown/unverifiable: a
            page that errors any check, an agent whose status
            cannot be read, or a dialog scan that could not run
            all count as BUSY — the cap never closes a browser it
            cannot prove idle."""
        if self._ctx is None or self._login_mode or self._lock.locked():
            return False
        for session in self._chats.values():
            page = session.page
            try:
                if page.is_closed():
                    return False
                self._assert_chat_identity(page, session.chat_id)
                if await self._is_generating(page):
                    return False
                for agent in await self._scrape_agents(page):
                    if (agent or {}).get("status") \
                            not in self._AGENT_TERMINAL_STATUSES:
                        return False
                decision, scanned = await self._scan_dialogs(page)
                if not scanned:
                    return False
                if decision.get("decision") in ("approve", "blocked"):
                    return False
            except Exception:  # noqa: BLE001 - unverifiable = busy
                return False
        return True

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
        return match_vnc_pids(read_proc_cmdlines(), cls.VNC_DISPLAY)

    @staticmethod
    async def _terminate_pids(pids: list[int]) -> None:
        """SIGTERM, brief grace period, then SIGKILL — for pids the
        callers have already matched conservatively as OURS."""
        import signal as _signal

        for pid in pids:
            try:
                os.kill(pid, _signal.SIGTERM)
            except OSError:
                pass
        for _ in range(25):
            alive = [pid for pid in pids
                     if os.path.exists(f"/proc/{pid}")]
            if not alive:
                return
            await asyncio.sleep(0.2)
        for pid in pids:
            try:
                os.kill(pid, _signal.SIGKILL)
            except OSError:
                pass

    async def _kill_our_vnc_processes(self) -> None:
        """SIGTERM (then SIGKILL) every Xvnc :100 process — ours only,
        including orphans from a previous server run."""
        await self._terminate_pids(self._our_vnc_pids())
        # A dead Xvnc can leave its socket/lock behind; a stale lock
        # makes the next Xvnc refuse to start. They are ours (:100).
        display_num = self.VNC_DISPLAY.lstrip(":")
        for path in (f"/tmp/.X11-unix/X{display_num}",
                     f"/tmp/.X{display_num}-lock"):
            try:
                os.unlink(path)
            except OSError:
                pass

    # Chrome profile singleton files. A Chrome that died without
    # closing (e.g. a launch_persistent_context that timed out at
    # 180s and left a zombie, observed live 2026-12-08 on the
    # rhgrive account) leaves these behind, and the NEXT launch on
    # the same profile then fails instantly with TargetClosedError
    # or hangs against the zombie's lock.
    PROFILE_LOCK_FILES = ("SingletonLock", "SingletonSocket",
                          "SingletonCookie")

    @staticmethod
    def _remove_stale_profile_locks(profile_dir: str,
                                    live_pids: list[int]) -> list[str]:
        """Remove Chrome's singleton lock files from `profile_dir`
        — ONLY when `live_pids` (Chrome processes currently using
        exactly this profile, from match_chrome_pids_for_profile)
        is empty. Returns the file names actually removed. Pure
        apart from the unlinks themselves, so tests can drive it
        with fake live-pid lists."""
        if live_pids:
            return []
        removed = []
        for name in GeminiDriver.PROFILE_LOCK_FILES:
            try:
                os.unlink(os.path.join(profile_dir, name))
                removed.append(name)
            except OSError:
                pass
        return removed

    async def _sweep_login_leftovers(self) -> dict:
        """Pre-launch hygiene for the login handover on THIS
        account's profile: kill zombie Chrome processes still
        holding the profile (left by a timed-out / crashed launch
        attempt), then drop the profile's singleton locks if — and
        only if — no live Chrome uses the profile anymore. Matches
        are by exact --user-data-dir, so other accounts' running
        browsers are never touched. Returns a small report dict;
        every action is also printed to the server log."""
        entries = read_proc_cmdlines()
        zombies = match_chrome_pids_for_profile(entries,
                                                self.profile_dir)
        if zombies:
            print(f"[login-sweep] account profile {self.profile_dir}: "
                  f"killing zombie Chrome pids {zombies}",
                  flush=True)
            await self._terminate_pids(zombies)
            entries = read_proc_cmdlines()
        live = match_chrome_pids_for_profile(entries, self.profile_dir)
        removed = self._remove_stale_profile_locks(self.profile_dir,
                                                   live)
        if removed:
            print(f"[login-sweep] account profile {self.profile_dir}: "
                  f"removed stale locks {removed}", flush=True)
        return {"killed_chrome_pids": zombies,
                "removed_locks": removed,
                "live_chrome_pids": live}

    async def sweep_zombie_chromes(self) -> dict:
        """Kill orphaned Chrome processes holding THIS profile and
        drop its singleton locks once no live Chrome remains.

        An orphan is a Chrome whose --user-data-dir is exactly
        this profile while this driver has NO live browser: within
        this container the profile is exclusively ours, so such a
        process can only be a leftover of a crashed/timed-out
        launch (its own, or a previous server run's). Orphans keep
        counting against the container's thread/pid budget until
        killed — they are what turns later launches into
        pthread_create failures.

        Safety: REFUSES (returns zeros) while this driver is
        running or in login-handover mode — a live browser's
        processes are never touched. Callers that sweep across
        accounts (DriverRegistry.sweep_orphan_chromes) additionally
        skip drivers whose launch is in flight. Kills are counted
        in self.zombies_swept_total and logged, one line per sweep
        that killed anything."""
        empty = {"killed": 0, "pids": [], "removed_locks": []}
        if self._ctx is not None or self._login_mode:
            return empty
        entries = read_proc_cmdlines()
        zombies = match_chrome_pids_for_profile(entries,
                                                self.profile_dir)
        if zombies:
            await self._terminate_pids(zombies)
            entries = read_proc_cmdlines()
        live = match_chrome_pids_for_profile(entries, self.profile_dir)
        removed = self._remove_stale_profile_locks(self.profile_dir,
                                                   live)
        if zombies:
            self.zombies_swept_total += len(zombies)
            print(f"[zombie-sweep] killed {len(zombies)} "
                  f"process(es) for "
                  f"{self.account_label or 'default'}", flush=True)
        if removed:
            print(f"[zombie-sweep] removed stale locks {removed} "
                  f"for {self.account_label or 'default'}",
                  flush=True)
        return {"killed": len(zombies), "pids": zombies,
                "removed_locks": removed}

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

    async def _launch_headed(self) -> tuple[Page, dict]:
        """One headed-launch attempt for the login handover: start
        the browser on the Xvnc display (which _start_vnc_stack has
        already brought up and verified), open the Gemini app, and
        verify the window size. Raises whatever the launch raises —
        login_start owns the sweep-and-retry policy."""
        await self.start(headless=False, launch_timeout_ms=120_000)
        page = await self._any_page()
        await page.goto(GEMINI_APP, wait_until="domcontentloaded",
                        timeout=60_000)
        window_size = await self._verify_window_size(page)
        return page, window_size

    async def login_start(self) -> dict:
        """Enter login-handover mode: headed Chromium under Xvnc on
        the same persistent profile, opened on the Gemini app. The
        caller (server.py) exposes it at /vnc/ behind the MCP token.

        Hardened after a live double failure (2026-12-08, account
        rhgrive): the first launch_persistent_context timed out at
        180s (two other accounts' browsers were up — resource
        contention) and left a zombie Chrome holding the profile;
        the retry then died instantly with TargetClosedError
        against the zombie / its stale SingletonLock. So: sweep
        this profile's zombie Chromes and stale locks BEFORE
        launching, and if the launch still fails, sweep once more
        and retry exactly ONCE before raising."""
        async with self.hold_operation_lock():
            # Closing the headless context releases the profile lock so
            # the headed instance can use the same profile dir.
            await self.close()
            sweep = await self._sweep_login_leftovers()
            await self._start_vnc_stack()
            self._login_mode = True
            attempts = 1
            try:
                page, window_size = await self._launch_headed()
            except Exception as first_exc:
                print(f"[login-start] first headed launch failed: "
                      f"{first_exc!r}; sweeping and retrying once",
                      flush=True)
                await self.close()
                sweep = await self._sweep_login_leftovers()
                attempts = 2
                try:
                    page, window_size = await self._launch_headed()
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
                "launch_attempts": attempts,
                "pre_launch_sweep": sweep,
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
        async with self.hold_operation_lock():
            await self.close()
            self._login_mode = False
            await self._stop_vnc_stack()
            await self.start()
            return await self.status()

    async def status(self) -> dict:
        if self._page_crashed and self._ctx is not None:
            # Event-flagged crash: invalidate before reporting,
            # so a crashed account reads "down", never "up".
            await self._invalidate_after_crash("page_crash_event")
        if self._ctx is None:
            return {"browser": "down", "logged_in": None,
                    "login_mode": self._login_mode, "open_chats": [],
                    "region_restricted": False, "pages": [],
                    "last_crash": self._last_crash}
        logged_in: bool | None = None
        region_restricted = False
        try:
            page = await self._any_page()
            # Only a fresh, unregistered blank page may be initialized.
            # Never navigate a page displaying a conversation.
            if page.url == "about:blank" and not any(
                    s.page is page for s in self._chats.values()):
                await page.goto(GEMINI_APP, wait_until="domcontentloaded",
                                timeout=30_000)
            login_state = await self._login_state(page)
            region_restricted = login_state == "region_restricted"
            logged_in = (None if region_restricted else login_state)
        except Exception as exc:  # noqa: BLE001
            if is_page_crash_error(exc):
                await self._invalidate_after_crash(exc)
                return {"browser": "down", "logged_in": None,
                        "login_mode": self._login_mode,
                        "open_chats": [],
                        "region_restricted": False, "pages": [],
                        "last_crash": self._last_crash}
            logged_in = None
        return {
            "browser": "up",
            "logged_in": logged_in,
            "login_mode": self._login_mode,
            "profile_dir": self.profile_dir,
            "open_chats": sorted(self._chats.keys()),
            "region_restricted": region_restricted,
            "pages": await self._pages_info(),
            "last_crash": self._last_crash,
        }

    async def _login_state(self, page: Page) -> bool | str | None:
        """Login detection that also recognises the region wall:
        True / False / None exactly as _detect_login, or the
        string \"region_restricted\" when the page IS the wall.
        The wall proves nothing about login — it must never be
        read as logged_in=False (its sign-in affordances are not
        evidence) nor as a dialog/logout by any consumer."""
        if await self._page_shows_region_wall(page):
            return "region_restricted"
        return await self._detect_login(page)

    async def _login_state_on_current_page(self) -> bool | None:
        """Login detection on whatever page is currently open,
        WITHOUT navigating (unlike status(), which loads the app
        page first). None when the page offers no evidence — a
        region-wall page included (the wall is not a logout)."""
        try:
            page = await self._any_page()
            state = await self._login_state(page)
            return None if state == "region_restricted" else state
        except Exception:  # noqa: BLE001 - unknown is a valid answer
            return None

    async def _pages_info(self) -> list[dict]:
        """Every open tab of this account's context, as
        {url, region_wall} — session-comparison diagnostics:
        two MCP clients connected to this same server can verify
        they are looking at the same browsers, tab for tab.
        Read-only; an unreadable page reports region_wall False
        (no evidence is not a wall)."""
        if self._ctx is None:
            return []
        out = []
        for page in self._ctx.pages:
            if page.is_closed():
                continue
            out.append({"url": page.url,
                        "region_wall":
                            await self._page_shows_region_wall(page)})
        return out

    async def snapshot(self) -> dict:
        """status()-shaped summary WITHOUT navigating anywhere: the
        current page is inspected as-is. Used for the non-default
        accounts in browser_status, where hijacking a chat page just
        to check login would be rude. A down browser reports down;
        nothing is launched."""
        if self._page_crashed and self._ctx is not None:
            # Event-flagged crash: invalidate before reporting,
            # so a crashed account reads "down", never "up".
            await self._invalidate_after_crash("page_crash_event")
        if self._ctx is None:
            return {"browser": "down", "logged_in": None,
                    "login_mode": self._login_mode,
                    "profile_dir": self.profile_dir, "open_chats": [],
                    "pages": [],
                    "last_crash": self._last_crash}
        return {"browser": "up",
                "logged_in": await self._login_state_on_current_page(),
                "login_mode": self._login_mode,
                "profile_dir": self.profile_dir,
                "open_chats": sorted(self._chats.keys()),
                "pages": await self._pages_info(),
                "last_crash": self._last_crash}

    async def overview(self) -> dict:
        """This account's slice of accounts_overview: login state
        (inspected on the current page, never navigated) and each
        open chat's generation state read from its live page via the
        same cheap Stop-button check get_state uses. A chat whose
        page is gone (or errors) reports "unknown". Read-only:
        launches nothing, navigates nothing."""
        if self._page_crashed and self._ctx is not None:
            # Event-flagged crash: invalidate before reporting,
            # so a crashed account reads "down", never "up".
            await self._invalidate_after_crash("page_crash_event")
        if self._ctx is None:
            return {"browser": "down", "logged_in": None,
                    "open_chats": [], "last_crash": self._last_crash}
        chats = []
        for chat_id in sorted(self._chats.keys()):
            state = "unknown"
            page = self._chats[chat_id].page
            try:
                if not page.is_closed():
                    self._assert_chat_identity(page, chat_id)
                    generating = await self._is_generating(page)
                    capture = await self._scrape_agents_detailed(page)
                    agents = capture["agents"]
                    decision, scanned = await self._scan_dialogs(page)
                    replies = await self._extract_replies_once(page)
                    self._assert_chat_identity(page, chat_id)
                    parent = ("generating" if generating else
                              "finished" if replies else "unknown")
                    if scanned:
                        state = compute_task_state(
                            parent, agents,
                            capture.get("subagents_running") or 0)
                        if decision.get("decision") in ("approve", "blocked"):
                            state = "generating"
            except Exception:  # noqa: BLE001 - a dead page is "unknown"
                state = "unknown"
            chats.append({"chat_id": chat_id, "state": state})
        return {"browser": "up",
                "logged_in": await self._login_state_on_current_page(),
                "open_chats": chats,
                "last_crash": self._last_crash}

    # -- health ------------------------------------------------------------

    @staticmethod
    def _text_shows_usage_limit(text: str) -> bool:
        """True when page text carries a usage-limit marker
        (USAGE_LIMIT_MARKERS, case-insensitive). Pure — fixture-
        tested."""
        lowered = (text or "").lower()
        return any(marker in lowered for marker in USAGE_LIMIT_MARKERS)

    @staticmethod
    def _text_shows_region_wall(text: str) -> bool:
        """True when page text IS Gemini's region-restriction
        wall. Conservative by design (see REGION_WALL_* notes):
        the JP wall's country phrase (「お住まいの国では」) plus
        any one of its refusal phrases require a \"Gemini\"
        mention on the same page, and so do the EN forms — the
        literal country phrases (both the \"available\" and
        the \"supported\" copy families) and the generalised
        negation shape in _REGION_WALL_EN_RE — so a
        conversation merely discussing countries matches
        neither. Pure — fixture-tested."""
        if not text:
            return False
        if "Gemini" in text and REGION_WALL_JP_COUNTRY in text \
                and any(phrase in text
                        for phrase in REGION_WALL_JP_REFUSALS):
            return True
        # Curly apostrophes (isn’t) count as ASCII ones.
        lowered = text.lower().replace("’", "'").replace("‘", "'")
        if "gemini" not in lowered:
            return False
        if any(phrase in lowered
               for phrase in REGION_WALL_EN_PHRASES):
            return True
        return _REGION_WALL_EN_RE.search(lowered) is not None

    @staticmethod
    def _classify_health(facts: dict) -> str:
        """Map gathered page facts to one health class:
        browser_down / browser_crash / region_restricted /
        usage_limit / logged_out / generating / ok / unknown.
        Pure — fixture-tested. Precedence: a dead browser beats
        everything; the region wall beats every page-content
        class (a walled page's sign-in affordances and buttons
        are meaningless — the wall proves nothing about login);
        a usage-limit banner beats logged_out (the banner is the
        actionable fact); logged_out beats generating (a signed-out
        page's Stop button is not a generation); generating beats ok.
        ("browser_crash" is the supervision taxonomy's name —
        error_kind aligns 1:1 for every class but "generating",
        which maps to error_kind "ok".)"""
        if not facts.get("browser_up"):
            return "browser_down"
        if not facts.get("page_alive"):
            return "browser_crash"
        if facts.get("region_wall"):
            return "region_restricted"
        if facts.get("usage_limit"):
            return "usage_limit"
        if facts.get("logged_in") is False:
            return "logged_out"
        if facts.get("generating"):
            return "generating"
        if facts.get("logged_in") is True:
            return "ok"
        return "unknown"

    async def health(self) -> dict:
        """Classify this account's health from its LIVE page —
        without launching anything: a down browser reports
        browser_down (gemini_health must never start a browser just
        to look). The current page is inspected as-is (no
        navigation), like snapshot(). A page found crashed is
        invalidated on the spot (see _invalidate_after_crash), so
        this report — and every later one — reads the browser as
        down with the crash in last_crash, and the next operation
        relaunches fresh."""
        base = {"login_mode": self._login_mode,
                "profile_dir": self.profile_dir,
                "open_chats": sorted(self._chats.keys()),
                "last_crash": self._last_crash}
        if self._page_crashed and self._ctx is not None:
            # Event-flagged crash: invalidate before classifying,
            # so the account reports crashed/down, never "up".
            await self._invalidate_after_crash("page_crash_event")
            base = {"login_mode": self._login_mode,
                    "profile_dir": self.profile_dir,
                    "open_chats": sorted(self._chats.keys()),
                    "last_crash": self._last_crash}
        if self._ctx is None:
            # Down BECAUSE a crash invalidated the driver reads
            # as browser_crash (the informative headline); a
            # never-launched / intentionally closed browser is
            # plain browser_down.
            return {"health": ("browser_crash" if self._last_crash
                               else "browser_down"),
                    "browser": "down",
                    "logged_in": None, "generating": False,
                    "usage_limit_detected": False,
                    "region_restricted": False, **base}
        facts: dict = {"browser_up": True, "page_alive": False,
                       "usage_limit": False, "region_wall": False,
                       "logged_in": None, "generating": False}
        try:
            page = await self._any_page()
            await page.evaluate("() => 1")
            facts["page_alive"] = True
        except Exception as exc:  # noqa: BLE001 - a dead page IS the fact
            if is_page_crash_error(exc):
                # Self-heal: tear the corpse down NOW so this
                # report (and every later one) reads down, and
                # the next operation relaunches fresh.
                await self._invalidate_after_crash(exc)
                base = {"login_mode": self._login_mode,
                        "profile_dir": self.profile_dir,
                        "open_chats": sorted(self._chats.keys()),
                        "last_crash": self._last_crash}
                return {"health": "browser_crash", "browser": "down",
                        "logged_in": None, "generating": False,
                        "usage_limit_detected": False,
                        "region_restricted": False, **base}
            return {"health": "browser_crash", "browser": "up",
                    "logged_in": None, "generating": False,
                    "usage_limit_detected": False,
                    "region_restricted": False, **base}
        # Page text first: the region wall and the usage-limit
        # banner both live there, and the wall decides whether
        # login detection means anything at all on this page.
        text = ""
        try:
            text = await page.evaluate(
                "() => (document.body && document.body.innerText) "
                "|| ''")
        except Exception:  # noqa: BLE001
            pass
        facts["usage_limit"] = self._text_shows_usage_limit(text)
        facts["region_wall"] = self._text_shows_region_wall(text)
        if facts["region_wall"]:
            # The wall proves nothing about login — its sign-in
            # affordances (or their absence) are not evidence.
            # logged_in stays None; the class is region_restricted.
            facts["logged_in"] = None
        else:
            try:
                facts["logged_in"] = await self._detect_login(page)
            except Exception:  # noqa: BLE001 - unknown is valid
                facts["logged_in"] = None
        try:
            generating = await self._is_generating(page)
            if not generating:
                for session in self._chats.values():
                    if not session.page.is_closed() and \
                            await self._is_generating(session.page):
                        generating = True
                        break
            facts["generating"] = generating
        except Exception:  # noqa: BLE001
            pass
        return {"health": self._classify_health(facts),
                "browser": "up", "logged_in": facts["logged_in"],
                "generating": facts["generating"],
                "usage_limit_detected": facts["usage_limit"],
                "region_restricted": facts["region_wall"], **base}

    @_crash_guarded
    async def get_user_messages(self, chat_id: str) -> list[str]:
        """The user's own message texts in a chat, read from the
        live page (DOM order). Used by the retry double-send guard.
        An unreadable page yields [] — the guard treats that as
        'not seen', and the retry docstring owns that risk."""
        page = await self._page_for(chat_id)
        return await self._user_messages_on_page(page)

    @staticmethod
    async def _user_messages_on_page(page) -> list[str]:
        try:
            return await page.evaluate(_USER_MESSAGES_JS) or []
        except Exception:  # noqa: BLE001 - no evidence
            return []

    # -- models + limits ---------------------------------------------------

    @_crash_guarded
    async def get_models(self) -> dict:
        """Read what the model picker offers on the new-chat
        view: the visible model labels (from the opened menu),
        which one is selected, and whether the Chat/Task toggle
        is present there (and its current selection). The
        selection's primary source is the CLOSED picker's own
        label (picker-primary-text, CALIBRATED live 2026-12-08);
        the menu's checked item is the fallback. Launches the
        browser and navigates to the app page — this is an
        inspection op, unlike gemini_health. When neither read
        works the model list is empty plus a note — labels are
        never invented."""
        await self.start()
        page = await self._any_page()
        await page.goto(GEMINI_APP, wait_until="domcontentloaded",
                        timeout=60_000)
        primary = await self._read_selected_model_text(page)
        models: list[dict] = []
        note = None
        items = await self._open_model_menu(page)
        if items is not None:
            models = [item for item in items
                      if isinstance(item, dict)]
            await self._close_model_menu(page)
        if primary is None and not models:
            note = ("model picker not found (no picker label "
                    "read and the menu did not open)")
        sigs = {label: await self._toggle_signature(page, label)
                for label in ("Chat", "Task")}
        toggle_present = all(sig is not None for sig in sigs.values())
        selected = primary if primary is not None else next(
            (m["label"] for m in models if m.get("selected")), None)
        return {"models": models, "selected": selected,
                "task_toggle": {
                    "present": toggle_present,
                    "selected": (self._selected_label(sigs)
                                 if toggle_present else None)},
                "logged_in": await self._detect_login(page),
                "note": note}

    @staticmethod
    def _extract_limit_info(text: str) -> dict:
        """Pull limit facts out of visible page text: the first
        usage-limit line (USAGE_LIMIT_MARKERS) and the first reset
        line (mentions reset/リセット AND a when — a digit, or
        tomorrow/明日）. Returns the UI's own lines verbatim;
        fields are None when the UI shows nothing. Pure —
        fixture-tested; numbers are never invented."""
        usage_limit_text = None
        reset_time_text = None
        for raw in (text or "").splitlines():
            line = " ".join(raw.split())
            if not line or len(line) > 300:
                continue
            lowered = line.lower()
            if usage_limit_text is None and any(
                    marker in lowered
                    for marker in USAGE_LIMIT_MARKERS):
                usage_limit_text = line
            if reset_time_text is None and (
                    "reset" in lowered or "リセット" in line) and (
                    any(ch.isdigit() for ch in line)
                    or "tomorrow" in lowered or "明日" in line):
                reset_time_text = line
            if usage_limit_text and reset_time_text:
                break
        return {"usage_limit_text": usage_limit_text,
                "reset_time_text": reset_time_text}

    @_crash_guarded
    async def get_limits(self) -> dict:
        """Whatever limit info the UI actually shows, gathered from
        the app page's visible text AND the model-picker menu's
        (Gemini surfaces quota text there). Fields are null when
        neither displays anything — see _extract_limit_info."""
        await self.start()
        page = await self._any_page()
        if "gemini.google.com" not in (page.url or ""):
            await page.goto(GEMINI_APP, wait_until="domcontentloaded",
                            timeout=60_000)
        texts: list[str] = []
        try:
            texts.append(await page.evaluate(
                "() => (document.body && document.body.innerText) "
                "|| ''"))
        except Exception:  # noqa: BLE001 - menu text may still work
            pass
        try:
            if await self._click_model_picker(page) is not None:
                await page.wait_for_timeout(600)
                texts.append(await page.evaluate(
                    "() => (document.body && document.body.innerText) "
                    "|| ''"))
                await page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001 - page text already gathered
            pass
        info: dict = {"usage_limit_text": None,
                      "reset_time_text": None}
        for text in texts:
            found = self._extract_limit_info(text)
            for key, value in found.items():
                if info[key] is None and value is not None:
                    info[key] = value
        return {**info,
                "logged_in": await self._detect_login(page),
                "source": "app page + model picker menu visible text"}

    # -- Task-mode agent monitoring -----------------------------------------

    @staticmethod
    def _agent_status_from_text(text: str) -> str:
        """Map one UI entry's text to a status: running / done /
        stopped / error / unknown — from the words the UI itself
        uses (EN + JP). Precedence: error > stopped > running >
        done, because a summary line can mention several states
        ("…に失敗しました" inside an otherwise completed task).
        Pure — fixture-tested."""
        lowered = (text or "").lower()
        if any(k in lowered for k in
               ("エラー", "失敗", "error", "failed", "failure")):
            return "error"
        if any(k in lowered for k in
               ("停止", "中止", "stopped", "cancelled",
                "canceled", "キャンセル")):
            return "stopped"
        if any(k in lowered for k in
               ("実行中", "処理中", "進行中", "生成中", "検索中",
                "考え中", "running", "working", "in progress",
                "thinking", "searching", "generating")):
            return "running"
        if any(k in lowered for k in
               ("完了", "done", "completed", "finished",
                "complete", "成功")):
            return "done"
        return "unknown"

    @classmethod
    def _agent_status_from_structure(cls, cand: dict) -> str:
        """Map one panel step's STRUCTURAL status evidence to a
        status: the step's own data-status/data-state attribute,
        its status icon, a visible spinner, or its status
        element's short label — in that order. The step's body
        text is NEVER consulted: prose in the entry ("…は実行中
        です" inside a work summary, 「テスト失敗1件」 in a
        result) is content, not state (live false positives,
        2026-12-09). Pure — fixture-tested."""
        attr = str(cand.get("status_attr") or "").strip().lower()
        if attr in AGENT_STATUS_ATTR_MAP:
            return AGENT_STATUS_ATTR_MAP[attr]
        icon = str(cand.get("status_icon") or "").strip().lower()
        if icon in AGENT_STATUS_ICON_MAP:
            return AGENT_STATUS_ICON_MAP[icon]
        if cand.get("spinner"):
            return "running"
        status_text = str(cand.get("status_text") or "").strip()
        if status_text:
            return cls._agent_status_from_text(status_text)
        return "unknown"

    # A verbatim completion timestamp as the Task UI might show
    # one: a full date, a JP month/day date, or a bare clock time
    # (24h, or with AM/PM / 午前・午後). Matched as a SUBSTRING and
    # returned verbatim — never reformatted, never invented.
    _AGENT_TIME_RES = (
        re.compile(r"\d{4}/\d{1,2}/\d{1,2}"
                   r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?"),
        re.compile(r"\d{1,2}月\d{1,2}日"
                   r"(?:\s*(?:午前|午後)?\s*\d{1,2}:\d{2})?"),
        re.compile(r"(?:午前|午後)\s*\d{1,2}:\d{2}"),
        re.compile(r"\d{1,2}:\d{2}(?::\d{2})?"
                   r"\s*(?:AM|PM|am|pm)?"),
    )
    _AGENT_COMPLETION_CUES = ("完了", "completed", "complete",
                              "done", "finished")

    # A line that is NOTHING but a status word (the entry's own
    # status label rendered as its last line) — activity skips it.
    # A work line that merely CONTAINS a cue ("Searching the
    # web") is activity, not a status line, so this is an
    # exact-match set, not substring matching.
    _AGENT_STATUS_WORDS = frozenset({
        "running", "working", "in progress", "thinking",
        "searching", "generating", "done", "completed", "complete",
        "finished", "stopped", "cancelled", "canceled", "error",
        "failed", "実行中", "処理中", "進行中", "生成中", "検索中",
        "考え中", "完了", "停止", "中止", "キャンセル", "エラー",
        "失敗", "成功"})

    @classmethod
    def _agent_completed_at(cls, lines: list[str]) -> str | None:
        """The completion timestamp an agent entry SHOWS, verbatim,
        or None. Lines carrying a completion cue are searched
        first, then any line — a bare clock time elsewhere in the
        entry is still the only time the UI shows for it. Pure."""
        ordered = [ln for ln in lines
                   if any(cue in ln.lower()
                          for cue in cls._AGENT_COMPLETION_CUES)]
        ordered += [ln for ln in lines if ln not in ordered]
        for line in ordered:
            for pattern in cls._AGENT_TIME_RES:
                match = pattern.search(line)
                if match:
                    return match.group(0)
        return None

    @classmethod
    def _agent_entries_from_candidates(cls,
                                       candidates: list) -> list[dict]:
        """Turn _AGENTS_JS panel entries into agent entries:
        {label, status, activity, result_excerpt, completed_at,
        text, source}.

          label          the entry's first line (<=120 chars)
          status         from the step's OWN status evidence
                         (_agent_status_from_structure) when the
                         candidate carries structural fields —
                         the shape _AGENTS_JS returns; a legacy
                         candidate without them (older fixtures)
                         falls back to _agent_status_from_text
                         over the entry text
          activity       the latest work line the entry shows:
                         its LAST line when it has more than one
                         (skipping a trailing completion-timestamp
                         line), else None — a one-line entry shows
                         no separate activity line
          result_excerpt for a finished agent (done / stopped /
                         error), the entry text after its first
                         line (<=300 chars) — the result AS SHOWN;
                         None while running, or when the entry
                         shows nothing beyond its label line
          completed_at   a timestamp the entry itself shows,
                         verbatim (see _agent_completed_at), else
                         None — the UI does not always show one

        Empty/duplicate texts are dropped; order is DOM order.
        Pure — fixture-tested. Fields the UI does not show are
        honest nulls, never reconstructions."""
        entries: list[dict] = []
        seen: set[str] = set()
        for cand in candidates or []:
            raw = str(cand.get("text") or "")
            text = " ".join(raw.split())
            if not text or text in seen:
                continue
            seen.add(text)
            lines = [ln.strip() for ln in raw.splitlines()
                     if ln.strip()]
            if not lines:
                lines = [text]
            status = (cls._agent_status_from_structure(cand)
                      if any(key in cand for key in
                             ("status_text", "status_attr",
                              "status_icon", "spinner"))
                      else cls._agent_status_from_text(text))
            completed_at = cls._agent_completed_at(lines)
            activity = None
            if len(lines) >= 2:
                last = lines[-1]
                last_is_status_line = (
                    last.lower().strip(" .:・")
                    in cls._AGENT_STATUS_WORDS
                    or any(cue in last.lower()
                           for cue in cls._AGENT_COMPLETION_CUES)
                    or (completed_at is not None
                        and completed_at in last))
                if last_is_status_line:
                    # The last line is the completion/status
                    # line; the activity is the line above it —
                    # when there is one above the label.
                    activity = lines[-2] if len(lines) >= 3 \
                        else None
                else:
                    activity = last
            result_excerpt = None
            if status in ("done", "stopped", "error") \
                    and len(lines) >= 2:
                rest = " ".join(lines[1:]).strip()
                result_excerpt = rest[:300] if rest else None
            entries.append({
                "label": lines[0][:120],
                "status": status,
                "activity": activity[:300] if activity else None,
                "result_excerpt": result_excerpt,
                "completed_at": completed_at,
                "text": text[:300],
                "source": cand.get("source"),
            })
        return entries

    async def _scrape_agents_detailed(
            self, page: Page,
            expected_chat_id: str | None = None) -> dict:
        """One agent-panel capture, WITH its failure reason:
        {agents, raw_texts, panel_found, panel, capture_reason,
        note}.

        capture_reason is one of CAPTURE_REASONS — WHY the
        capture produced what it did, so "no panel on this page"
        (panel_not_found: a plain chat, or a finished Task chat
        whose panel is not rendered) is never confused with "the
        page never loaded" (page_loading), "the region wall is
        up" (region_restricted), "the browser is down"
        (browser_down), "another operation holds the driver"
        (driver_busy), or "this page is not the requested chat"
        (chat_unverified). Agents come ONLY from a positively
        identified panel (see _AGENTS_JS); a missing panel yields
        agents=[] — never a transcript-derived guess."""
        empty = {"agents": [], "raw_texts": [], "panel_found": False,
                 "panel": None, "capture_reason": CAPTURE_OK,
                 "subagents_running": 0, "note": None}
        if self._lock.locked() \
                and self._lock_owner is not asyncio.current_task():
            return {**empty, "capture_reason": CAPTURE_DRIVER_BUSY,
                    "note": "another driver operation is in flight; "
                            "the panel was not read"}
        is_closed = getattr(page, "is_closed", None)
        if callable(is_closed) and is_closed():
            return {**empty, "capture_reason": CAPTURE_BROWSER_DOWN,
                    "note": "the chat page is closed"}
        if expected_chat_id not in (None, "new") \
                and self._chat_id_from_url(page.url) \
                != expected_chat_id:
            return {**empty,
                    "capture_reason": CAPTURE_CHAT_UNVERIFIED,
                    "note": "the page is not the requested chat; "
                            "the panel was not read"}
        try:
            data = await page.evaluate(_AGENTS_JS, _AGENTS_CFG)
        except Exception as exc:  # noqa: BLE001 - classified below
            lowered = str(exc).lower()
            if "closed" in lowered or "crashed" in lowered:
                return {**empty,
                        "capture_reason": CAPTURE_BROWSER_DOWN,
                        "note": f"panel capture failed: {exc!r}"}
            return {**empty,
                    "capture_reason": CAPTURE_PANEL_NOT_FOUND,
                    "note": f"panel capture failed: {exc!r}"}
        if not isinstance(data, dict):
            return {**empty,
                    "capture_reason": CAPTURE_PANEL_NOT_FOUND,
                    "note": "panel capture returned no data"}
        subagents_running = data.get("subagents_running") or 0
        candidates = data.get("entries") or []
        agents = self._agent_entries_from_candidates(candidates)
        raw = [str(c.get("text") or "")[:300]
               for c in candidates if c.get("text")]
        if data.get("panel_found"):
            return {"agents": agents, "raw_texts": raw[:50],
                    "panel_found": True, "panel": data.get("panel"),
                    "capture_reason": CAPTURE_OK,
                    "subagents_running": subagents_running,
                    "note": None}
        # No panel: say why, in precedence order — a page still
        # loading and the region wall both render panel-less
        # pages that must not read as "plain chat".
        if data.get("ready_state") != "complete" \
                or not data.get("app_mounted"):
            return {**empty, "capture_reason": CAPTURE_PAGE_LOADING,
                    "note": "the page is still loading; the agent "
                            "panel was not rendered yet"}
        if await self._page_shows_region_wall(page):
            return {**empty,
                    "capture_reason": CAPTURE_REGION_RESTRICTED,
                    "note": "the region-restriction wall is up; "
                            "no agent panel exists on it"}
        return {**empty, "capture_reason": CAPTURE_PANEL_NOT_FOUND,
                "subagents_running": subagents_running,
                "note": "no Task agent panel is present on this "
                        "page (structural selectors only; the "
                        "transcript is never scanned for agents)"}

    async def _scrape_agents(self, page: Page) -> list[dict]:
        """The agent entries visible on a chat page (see
        get_agents). Never raises: an unreadable page yields []
        (no agents seen) rather than failing the caller —
        get_state's hot path and the idle check use this; callers
        that need the WHY use _scrape_agents_detailed."""
        detailed = await self._scrape_agents_detailed(page)
        return detailed["agents"]

    @_crash_guarded
    async def get_agents(self, chat_id: str) -> dict:
        """What the Task-mode UI's agent PANEL shows about its
        internal agents/steps for this chat: the panel's step
        entries with their label and displayed status, plus the
        raw panel texts the entries were derived from.
        UI-visible information ONLY, and STRUCTURAL: entries are
        read from inside a positively identified agent panel
        (AGENT_PANEL_SELECTORS) and each status from the step's
        own status element — the conversation transcript is
        never scanned, so a reply's prose cannot fabricate an
        agent or a state. When no panel is present, returns
        {agents: [], panel_found: false, capture_reason, note}
        naming WHY (panel_not_found / page_loading /
        region_restricted / ...); agent counts are never
        invented.

        parent_state / task_state follow the supervision rule
        (P0-1): task_state is "generating" while the parent OR
        any agent is still running — a finished parent with
        running children is not finished."""
        page = await self._page_for(chat_id)
        parent_state = ("generating"
                        if await self._is_generating(page)
                        else "finished")
        detailed = await self._scrape_agents_detailed(
            page, expected_chat_id=chat_id)
        return {"agents": detailed["agents"],
                "raw_texts": detailed["raw_texts"],
                "panel_found": detailed["panel_found"],
                "panel": detailed["panel"],
                "capture_reason": detailed["capture_reason"],
                "parent_state": parent_state,
                "subagents_running":
                    detailed.get("subagents_running") or 0,
                "task_state": compute_task_state(
                    parent_state, detailed["agents"],
                    detailed.get("subagents_running") or 0),
                "note": detailed["note"]}

    # -- helpers -----------------------------------------------------------

    async def _any_page(self) -> Page:
        """The driver's fallback page for whole-browser reads
        (health, status, page_info, login detection).

        Selection order — NOT blindly pages[0]: a stale tab can
        outlive the page everyone actually means. Live incident
        (2026-12-08): a tab holding Gemini's region-restriction
        wall sat at pages[0] while a healthy Gemini tab was open;
        every fallback read kept seeing the wall and reporting
        \"unknown\", and the wall tab also wasted PID headroom.
          (a) a page registered to an open chat session;
          (b) a Gemini page that is NOT showing the region wall —
              unregistered wall tabs seen on the way are closed
              once a healthy page is found (stale wall tabs are
              pure PID cost);
          (c) when the wall is all there is, the wall page
              itself — callers must be able to CLASSIFY it
              (health reads region_restricted off it), so it is
              never closed out from under them;
          (d) the first remaining page, as a last resort.
        During the login handover the headed browser belongs to
        the user's VNC session: legacy first-page behaviour, no
        probing, no closing."""
        assert self._ctx is not None
        pages = [p for p in self._ctx.pages if not p.is_closed()]
        if not pages:
            page = await self._ctx.new_page()
            self._watch_page(page)
            return page
        if self._login_mode:
            page = pages[0]
            self._watch_page(page)
            return page
        registered = {id(s.page) for s in self._chats.values()}
        for page in pages:
            if id(page) in registered:
                self._watch_page(page)
                return page
        walls: list[Page] = []
        for page in pages:
            if page.is_closed():
                continue
            if (page.url or "").startswith(GEMINI_BASE):
                if await self._page_shows_region_wall(page):
                    walls.append(page)
                    continue
                for wall in walls:
                    await self._close_stale_wall_page(wall)
                self._watch_page(page)
                return page
        if walls:
            page = walls[0]
            self._watch_page(page)
            return page
        page = pages[0]
        self._watch_page(page)
        return page

    async def _page_shows_region_wall(self, page: Page) -> bool:
        """True only when the page's visible text positively
        matches the region-restriction wall (see
        _text_shows_region_wall). An unreadable page proves
        nothing — False, never a guess."""
        try:
            text = await page.evaluate(
                "() => (document.body && document.body.innerText) "
                "|| ''")
        except Exception:  # noqa: BLE001 - no evidence
            return False
        return self._text_shows_region_wall(text or "")

    async def _close_stale_wall_page(self, page: Page) -> None:
        """Close a page positively identified as a stale
        region-wall tab. NEVER closes a page registered to a chat
        session, and never anything during the login handover
        (the handover owns its browser). Best-effort: a failed
        close changes nothing — the page is simply skipped as a
        fallback candidate again next time."""
        if self._login_mode:
            return
        if any(s.page is page for s in self._chats.values()):
            return
        try:
            await page.close()
            print(f"[region-wall] closed stale wall tab on "
                  f"{self.account_label or 'default'}", flush=True)
        except Exception:  # noqa: BLE001 - best-effort hygiene
            pass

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

    @staticmethod
    def _interpret_chip_facts(facts: dict | None) -> bool | None:
        """Decide login from _ACCOUNT_CHIP_JS facts. True ONLY when
        a visible Google account avatar sits in the sidebar-footer
        region (the signed-in account chip). An avatar elsewhere on
        the page is weaker evidence (it can appear in content) and
        decides nothing; no avatar decides nothing either — the
        logged-out case is proven by the sign-in affordances, which
        _detect_login checks first."""
        if not facts:
            return None
        if facts.get("avatar_in_footer"):
            return True
        return None

    async def _detect_login_once(self, page: Page) -> bool | None:
        """One detection pass over the page as it stands right now."""
        if "accounts.google.com" in (page.url or ""):
            return False
        for selector in SIGN_IN_SELECTORS:
            if await self._any_visible(page, selector):
                return False
        if await self._any_visible(page, SEL_ACCOUNT_AVATAR):
            return True
        # Sidebar-footer account chip (see SEL_ACCOUNT_AVATAR's
        # comment): the signal that was missed live for hataritu77.
        try:
            facts = await page.evaluate(_ACCOUNT_CHIP_JS)
        except Exception:  # noqa: BLE001 - no evidence, not a crash
            facts = None
        if self._interpret_chip_facts(facts) is True:
            print(f"[detect-login] account chip in sidebar footer: "
                  f"{(facts or {}).get('chip_text')!r}", flush=True)
            return True
        return None

    async def _detect_login(self, page: Page) -> bool | None:
        """Tri-state login detection — conservative and evidence-based.

        True  : positive evidence of a signed-in UI — a visible Google
                account avatar/button, or the sidebar-footer account
                chip, AND no sign-in affordance.
        False : the page is a Google sign-in page (accounts.google.com),
                or a visible "Sign in" affordance is shown.
        None  : neither kind of evidence — unknown. Absence of evidence
                is never treated as proof either way. (The previous
                heuristic inferred state from a missing prompt input /
                the URL and reported logged_in=True for a fresh empty
                profile; that failure mode is why this is tri-state.)

        An undecided first pass is retried ONCE after a short settle:
        the Gemini SPA renders its chrome asynchronously, and a check
        that races the initial render sees neither the avatar nor
        the sign-in button (a plausible contributor to the live
        hataritu77 null, where a screenshot showed the signed-in
        chip plainly)."""
        state = await self._detect_login_once(page)
        if state is not None:
            return state
        try:
            await page.wait_for_timeout(1_500)
        except Exception:  # noqa: BLE001 - page gone: still unknown
            return None
        return await self._detect_login_once(page)

    async def _require_login(self, page: Page) -> None:
        if await self._page_shows_region_wall(page):
            raise RegionRestricted(
                "Gemini is showing its region-restriction wall "
                "(\"not available in your country\") for this "
                "account's browser — Google is judging the "
                "server's egress region unsupported. The wall "
                "proves nothing about login; retry later or from "
                "a different egress."
            )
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

    @staticmethod
    def _chat_id_from_url(url: str) -> str | None:
        """Only an exact HTTPS Gemini conversation route identifies a chat."""
        try:
            parsed = urlsplit(url)
        except ValueError:
            return None
        if parsed.scheme != "https" or parsed.netloc != "gemini.google.com":
            return None
        match = CHAT_URL_RE.fullmatch(parsed.path.rstrip("/"))
        return match.group(1) if match else None

    def _assert_chat_identity(self, page: Page, chat_id: str) -> None:
        if chat_id != "new" and self._chat_id_from_url(page.url) != chat_id:
            raise ChatUnverified(
                f"Requested chat {chat_id!r}, but Gemini is at "
                f"{urlsplit(page.url).path!r}; no operation performed "
                "on the unverified conversation.")

    async def _page_for(self, chat_id: str) -> Page:
        """Return only a page positively associated with the requested chat."""
        if chat_id != "new" and not re.fullmatch(r"[0-9a-f]{8,}", chat_id):
            raise ChatUnverified("Invalid Gemini conversation id.")
        await self.start()
        assert self._ctx is not None
        if chat_id != "new" and chat_id in self._chats:
            page = self._chats[chat_id].page
            if not page.is_closed() and self._chat_id_from_url(page.url) == chat_id:
                self._chats[chat_id].last_used = time.time()
                return page
            # A redirected or replaced page is not evidence of completion.
            # Never navigate a page now displaying another conversation.
            del self._chats[chat_id]
        page = await self._ctx.new_page()
        self._watch_page(page)
        try:
            url = GEMINI_APP if chat_id == "new" else f"{GEMINI_APP}/{chat_id}"
            await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            if chat_id != "new":
                self._assert_chat_identity(page, chat_id)
                self._chats[chat_id] = ChatSession(chat_id=chat_id, page=page)
                await self._prune_chat_pages(keep=chat_id)
        except BaseException:
            # Only this newly-created, unregistered page is ours to close.
            try:
                await page.close()
            except Exception:
                pass
            raise
        return page

    async def _prune_chat_pages(self, keep: str) -> None:
        """Close least-recently-used chat pages beyond
        MAX_OPEN_CHAT_PAGES. Generating pages and the `keep`
        chat are never closed; a page whose generating check
        errors is kept (unverifiable = busy, same rule as
        is_idle)."""
        while len(self._chats) > MAX_OPEN_CHAT_PAGES:
            candidates = sorted(
                (s for cid, s in self._chats.items() if cid != keep),
                key=lambda s: s.last_used)
            closed_any = False
            for session in candidates:
                try:
                    if session.page.is_closed():
                        del self._chats[session.chat_id]
                        closed_any = True
                        break
                    if await self._is_generating(session.page):
                        continue
                except Exception:  # noqa: BLE001 - unverifiable = busy
                    continue
                del self._chats[session.chat_id]
                try:
                    await session.page.close()
                except Exception:  # noqa: BLE001
                    pass
                closed_any = True
                break
            if not closed_any:
                return

    async def _current_chat_id(self, page: Page) -> str | None:
        return self._chat_id_from_url(page.url)

    # -- whole-browser inspection (no chat required) -----------------------

    @_crash_guarded
    async def main_screenshot(self) -> bytes:
        """PNG screenshot of the driver's current/main page — whatever is
        open right now. Launches the browser first if it is down. Does
        not navigate anywhere and does not require a chat to exist, so it
        works on the logged-out landing page too."""
        await self.start()
        page = await self._any_page()
        return await page.screenshot(full_page=False)

    @_crash_guarded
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

    @_crash_guarded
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

    @_crash_guarded
    async def new_chat(self) -> dict:
        async with self.hold_operation_lock():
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

    @staticmethod
    def _chats_from_anchors(anchors) -> list[dict]:
        """Shape raw {href, title} anchor facts into the chat list:
        keep anchors whose href carries a chat id (CHAT_URL_RE),
        collapse title whitespace, dedupe by chat id (first in DOM
        order wins — the sidebar lists most-recent first). An
        untitled chat keeps an empty title; it is still a chat.
        Pure — fixture-tested."""
        chats: list[dict] = []
        seen: set[str] = set()
        for anchor in anchors or []:
            if not isinstance(anchor, dict):
                continue
            m = CHAT_URL_RE.search(anchor.get("href") or "")
            if not m:
                continue
            chat_id = m.group(1)
            if chat_id in seen:
                continue
            seen.add(chat_id)
            title = " ".join((anchor.get("title") or "").split())
            chats.append({"chat_id": chat_id, "title": title})
        return chats

    async def _extract_chat_list_once(self, page: Page) -> list[dict]:
        """One chat-list extraction pass; a JS failure reads as an
        empty sidebar, never as a crash."""
        try:
            anchors = await page.evaluate(_CHAT_LIST_JS)
        except Exception:  # noqa: BLE001 - report empty, not a crash
            return []
        return self._chats_from_anchors(anchors)

    async def _extract_chat_list_patient(
            self, page: Page) -> tuple[list[dict], int]:
        """Extract the sidebar chat list, waiting out the sidebar
        render. Returns (chats, extraction_attempts). The sidebar
        renders asynchronously after navigation — and may start
        collapsed — so an empty first pass polls on the same window
        as reply extraction (RESPONSES_WAIT_*) until a chat appears
        or the window passes. An empty list after the full wait is
        a truthful result (an account with no chats yet)."""
        chats = await self._extract_chat_list_once(page)
        attempts = 1
        if chats:
            return chats, attempts
        deadline = time.monotonic() + RESPONSES_WAIT_TIMEOUT
        while time.monotonic() < deadline:
            await asyncio.sleep(RESPONSES_WAIT_INTERVAL)
            chats = await self._extract_chat_list_once(page)
            attempts += 1
            if chats:
                break
        return chats, attempts

    @_crash_guarded
    async def list_chats(self) -> dict:
        # Cold-start robustness: _any_page() needs a launched
        # context, so a down browser must be started first (the
        # normal start() path — the registry's cap guard applies).
        # A freshly launched context's page sits at about:blank;
        # the patient extraction would poll a blank page forever,
        # so navigate to the app first whenever the current page
        # is not already on gemini.google.com. (Live 2026-12-08:
        # the first list_chats after a redeploy returned [] with
        # the page at about:blank; only a browser_recover — which
        # lands on the app — made it work.)
        await self.start()
        page = await self._any_page()
        if not (page.url or "").startswith(GEMINI_BASE):
            await page.goto(GEMINI_APP, wait_until="domcontentloaded",
                            timeout=60_000)
        chats, _attempts = await self._extract_chat_list_patient(page)
        return {"chats": chats,
                "open_chat_ids": sorted(self._chats.keys())}

    @_crash_guarded
    async def switch_chat(self, chat_id: str) -> dict:
        page = await self._page_for(chat_id)
        # Wait out the conversation render (result discarded): a
        # switch that returns before the replies exist makes the
        # caller's first get_state race the render. On an
        # already-rendered page this is a single extraction.
        await self._extract_replies_patient(page)
        self._assert_chat_identity(page, chat_id)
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

    async def _composer_facts(self, page: Page) -> dict | None:
        """Facts about the composer element (see _COMPOSER_JS), or
        None when the probe itself failed — no evidence is a result
        too, and it never reads as a usable input."""
        try:
            return await page.evaluate(_COMPOSER_JS)
        except Exception:  # noqa: BLE001 - no evidence is a result too
            return None

    @staticmethod
    def _task_input_state(facts: dict | None,
                          placeholder_before: str | None = None,
                          ) -> bool | None:
        """Interpret composer facts as task-input evidence.

        True — the composer is POSITIVELY in its task form: its
        prompt text carries a known Task marker (TASK_INPUT_MARKERS),
        or it visibly CHANGED to a different non-empty prompt when
        Task was selected (the before/after differential — the
        language-independent signal).
        False — positively NOT task form: no visible composer at
        all, or the prompt text is a known Chat marker
        (CHAT_INPUT_MARKERS).
        None — undecided (composer present but its prompt text is
        neither a known marker nor a proven change); callers must
        treat None as NOT verified, never as success.
        """
        if facts is None:
            return None
        if not facts.get("present"):
            return False
        text = (facts.get("placeholder") or "").strip().lower()
        if any(marker in text for marker in TASK_INPUT_MARKERS):
            return True
        if any(marker in text for marker in CHAT_INPUT_MARKERS):
            return False
        before = (placeholder_before or "").strip().lower()
        if text and before and text != before:
            return True
        return None

    # -- Task-mode history (existing chats) ---------------------
    # Chats verified as Task chats are remembered per profile
    # (task_chats.json in the profile dir, which persists across
    # redeploys). An EXISTING chat has no Chat/Task toggle, so
    # this history is one of the signals ensure_task_mode can
    # verify it by (see there).

    def _task_history_path(self) -> str:
        return os.path.join(self.profile_dir, "task_chats.json")

    def _load_task_history(self) -> set[str]:
        try:
            with open(self._task_history_path(),
                      encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, list):
                return {x for x in data if isinstance(x, str)}
        except Exception:  # noqa: BLE001 - no history is a result
            pass
        return set()

    def _remember_task_chat(self, chat_id: str | None) -> None:
        if not chat_id:
            return
        try:
            known = self._load_task_history()
            if chat_id in known:
                return
            known.add(chat_id)
            path = self._task_history_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(sorted(known), fh)
            os.replace(tmp, path)
        except Exception:  # noqa: BLE001 - history is best-effort
            pass

    async def ensure_task_mode(self, page: Page) -> dict:
        """Switch to Task mode if needed and VERIFY it is active.

        The single mode routine behind gemini_set_task_mode and
        send_prompt(task_mode=True): reads the composer, runs
        set_task_mode (pill signatures, click only when Task is not
        already selected, re-read after clicking), then re-reads
        the composer. The primary verification is the toggle path:
        the pill verifiably shows Task selected AND the composer is
        positively in its task form (_task_input_state is True).

        An EXISTING chat has no Chat/Task toggle at all, so the
        pill half can never pass there (field report 2026-12-09:
        sends to existing Task chats were refused although Gemini
        itself was in Task mode). When the toggle path does not
        verify, fall back to the evidence an existing Task chat
        does carry, strongest first: this driver has verified
        this chat as a Task chat before (durable per-profile
        history, _remember_task_chat), the composer is positively
        in its task form on its own (known Task marker), or the
        page renders the structural Task agent panel. A plain
        chat — chat-form composer, no panel, no history — still
        does NOT verify: the fail-closed contract is unchanged.
        The result says which signal verified (verification_via)
        and carries the raw evidence either way. Never types or
        sends anything.
        """
        facts_before = await self._composer_facts(page)
        switch = await self.set_task_mode(page, True)
        facts_after = await self._composer_facts(page)
        evidence = switch.get("evidence") or {}
        selected = evidence.get("selected_after")
        if selected is None:
            selected = evidence.get("selected_before")
        input_state = self._task_input_state(
            facts_after,
            (facts_before or {}).get("placeholder"))
        pill_ok = (switch.get("verified") is True
                   and switch.get("task_mode") is True)
        verified = bool(pill_ok and input_state is True)
        via = "pill+composer" if verified else None
        chat_id = self._chat_id_from_url(page.url)
        history_hit = False
        panel_info = None
        if not verified:
            history_hit = bool(chat_id) and \
                chat_id in self._load_task_history()
            if history_hit:
                verified, via = True, "history"
            elif input_state is True:
                verified, via = True, "composer_marker"
            else:
                capture = await self._scrape_agents_detailed(
                    page, chat_id)
                panel_info = {
                    "panel_found": capture.get("panel_found"),
                    "capture_reason": capture.get("capture_reason")}
                if capture.get("panel_found"):
                    verified, via = True, "agent_panel"
        if verified:
            self._remember_task_chat(chat_id)
        result: dict = {
            "mode": ("task" if verified else
                     "chat" if selected == "Chat" else "unknown"),
            "task_mode": True if verified else None,
            "verified": verified,
            "verification_via": via,
            "how": {
                "pill_selected": selected,
                "pill_verified": pill_ok,
                "task_input": input_state,
                "task_input_placeholder":
                    (facts_after or {}).get("placeholder"),
                "verification_via": via,
                "history_hit": history_hit,
                "panel_found": (panel_info or {}).get("panel_found"),
                "composer_conflict": bool(
                    verified and input_state is False),
            },
            "switch": switch,
            "composer": {"before": facts_before, "after": facts_after},
            "panel": panel_info,
            "evidence": evidence,
        }
        if not verified:
            reasons = []
            if not pill_ok:
                reasons.append(
                    "the Task pill does not verifiably show as "
                    f"selected (selected={selected!r})")
            if input_state is not True:
                reasons.append(
                    "the composer is not positively in its task "
                    "form (task_input="
                    f"{input_state!r}, placeholder="
                    f"{(facts_after or {}).get('placeholder')!r})")
            reasons.append(
                "no Task history for this chat, and "
                f"panel={panel_info!r}")
            result["warning"] = ("Task mode not verified: "
                                 + "; ".join(reasons) + ".")
        return result

    @_crash_guarded
    async def set_task_mode_for_chat(self, chat_id: str) -> dict:
        """gemini_set_task_mode's driver op: open the chat (or the
        fresh-chat view for "new"), require login, and run
        ensure_task_mode — switch + verify, WITHOUT typing or
        sending anything. An unverified outcome is a normal result
        (verified: False with the evidence), not an exception."""
        async with self.hold_operation_lock():
            page = await self._page_for(chat_id)
            await self._require_login(page)
            result = await self.ensure_task_mode(page)
            resolved = await self._current_chat_id(page)
            return {"chat_id": (resolved if chat_id == "new"
                                else chat_id),
                    **result}

    async def set_model(self, page: Page, model: str) -> dict:
        """Select a model in the picker by visible label (e.g.
        'Neon'). Best-effort — send_prompt's strict_model path is
        the verified one. Opens the menu via the calibrated
        picker-label path (_open_model_menu) and clicks the
        matching option."""
        items = await self._open_model_menu(page)
        if not items:
            return {"model": None,
                    "warning": "Model picker not found or its menu "
                               "did not open."}
        option = page.get_by_text(model, exact=False)
        if await option.count() == 0:
            await self._close_model_menu(page)
            return {"model": None,
                    "warning": f"No menu entry matching {model!r}."}
        await option.first.click()
        return {"model": model}

    # -- strict model verification (P0-4) ------------------------------
    #
    # set_model above is best-effort: when the picker could not be
    # read, a send still went out under whatever model happened to
    # be selected (observed in production: NEON requested, the old
    # aria-label picker selector never even matched, the prompt
    # sent anyway). The strict path below exists for callers who
    # would rather not send at all. Its primary evidence is the
    # CLOSED picker's own label — the picker-primary-text span the
    # live UI renders with the selected model's name (CALIBRATED
    # 2026-12-08) — read via _read_selected_model_text(); the
    # opened menu (_MODELS_JS, the same extraction get_models
    # uses) supplies the options and a checked-item cross-check.
    # verify_model() only reports verified when one of those
    # reads positively shows the requested model selected (after
    # the switch, when one was needed).

    @staticmethod
    def _model_label_matches(label: str | None, model: str) -> bool:
        """Does a picker item's label name `model`? Menu items can
        carry a suffix ("Neon — fastest" style), so an exact match
        OR the model at the label's start counts; a label merely
        CONTAINING the name mid-string does not (a different,
        longer model name must not impersonate the requested
        one)."""
        if not label or not model:
            return False
        label = label.strip()
        aliases = {"Neon": ("Neon", "ネオン"),
                   "Helium": ("Helium", "ヘリウム"),
                   "Hydrogen": ("Hydrogen", "水素")}
        names = aliases.get(model, (model,))
        return any(label == name or label.startswith(name)
                   for name in names)

    @staticmethod
    def _choose_picker_candidate(facts) -> int | None:
        """Index of the picker-primary-text fact that names the
        selected model, or None. Preference: a span carried by a
        clickable element (the closed picker button) over a bare
        span; among peers the LOWEST on the page (the composer
        sits at the bottom); then DOM order. Pure —
        fixture-tested."""
        best = None
        best_key = None
        for idx, fact in enumerate(facts or []):
            if not isinstance(fact, dict):
                continue
            if not (fact.get("text") or "").strip():
                continue
            top = fact.get("top")
            key = (1 if fact.get("clickable") else 0,
                   top if isinstance(top, (int, float)) else -1)
            if best_key is None or key > best_key:
                best, best_key = idx, key
        return best

    async def _picker_text_facts(self, page: Page) -> list:
        """Visible picker-primary-text facts (see
        _MODEL_PICKER_TEXT_JS); a JS failure reads as no facts."""
        try:
            return await page.evaluate(_MODEL_PICKER_TEXT_JS) or []
        except Exception:  # noqa: BLE001 - no evidence
            return []

    async def _read_selected_model_text_once(
            self, page: Page) -> str | None:
        """One immediate read of the selected model's name as the
        CLOSED picker button displays it (picker-primary-text),
        or None when no such label is on the page right now.
        Opens nothing."""
        facts = await self._picker_text_facts(page)
        idx = self._choose_picker_candidate(facts)
        if idx is None:
            return None
        return (facts[idx].get("text") or "").strip() or None

    async def _read_selected_model_text(self, page: Page) -> str | None:
        """The selected model's name (picker-primary-text),
        waiting out the label's render. The first read is
        immediate — a warm page costs exactly one read. Only when
        it finds no label do we poll, every
        MODEL_LABEL_WAIT_INTERVAL seconds until a label appears
        or MODEL_LABEL_WAIT_TIMEOUT elapses (see the constants:
        on a cold page the span renders a few seconds after
        navigation). None after the full wait is a truthful
        result — the picker is genuinely unreadable — just no
        longer a race artifact. Shared by get_models,
        get_current_model and verify_model (strict mode)."""
        text = await self._read_selected_model_text_once(page)
        if text is not None:
            return text
        deadline = time.monotonic() + MODEL_LABEL_WAIT_TIMEOUT
        while time.monotonic() < deadline:
            await asyncio.sleep(MODEL_LABEL_WAIT_INTERVAL)
            text = await self._read_selected_model_text_once(page)
            if text is not None:
                break
        return text

    async def _click_model_picker(self, page: Page) -> str | None:
        """Click the model picker's closed button to open its
        menu. Primary path (CALIBRATED): tag the clickable
        ancestor of the chosen picker-primary-text span and click
        it. Fallback: the legacy SEL_MODEL_PICKER locator.
        Returns "primary" / "legacy" / None (nothing clickable
        found or every click failed)."""
        facts = await self._picker_text_facts(page)
        idx = self._choose_picker_candidate(facts)
        if idx is not None:
            try:
                tagged = await page.evaluate(_MODEL_PICKER_TAG_JS,
                                             idx)
            except Exception:  # noqa: BLE001 - fall through
                tagged = False
            if tagged:
                button = page.locator(SEL_MODEL_PICKER_TAGGED)
                try:
                    if await button.count() > 0:
                        await button.first.click()
                        return "primary"
                except Exception:  # noqa: BLE001 - fall through
                    pass
        picker = page.locator(SEL_MODEL_PICKER)
        try:
            if await picker.count() > 0:
                await picker.first.click()
                return "legacy"
        except Exception:  # noqa: BLE001 - callers report it
            return None
        return None

    async def _open_model_menu(self, page: Page) -> list | None:
        """Open the model picker and read its items (_MODELS_JS),
        LEAVING the menu open on success. None when the picker is
        absent or the menu does not open/read."""
        if await self._click_model_picker(page) is None:
            return None
        try:
            await page.wait_for_timeout(800)
            return await page.evaluate(_MODELS_JS)
        except Exception:  # noqa: BLE001 - unreadable is a result
            return None

    async def _close_model_menu(self, page: Page) -> None:
        try:
            await page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001 - best effort
            pass

    @classmethod
    def _selected_model_label(cls, items: list | None) -> str | None:
        """The label the menu marks selected, or None."""
        for item in items or []:
            if isinstance(item, dict) and item.get("selected"):
                return item.get("label")
        return None

    async def verify_model(self, page: Page, model: str) -> dict:
        """Verify (switching if needed) that `model` is the
        picker's selected model. Returns {verified, selected,
        options, note}.

        Evidence order: (1) the CLOSED picker's label
        (picker-primary-text) already naming `model` verifies
        with no menu open and no click; (2) the opened menu's
        checked item naming `model` verifies; (3) otherwise the
        matching menu option is clicked and the switch verifies
        only when a RE-READ positively shows `model` selected —
        the picker label first, the reopened menu's checked item
        as fallback. The picker is never left open."""
        primary = await self._read_selected_model_text(page)
        if self._model_label_matches(primary, model):
            return {"verified": True, "selected": primary,
                    "options": [],
                    "note": "picker label already shows the "
                            "requested model"}
        items = await self._open_model_menu(page)
        if not items:
            return {"verified": False, "selected": primary,
                    "options": [],
                    "note": "model picker menu could not be "
                            "opened/read and its label does not "
                            "show the requested model"}
        options = [str(item.get("label") or "")
                   for item in items if isinstance(item, dict)]
        selected = self._selected_model_label(items)
        if self._model_label_matches(selected, model):
            await self._close_model_menu(page)
            return {"verified": True, "selected": selected,
                    "options": options,
                    "note": "menu shows the requested model "
                            "selected"}
        target = next(
            (label for label in options
             if self._model_label_matches(label, model)), None)
        if target is None:
            await self._close_model_menu(page)
            return {"verified": False,
                    "selected": (selected if selected is not None
                                 else primary),
                    "options": options,
                    "note": f"requested model {model!r} is not "
                            "among the picker's options"}
        # Switch: the menu is still open from the read above.
        try:
            option = page.get_by_text(model, exact=False)
            if await option.count() == 0:
                await self._close_model_menu(page)
                return {"verified": False, "selected": selected,
                        "options": options,
                        "note": f"option for {model!r} vanished "
                                "before it could be clicked"}
            await option.first.click()
            await page.wait_for_timeout(500)
        except Exception as exc:  # noqa: BLE001 - reported
            await self._close_model_menu(page)
            return {"verified": False, "selected": selected,
                    "options": options,
                    "note": f"clicking the {model!r} option failed: "
                            f"{exc!r}"}
        # Confirm the switch: the closed picker's label is the
        # primary re-read; the reopened menu is the fallback.
        primary = await self._read_selected_model_text(page)
        if self._model_label_matches(primary, model):
            return {"verified": True, "selected": primary,
                    "options": options,
                    "note": "selection switched; picker label "
                            "confirms"}
        items = await self._open_model_menu(page)
        selected = self._selected_model_label(items)
        if items:
            options = [str(item.get("label") or "")
                       for item in items
                       if isinstance(item, dict)]
        await self._close_model_menu(page)
        verified = self._model_label_matches(selected, model)
        return {"verified": verified,
                "selected": (selected if selected is not None
                             else primary),
                "options": options,
                "note": ("selection switched and verified"
                         if verified else
                         "clicked the option but neither the "
                         "picker label nor the menu re-read shows "
                         "it selected")}

    @_crash_guarded
    async def get_current_model(self, chat_id: str | None = None) -> dict:
        """Read the model picker's current selection on a chat
        page (or the account's current page): {selected_model,
        options_visible, verified}. The CLOSED picker's label
        (picker-primary-text) is the primary source and verifies
        on its own; the opened menu supplies options_visible and
        a checked-item cross-check. verified is True when either
        read positively identifies the selection; when neither
        does, selected_model is None and verified False — never
        a guessed label."""
        if chat_id:
            page = await self._page_for(chat_id)
        else:
            await self.start()
            page = await self._any_page()
            if "gemini.google.com" not in (page.url or ""):
                await page.goto(GEMINI_APP,
                                wait_until="domcontentloaded",
                                timeout=60_000)
        primary = await self._read_selected_model_text(page)
        items = await self._open_model_menu(page)
        await self._close_model_menu(page)
        menu_selected = self._selected_model_label(items)
        options = [str(item.get("label") or "")
                   for item in items
                   if isinstance(item, dict)] if items else []
        selected = (primary if primary is not None
                    else menu_selected)
        verified = selected is not None
        return {"selected_model": selected,
                "options_visible": options,
                "verified": verified,
                "note": (None if verified else
                         "model picker could not be read (no "
                         "picker-primary-text label and the menu "
                         "did not open)")}

    @_crash_guarded
    async def send_prompt(self, chat_id: str, text: str,
                          task_mode: bool = False,
                          model: str | None = None,
                          strict_model: bool = False) -> dict:
        async with self.hold_operation_lock():
            page = await self._page_for(chat_id)
            await self._require_login(page)
            notes: dict = {}
            if task_mode:
                # Fail-closed (the strict_model contract, for the
                # Chat/Task toggle): a task_mode=True send proceeds
                # ONLY when Task mode is POSITIVELY verified —
                # by the toggle+composer check, or, for an existing
                # chat (which has no toggle), by Task history, the
                # task-form composer marker, or the structural
                # agent panel (see ensure_task_mode). Anything less
                # aborts with TaskModeUnverified; nothing is typed
                # or posted into a Chat-Mode (or unverifiable) chat.
                mode_check = await self.ensure_task_mode(page)
                if not mode_check["verified"]:
                    raise TaskModeUnverified(
                        "task_mode: Task mode could not be "
                        "verified as active (no verification path "
                        "passed: toggle+composer, Task history, "
                        "composer marker, agent panel); nothing "
                        "was sent", mode_check)
                notes["task_mode"] = mode_check
            if model and strict_model:
                # Strict model verification (P0-4): the requested
                # model must be POSITIVELY verified as selected
                # before anything is typed. Any failure — picker
                # unopenable, model not offered, selection not
                # confirmed after switching — aborts the send with
                # ModelUnverified; nothing is posted under an
                # unverified model.
                verification = await self.verify_model(page, model)
                if not verification["verified"]:
                    raise ModelUnverified(
                        f"strict_model: requested model {model!r} "
                        f"could not be verified as selected "
                        f"({verification.get('note')}); nothing "
                        "was sent", verification)
                notes["model"] = {
                    "model": model, "verified": True,
                    "selected": verification["selected"]}
            elif model:
                notes["model"] = await self.set_model(page, model)
            # Pre-send baseline for send confirmation: the user
            # messages already in the chat. Success is reported
            # ONLY when a NEW user message carrying this prompt
            # appears after the click (live incident 2026-12-12:
            # follow-up sends to existing Task chats returned
            # state=generating while the text sat unsent in the
            # composer — the old check only waited for a chat id
            # in the URL, which an existing chat already has).
            baseline_messages = await self._user_messages_on_page(
                page)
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
            self._assert_chat_identity(page, chat_id)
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
            if probe_text and (probe_text not in actual
                               or actual.count(probe_text) > 1
                               or len(actual) < len(text) * 0.9):
                # Not typed, double-inserted, or truncated:
                # replace the composer content wholesale.
                await box.fill(text)
            self._assert_chat_identity(page, chat_id)

            async def _click_send() -> None:
                send = page.locator(SEL_SEND_BUTTON)
                try:
                    await send.first.wait_for(state="visible",
                                              timeout=5_000)
                    await send.first.click()
                except Exception:  # noqa: BLE001 - Enter sends
                    await page.keyboard.press("Enter")

            await _click_send()
            # Confirm the submission actually landed: poll for a
            # NEW user message carrying the prompt. One re-click
            # is allowed while the text still sits in the
            # composer and no new message has appeared (the
            # first click can land before the button enables);
            # never re-click once the composer has cleared, so a
            # slow submission cannot double-post.
            reclicked = False
            composer_has_text = True
            messages_after = baseline_messages
            for tick in range(SEND_CONFIRM_POLLS):
                await asyncio.sleep(SEND_CONFIRM_INTERVAL)
                messages_after = \
                    await self._user_messages_on_page(page)
                if _new_user_message_seen(baseline_messages,
                                          messages_after,
                                          probe_text):
                    cid = await self._current_chat_id(page) \
                        or chat_id
                    self._assert_chat_identity(page, chat_id)
                    if cid and cid != "new":
                        self._chats[cid] = ChatSession(
                            chat_id=cid, page=page)
                    # Post-send observation: watch briefly for an
                    # approval dialog the new generation opens
                    # with (Task mode can ask immediately) and
                    # auto-approve it when allowed.
                    observed = await self._observe_approvals(
                        page, cid)
                    return {"chat_id": cid, "sent": True,
                            "state": "generating",
                            **notes, **observed}
                try:
                    composer_now = (await box.inner_text()).strip()
                except Exception:  # noqa: BLE001
                    composer_now = ""
                composer_has_text = bool(
                    probe_text and probe_text in composer_now)
                if (tick >= 4 and not reclicked
                        and composer_has_text):
                    reclicked = True
                    await _click_send()
            return {"chat_id": await self._current_chat_id(page),
                    "sent": False,
                    "state": "send_unconfirmed",
                    "error_kind": "send_unconfirmed",
                    "warning": "No new user message appeared after "
                               "the send click; the prompt may "
                               "still be in the composer. Not "
                               "resent automatically.",
                    "evidence": {
                        "user_messages_before":
                            len(baseline_messages),
                        "user_messages_after":
                            len(messages_after),
                        "composer_has_text": composer_has_text,
                        "reclicked": reclicked},
                    **notes}

    async def _is_generating(self, page: Page) -> bool:
        """Cheap generation check shared by get_state() and the
        accounts overview: the Stop button is present while Gemini
        is generating. UNVERIFIED selector, as before."""
        return await page.locator(SEL_STOP_BUTTON).count() > 0

    async def _extract_replies_once(self, page: Page) -> list[str]:
        """One reply-extraction pass; a JS failure reads as no
        replies yet, never as a crash."""
        try:
            return await page.evaluate(
                _RESPONSES_JS, _RESPONSES_CFG) or []
        except Exception:  # noqa: BLE001 - report empty, not a crash
            return []

    async def _extract_replies_patient(
            self, page: Page) -> tuple[list[str], int]:
        """Extract replies, waiting out the conversation render on
        existing-chat pages. Returns (replies, extraction_attempts).

        The first pass is immediate: a page whose replies are already
        rendered costs exactly one extraction. Only when it finds
        nothing AND the URL is a chat page (/app/<id>) do we poll —
        every RESPONSES_WAIT_INTERVAL seconds until a reply appears
        or RESPONSES_WAIT_TIMEOUT elapses. The home/new-chat page
        never waits. An empty list after the full wait is a truthful
        result (a chat with no model reply yet), just no longer a
        race artifact."""
        replies = await self._extract_replies_once(page)
        attempts = 1
        if replies or await self._current_chat_id(page) is None:
            return replies, attempts
        deadline = time.monotonic() + RESPONSES_WAIT_TIMEOUT
        while time.monotonic() < deadline:
            await asyncio.sleep(RESPONSES_WAIT_INTERVAL)
            replies = await self._extract_replies_once(page)
            attempts += 1
            if replies:
                break
        return replies, attempts

    @_crash_guarded
    async def get_state(self, chat_id: str) -> dict:
        page = await self._page_for(chat_id)
        generating = await self._is_generating(page)
        # Extract via JS: structural response containers, in DOM
        # order (see _RESPONSES_JS — pass 1 document-wide, pass 2
        # inside the task region for Task chats whose responses
        # nest there). all_replies is included so a wrong
        # extraction is diagnosable from the tool result alone.
        # On an existing chat the extraction is patient (see
        # _extract_replies_patient): the conversation may still be
        # rendering when we arrive.
        # Bounded: on huge Task transcripts under pid pressure
        # extraction can hang for minutes, holding the driver
        # lock and timing out every queued caller (2026-12-13,
        # P1 chat read timeout at 494/512 pids). A bounded
        # unknown beats a multi-minute stall.
        try:
            replies, attempts = await asyncio.wait_for(
                self._extract_replies_patient(page), timeout=30)
        except asyncio.TimeoutError:
            replies, attempts = [], 0
        if attempts > 1:
            # The wait means the page was still rendering when we
            # arrived, so the Stop-button sample above may predate
            # the render too; re-sample it (same check, not a new
            # state source) before classifying.
            generating = await self._is_generating(page)
        self._assert_chat_identity(page, chat_id)
        latest = replies[-1] if replies else ""
        parent_state = ("generating" if generating else
                        "finished" if replies else "unknown")
        # Agent separation (P0-1): the parent's own state is only
        # half the story in Task mode — the parent row can read
        # finished while its sub-agents still run. Capture the
        # agent panel STRUCTURALLY (panel-scoped, status from the
        # steps' own status elements — never transcript keywords)
        # and compute the task state from BOTH: "state" IS the
        # task state, so every existing consumer (watcher, ledger,
        # wait tools) inherits the rule — a chat is finished only
        # when the parent finished AND no agent is running. The
        # capture carries its reason (capture_reason): when it
        # says the page was mid-load, settle once and capture
        # again before classifying, so a rendering race never
        # reads as a finished/empty chat.
        try:
            capture = await asyncio.wait_for(
                self._scrape_agents_detailed(
                    page, expected_chat_id=chat_id), timeout=30)
        except asyncio.TimeoutError:
            capture = {"agents": [], "subagents_running": 0,
                       "panel_found": False,
                       "capture_reason": "timeout"}
        if capture["capture_reason"] == CAPTURE_PAGE_LOADING:
            await asyncio.sleep(STATE_SETTLE_WAIT)
            capture = await self._scrape_agents_detailed(
                page, expected_chat_id=chat_id)
            generating = await self._is_generating(page)
            parent_state = ("generating" if generating else
                            "finished" if replies else "unknown")
        agents = capture["agents"]
        task_state = compute_task_state(
            parent_state, agents,
            capture.get("subagents_running") or 0)
        result = {
            "chat_id": chat_id,
            "state": task_state,
            "parent_state": parent_state,
            "task_state": task_state,
            "agents": agents,
            "subagents_running":
                capture.get("subagents_running") or 0,
            "panel_found": capture["panel_found"],
            "capture_reason": capture["capture_reason"],
            "latest_reply": latest[:20000],
            # Capped: returning every reply of a huge transcript
            # on every poll is megabytes through the MCP edge.
            "all_replies": [r[:4000] for r in replies[-3:]],
            "response_count": len(replies),
            "url": page.url,
        }
        # Auto-approval: a chat can be sitting on an approval
        # dialog instead of generating. Scan for one (clicking it
        # when AUTO_APPROVE allows), report the clicks made for
        # this chat since the previous get_state (drained here),
        # and surface any dialog that must NOT be auto-approved
        # as pending_dialog. The scan never fails get_state.
        approval = await self._auto_approve_pass(page, chat_id)
        result["auto_approved"] = self._drain_auto_approved(chat_id)
        self._assert_chat_identity(page, chat_id)
        if approval["pending_dialog"] is not None:
            result["pending_dialog"] = approval["pending_dialog"]
        # An approval or just-clicked approval is not task completion.
        # Keep legacy generating semantics so existing waiters/watchers
        # retain the job; pending_dialog gives the specific reason.
        if approval["pending_dialog"] is not None or approval["clicked"]:
            result["state"] = result["task_state"] = "generating"
        elif result["state"] == "unknown" and chat_id != "new":
            # An unreadable chat page may be the region wall, not
            # an unverifiable chat: the wall is its own class. The
            # panel capture already classified it when it ran;
            # fall back to a direct wall read when it did not.
            if capture["capture_reason"] == CAPTURE_REGION_RESTRICTED:
                result["error_kind"] = "region_restricted"
            elif await self._page_shows_region_wall(page):
                result["error_kind"] = "region_restricted"
            else:
                result["error_kind"] = "chat_unverified"
        return result

    # -- auto-approval of in-app approval prompts ---------------------

    @staticmethod
    def _match_actions(text: str) -> list[str]:
        """Whitelist action words named in a dialog text, in
        order of appearance (duplicates dropped). JP words match
        as substrings; EN words match case-insensitively on word
        boundaries and are recorded in canonical whitelist
        spelling. The conditional 送信/send entry counts only
        with a context word (チャット/指示/プロンプト, chat /
        instruction / prompt) in the same text and is recorded
        as "送信+<context>" / "send+<context>" (first context
        word by position). Pure — fixture-tested."""
        if not text:
            return []
        hits: list[tuple[int, str]] = []
        for word in ACTION_WORDS_JP:
            idx = text.find(word)
            if idx >= 0:
                hits.append((idx, word))
        for match in _ACTION_WORD_EN_RE.finditer(text):
            hits.append((match.start(), _ACTION_EN_CANONICAL[
                match.group(0).casefold()]))
        # Conditional 送信 / send (+ context word).
        send_form: str | None = None
        send_idx = text.find("送信")
        if send_idx >= 0:
            send_form = "送信"
        else:
            send_match = _SEND_EN_RE.search(text)
            if send_match:
                send_form, send_idx = "send", send_match.start()
        if send_form is not None:
            contexts: list[tuple[int, str]] = []
            for word in SEND_CONTEXT_WORDS_JP:
                idx = text.find(word)
                if idx >= 0:
                    contexts.append((idx, word))
            for match in _SEND_CONTEXT_EN_RE.finditer(text):
                contexts.append((match.start(), match.group(0)
                                 .lower()))
            if contexts:
                contexts.sort(key=lambda hit: hit[0])
                hits.append((send_idx,
                             f"{send_form}+{contexts[0][1]}"))
        hits.sort(key=lambda hit: hit[0])
        matched: list[str] = []
        for _, word in hits:
            if word not in matched:
                matched.append(word)
        return matched

    @staticmethod
    def _dialog_residue(text: str) -> str:
        """What remains of a dialog text after permission-ask
        scaffolding is stripped: cue phrases, approve-button
        labels, JP filler phrases and particles, EN filler words.
        The residue is the dialog's actual content — see
        _describes_specific_action. Pure — fixture-tested."""
        residue = (text or "").lower()
        phrases = sorted(
            list(APPROVAL_REQUEST_CUES)
            + list(APPROVE_BUTTON_TEXTS)
            + list(_GENERIC_FILLER_JP),
            key=len, reverse=True)
        for phrase in phrases:
            residue = residue.replace(phrase.lower(), " ")
        for char in "はがをにへとのでもや、。・「」『』":
            residue = residue.replace(char, " ")
        tokens = [token for token in re.split(
            r"[^0-9a-z\u3040-\u30ff\u4e00-\u9fff]+", residue)
            if token and token not in _GENERIC_WORDS_EN]
        return "".join(tokens)

    @classmethod
    def _describes_specific_action(cls, text: str) -> bool:
        """True when the dialog describes a specific action
        rather than being a generic permission ask: its residue
        (see _dialog_residue) is at least
        SPECIFIC_ACTION_MIN_RESIDUE_CHARS long. "メールを送信
        しますか" -> residue "メール送信" (specific);
        "許可しますか？" -> residue "" (generic)."""
        return len(cls._dialog_residue(text)) \
            >= SPECIFIC_ACTION_MIN_RESIDUE_CHARS

    @staticmethod
    def _hard_exclusion_reason(text: str) -> str | None:
        """The hard-exclusion reason one container's text trips,
        or None: payment/purchase wording, Google-account consent
        wording, destructive wording. Shared by _classify_dialog
        (auto-approve) and approve_pending_dialog (manual
        approval): a hard-excluded dialog may not be clicked by
        EITHER path, ever."""
        lowered = (text or "").lower()
        if any(marker in text
               for marker in PAYMENT_TEXT_MARKERS) \
                or PAYMENT_WORD_RE.search(lowered) \
                or PAYMENT_AMOUNT_RE.search(text or ""):
            return "payment"
        if any(marker in lowered or marker in text
               for marker in CONSENT_MARKERS):
            return "account_consent"
        if any(marker in lowered or marker in text
               for marker in DESTRUCTIVE_MARKERS):
            return "destructive"
        return None

    @staticmethod
    def _button_labels(container: dict) -> list[str]:
        """The container's visible button labels, whitespace-
        normalised, empties dropped — what a human reviewing the
        dialog (see the pending-approvals store) is told it
        offers."""
        labels = []
        for button in container.get("buttons") or []:
            label = " ".join(
                str(button.get("text") or "").split())
            if label:
                labels.append(label)
        return labels

    @staticmethod
    def _classify_dialog(facts: dict | None) -> dict:
        """Map _DIALOGS_JS facts (+ the page URL) to a decision:
        {"decision": "approve"|"blocked"|"none", "reason",
        "button_text", "dialog_text", "button_labels",
        "container_index", "button_index", "matched_actions"}.
        Pure — fixture-tested.

        Precedence is safety-first: an auth page beats everything;
        a visible password/OTP input beats everything else; then
        ANY container tripping a hard exclusion (payment /
        account-consent / destructive wording) blocks the whole
        page — an approvable dialog elsewhere does not rescue it.
        Only then may a container approve: its text must read like
        a permission/confirmation request (APPROVAL_REQUEST_CUES)
        and one of its buttons must EXACTLY match an
        APPROVE_BUTTON_TEXTS entry (whitespace-normalised,
        case-insensitive for Latin). Finally the ACTION WHITELIST
        gates the candidate: a dialog describing a specific action
        (see _describes_specific_action) whose text names no
        whitelisted action (_match_actions) is blocked with
        reason "action_not_whitelisted"; a generic ask needs no
        action word. Approved decisions carry the matched action
        words for the approvals log."""
        none = {"decision": "none", "reason": None,
                "button_text": None, "dialog_text": None,
                "button_labels": [],
                "container_index": None, "button_index": None,
                "matched_actions": []}
        if not facts:
            return none
        url = str(facts.get("url") or "")
        if "accounts.google.com" in url or "ServiceLogin" in url \
                or "/signin" in url:
            return {**none, "decision": "blocked",
                    "reason": "auth_page"}
        if facts.get("has_password_input") \
                or facts.get("has_otp_input"):
            return {**none, "decision": "blocked",
                    "reason": "credential_input"}
        first_approve = None
        for ci, container in enumerate(facts.get("containers")
                                       or []):
            raw_buttons = container.get("buttons") or []
            if raw_buttons and all(
                    isinstance(b, dict) and b.get("disabled")
                    for b in raw_buttons):
                # A card whose every button is disabled is a
                # RESOLVED approval Gemini leaves in the DOM
                # (greyed out, often scrolled above the live
                # region): it is not pending, must never be
                # clicked, and must not block the page either.
                continue
            text = " ".join(
                str(container.get("text") or "").split())
            lowered = text.lower()
            labels = GeminiDriver._button_labels(container)
            reason = GeminiDriver._hard_exclusion_reason(text)
            if reason is not None:
                return {**none, "decision": "blocked",
                        "reason": reason,
                        "button_labels": labels,
                        "dialog_text": text[:300]}
            if first_approve is not None:
                continue
            if not any(cue in lowered or cue in text
                       for cue in APPROVAL_REQUEST_CUES):
                continue
            for bi, button in enumerate(container.get("buttons")
                                        or []):
                if isinstance(button, dict) \
                        and button.get("disabled"):
                    continue
                btext = " ".join(
                    str(button.get("text") or "").split())
                if btext and btext.casefold() in \
                        _APPROVE_BUTTON_SET:
                    matched = GeminiDriver._match_actions(text)
                    if not matched and GeminiDriver \
                            ._describes_specific_action(text):
                        return {
                            **none, "decision": "blocked",
                            "reason": "action_not_whitelisted",
                            "button_text": btext,
                            "button_labels": labels,
                            "dialog_text": text[:300]}
                    first_approve = {
                        **none, "decision": "approve",
                        "button_text": btext,
                        "button_labels": labels,
                        "dialog_text": text[:300],
                        "container_index": ci, "button_index": bi,
                        "matched_actions": matched}
                    break
        return first_approve if first_approve is not None else none

    async def _scan_dialogs(self, page: Page) -> tuple[dict, bool]:
        """One _DIALOGS_JS pass over the page + classification.
        Returns (decision, scanned): scanned is False when the
        page could not be evaluated at all — the decision is then
        "none", but the caller must not treat that as proof that
        no dialog is present. A readable page always classifies
        from its real facts."""
        try:
            facts = await page.evaluate(_DIALOGS_JS)
        except Exception:  # noqa: BLE001 - no evidence, no decision
            return self._classify_dialog(None), False
        if isinstance(facts, dict):
            facts = {**facts, "url": page.url}
            return self._classify_dialog(facts), True
        return self._classify_dialog(None), True

    async def _click_approval(self, page: Page, chat_id: str,
                              decision: dict) -> dict | None:
        """Click the button _classify_dialog picked (located by
        the data-gemini-approve-btn tag _DIALOGS_JS set), record
        the click in the approvals log + the per-chat pending
        list, and return the record. None when the click did not
        land (stale tag, vanished button) — nothing is recorded
        for a click that didn't happen."""
        tag = (f"{decision.get('container_index')}:"
               f"{decision.get('button_index')}")
        loc = page.locator(f'[data-gemini-approve-btn="{tag}"]')
        try:
            if await loc.count() == 0:
                return None
            self._assert_chat_identity(page, chat_id)
            await loc.first.click(timeout=3_000)
        except ChatUnverified:
            raise
        except Exception:  # noqa: BLE001 - a failed click is no click
            return None
        record = {"account": self.account_label,
                  "chat_id": chat_id,
                  "button_text": decision.get("button_text"),
                  "dialog_text": decision.get("dialog_text"),
                  "matched_actions":
                      decision.get("matched_actions") or [],
                  "at": time.time()}
        if self._approvals_log is not None:
            try:
                record = self._approvals_log.record(
                    self.account_label, chat_id,
                    decision.get("button_text") or "",
                    decision.get("dialog_text") or "",
                    matched_actions=decision.get("matched_actions"))
            except Exception:  # noqa: BLE001 - the click still counts
                pass
        self._auto_approved_pending.setdefault(chat_id, []) \
            .append(record)
        # Let the UI react before any rescan looks at it.
        await asyncio.sleep(0.5)
        return record

    async def _model_ok_for_approve(
            self, page: Page) -> tuple[bool, str | None]:
        """May the auto-approve pass click right now, model-wise?
        Returns (may_click, observed_label).

        Gemini UI bug (field report 2026-12-10): during a Neon
        generation the picker label sometimes flips to Hydrogen,
        and approving an execution dialog in that state locks
        the chat onto Hydrogen from the next turn. So before
        every auto click the closed picker's label must name
        self.auto_approve_model (default Neon; "" disables the
        guard):
          - label matches -> click.
          - label unreadable -> click: no evidence of a flip,
            and a chronically unreadable picker must not stall
            every approval (the pre-guard behaviour).
          - label names another model -> try switching back via
            set_model and re-read; click only when the label
            then matches. When the picker cannot be operated
            mid-dialog, defer: the caller surfaces the dialog
            as pending (reason "model_not_neon") and the
            watcher's next poll retries — the dialog waits,
            the chat is never downgraded.
        Never raises."""
        expected = self.auto_approve_model
        if not expected:
            return True, None
        try:
            label = await self._read_selected_model_text_once(page)
            if label is None or self._model_label_matches(
                    label, expected):
                return True, label
            await self.set_model(page, expected)
            label = await self._read_selected_model_text_once(page)
            if label is not None and self._model_label_matches(
                    label, expected):
                return True, label
            return False, label
        except Exception:  # noqa: BLE001 - no evidence, no block
            return True, None

    async def _auto_approve_pass(self, page: Page,
                                 chat_id: str) -> dict:
        """Scan the chat page for approval dialogs and act on the
        classification:
          - approve + AUTO_APPROVE on -> click (chained dialogs
            are followed, up to MAX_AUTO_CLICKS_PER_PASS per pass)
          - blocked, or approve with AUTO_APPROVE off -> nothing
            is clicked; the dialog is returned as pending_dialog
        Returns {"clicked": [records], "pending_dialog": dict |
        None}. Never raises."""
        clicked: list[dict] = []
        pending: dict | None = None
        scanned = False
        try:
            while True:
                self._assert_chat_identity(page, chat_id)
                decision, scanned = await self._scan_dialogs(page)
                self._assert_chat_identity(page, chat_id)
                kind = decision.get("decision")
                if kind == "approve" and self.auto_approve \
                        and len(clicked) < MAX_AUTO_CLICKS_PER_PASS:
                    may_click, model_label = \
                        await self._model_ok_for_approve(page)
                    if not may_click:
                        # Picker names another model (the Neon ->
                        # Hydrogen label flip) and could not be
                        # switched back: approving now would lock
                        # the chat onto that model. Defer to a
                        # later pass; surface why.
                        pending = {
                            "reason": "model_not_neon",
                            "model_label": model_label,
                            "dialog_text":
                                decision.get("dialog_text"),
                            "button_text":
                                decision.get("button_text"),
                            "button_labels":
                                decision.get("button_labels")
                                or []}
                        break
                    record = await self._click_approval(
                        page, chat_id, decision)
                    if record is None:
                        break  # stale tag; don't loop on it
                    clicked.append(record)
                    continue
                if kind == "blocked":
                    pending = {
                        "reason": decision.get("reason"),
                        "dialog_text": decision.get("dialog_text"),
                        "button_text": decision.get("button_text"),
                        "button_labels":
                            decision.get("button_labels") or []}
                elif kind == "approve":
                    pending = {
                        "reason": ("auto_approve_disabled"
                                   if not self.auto_approve
                                   else "auto_approve_pass_cap"),
                        "dialog_text": decision.get("dialog_text"),
                        "button_text": decision.get("button_text"),
                        "button_labels":
                            decision.get("button_labels") or []}
                break
        except ChatUnverified:
            raise
        except Exception:  # noqa: BLE001 - never break the caller
            pass
        self._assert_chat_identity(page, chat_id)
        self._note_pending_outcome(chat_id, pending, scanned)
        return {"clicked": clicked, "pending_dialog": pending}

    def _note_pending_outcome(self, chat_id: str,
                              pending: dict | None,
                              scanned: bool) -> None:
        """Record one auto-approve pass's outcome in the pending
        store (when one is attached): a surfaced dialog becomes
        (or refreshes) a pending entry for human review; a pass
        that actually read the page and found NO pending dialog
        marks the chat's open entries gone (resolved in the UI,
        dismissed, or the generation moved on). A pass whose
        scan failed proves nothing and records nothing. Page-
        level blocks carry no dialog text and are not recorded
        (observe() no-ops on them — a login wall is not an
        approvable dialog). Never raises: the store is a record,
        not a gate."""
        store = self._pending_store
        if store is None:
            return
        try:
            if pending is not None:
                store.observe(
                    self.account_label, chat_id,
                    pending.get("dialog_text") or "",
                    button_labels=pending.get("button_labels"),
                    reason=pending.get("reason"))
            elif scanned:
                store.mark_gone_for_chat(self.account_label,
                                         chat_id)
        except Exception:  # noqa: BLE001 - never break the caller
            pass

    async def _observe_approvals(self, page: Page,
                                 chat_id: str) -> dict:
        """Post-send observation for send_prompt: a few approval
        passes while the response gets going — Task-mode approval
        cards typically appear seconds into a generation, not at
        send time. Bounded (3 passes, ~1.2s apart, stops early
        when the page is no longer generating). Returns the
        {"auto_approved": [...], "pending_dialog": ...} fields
        for the send result; the clicks are ALSO queued for the
        next get_state drain."""
        clicked: list[dict] = []
        pending: dict | None = None
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(1.2)
            passed = await self._auto_approve_pass(page, chat_id)
            clicked.extend(passed["clicked"])
            if passed["pending_dialog"] is not None:
                pending = passed["pending_dialog"]
                break
            if not await self._is_generating(page):
                break
        out: dict = {}
        if clicked:
            out["auto_approved"] = clicked
        if pending is not None:
            out["pending_dialog"] = pending
        return out

    def _drain_auto_approved(self, chat_id: str) -> list[dict]:
        """Pop the auto-approval records queued for a chat (by
        send_prompt's observation and earlier get_state scans)
        since the previous drain."""
        return self._auto_approved_pending.pop(chat_id, [])

    # -- manual approval (human-in-the-loop) ---------------------------

    @staticmethod
    def _dialog_texts_match(recorded: str | None,
                            current: str | None) -> bool:
        """Does a live container's text correspond to a recorded
        pending entry's dialog_text? Both sides are whitespace-
        normalised. The recorded text was truncated at 300 chars,
        so equality, or the shorter side being a prefix of the
        longer (with a minimum length, so a stub of scaffolding
        can never "match" everything), counts as the same
        dialog. Pure — fixture-tested."""
        a = " ".join(str(recorded or "").split())
        b = " ".join(str(current or "").split())
        if not a or not b:
            return False
        if a == b:
            return True
        short, longer = (a, b) if len(a) <= len(b) else (b, a)
        return len(short) >= 40 and longer.startswith(short)

    @_crash_guarded
    async def approve_pending_dialog(self, chat_id: str,
                                     entry: dict) -> dict:
        """Manually approve ONE recorded pending dialog (the
        gemini_approve path): open the chat, rescan its dialogs,
        and click the approve button of the dialog matching the
        recorded entry — if it is still there and does not trip
        a HARD exclusion.

        The hard exclusions bind this path exactly as they bind
        the auto-approver: an auth page, a visible password/OTP
        input, or a matching dialog carrying payment / account-
        consent / destructive wording is refused with
        error_kind "hard_excluded" and NOTHING is clicked. A
        successful click is recorded in the approvals log with
        actor "manual" and the entry's id as approval_id.

        Returns a result dict (approved True/False + reason).
        Raises only when the chat cannot be opened or the page
        cannot be scanned at all — the caller maps that onto
        the error taxonomy and the entry stays pending."""
        page = await self._page_for(chat_id)
        try:
            facts = await page.evaluate(_DIALOGS_JS)
        except Exception as exc:  # noqa: BLE001 - reported, not hidden
            raise RuntimeError(
                f"dialog scan failed: {exc!r}") from exc
        if not isinstance(facts, dict):
            facts = {}
        facts = {**facts, "url": page.url}
        base = {"account": self.account_label, "chat_id": chat_id,
                "approval_id": entry.get("id")}
        url = str(facts.get("url") or "")
        if "accounts.google.com" in url or "ServiceLogin" in url \
                or "/signin" in url:
            return {**base, "approved": False,
                    "hard_excluded": True,
                    "error_kind": "hard_excluded",
                    "reason": "auth_page"}
        if facts.get("has_password_input") \
                or facts.get("has_otp_input"):
            return {**base, "approved": False,
                    "hard_excluded": True,
                    "error_kind": "hard_excluded",
                    "reason": "credential_input"}
        recorded = entry.get("dialog_text") or ""
        for ci, container in enumerate(facts.get("containers")
                                       or []):
            text = " ".join(
                str(container.get("text") or "").split())
            if not self._dialog_texts_match(recorded, text):
                continue
            hard = self._hard_exclusion_reason(text)
            if hard is not None:
                return {**base, "approved": False,
                        "hard_excluded": True,
                        "error_kind": "hard_excluded",
                        "reason": hard,
                        "dialog_text": text[:300]}
            for bi, button in enumerate(container.get("buttons")
                                        or []):
                if isinstance(button, dict) \
                        and button.get("disabled"):
                    continue
                btext = " ".join(
                    str(button.get("text") or "").split())
                if not btext or btext.casefold() not in \
                        _APPROVE_BUTTON_SET:
                    continue
                tag = f"{ci}:{bi}"
                loc = page.locator(
                    f'[data-gemini-approve-btn="{tag}"]')
                try:
                    if await loc.count() == 0:
                        return {**base, "approved": False,
                                "reason": "button_vanished",
                                "dialog_text": text[:300]}
                    self._assert_chat_identity(page, chat_id)
                    await loc.first.click(timeout=3_000)
                except ChatUnverified:
                    raise
                except Exception:  # noqa: BLE001 - no click happened
                    return {**base, "approved": False,
                            "reason": "click_failed",
                            "dialog_text": text[:300]}
                matched = self._match_actions(text)
                record = {"account": self.account_label,
                          "chat_id": chat_id,
                          "button_text": btext,
                          "dialog_text": text[:300],
                          "matched_actions": matched,
                          "actor": "manual",
                          "approval_id": entry.get("id"),
                          "at": time.time()}
                if self._approvals_log is not None:
                    try:
                        record = self._approvals_log.record(
                            self.account_label, chat_id, btext,
                            text[:300], matched_actions=matched,
                            actor="manual",
                            approval_id=entry.get("id"))
                    except Exception:  # noqa: BLE001
                        pass  # the click still counts
                # Let the UI react before the caller rescans.
                await asyncio.sleep(0.5)
                return {**base, "approved": True,
                        "button_text": btext,
                        "dialog_text": text[:300],
                        "matched_actions":
                            record.get("matched_actions") or [],
                        "actor": "manual",
                        "at": record.get("at")}
            return {**base, "approved": False,
                    "reason": "no_approve_button",
                    "dialog_text": text[:300]}
        return {**base, "approved": False,
                "reason": "dialog_gone"}

    @_crash_guarded
    async def stop(self, chat_id: str) -> dict:
        page = await self._page_for(chat_id)
        btn = page.locator(SEL_STOP_BUTTON)  # UNVERIFIED
        if await btn.count() == 0:
            return {"chat_id": chat_id, "stopped": False,
                    "note": "No stop button visible (not generating?)."}
        await btn.first.click()
        return {"chat_id": chat_id, "stopped": True}

    @_crash_guarded
    async def _first_visible_by_role(self, page: Page, role: str,
                                     labels, exact: bool = True):
        """First visible element with this role and any of these
        accessible names, or None. Short waits only — the caller
        decides what absence means."""
        for label in labels:
            loc = page.get_by_role(role, name=label, exact=exact)
            try:
                if await loc.count() and \
                        await loc.first.is_visible():
                    return loc.first
            except Exception:  # noqa: BLE001 - try next label
                continue
        return None

    async def _attachment_chip_seen(self, page: Page,
                                    filename: str) -> bool:
        """Did the composer take the file? The attached file
        shows as a chip carrying its name; poll briefly for it
        (upload of a large file can lag the chooser returning)."""
        stem = os.path.splitext(filename)[0]
        for _ in range(10):
            try:
                if await page.get_by_text(
                        stem, exact=False).count():
                    return True
            except Exception:  # noqa: BLE001 - keep polling
                pass
            await asyncio.sleep(0.5)
        return False

    async def upload_file(self, chat_id: str, path: str) -> dict:
        """Attach a local file to the chat's composer.

        Calibrated flow (2026-12-11): a file input may already
        be in the DOM (set it directly); otherwise click the
        composer's "+" (アップロードとツール / Upload and tools),
        then the menu's upload entry (menuitem
        ファイルをアップロード / Upload files on desktop, the
        ファイル / Files button in the narrow bottom sheet) under
        expect_file_chooser. The result says whether the
        attachment chip was actually seen — never a fake success."""
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        page = await self._page_for(chat_id)
        await self._require_login(page)
        name = os.path.basename(path)
        file_input = page.locator(SEL_FILE_INPUT)
        if await file_input.count() > 0:
            await file_input.first.set_input_files(path)
            return {"chat_id": chat_id, "uploaded": name,
                    "attached_verified":
                        await self._attachment_chip_seen(page, name)}
        attach = await self._first_visible_by_role(
            page, "button", ATTACH_BUTTON_LABELS)
        if attach is None:
            return {"chat_id": chat_id, "uploaded": None,
                    "warning": "No file input and no attach button "
                               "(アップロードとツール) found on "
                               "the composer."}
        await attach.click()
        entry = None
        for _ in range(10):  # menu/sheet animation
            entry = await self._first_visible_by_role(
                page, "menuitem", UPLOAD_MENU_LABELS, exact=False)
            if entry is None:
                entry = await self._first_visible_by_role(
                    page, "button", UPLOAD_SHEET_LABELS)
            if entry is not None:
                break
            await asyncio.sleep(0.3)
        if entry is None:
            try:
                await page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001 - best effort
                pass
            return {"chat_id": chat_id, "uploaded": None,
                    "warning": "Attach menu opened but no upload "
                               "entry (ファイルをアップロード / "
                               "ファイル) appeared."}
        async with page.expect_file_chooser() as fc_info:
            await entry.click()
        chooser = await fc_info.value
        await chooser.set_files(path)
        return {"chat_id": chat_id, "uploaded": name,
                "attached_verified":
                    await self._attachment_chip_seen(page, name)}

    @_crash_guarded
    async def screenshot(self, chat_id: str) -> bytes:
        page = await self._page_for(chat_id)
        return await page.screenshot(full_page=False)

    @_crash_guarded
    async def download_latest(self, chat_id: str,
                              dest_dir: str) -> dict:
        """Download the latest generated file, for real.

        Calibrated shapes (2026-12-11): a generated file shows
        as an embedded preview whose header has an エクスポート
        (Export) button — the download item is inside that menu
        — or as a file card whose only control is 開く (Open),
        which opens the preview. Some replies may also carry a
        direct download control. This tries, in order: the last
        Export button's menu, a direct download control, then
        opening the last file card and retrying Export. Returns
        {downloaded: True, filename, size, path}, or
        {downloaded: False, note} — the note names what was
        actually seen (including the Export menu's items when
        none of them downloads), never a fake success."""
        page = await self._page_for(chat_id)
        os.makedirs(dest_dir, exist_ok=True)

        async def save_via(click) -> dict:
            try:
                async with page.expect_download(
                        timeout=30_000) as dl_info:
                    await click()
                download = await dl_info.value
                failure = await download.failure()
                if failure is not None:
                    return {"downloaded": False,
                            "note": "download started but "
                                    f"failed: {failure}"}
                suggested = download.suggested_filename \
                    or "download.bin"
                name = os.path.basename(
                    suggested.replace("\\", "/")) \
                    or "download.bin"
                dest = os.path.join(dest_dir, name)
                await download.save_as(dest)
            except Exception as exc:  # noqa: BLE001 - reported
                if is_page_crash_error(exc):
                    # The note-return contract swallows the
                    # raise, so the crash guard cannot see it —
                    # invalidate explicitly, or the corpse stays
                    # "up".
                    await self._invalidate_after_crash(exc)
                return {"downloaded": False,
                        "note": "download control clicked but no "
                                f"download completed: {exc!r}"}
            return {"downloaded": True, "filename": name,
                    "size": os.path.getsize(dest), "path": dest}

        async def via_export() -> dict | None:
            """Last Export button -> its menu's download item.
            None when no Export button exists at all."""
            export = None
            for label in EXPORT_BUTTON_LABELS:
                loc = page.get_by_role("button", name=label,
                                       exact=True)
                try:
                    if await loc.count():
                        export = loc.last
                        break
                except Exception:  # noqa: BLE001 - next label
                    continue
            if export is None:
                return None
            await export.click()
            item = None
            for _ in range(10):  # menu animation
                for role in ("menuitem", "button", "link"):
                    item = await self._first_visible_by_role(
                        page, role, DOWNLOAD_LABELS, exact=False)
                    if item is not None:
                        break
                if item is not None:
                    break
                await asyncio.sleep(0.3)
            if item is None:
                seen = []
                try:
                    seen = await page.get_by_role(
                        "menuitem").all_inner_texts()
                except Exception:  # noqa: BLE001 - note only
                    pass
                try:
                    await page.keyboard.press("Escape")
                except Exception:  # noqa: BLE001 - best effort
                    pass
                return {"downloaded": False,
                        "note": "Export menu opened but no "
                                "download item in it; menu items "
                                f"seen: {seen!r}"}
            return await save_via(item.click)

        result = await via_export()
        if result is not None:
            return result

        direct = page.locator(
            'button[aria-label*="ダウンロード"], '
            'a[aria-label*="ダウンロード"], '
            'button[aria-label*="Download"], '
            'a[aria-label*="Download"]')
        if await direct.count() > 0:
            return await save_via(direct.last.click)

        # File-card form: 開く opens the preview, which carries
        # the Export button.
        cards = page.locator('button[aria-label$="を開く"]')
        if await cards.count() > 0:
            await cards.last.click()
            for _ in range(10):
                await asyncio.sleep(0.5)
                result = await via_export()
                if result is not None:
                    return result
            return {"downloaded": False,
                    "note": "opened the latest file card but no "
                            "Export button appeared in the "
                            "preview"}
        return {"downloaded": False,
                "note": "no Export button, download control, or "
                        "file card on this chat page (the latest "
                        "reply may offer nothing downloadable)"}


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

    Concurrent-browser cap (MAX_BROWSERS, default 2): profiles on
    disk are unlimited, but the 4 GiB / 125%-CPU container cannot
    run many Chromes at once — a third concurrent launch died live
    (2026-12-08) with "pthread_create: Resource temporarily
    unavailable" and then a 120 s launch timeout. Every driver the
    registry creates gets a launch guard (see
    GeminiDriver.launch_guard): before any launch — headless via a
    tool, or headed via login_start — _enforce_browser_cap closes
    least-recently-used IDLE browsers until there is room. A
    browser in login mode or with a generating chat is NEVER
    closed; if every other browser is busy the launch proceeds
    anyway with a warning in its result (no deadlock, no refusal).
    Closed accounts keep their profile on disk and relaunch lazily
    on next use.

    Idle reaper (BROWSER_IDLE_CLOSE_MINUTES, default 15):
    independently of the cap, close_idle_browsers() closes a
    running browser that has had NO operation for that long and
    is provably idle (the cap's is_idle proof, plus: no chat of
    the account in the watcher's watch set, never the login
    handover). The resident watcher drives it periodically; a
    reaped browser relaunches on next use, so idle accounts do
    not hold their ~200 pids between workflows.
    """

    def __init__(self, accounts_dir: str, legacy_profile_dir: str,
                 headless: bool = True,
                 browser_channel: str | None = None,
                 max_browsers: int | None = None,
                 idle_close_minutes: float | None = None,
                 approvals_log=None, pending_store=None) -> None:
        self.accounts_dir = accounts_dir
        self.legacy_profile_dir = legacy_profile_dir
        self.headless = headless
        self.browser_channel = browser_channel
        # Shared approvals log (approvals_log.ApprovalsLog or
        # None): handed to every created driver so auto-approval
        # clicks from any account land in the one audit file.
        self._approvals_log = approvals_log
        # Shared pending-approvals store (or None): handed to
        # every driver the same way, so pending dialogs from any
        # account land in the one human-review queue.
        self._pending_store = pending_store
        if max_browsers is None:
            max_browsers = parse_max_browsers(
                os.environ.get("MAX_BROWSERS"))
        self.max_browsers = max(1, int(max_browsers))
        # Idle-reaper threshold (BROWSER_IDLE_CLOSE_MINUTES,
        # default 15; 0 disables): how long a running browser
        # may go with NO operation before close_idle_browsers
        # may close it (it must also be provably idle — see that
        # method). Read from the env like the cap.
        if idle_close_minutes is None:
            idle_close_minutes = parse_browser_idle_close_minutes(
                os.environ.get("BROWSER_IDLE_CLOSE_MINUTES"))
        self.idle_close_minutes = float(idle_close_minutes)
        self._drivers: dict[str, GeminiDriver] = {}
        self._profile_dirs: dict[str, str] = {}
        self._login_account: str | None = None
        self._login_lock = asyncio.Lock()
        # ONE launch lock shared by every driver (installed in
        # get()): a driver's start() holds it across the cap
        # guard + its launch, serialising launches registry-wide
        # so concurrent requests cannot overshoot the cap.
        self._launch_lock = asyncio.Lock()
        # Last tool-call time per account label, for the cap's LRU
        # choice. Updated by get() (every account tool routes
        # through it) and by the cap guard for the launching
        # account. Pure reporting (snapshot/overview) does NOT
        # touch, so merely looking at the accounts never reshuffles
        # the eviction order.
        self._last_used: dict[str, float] = {}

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

    def touch(self, label: str | None = None) -> None:
        """Mark an account as used *now* (the LRU clock for the
        browser cap)."""
        self._last_used[sanitize_account_label(label)] = time.time()

    def get(self, label: str | None = None) -> GeminiDriver:
        """The driver for an account — created on first use, but its
        browser is NOT launched until an operation needs it. Every
        get() also touches the account's last-used time: account
        tools all route through here, so "last used" means "last
        tool call"."""
        label = sanitize_account_label(label)
        driver = self._drivers.get(label)
        if driver is None:
            driver = GeminiDriver(
                profile_dir=self.profile_dir_for(label),
                headless=self.headless,
                browser_channel=self.browser_channel,
                approvals_log=self._approvals_log,
                pending_store=self._pending_store)
            driver.account_label = label  # for logs/debugging
            driver.launch_guard = self._enforce_browser_cap
            driver.launch_lock = self._launch_lock
            self._drivers[label] = driver
        self.touch(label)
        return driver

    # -- concurrent-browser cap -----------------------------------------

    async def _lru_idle_candidate(self, labels: list[str],
                                  blocked: set[str]) -> str | None:
        """The least-recently-used label in `labels` whose browser
        is provably idle, or None. The account in login handover is
        never a candidate (on top of its driver's own login-mode
        flag, which is_idle already checks)."""
        for name in sorted(labels,
                           key=lambda n: self._last_used.get(n, 0.0)):
            if name in blocked or name == self._login_account:
                continue
            driver = self._drivers.get(name)
            if driver is None or not driver.is_running:
                continue
            if await driver.is_idle():
                return name
        return None

    async def _enforce_browser_cap(self,
                                   launching: GeminiDriver) -> dict | None:
        """Launch guard installed on every registry driver (see
        GeminiDriver.launch_guard): runs inside start() —
        under the registry launch lock — immediately before
        `launching`'s browser actually launches. Closes LRU idle
        browsers of OTHER accounts until the running count leaves
        room under the cap, and returns the launch report for the
        launching driver's result.

        STRICT cap: when every other running browser is busy
        (generating, holding a pending approval dialog, in login
        mode, or unverifiable — see GeminiDriver.is_idle), the
        guard raises BrowserCapacityReached and the launch does
        NOT proceed. The previous behaviour (launch anyway with a
        warning) is what let a third Chrome into a full container
        and produced the pthread_create thread-exhaustion crashes;
        a clean refusal the caller can retry later is strictly
        better than a crashed launch."""
        label = launching.account_label
        if label is not None:
            self.touch(label)
        others = [name for name in self.running_labels()
                  if name != label]
        closed: list[str] = []
        blocked: set[str] = set()
        while len(others) - len(closed) >= self.max_browsers:
            candidate = await self._lru_idle_candidate(others, blocked)
            if candidate is None:
                raise BrowserCapacityReached(
                    f"browser cap MAX_BROWSERS={self.max_browsers} "
                    f"reached: {len(others) - len(closed)} other "
                    "browser(s) running and none is evictable "
                    "(every one is generating, holding a pending "
                    "approval dialog, in login mode, or "
                    f"unverifiable); refusing to launch {label!r}")
            print(f"[browser-cap] closing idle browser "
                  f"{candidate!r} (least recently used) to make "
                  f"room for {label!r}", flush=True)
            try:
                await self._drivers[candidate].close()
            except Exception as exc:  # noqa: BLE001
                print(f"[browser-cap] closing {candidate!r} failed: "
                      f"{exc!r}; treating it as busy", flush=True)
                blocked.add(candidate)
                continue
            closed.append(candidate)
        if not closed:
            return None
        return {"closed_idle_browsers": closed}

    # -- idle reaper ---------------------------------------------------

    async def close_idle_browsers(self, *, now: float | None = None,
                                  watched_labels=()) -> list[str]:
        """Close every running browser that has been untouched
        for idle_close_minutes AND is provably idle — the idle
        reaper. Driven periodically by the resident watcher
        (watcher.py's idle_close_hook), which supplies
        `watched_labels`: the accounts with a chat in its watch
        set.

        A browser is closed only when ALL of these hold:
          - it is running and not in login-handover mode (and
            its account is not the registry's handover account);
          - its account has NO chat in the watch set (a watched
            chat is being polled to completion; its browser is
            the watcher's instrument and stays);
          - the driver's last-activity clock (operations +
            launches — see GeminiDriver.note_activity) is at
            least idle_close_minutes old. No recorded activity
            counts as unproven and blocks the close;
          - GeminiDriver.is_idle() proves it: no chat generating
            (parent or sub-agent), no pending approval dialog,
            the operation lock free, and every check verifiable
            — anything unknown reads BUSY and blocks the close.

        A closed browser relaunches lazily on its account's next
        operation (the profile persists on disk), so a reaped
        account costs one cold launch, never its login. Returns
        the labels closed, in label order; each close is logged
        as "[idle-close] account=<label> after N min". Disabled
        (a no-op returning []) when idle_close_minutes <= 0."""
        if self.idle_close_minutes <= 0:
            return []
        if now is None:
            now = time.time()
        threshold = self.idle_close_minutes * 60.0
        watched = set(watched_labels)
        closed: list[str] = []
        for label in sorted(self._drivers):
            if label in watched or label == self._login_account:
                continue
            driver = self._drivers[label]
            if not driver.is_running or driver.in_login_mode:
                continue
            last = driver.last_activity
            if last is None or now - last < threshold:
                continue
            try:
                if not await driver.is_idle():
                    continue
            except Exception:  # noqa: BLE001 - unverifiable = busy
                continue
            try:
                await driver.close()
            except Exception as exc:  # noqa: BLE001
                print(f"[idle-close] closing {label!r} failed: "
                      f"{exc!r}", flush=True)
                continue
            print(f"[idle-close] account={label} after "
                  f"{(now - last) / 60.0:.0f} min", flush=True)
            closed.append(label)
        return closed

    # -- zombie / orphan Chrome sweep --------------------------------

    @property
    def zombies_swept_total(self) -> int:
        """Cumulative orphaned Chrome processes killed by every
        created driver's sweeps since this server started
        (surfaced by browser_status)."""
        return sum(driver.zombies_swept_total
                   for driver in self._drivers.values())

    async def sweep_orphan_chromes(self) -> dict:
        """Sweep EVERY known account profile for orphaned Chrome
        processes (see GeminiDriver.sweep_zombie_chromes): a
        profile is swept only when its driver is not running, not
        in login handover, and not mid-launch — a live browser's
        processes are never touched. Drivers are created (never
        launched) for accounts not seen yet this run so their
        on-disk profiles are covered too. Returns
        {"killed": {account: n}, "total": n,
        "zombies_swept_total": cumulative}."""
        killed: dict[str, int] = {}
        for label in self.known_labels():
            driver = self._drivers.get(label)
            if driver is None:
                driver = self.get(label)
            if driver.is_running or driver.in_login_mode \
                    or driver.launch_in_progress:
                continue
            report = await driver.sweep_zombie_chromes()
            if report["killed"]:
                killed[label] = report["killed"]
        return {"killed": killed,
                "total": sum(killed.values()),
                "zombies_swept_total": self.zombies_swept_total}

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
            driver = self.get(label)
            result = await driver.login_start()
            self._login_account = label
            # Surface any browsers the cap closed to make room for
            # the headed launch (see _enforce_browser_cap).
            launch_report = driver.consume_launch_report()
            if launch_report:
                if launch_report.get("closed_idle_browsers"):
                    result["closed_idle_browsers"] = \
                        launch_report["closed_idle_browsers"]
                if launch_report.get("browser_cap_warning"):
                    result["browser_cap_warning"] = \
                        launch_report["browser_cap_warning"]
            # Resource contention is a real failure factor here
            # (a headed launch timed out at 180s while two other
            # accounts' browsers were up): surface how many OTHER
            # accounts' browsers are still running, so the caller
            # can see the remaining contention instead of guessing.
            # The browser cap will already have closed the idle
            # ones (see closed_idle_browsers above); browsers still
            # up here are busy ones, which are never closed.
            others = [name for name in self.running_labels()
                      if name != label]
            result["other_browsers_up"] = len(others)
            if others:
                result["contention_warning"] = (
                    f"{len(others)} other account browser(s) are "
                    f"running ({', '.join(sorted(others))}); the "
                    "container has ~4 GiB RAM, so a headed launch "
                    "under contention can be slow.")
                print(f"[login-start] account {label!r} entering "
                      f"login mode with {len(others)} other "
                      f"browser(s) up: {sorted(others)}", flush=True)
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
            driver = self.get(label)
            result = await driver.login_done()
            self._login_account = None
            # login_done relaunches the headless browser — surface
            # any browsers the cap closed to make room for it.
            launch_report = driver.consume_launch_report()
            if launch_report:
                if launch_report.get("closed_idle_browsers"):
                    result["closed_idle_browsers"] = \
                        launch_report["closed_idle_browsers"]
                if launch_report.get("browser_cap_warning"):
                    result["browser_cap_warning"] = \
                        launch_report["browser_cap_warning"]
            return {"account": label, **result}
