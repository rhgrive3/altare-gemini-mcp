# altare-gemini-mcp

An MCP server that remotely operates the **Gemini web app**
(gemini.google.com) through a persistent headless Chromium, hosted on the
**Altare Always Free** tier. Built so an MCP client (ChatGPT / Claude /
generic) can drive Gemini — including Task mode and the "Neon" model — from
chat.

Status: **skeleton**. The MCP plumbing and driver structure are in place;
most Gemini DOM selectors are marked `UNVERIFIED` in `gemini_driver.py` and
must be confirmed against the live page before anything is relied on. One
exception: the model picker's selection label (`picker-primary-text`) was
calibrated against the live signed-in UI on 2026-12-08 (see below).
Research notes (Altare facts, limits, sources): see `research.md`.

## Architecture

```
MCP client ──HTTPS──▶ Altare Docker App  https://<app>.go.altare.global/mcp
                        │  FastMCP (Streamable HTTP, bearer auth)
                        │  server.py  ── tools ──▶  gemini_driver.py
                        │                              │ Playwright
                        │              one persistent Chromium per account
                        │              default: /data/profile (legacy dir)
                        │              <label>: /data/profiles/<label>
                        └────────────  /data = Altare data folder
                                       (survives redeploys)
```

- One Altare **Docker App** (chosen over a Sandbox: the app's port + HTTPS
  address are included, while a Sandbox extra port costs bolts — and this
  project must consume **zero bolts**).
- One Chromium per Google account, one persistent context per account,
  one `Page` per Gemini chat. A single global lock per account
  serialises sends so parallel tool calls can't fight over the UI.
  Accounts are operated through a driver registry (see
  "Multiple Google accounts" below); browsers launch lazily, only on
  first use of their account.
- Altare apps stay online 24/7 with no idle sleep, so no keep-alive tricks.

## Files

