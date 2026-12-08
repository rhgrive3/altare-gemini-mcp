# altare-gemini-mcp

An MCP server that remotely operates the **Gemini web app**
(gemini.google.com) through a persistent headless Chromium, hosted on the
**Altare Always Free** tier. Built so an MCP client (ChatGPT / Claude /
generic) can drive Gemini — including Task mode and the "Neon" model — from
chat.

Status: **skeleton**. The MCP plumbing and driver structure are in place;
all Gemini DOM selectors are marked `UNVERIFIED` in `gemini_driver.py` and
must be confirmed against the live page before anything is relied on.
Research notes (Altare facts, limits, sources): see `research.md`.

## Architecture

```
MCP client ──HTTPS──▶ Altare Docker App  https://<app>.go.altare.global/mcp
                        │  FastMCP (Streamable HTTP, bearer auth)
                        │  server.py  ── tools ──▶  gemini_driver.py
                        │                              │ Playwright
                        │                     persistent Chromium
                        │                     profile in /data/profile
                        └────────────  /data = Altare data folder
                                       (survives redeploys)
```

- One Altare **Docker App** (chosen over a Sandbox: the app's port + HTTPS
  address are included, while a Sandbox extra port costs bolts — and this
  project must consume **zero bolts**).
- One Chromium, one persistent context, one `Page` per Gemini chat.
  A single global lock serialises sends so parallel tool calls can't fight
  over the UI.
- Altare apps stay online 24/7 with no idle sleep, so no keep-alive tricks.

## Files

| File | Role |
| --- | --- |
| `server.py` | FastMCP server, bearer auth, tool definitions, token-gated noVNC HTTP/WebSocket layer |
| `gemini_driver.py` | Playwright automation of gemini.google.com; all selectors centralised at the top, with calibration status noted per selector; Xvnc (TigerVNC) login-mode management |
| `Dockerfile` | Playwright Python base image + TigerVNC Xvnc; copies the vendored noVNC client from `novnc/` |
| `research.md` | Altare / FastMCP / ChatGPT-connector research with sources |

## Tools

`gemini_send_prompt(chat_id|"new", text, task_mode, model="Neon")`,
`gemini_get_state(chat_id)`, `gemini_new_chat()`, `gemini_list_chats()`,
`gemini_switch_chat(chat_id)`, `gemini_upload_file(chat_id, path)`,
`gemini_download_latest(chat_id)` *(stub — lists links only)*,
`gemini_screenshot(chat_id)`, `gemini_stop(chat_id)`,
`browser_status()`, `browser_recover()`, `browser_screenshot()`,
`browser_page_info()`, `browser_probe(selector|text, chat_id)`,
`browser_login_start()`, `browser_login_done()`
(16 tools).

## Environment variables

| Var | Required | Default | Meaning |
| --- | --- | --- | --- |
| `MCP_TOKEN` | yes | — | Bearer token for the MCP endpoint. Generate a long random value; set it in the Altare console (stored encrypted). |
| `PROFILE_DIR` | no | `/data/profile` | Playwright persistent profile. **Must be inside the data folder.** |
| `UPLOAD_DIR` | no | `/data/files` | Only files under here can be attached via `gemini_upload_file`. |
| `PORT` | no | `8000` | Listen port (Altare injects its own for Docker Apps). |
| `HEADLESS` | no | `1` | `0` = headed mode for the login handover (with noVNC, below). |
| `BROWSER_CHANNEL` | no | `chrome` | Browser binary: real Google Chrome (installed in the image) — Google sign-in blocks Playwright's bundled Chromium. `chromium` = bundled Chromium fallback. One profile must never mix the two. |
| `NOVNC_DIR` | no | `/opt/novnc` | noVNC static client files (baked into the image at build time). |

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
server itself:

1. Call the MCP tool `browser_login_start()`. The headless browser stops
   (releasing the profile lock), Xvnc (TigerVNC) starts, and Chromium
   relaunches **headed** on the same persistent profile, open on the
   Gemini app.
2. Open `https://<app>.go.altare.global/vnc/?token=<MCP_TOKEN>&path=vnc/websockify&autoconnect=true`
   in any browser. `/vnc/` serves the full noVNC client (toolbar,
   extra keys, on-screen keyboard — the minimal lite client remains at
   `/vnc/lite` as a fallback); its `ui.js` takes the WebSocket path
   from the `path` query parameter, and the client connects through
   the WebSocket relay at `/vnc/websockify` on the same port. Log in to Google interactively —
   Google may challenge (device verification, "Verify it's you"); that
   is exactly why this step is manual.
3. Call `browser_login_done()`. The headed browser and the VNC stack
   stop, the normal headless browser relaunches on the same profile,
   and the tool returns the new `browser_status`.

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

- **All Gemini selectors are UNVERIFIED.** First real task on deploy:
  open the live Gemini UI, confirm/adjust every selector in
  `gemini_driver.py` — especially the Task-mode toggle and the model
  picker, which vary between UI variants.
- Task mode: Gemini's Task/Chat toggle behaviour (per-chat? per-account?)
  is unconfirmed; `set_task_mode` reports a warning instead of faking
  success when the control isn't found.
- `gemini_download_latest` is a stub (link listing only).
- One browser context = one Google account. Multi-account is out of scope.
- 4 GiB RAM fits one Chromium + this server comfortably, but many parallel
  chat pages will pressure memory; the driver keeps one page per chat id —
  close unused chats (restart via `browser_recover`) if memory grows.
- Redeploying the Docker image wipes everything outside `/data`.
  Altare sandbox/app restarts keep `/data` (the data folder).
- Screenshots return base64 JSON, not MCP image content blocks (portable
  skeleton choice; can be upgraded).

## Local syntax check

`python3 -m py_compile server.py gemini_driver.py` — no server/browser is
started by design in this repo's checks.
