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
| `server.py` | FastMCP server, bearer auth, tool definitions |
| `gemini_driver.py` | Playwright automation of gemini.google.com; all selectors centralised at the top, marked UNVERIFIED |
| `Dockerfile` | Playwright Python base image + app |
| `research.md` | Altare / FastMCP / ChatGPT-connector research with sources |

## Tools

`gemini_send_prompt(chat_id|"new", text, task_mode, model="Neon")`,
`gemini_get_state(chat_id)`, `gemini_new_chat()`, `gemini_list_chats()`,
`gemini_switch_chat(chat_id)`, `gemini_upload_file(chat_id, path)`,
`gemini_download_latest(chat_id)` *(stub — lists links only)*,
`gemini_screenshot(chat_id)`, `gemini_stop(chat_id)`,
`browser_status()`, `browser_recover()`.

## Environment variables

| Var | Required | Default | Meaning |
| --- | --- | --- | --- |
| `MCP_TOKEN` | yes | — | Bearer token for the MCP endpoint. Generate a long random value; set it in the Altare console (stored encrypted). |
| `PROFILE_DIR` | no | `/data/profile` | Playwright persistent profile. **Must be inside the data folder.** |
| `UPLOAD_DIR` | no | `/data/files` | Only files under here can be attached via `gemini_upload_file`. |
| `PORT` | no | `8000` | Listen port (Altare injects its own for Docker Apps). |
| `HEADLESS` | no | `1` | `0` = headed mode for the login handover (with noVNC, below). |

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

## Getting the Google login into the profile (handover plan)

The profile starts empty and **automation never types Google credentials**.
First login is a human handover:

- **Planned:** run the same image with `HEADLESS=0` plus a noVNC sidecar
  (Xvfb + x11vnc + websockify) *temporarily*, protected by the same token /
  a one-time password, let the user log in to Google in the visible browser,
  then switch back to headless. The session persists in `/data/profile`.
- **Simpler alternative for first setup:** run the stack locally (or in an
  Altare Sandbox) headed, log in, then copy the profile directory into the
  Docker App's `/data/profile` via the console file manager / SFTP.
- Google may still challenge (device verification, "Verify it's you") —
  that is exactly why the login must be done by the user interactively.
- Cookies/session live only inside the Altare data folder. Never export the
  profile anywhere else; treat it like a password.

Note: automating a consumer web UI sits in a grey area of Google's terms;
this is for the account owner's own use, at their own risk, at human-like
volume. See `research.md`.

## ChatGPT connection — known caveat

ChatGPT's developer-mode connector UI expects an **OAuth 2.1** flow and
offers no static bearer-header field (see `research.md` §6). This skeleton
ships bearer auth per spec, which works with generic MCP clients today.
To connect ChatGPT itself, an OAuth layer (FastMCP supports OAuth
providers / OIDC proxy) will likely need to be added in front — decide at
deploy time after testing what the current ChatGPT UI accepts.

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