| File | Role |
| --- | --- |
| `server.py` | FastMCP server, bearer auth, tool definitions, token-gated noVNC HTTP/WebSocket layer |
| `gemini_driver.py` | Playwright automation of gemini.google.com; all selectors centralised at the top, with calibration status noted per selector; Xvnc (TigerVNC) login-mode management |
| `jobs_ledger.py` | On-disk jobs ledger (`/data/jobs.json`): per-account send/state history with atomic-ish writes and corruption tolerance |
| `approvals_log.py` | On-disk approvals log (`/data/approvals.json`): every approved dialog — auto (actor `auto`) and manual via `gemini_approve` (actor `manual`, with the approval id) — same write/corruption rules as the jobs ledger |
| `pending_approvals.py` | On-disk pending-approvals store (`/data/pending_approvals.json`): dialogs the auto-approver surfaced but did NOT click, queued for human review via `gemini_get_pending_approvals` / `gemini_approve` |
| `disk_tools.py` | Data-folder disk tooling: read-only usage attribution (per top-level entry, per profile), the whitelist-only Chrome cache cleanup behind `server_disk_usage` / `server_cleanup_caches`, and the cgroup PID/memory reader behind `gemini_health`'s `resources` |
| `watcher.py` | Resident chat watcher: background poll loop + persisted watch set (`/data/watch.json`) behind `gemini_get_watch` — see "Resident watcher" below |
| `supervision.py` | Pure supervision logic (no browser imports): the error taxonomy, `task_state` computation, snapshot diffing for `gemini_wait_event` / `gemini_get_delta`, delta cursors, send fingerprints — see "Supervision" below |
| `session_activity.py` | MCP client-session activity tracker (activity-based session-end detection for the watcher's zombie sweep — FastMCP exposes no per-session close callback) |
| `warp.py` | Optional WARP egress (off unless `WARP_ENABLED=1`): supervises the bundled `usque` tunnel (SOCKS5 on `127.0.0.1:11080`, account registered at runtime into `/data/warp`) and resolves the per-launch proxy decision behind a probe gate — see "WARP egress" below |
| `Dockerfile` | Playwright Python base image + TigerVNC Xvnc; copies the vendored noVNC client from `novnc/` |
| `research.md` | Altare / FastMCP / ChatGPT-connector research with sources |

## Tools

Every tool below takes an optional `account` label (default
`"default"`) selecting which Google account it operates on — see
"Multiple Google accounts".

`gemini_send_prompt(chat_id|"new", text, task_mode, model="Neon", strict_model, account)`,
`gemini_get_state(chat_id, account)`, `gemini_new_chat(account)`,
`gemini_list_chats(account)`, `gemini_switch_chat(chat_id, account)`,
`gemini_set_task_mode(chat_id?, account)`,
`gemini_upload_file(chat_id, path?, content_base64?, filename?, account)`,
`gemini_download_latest(chat_id, account)`,
`gemini_screenshot(chat_id, account)`, `gemini_stop(chat_id, account)`,
`browser_status()`, `accounts_overview()`, `browser_recover(account)`,
`browser_screenshot(account)`, `browser_page_info(account)`,
`browser_probe(selector|text, chat_id, account)`,
`browser_login_start(account)`, `browser_login_done(account)`,
`gemini_get_jobs(account?)`, `gemini_get_history(account, chat_id)`,
`gemini_health(account)`, `gemini_retry(account, chat_id?)`,
`gemini_get_models(account)`, `gemini_get_limits(account)`,
`gemini_batch_send(items)`, `gemini_wait_any(targets, timeout_seconds)`,
`gemini_batch_get_state(targets)`, `gemini_get_agents(account, chat_id)`,
`gemini_get_approvals(account?, chat_id?)`,
`gemini_get_pending_approvals(account?, chat_id?)`,
`gemini_approve(approval_id)`, `gemini_get_watch()`,
`server_disk_usage()`, `server_cleanup_caches()`,
`gemini_batch_status(targets)`, `gemini_wait_event(targets, events?, timeout_seconds)`,
`gemini_get_delta(account, chat_id)`, `gemini_get_model(account, chat_id?)`
(38 tools).

On an existing chat, `gemini_get_state` (and `gemini_switch_chat`)
waits for the conversation to finish rendering before reporting —
if the first reply extraction comes back empty it retries for up
to ~12s, so a just-opened chat no longer reads as a false
"finished, 0 replies". `gemini_list_chats` likewise waits out the
sidebar render and reads the conversation links (`/app/<id>`
anchors) document-wide, instead of scraping a `nav` locator once.
It is also cold-start safe: a down browser is launched first and
a blank (`about:blank`) page is navigated to the app before
extracting.

`browser_status()` keeps its historical shape — the top-level fields
describe the **default** account — and adds an `accounts` map with a
status snapshot per known account, plus `zombies_swept_total`: the
cumulative count of orphaned Chrome processes the zombie sweep has
killed since the server started (see "Zombie Chrome processes &
launch retries"). Every account entry also carries `pages` — every
open tab of that account's context as `{url, region_wall}` — and
the top level carries a `server` block `{pid, headless,
tool_count}` (see "Region-restriction wall & fallback page
selection" for why: two clients can verify they see the same
server and the same browsers). `accounts_overview()` is the
cross-account dashboard: one call returns, for every known account,
`{account, browser, logged_in, open_chats: [{chat_id, state}]}` so a
client can see which accounts are logged in and which chats have
finished generating (replies waiting). It is read-only: accounts
whose browser is down are reported from disk state only, and no
browser is launched to build it.

### Jobs ledger, health, retry

Every `gemini_send_prompt` (and every batch item) is recorded in a
jobs ledger at `JOBS_FILE` (default `/data/jobs.json`, inside the
data folder so it survives redeploys): `{account, chat_id, prompt
(truncated to 500 chars), task_mode, model, state, latest_reply
(truncated to 2000), created_at, updated_at, events}`; `get_state`
observations update it too. Writes are temp-file + rename and a
corrupt file degrades to an empty ledger, never a crash.
`gemini_get_jobs(account?)` lists jobs from disk (works with all
browsers down); `gemini_get_history(account, chat_id)` returns one
chat's record. `gemini_health(account)` classifies a live account
without launching anything: `ok / logged_out / browser_down /
browser_crash / region_restricted / generating / usage_limit /
disk_full / unknown`
(usage-limit banners are matched from the page's own text, EN + JP;
`region_restricted` is Gemini's region wall — the page is up but
Google refuses service for the server's egress region, and
`logged_in` stays null there because the wall proves nothing
about login;
`disk_full` is the server-level class — the data filesystem at
≥ 95% used — and overrides only the soft `ok`/`generating`/
`unknown` classes). The result also carries `error_kind` from the
shared error taxonomy (see "Supervision"), and `resources`: the
container's cgroup readings `{pids_current, pids_max,
memory_current_bytes, memory_max_bytes, pids_used_pct}` (cgroup v2,
with v1 fallbacks; missing files read as `null`, an unlimited limit
reads as the string `"max"`) — so whether a launch failure is a
PID-budget problem (zombie Chrome processes piling up against
`pids.max`) or a memory problem is answerable from data, whatever
the health classification. The health result (like
`browser_status` and the per-account snapshots) also carries
`last_crash` — `{reason, at, detail}` for the account's most
recent page/renderer crash, or `null` — see "Page/renderer
crash self-healing" below: an account whose page crashed is
invalidated on the spot and reports `browser_crash` / down,
never "up", until a relaunch succeeds.
`gemini_retry(account, chat_id?)` re-sends the last failed send
for a chat — but first checks the chat's visible user messages:
if the prompt already appears there, it does NOT resend
(double-send prevention) and returns the current state instead.
Caveat: the ledger truncates prompts at 500 chars, so a retried
prompt longer than that is resent in its recorded (truncated)
form, flagged via `prompt_may_be_truncated`.

### Resident watcher

A background task inside the server (started/stopped with the app
lifespan; `watcher.py`) mechanically watches chats to completion,
so completion no longer depends on a client polling
`gemini_get_state`. A chat enters the watch set whenever
`gemini_send_prompt` or `gemini_get_state` observes it generating,
and leaves when a poll shows it finished. Every ~20s (staggered
per chat) the watcher polls each watched chat with the same state
pass `gemini_get_state` runs — driver `get_state`, auto-approve
pass included — and records the outcome in the jobs ledger, so a
finished generation (and any approval clicked on the way) is on
record even if no client ever asks again. The set persists at
`WATCH_FILE` (default `/data/watch.json`), so a restart/redeploy
resumes watching the same chats; a chat whose polls fail 10 times
in a row is dropped and the drop is logged. Capacity and launch
failures are NOT failures for this bound: a poll that cannot run
because the strict browser cap refused the relaunch
(`browser_capacity_reached`), the browser crashed, or the launch
hit `pthread_create` thread exhaustion is a skip — the chat waits
for a better tick and is never dropped for container-full reasons.
A poll that reads Gemini's region wall (`region_restricted`) is
likewise a skip: the wall is an egress-region condition, not a
property of the chat. Polls take the
driver's operation lock non-blockingly — a chat whose account is
mid-send or mid-login-handover is skipped that tick, never raced —
and a down browser is relaunched through the driver's normal
start path, so the `MAX_BROWSERS` cap applies unchanged (strictly:
a watcher relaunch can be refused by the cap, and per the rule
above that costs the chat nothing). The
watcher never sends prompts and never clicks anything beyond the
auto-approve path inside the state pass. `gemini_get_watch()`
reports `{enabled, running, poll_interval_seconds, chats}`.
Set `WATCHER=0` to disable it entirely. On startup the watcher
also **adopts** any chat whose latest jobs-ledger state is
`generating` into the watch set, so a generation in flight across
a restart/redeploy is watched to completion even when the
persisted watch file never recorded it. Honest note: beyond that
adoption, it only watches chats the server has seen
send/generate — a chat created entirely outside this server is
not watched until some tool call observes it generating here.

### Auto-approval of in-app prompts

While a chat generates, Gemini — Task mode especially — can stop
and ask for approval (run this command? use this tool?) with an
inline card or modal. With `AUTO_APPROVE` on (the default), the
driver clicks such approvals itself: `gemini_get_state` scans the
chat page on every call, `gemini_send_prompt` watches briefly
right after sending, and the `gemini_wait_any` /
`gemini_batch_get_state` polls inherit the behaviour through
`get_state`.

The scope is strict. A click happens only when **all** of these
hold: the button sits inside a visible confirmation container
(dialog / modal / approval card); the container's text reads like
a permission/confirmation request; and the button's text exactly
matches an approve label (許可する / 許可 / Allow / Approve /
続行する / Continue / はい / Yes / 実行 / Run). Hard exclusions
are **never** clicked and are surfaced as `pending_dialog` in the
`get_state` result instead: auth pages (`accounts.google.com`),
any page showing a password or one-time-code input,
payment/purchase wording, Google-account consent wording, and
destructive wording (削除 / delete account / …). When in doubt,
nothing is clicked.

On top of that sits an **action whitelist**: when a dialog
describes a specific action — measured by what remains of its
text after permission-ask scaffolding is stripped ("メールを
送信しますか" leaves content; "許可しますか？" leaves nothing) —
the described action must name a whitelisted action word
（マージ, テスト, プッシュ, 同期, レビュー, 返信, 解決, 確認,
分析, 取得, 読む/読み取り, 検索, 表示, 一覧, 実行, ビルド,
コンパイル, 作成, 生成, 編集, 更新, コミット, ブランチ,
チェックアウト, クローン, フェッチ, プル; merge, test, push,
sync, review, reply, resolve, confirm, PR, CI, analyze, get,
fetch, read, search, list, view, run, build, compile, create,
edit, update, commit, branch, checkout, clone, pull — English
matched on word boundaries, so "test" does not fire inside
"latest"). A specific action with no whitelist hit is **not**
clicked; it surfaces as `pending_dialog` with reason
`action_not_whitelisted`. Generic asks need no action word.
送信 / send is conditional: it counts only when the same dialog
also mentions チャット / 指示 / プロンプト (chat / instruction /
prompt) — sending a prompt is fine, sending mail is not.
Matched words are recorded in each approvals-log entry as
`matched_actions` (e.g. `["push", "実行"]`, `["送信+プロンプト"]`).

Every click is recorded twice: in the tool result
(`auto_approved` in `gemini_get_state` / `gemini_send_prompt`)
and in the approvals log at `APPROVALS_FILE` (default
`/data/approvals.json`), readable any time via
`gemini_get_approvals(account?, chat_id?)` — the audit trail of
what was approved on your behalf. Set `AUTO_APPROVE=0` to disable
clicking entirely; detection still runs and dialogs still
surface as `pending_dialog` (with reason
`auto_approve_disabled`). The dialog container selectors are
first-cut and uncalibrated against a live approval card; the
classification rules above are the real gate.

**Manual approval (human in the loop).** A dialog the
auto-approver surfaces but does NOT click is not lost: every
state pass (`gemini_get_state`, watcher polls, send observation)
records it in the pending-approvals store at `PENDING_FILE`
(default `/data/pending_approvals.json`) — `{id, account,
chat_id, dialog_text (≤300 chars), button_labels, reason,
first_seen, last_seen, status}` — where the id is a stable hash
of account + chat + dialog text, so re-observing the same dialog
refreshes `last_seen` instead of duplicating it. When a later
pass on that chat finds no pending dialog, the chat's open
entries are marked `gone` (approved in the UI, dismissed, or the
generation moved on). `gemini_get_pending_approvals(account?,
chat_id?)` lists the currently pending entries (with `age_seconds`)
straight from the store — no browser is launched; presence is as
of each entry's `last_seen`. `gemini_approve(approval_id)` is the
human's click: it opens that chat on that account, re-scans, and
— only if a dialog matching the recorded one is still present —
clicks its approve button, logs the click in the same approvals
log with `actor: "manual"` (auto clicks carry `actor: "auto"`)
and the approval id, and marks the entry approved. The HARD
exclusions bind manual approval too: on an auth page, with a
password/OTP field present, or for payment / account-consent /
destructive dialogs, `gemini_approve` clicks nothing and returns
`error_kind: "hard_excluded"` with the reason. If the dialog is
no longer there it returns `{approved: false, reason:
"dialog_gone"}` and marks the entry gone; if the chat cannot be
opened, the taxonomy `error_kind` is returned and the entry stays
pending for a later attempt.

### File transfer

`gemini_upload_file` accepts either a server-side `path` under
`UPLOAD_DIR` or inline `content_base64` + `filename` — the content
is decoded (strict base64), size-capped at **10 MiB**, and written
into `UPLOAD_DIR` under its basename only (path traversal is
jailed) before being attached to the chat.
`gemini_download_latest` clicks the latest reply's download
control, saves the file into `UPLOAD_DIR`, and returns it inline
as base64 up to **5 MiB**; larger files return metadata + the
saved path with `content_base64: null`.

### Disk usage & cache cleanup

The data folder is capped at 15 GiB and read **14.26 GiB used**
on 2026-12-08 — almost all of it Chrome profile caches across
the accounts (the profiles themselves, uploads and the JSON
ledgers are small). Two tools manage it, both pure disk
operations that never launch a browser:

- `server_disk_usage()` — the see-it report: filesystem totals
  for the data folder, bytes per top-level entry, and per
  account profile a top-10 breakdown by subdir name, so what
  eats the disk is visible before anything is deleted.
- `server_cleanup_caches()` — the reclaim-it counterpart: for
  every profile whose browser is **down**, it deletes ONLY a
  fixed whitelist of cache locations (`Cache`, `Code Cache`,
  `GPUCache`, `ShaderCache`, `GrShaderCache`, `DawnCache`,
  `blob_storage`, `Service Worker/CacheStorage`,
  `Crashpad/reports`, stale `BrowserMetrics*.tmp` — at the
  profile root and under `Default/`) and returns the freed
  bytes per profile. Login state is never on the list
  (`Cookies`, `Login Data`, `Local Storage`, `IndexedDB`,
  `Preferences`, …), so cleanup logs nobody out. Profiles
  whose browser is running are skipped and reported — files
  are never pulled from under a live Chrome — and every
  target is resolved and refused if it would escape its
  profile dir (e.g. a cache name symlinked outside).

Prevention: every Chrome launch (headless and headed alike)
now passes `--disk-cache-size=67108864` and
`--media-cache-size=67108864`, capping each profile's disk and
media caches at 64 MiB so the growth that filled the disk
cannot recur at the same rate. The data dir the tools resolve
is `DATA_DIR` when set, else the common parent of
`PROFILE_DIR` / `ACCOUNTS_DIR` (`/data`).

Core dumps: server startup sets `RLIMIT_CORE` to 0 — Chrome
inherits the limit, so crashes write no `core.*` files — and
sweeps any pre-existing `core.*` dumps from the container home
at boot (the 16.79 GiB over-limit reading later on 2026-12-08
was 43 Chrome core dumps in the home dir, deleted by hand;
they cannot regrow now).

### Zombie Chrome processes & launch retries

A crashed or timed-out Chrome launch can leave its processes
behind — a defunct main process, orphaned renderers — still
counting against the container's thread/PID budget. Enough of
them and every later launch dies with `pthread_create: Resource
temporarily unavailable` (SIGTRAP), the failure that took the
fleet down repeatedly on 2026-12-08. The zombie sweep reclaims
them: a Chrome process whose `--user-data-dir` is exactly one of
this server's profile dirs while that account's driver has **no
live browser** is an orphan by construction (the profiles are
exclusively ours) and is terminated (SIGTERM, grace, SIGKILL —
the login handover's sweep pattern, generalised); the profile's
stale singleton locks are dropped once no live Chrome remains.
A running browser's processes, a mid-launch browser's, and the
login-handover browser's are **never** touched — when in doubt,
nothing is killed. Each sweep that kills logs one line
(`[zombie-sweep] killed N process(es) for <account>`), and
`browser_status` reports the cumulative `zombies_swept_total`.
The sweep runs:

- inside `start()`, before a launch, when the previous launch
  for that profile crashed or failed;
- inside the launch retry below, before every retry;
- periodically from the resident watcher (every 15 ticks);
- when the **last MCP client session ends**. FastMCP's
  streamable-HTTP stack exposes no per-session close callback,
  so this trigger is activity-based (see `session_activity.py`):
  the auth middleware observes `mcp-session-id` headers
  (initialize registers a session, DELETE ends one, 600 s of
  inactivity expires one) and the watcher sweeps when the active
  count drops to zero. It is an honest equivalent, not a real
  hook — and it only ever kills orphans, so the watcher keeps
  watching its chats after clients disconnect.

Launch retries: a launch that fails with the thread-exhaustion
signature (`pthread_create` / `Resource temporarily
unavailable` in the error text) is retried with exponential
backoff — sweep, wait 5 s → 15 s → 45 s, up to 3 retries — and a
launch that succeeds after a retry is flagged
`launch_retried: true` in the launching call's result. The
strict cap's `browser_capacity_reached` refusal and all other
launch errors are NOT retried: they are clean answers, not
transient resource pressure.

### Page/renderer crash self-healing

A Chrome **renderer** can die while the browser process stays
alive — under this container's PID pressure it is a when, not an
if (live incident 2026-12-08, account hataritu70: every call
failed with `TargetClosedError` / `Locator.count: Page crashed`
while `browser_status` kept reporting the account "up" with its
chats registered; only a manual `browser_recover` cured it). The
driver now heals itself:

- **Detection.** Any driver operation that raises a page-crash
  signature — Playwright's `TargetClosedError`, or error text
  containing `Page crashed`, `Target closed`, `Session closed`,
  or `... has been closed` — marks the driver crashed. So do the
  `page.on("crash")` event and a context `close` that the driver
  did not initiate (wired on every page/context at launch). The
  transient "Execution context was destroyed" navigation race is
  deliberately NOT a crash signature.
- **Invalidation.** A crashed driver tears the corpse down
  best-effort (context/Playwright close errors are swallowed —
  invalidation never raises), drops its chat registrations, and
  records the crash as `last_crash` (`{reason, at, detail}`),
  surfaced by `browser_status`, per-account snapshots, and
  `gemini_health`. It also flags its next launch to run the
  zombie sweep first, since a crashed renderer can leave the
  browser process holding PIDs. From the invalidation on, the
  account reports **down** (health: `browser_crash`) — never
  "up" — until a relaunch succeeds.
- **Relaunch.** The *next* call for the account launches fresh
  through the normal `start()` path — registry launch lock,
  strict browser cap, backoff, and zombie sweep all apply
  unchanged. Because the crashed driver closed first, its own
  relaunch never counts as an extra browser toward the cap.
- **The hitting call still fails.** The operation that trips
  over the crash returns `error_kind: "browser_crash"` as
  before; it is never silently re-executed (a send is not
  re-posted on a guess — the send idempotency guard and
  `gemini_retry` own that decision). Healing is lazy by design:
  invalidation is immediate, relaunch happens on the next call.
- **Watcher composition.** A watcher poll whose state pass hits
  a crashed page invalidates the driver inside the pass; the
  poll classifies as a `browser_crash` skip (the chat stays
  watched, no failure is counted toward the drop bound), and
  the next tick's pass relaunches and resumes polling.
- **Login handover exception.** During the noVNC handover a
  crash is recorded (`last_crash`) but nothing is torn down —
  the headed browser belongs to the user's session, and the
  handover's own lifecycle (with its sweep-and-retry) owns it.

### Region-restriction wall & fallback page selection

Gemini sometimes answers the app URL itself with a **region
wall** — 「現在のところ、お住まいの国では Gemini をご利用いただけません」
/ "Gemini isn't available in your country" — when Google judges
the server's egress region unsupported (live incident
2026-12-08). The wall poisoned reads twice over: the driver's
fallback page picker took `ctx.pages[0]` unconditionally, so a
stale wall tab hid a healthy Gemini tab from every fallback
read (two MCP clients looking at the same server disagreed —
they were reading different tabs), and the wall itself
classified as `unknown`, indistinguishable from a rendering
race. Now:

- **Fallback page selection** (`_any_page`, behind health /
  status / page_info / login detection): (a) a page registered
  to an open chat session; (b) a Gemini page that is NOT
  showing the wall — unregistered wall tabs passed on the way
  are closed (stale tabs are pure PID cost under
  `pids.max` 512); (c) when the wall is all there is, the wall
  page itself, so callers can classify it; (d) the first
  remaining page. A chat-registered page is never closed, and
  during the login handover nothing is probed or closed.
- **Detection** is conservative: the JP wall sentence's
  phrases (「お住まいの国では」 + 「ご利用いただけません」) plus a
  "Gemini" mention, or an EN country-availability phrase plus
  a "Gemini" mention — a chat merely discussing countries
  matches neither.
- **Its own class everywhere**: health `region_restricted`
  and `error_kind: "region_restricted"` (the result also
  carries the `region_restricted` fact). On a wall,
  `logged_in` stays `null` — the wall proves nothing about
  login — login detection never reports a wall as a logout,
  the auto-approve scan never treats it as a dialog, and
  `_require_login` raises `RegionRestricted` (classified
  `region_restricted`, not `login_required`). A watcher poll
  that reads the wall is a **skip** (`skipped_region_restricted`):
  no failure counted, the chat stays watched.
- **Session-comparison diagnostics**: `browser_status` now
  carries, per account, `pages`: every open tab of that
  account's context as `{url, region_wall}`, and a top-level
  `server` block `{pid, headless, tool_count}` — two MCP
  clients can verify they are connected to the same server
  process and looking at the same browsers, tab for tab.

### WARP egress (optional, off by default)

The wall above is an **egress** problem: the browsers are fine,
but Google judges the server node's IP as an unsupported
region — and on 2026-12-09 the flapping worsened until most
accounts walled most of the time. `warp.py` tests the obvious
countermeasure: route Chrome's traffic through **Cloudflare
WARP** so it leaves from a different egress.

- **Opt-in only**: `WARP_ENABLED=1` (or `true`). Unset, nothing
  changes — no subprocess, no probe, no proxy.
- **Client**: `usque` (unofficial WARP client, MASQUE
  protocol) is baked into the image at build time — version
  and sha256 pinned in the Dockerfile — and exposes the tunnel
  as a SOCKS5 proxy on `127.0.0.1:11080`. A supervisor in
  `warp.py` keeps it running; if the post-start probe shows
  the default QUIC (UDP) transport never connected, the
  restart flips to `--http2` (MASQUE over TCP+TLS).
- **Account**: a free WARP account is registered **at
  runtime**, on first use, into `/data/warp/config.json`
  (`WARP_DIR` overrides the directory) — the data folder, so
  it survives redeploys. No account is baked into the image
  or committed to the repo.
- **Readiness gate / fallback-to-direct**: a launch only gets
  `proxy = socks5://127.0.0.1:11080` after a probe **through
  the tunnel** (`GET https://www.cloudflare.com/cdn-cgi/trace`,
  results cached ~30 s) reports `warp=on`/`plus`. Probe
  failed → the launch goes **direct** — Chrome is never sent
  into a dead proxy. The decision is resolved fresh on every
  launch (headless and the headed login handover alike) and
  logged (`[warp] connected loc=XX …` / `[warp] probe failed —
  launch direct …`).
- **Precedence**: WARP enabled → WARP-or-direct (a static
  `PROXY_SERVER` is NOT a fallback then). WARP disabled →
  `PROXY_SERVER` (if set) applies to every launch, else
  direct.
- **Observability**: `browser_status` carries
  `warp: {enabled, connected, egress_loc, proxy_applied}` —
  the last known probe state (building the report never
  probes). No new tool; the count stays 37.

### Models, limits, batch, agents

`gemini_get_models(account)` returns the model picker's visible
labels (from the opened menu), which one is selected (read from
the closed picker's `picker-primary-text` label), and whether
the Task toggle is present/selected on the new-chat view.
`gemini_get_limits(account)` returns the usage-limit / reset-time
lines the UI itself displays (fields are `null` when the UI shows
nothing — numbers are never invented).
`gemini_batch_send(items)` sends many prompts in one call: results
in request order, failures isolated per item, caps of 25 items
per call and 3 concurrent sends (each account browser costs
~0.5–1 GiB of the 4 GiB container; same-account sends serialise on
that account's driver). `gemini_wait_any(targets,
timeout_seconds)` polls every ~5 s and returns the moment one
target finishes (server-side cap 600 s, clamping reported);
`gemini_batch_get_state(targets)` is the one-call snapshot.
`gemini_get_agents(account, chat_id)` reports the agent/step
entries the Task-mode UI's agent panel displays — per agent
`{label, status, activity, result_excerpt, completed_at, text,
source}` plus `parent_state` / `task_state` (see "Supervision"),
`panel_found`, `capture_reason`, and the raw panel texts they
came from — UI-visible information only; when no panel is
present it returns an empty list with the reason rather than
inventing counts. `activity` is the latest work line the entry
shows, `result_excerpt` the result text it shows once finished
(≤300 chars), `completed_at` a timestamp the entry itself
displays verbatim; fields the UI does not show are `null`,
never reconstructed.

**Structural extraction rule.** Agent and reply extraction is
structural, never keyword-based. Agents are read ONLY from
inside a positively identified agent panel
(`AGENT_PANEL_SELECTORS` in `gemini_driver.py`); each agent's
status comes from the step's OWN status element — a
`data-status`/`data-state` attribute, a status icon, a spinner,
or the status element's short label — never from the step's
body text, and the conversation transcript is never scanned
for agents. (The previous keyword text pass classified a reply
merely saying 「テスト失敗1件」 as a sub-agent error and read
finished chats as generating because their work reports
contained 「実行中」.) `task_state`/`parent_state` are computed
only from the panel's status elements and the composer's
Stop-button state. Replies are extracted from response
containers, with a second pass inside the task/agent region
for Task chats whose responses nest there instead of rendering
as top-level `<model-response>` elements. All selector lists
live in one config block at the top of `gemini_driver.py`, so
calibrating against the live Task UI is a one-place edit; the
`raw_texts` `gemini_get_agents` returns are the calibration
data.

**Capture reasons.** When an agent/state capture cannot run or
finds nothing, `gemini_get_state` and `gemini_get_agents`
report `capture_reason` — WHY, as one of `ok`,
`panel_not_found` (no Task panel on this page: a plain chat,
or a finished Task chat whose panel is not rendered),
`page_loading` (the page was still rendering; `gemini_get_state`
waits and captures once more before reporting),
`region_restricted` (the region wall is up), `browser_down`,
`driver_busy` (another operation holds the driver), and
`chat_unverified` (the page is not the requested chat) —
instead of one generic unknown/empty.

### Supervision

The tools a supervisor (e.g. ChatGPT) drives a fleet of Task
chats with. All state reporting separates the parent conversation
from its Task-mode agents:

- **`task_state`** (in `gemini_get_state`, `gemini_get_agents`,
  and every supervision result) is the OVERALL task state:
  `"generating"` while the parent is generating **or any agent
  is still running** — a finished parent with running children is
  NOT finished (this exact case occurred in production).
  `parent_state` reports the parent alone; `gemini_get_state`'s
  legacy `state` field now mirrors `task_state`.
- **`gemini_batch_status(targets)`** — one-call snapshot for up to
  25 `{account?, chat_id}` targets: per target `{parent_state,
  task_state, agents: {total, running, completed, list}, model,
  latest_reply_excerpt (≤500 chars), pending_dialog, error_kind}`,
  failures isolated per target.
- **`gemini_wait_event(targets, events?, timeout_seconds=20)`** —
  polls every ~3 s with the same state pass as `get_state`
  (auto-approve and ledger recording apply) and returns as soon
  as any watched event fires on any target: `agent_completed`,
  `new_reply`, `approval_pending`, `error`, `finished` (snapshot
  transitions; already-finished / approval-already-pending /
  read-error fire from the first poll). On timeout: `fired: []` +
  snapshot + `timed_out: true`. Server-side cap 600 s.
- **`gemini_get_delta(account, chat_id)`** — only what changed
  since the last read of that chat (`get_state` / `batch_status` /
  `batch_get_state` / `get_delta`, whichever was most recent):
  full new replies, newly completed agents, state transitions,
  `pending_dialog` appearance. The cursor is per (account, chat),
  kept in memory and persisted in the jobs ledger file, so it
  survives restarts; the first read returns the full picture with
  `initial: true`, and `cursor_reset: true` marks a baseline the
  page contradicted (reply count shrank). Watcher polls do NOT
  advance cursors — they are not client reads.
- **Strict model verification** — `gemini_send_prompt` accepts
  `strict_model: true`: with a model requested, the send only
  proceeds when the picker positively verifies that model as
  selected (picker label → switch via the menu if needed →
  re-read); any failure aborts WITHOUT sending, with
  `error_kind: "model_unverified"`.
  `gemini_get_model(account, chat_id?)` reads the picker without
  sending: `{selected_model, options_visible, verified}`. The
  primary read is the CLOSED picker's own label: the live UI
  renders the selected model in a `picker-primary-text` span
  (calibrated live 2026-12-08), so the selection — and strict
  verification — usually needs no menu open at all; the opened
  menu's checked item is the cross-check/fallback, and the menu
  is opened by clicking that span's clickable ancestor. The
  label read is patient (up to ~10s): on a cold page the span
  renders a few seconds after navigation, so an early miss
  polls instead of reporting the model unverified.
- **Fail-closed Task mode** — `gemini_set_task_mode(chat_id?,
  account)` switches a chat (or the fresh-chat view) to Task mode
  WITHOUT sending: it clicks the "Task" pill in the Chat/Task
  toggle only when Task is not already selected, then verifies
  Task mode is active — pill verifiably selected AND the composer
  positively in its task form (its prompt text carries the task
  marker, or visibly changed when Task was selected; the page
  heading is never evidence). An existing chat has no Chat/Task
  toggle, so for those the same routine verifies from the
  evidence an existing Task chat carries: this server has
  verified the chat as a Task chat before (a durable per-profile
  history), the composer is positively in its task form, or the
  page renders the structural Task agent panel — the result
  names the signal that verified (`verification_via`). A plain
  chat (chat-form composer, no panel, no history) still does not
  verify. `gemini_send_prompt` /
  `gemini_batch_send` with `task_mode: true` run the same
  switch+verify before typing anything and abort WITHOUT sending
  when verification fails, with `error_kind:
  "task_mode_unverified"` and the observed state attached —
  a message is never posted into a Chat-Mode chat.
- **Error taxonomy** — one `error_kind` enum across results:
  `ok, usage_limit, logged_out, browser_down, browser_crash,
  browser_capacity_reached, region_restricted, chat_unverified,
  disk_full, network, model_unverified, task_mode_unverified,
  login_required, unknown`.
  `browser_capacity_reached` is the strict browser cap's refusal
  (see "Multiple Google accounts"): the cap was full and no
  running browser was evictable, so the launch did not happen —
  a clean, retryable-later answer, distinct from a crash.
  `region_restricted` is Gemini's region wall (see
  "Region-restriction wall & fallback page selection"): the
  browser and page are fine, but Google refuses service for
  the server's egress region — distinct from `logged_out`,
  which the wall never proves.
  `gemini_health` is aligned to it (above); per-target results
  carry `error_kind` instead of bare exceptions where feasible.
- **Double-post guard** — every successful send records a
  fingerprint (account, chat, sha256 of the prompt) in the jobs
  ledger. A repeat `gemini_send_prompt` to an EXISTING chat with
  an identical fingerprint within 10 minutes first checks the
  chat's visible user messages: if the prompt is already there,
  nothing is reposted (`{already_sent: true}`); if it is not
  visible the send proceeds — with `idempotency_unverified: true`
  when the messages could not be read at all, mirroring
  `gemini_retry`'s honesty rules.

## Environment variables

| Var | Required | Default | Meaning |
| --- | --- | --- | --- |
| `MCP_TOKEN` | yes | — | Bearer token for the MCP endpoint. Generate a long random value; set it in the Altare console (stored encrypted). |
| `PROFILE_DIR` | no | `/data/profile` | Legacy single-account profile. It is adopted in place as the **default** account's profile (never copied), so the existing login is preserved. **Must be inside the data folder.** |
| `ACCOUNTS_DIR` | no | `/data/profiles` | Base dir for per-account profiles: account `<label>` lives at `ACCOUNTS_DIR/<label>` (the default account uses it only once `ACCOUNTS_DIR/default` exists — until then it resolves to `PROFILE_DIR`). **Must be inside the data folder.** |
| `UPLOAD_DIR` | no | `/data/files` | Only files under here can be attached via `gemini_upload_file`; content uploads are written here and downloads land here too. |
| `JOBS_FILE` | no | `/data/jobs.json` | Jobs ledger path (send/state history per account+chat). **Must be inside the data folder** to survive redeploys. |
| `APPROVALS_FILE` | no | `/data/approvals.json` | Approvals log path — every approved dialog (auto and manual) is recorded here (see `gemini_get_approvals`). **Must be inside the data folder** to survive redeploys. |
| `PENDING_FILE` | no | `/data/pending_approvals.json` | Pending-approvals store path — dialogs surfaced but not auto-clicked, queued for `gemini_approve` (see "Manual approval"). **Must be inside the data folder** to survive redeploys. |
| `WATCHER` | no | `1` | `1` = the resident chat watcher runs (see "Resident watcher"): chats observed generating are polled to completion in-server. `0` disables it entirely. |
| `WATCH_FILE` | no | `/data/watch.json` | Watch-set path for the resident watcher. **Must be inside the data folder** to survive redeploys. |
| `DATA_DIR` | no | (parent of `PROFILE_DIR`) | The data folder the disk tools (`server_disk_usage` / `server_cleanup_caches`) report on. Defaults to the common parent of `PROFILE_DIR` / `ACCOUNTS_DIR`, i.e. `/data`; set it only for non-standard layouts. |
| `AUTO_APPROVE` | no | `1` | `1` = the driver clicks Gemini in-app approval prompts itself (strict scope — never auth pages, credential inputs, payment/consent/destructive dialogs; those surface as `pending_dialog`). `0` disables clicking; detection and `pending_dialog` reporting still work. |
| `MAX_BROWSERS` | no | `2` | STRICT cap on simultaneously running account browsers. Before a launch that would exceed the cap, the least-recently-used **idle** browsers are closed (idle = every open chat provably finished — no generating parent, no running sub-agent, no pending approval dialog — and not in login mode; anything unverifiable counts as busy). If NO running browser is evictable, the launch is REFUSED with `error_kind: browser_capacity_reached` — it never launches into a full house anymore. Cap check + launch are serialised under one registry lock, so concurrent launches cannot overshoot together. Profiles on disk are unlimited — only *running* browsers are capped. Tool results report closures as `closed_idle_browsers` and thread-exhaustion retries as `launch_retried`. |
| `LEAN_CHROME` | no | `1` | Lean Chrome launch flags: `--renderer-process-limit=2`, `--process-per-site`, `--num-raster-threads=1`, `--disable-sync`, plus a merged `--disable-features` — trims the per-browser pid/thread count (the container's `pids_max` is 512 and one busy Chrome costs ~200). Applied to headless and headed launches alike; switches Playwright already passes are deduped, never duplicated. `0` restores stock launch flags. |
| `BROWSER_IDLE_CLOSE_MINUTES` | no | `15` | Idle reaper: a running browser with no operation for this many minutes is closed when provably idle (cap-grade proof) — never a watched account, never the login handover. Reporting (`browser_status`/health) does not count as an operation. `0` disables; driven by the resident watcher, so `WATCHER=0` disables it too. |
| `PORT` | no | `8000` | Listen port (Altare injects its own for Docker Apps). |
| `HEADLESS` | no | `1` | `0` = headed mode for the login handover (with noVNC, below). |
| `BROWSER_CHANNEL` | no | `chrome` | Browser binary: real Google Chrome (installed in the image) — Google sign-in blocks Playwright's bundled Chromium. `chromium` = bundled Chromium fallback. One profile must never mix the two. |
| `NOVNC_DIR` | no | `/opt/novnc` | noVNC static client files (baked into the image at build time). |
| `WARP_ENABLED` | no | (off) | `1`/`true` routes the browsers' egress through Cloudflare WARP (see "WARP egress"): a supervised `usque` subprocess serves SOCKS5 on `127.0.0.1:11080`, used only while a probe through the tunnel reports WARP egress — otherwise launches go direct. |
| `WARP_DIR` | no | `/data/warp` | Where the runtime-registered WARP account (`config.json`) lives. **Must be inside the data folder** to survive redeploys. No account is baked into the image. |
| `PROXY_SERVER` | no | — | Static proxy (e.g. `socks5://host:port`) applied to every browser launch when WARP is **not** enabled. Ignored while `WARP_ENABLED` is set. |

## Deploy on Altare (console)

1. Build & push the image (GHCR or Docker Hub):
   `docker build -t ghcr.io/<you>/gemini-mcp:latest . && docker push …`
2. Console → Apps → New app → **Docker image** → enter the image, Check.
3. Set **Port** to the app's port, **Data folder** to `/data`, and variables
   `MCP_TOKEN`, `PROFILE_DIR=/data/profile`. Leave auto-update **off**.
4. The app gets `https://<app>.go.altare.global`; the MCP endpoint is that
   + `/mcp`.
5. Verify from any MCP client that sends a bearer header, e.g.:
   `claude mcp add --transport http gemini https://<app>.go.altare.global/mcp --header "Authorization: Bearer <MCP_TOKEN>"`

## Getting the Google login into the profile (noVNC handover)

The profile starts empty and **automation never types Google credentials**.
First login (and any re-login) is a human handover, implemented in the
server itself. The steps are per account: pass the account label to
both calls (omit it for the default account). Only one account can be
in login mode at a time — the VNC screen is single — so finish one
handover before starting another.

1. Call the MCP tool `browser_login_start(account)`. That account's
   headless browser stops (releasing its profile lock), Xvnc
   (TigerVNC) starts, and Chromium relaunches **headed** on that
   account's persistent profile, open on the Gemini app. Before
   launching, login_start sweeps leftovers of dead login attempts —
   zombie Chromes using *this account's* profile (matched by exact
   `--user-data-dir`) and the profile's stale `Singleton*` locks
   (removed only when no live Chrome uses the profile) — and a
   failed/timed-out launch is swept and retried once
   (`launch_attempts` in the result). Other accounts' running
   browsers are never touched; their count is reported as
   `other_browsers_up` (with a contention warning), since several
   browsers in a 4 GiB container can starve a headed launch.
2. Open `https://<app>.go.altare.global/vnc/?token=<MCP_TOKEN>&path=vnc/websockify&autoconnect=true`
   in any browser. `/vnc/` serves the full noVNC client (toolbar,
   extra keys, on-screen keyboard — the minimal lite client remains at
   `/vnc/lite` as a fallback); its `ui.js` takes the WebSocket path
   from the `path` query parameter, and the client connects through
   the WebSocket relay at `/vnc/websockify` on the same port. Log in to Google interactively —
   Google may challenge (device verification, "Verify it's you"); that
   is exactly why this step is manual.
3. Call `browser_login_done(account)`. The headed browser and the
   VNC stack stop, the normal headless browser relaunches on the
   same profile, and the tool returns the new `browser_status`.

Security notes:

- The VNC path is reachable **only with the MCP token**: `/vnc/` and
  its assets check the token (query param, bearer header, or the
  HttpOnly cookie the index page sets), and the WebSocket relay closes
  unauthenticated connections (code 4401) before any byte reaches VNC.
- Xvnc itself runs **passwordless but binds localhost only**
  (`-localhost`); the token-gated relay in `server.py` is the single
  entry point. websockify is not used — the relay is an ASGI WebSocket
  endpoint bridging to `127.0.0.1:5901`, so no second public port is
  needed (Altare Docker Apps expose exactly one).
- Our VNC server is TigerVNC's **Xvnc** (X server and VNC server in
  one process, no display-attach step). It replaced an Xvfb + x11vnc
  pair after x11vnc in this container — ours and the platform's alike
  — accepted TCP connections but never sent the RFB greeting.
- Our VNC stack uses its **own display `:100` and port `5901`**, on
  purpose: Altare's app wrapper already runs an Xvfb on `:99` and a
  password-protected x11vnc on `5900`, and colliding with those left
  the relay connected but byte-less. `browser_login_start()` verifies
  each step (stale-process sweep → X socket → TCP accept → RFB
  greeting) and fails loudly, naming the step and quoting the tail of
  Xvnc's log (`/tmp/xvnc-100.log`), instead of reporting a login mode
  that cannot carry bytes.
- Login mode is **temporary and user-driven**: it exists only between
  `browser_login_start()` and `browser_login_done()`. Don't leave it
  running unattended.
- Cookies/session live only inside the Altare data folder
  (`/data/profile`). Never export the profile anywhere else; treat it
  like a password.

Note: automating a consumer web UI sits in a grey area of Google's terms;
this is for the account owner's own use, at their own risk, at human-like
volume. See `research.md`.

## Multiple Google accounts

The server can operate Gemini under several Google accounts,
selectable per tool call via the `account` parameter:

- **Labels.** An account is a short label: `default`, or an
  operator-chosen name like `work` / `alt-2`. Labels are lowercased
  and must match `[a-z0-9][a-z0-9_-]*`; anything else (including
  path traversal) is rejected.
- **Profiles.** Each account has its own persistent profile dir:
  `ACCOUNTS_DIR/<label>` (`/data/profiles/<label>` by default). The
  **default account is special**: while the legacy `PROFILE_DIR`
  (`/data/profile`) exists and `ACCOUNTS_DIR/default` does not, the
  default account resolves to the legacy dir — the original
  single-account login is adopted in place, never copied, so
  upgrading loses nothing.
- **Chat state is per account.** A `chat_id` only exists inside its
  own account; passing one account's id with another `account` label
  will not find that chat.
- **Per-account login.** Log each account in separately with the
  noVNC handover above: `browser_login_start(account="work")` →
  log in through `/vnc/` → `browser_login_done(account="work")`.
  Only one handover runs at a time (single VNC screen); other
  accounts' browsers keep running meanwhile.
- **RAM.** The container has 4 GiB total. Browsers launch
  **lazily** — an account's Chromium starts only on its first real
  operation, never all at once — and each running browser costs
  roughly 0.5–1 GiB. `accounts_overview()` and `browser_status()`
  never launch a browser just to report state, and restarting the
  app releases all browsers (profiles/logins persist on disk).
- **Concurrent-browser cap (`MAX_BROWSERS`, default 2) — STRICT.**
  The number of accounts (profiles) on disk is unlimited, but only
  ~2 browsers can *run* at once in 4 GiB — a third concurrent
  Chrome died live with `pthread_create: Resource temporarily
  unavailable`. Before any launch (a tool's headless launch, or
  `browser_login_start`'s headed one) that would exceed the cap,
  the registry closes the least-recently-used **idle** browsers
  until there is room. Idle is strict: not in login mode, every
  open chat provably finished (parent not generating AND no
  Task-mode sub-agent still running — a finished parent with
  running children is busy), no approval dialog pending on any
  open chat, and nothing unverifiable (a chat whose state cannot
  be read counts as busy). If every other browser is busy, the
  launch is **refused**: the calling tool returns
  `error_kind: browser_capacity_reached` and nothing launches —
  the previous proceed-anyway behaviour is what produced the
  thread-exhaustion crashes. Cap check and launch are serialised
  under one registry-wide lock, so two concurrent launches
  cannot both pass the check. Closures are reported as
  `closed_idle_browsers` in the launching call's result; a closed
  account's profile and login persist on disk and it relaunches
  lazily on its next use. So the practical ceiling is: unlimited
  logged-in accounts stored, ~2 browsers actually running at any
  moment.
- **Lean launch flags (`LEAN_CHROME`, default on).** The binding
  resource is not RAM but the container's cgroup `pids_max` of
  512: Chrome's cost is renderer processes and the thread pools
  every process spawns (measured: idle server ~11 pids; two
  lightly-used browsers + server = 423 pids at ~1.5/4.7 GiB
  memory). Every launch — headless and the headed login handover
  alike — therefore adds `--renderer-process-limit=2`,
  `--process-per-site`, `--num-raster-threads=1`,
  `--disable-sync`, and a merged `--disable-features` (Translate,
  InterestFeedContentSuggestions, …) on top of Playwright's own
  defaults; switches Playwright already passes are not
  duplicated, and its disabled-features list is merged into, not
  replaced. `--single-process`/`--no-zygote` are deliberately not
  used (unstable / process-model changes). Set `LEAN_CHROME=0`
  to restore stock launch flags.
- **Idle reaper (`BROWSER_IDLE_CLOSE_MINUTES`, default 15).**
  Independently of the cap, a running browser with **no
  operation** for that many minutes is closed when it is
  provably idle — the same strict proof as the cap (no
  generating chat or sub-agent, no pending approval dialog,
  nothing unverifiable) — plus two exclusions: an account with
  a chat in the resident watcher's watch set is never reaped,
  and neither is the login handover. Pure reporting
  (`browser_status`, health) does not count as an operation, so
  looking at an account cannot keep its browser alive. Closures
  are logged as `[idle-close] account=<label> after N min`; a
  reaped account relaunches lazily on its next operation, so
  idle accounts hold no pids between workflows. `0` disables
  the reaper; it is driven by the resident watcher, so
  `WATCHER=0` disables it too.

## Connecting from ChatGPT

ChatGPT's custom-MCP registration UI offers only **"No authentication"**
or **"OAuth"** — there is no field for a static bearer token. So
register the server in ChatGPT like this:

- **URL:** `https://gemini-mcp.go.altare.global/mcp?token=<MCP_TOKEN>`
- **Authentication:** **No authentication** （認証なし）

The token still gates every request: `QueryTokenAuthMiddleware` in
`server.py` turns a matching `?token=` query parameter into the usual
`Authorization: Bearer …` header before FastMCP's verifier runs (a
wrong token gets the same 401 as no token). Keep the URL private —
anyone who has it has the token.

Other MCP clients that can send headers (Claude, Cursor, FastMCP
client, mcp-remote) should use the plain endpoint
`https://gemini-mcp.go.altare.global/mcp` with the header
`Authorization: Bearer <MCP_TOKEN>` instead of putting the token in
the URL.

## Known limitations

- **Most Gemini selectors are UNVERIFIED.** First real task on deploy:
  open the live Gemini UI, confirm/adjust every selector in
  `gemini_driver.py` — especially the Task-mode toggle, which varies
  between UI variants. The model picker is the exception: its
  selection label (`picker-primary-text`) was probed live on the
  signed-in UI (2026-12-08) and is the primary read for
  `gemini_get_model` / strict-model verification; only the menu-item
  scraping behind it remains best-effort.
- Task mode: Gemini's Task/Chat toggle behaviour (per-chat? per-account?)
  is unconfirmed; `set_task_mode` reports a warning instead of faking
  success when the control isn't found.
- `gemini_download_latest` is a stub (link listing only).
- 4 GiB RAM fits the server plus ~2 running account browsers
  (`MAX_BROWSERS`, see "Multiple Google accounts"); each
  running account's Chromium costs roughly 0.5–1 GiB. The driver keeps one page per chat
  id per account — restart via `browser_recover(account)` if an
  account's memory grows.
- Redeploying the Docker image wipes everything outside `/data`.
  Altare sandbox/app restarts keep `/data` (the data folder).
- The data folder is 15 GiB and fills mostly with Chrome
  profile caches: watch it with `server_disk_usage()`, reclaim
  with `server_cleanup_caches()`; per-profile caches are now
  capped at 64 MiB per launch (see "Disk usage & cache
  cleanup").
- Screenshots return base64 JSON, not MCP image content blocks (portable
  skeleton choice; can be upgraded).

## Local syntax check

`python3 -m py_compile server.py gemini_driver.py disk_tools.py watcher.py supervision.py pending_approvals.py session_activity.py` — no server/browser is
started by design in this repo's checks.
