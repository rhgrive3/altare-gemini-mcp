# Research: Altare + FastMCP for a Gemini-web MCP bridge

Researched 2026-12-07 from public docs/help pages. Facts are cited per item.
Where sources disagree, the disagreement is stated — the live console is the
final arbiter.

## 1. What Altare is

Altare is an app/server hosting platform ("the agentic cloud"): apps from
GitHub, Docker images, game/bot servers, persistent Linux sandboxes, throwaway
"Altare Go" machines, and edge functions, all under one team with a shared
resource pool.

- Compute overview: https://altare.gg/en/platform/compute
- Changelog (Altare 14, Nov 2026 — sandboxes, Docker images, GitHub deploys):
  https://altare.gg/en/changelog

## 2. App types relevant here

### Docker Apps (recommended for this project)
- Runs any public Docker image (Docker Hub, GHCR, any registry; private
  registries with a username + token). linux/amd64 only.
- Fields at creation: image+tag, **Port** (the port the app listens on),
  **Data folder** (a folder kept across redeploys, e.g. `/data`),
  **Start command** (overrides image CMD; `$PORT` and env vars are expanded),
  **Variables** (env vars, stored encrypted, max 200 vars / 32 KB total).
- Optional auto-update: re-checks the tag every 15 min and redeploys on change
  (off by default — keep OFF for this project so the browser profile isn't
  churned unexpectedly).
- **Persistence:** files outside the data folder are *replaced* when the image
  is redeployed; the app is offline while a new image unpacks. So the
  Playwright profile MUST live in the data folder.
- **Networking:** only TCP reaches the app. An app with a port gets an HTTPS
  address `<app-name>.go.altare.global` (custom domains possible).
- Platform also injects `ALTARE=1`, `ALTARE_ENV`, `ALTARE_URL`, `PORT`, etc.
- Source: https://docs.altare.gg/apps/docker

### App Hosting (GitHub)
- Deploys from a GitHub repo; Altare detects runtime (Node/Bun/Python/Go/Rust)
  and framework; Procfile `web` entry sets the start command. Web apps must
  listen on `0.0.0.0:$PORT`. Every push can auto-deploy; PR previews.
- No SFTP for GitHub apps. Health-check path configurable.
- Source: https://docs.altare.gg/apps and https://altare.gg/en/products/app-hosting
- Note: App Hosting builds on Altare's own runtimes — installing a full
  Chromium + Playwright stack is far more predictable in a Docker App, which
  is why Docker Apps are recommended here.

### Sandboxes
- A persistent Linux box (Ubuntu/Debian/Alpine/Fedora/Rocky/Alma/Arch, or any
  public Docker Hub image) with root SSH. Everything installed persists across
  restarts; reinstall keeps `/root` and `/home`. Snapshots supported.
- **No systemd** — long-running processes must be started manually
  (tmux/screen/nohup) and restarted by hand after a stop/restart.
- No Docker inside, no kernel modules, no mounts/network changes.
- The main port is SSH. **Extra ports cost bolts** (see §4): "add a port in
  the sandbox's Network section (see bolts for the price; Altare Plus
  includes up to 10 per server)".
- Source: https://docs.altare.gg/sandboxes
- Verdict: a Sandbox would work for tinkering, but exposing the MCP HTTPS
  endpoint from a Sandbox costs bolts for the extra port, while a Docker App's
  port + HTTPS address is part of the app itself. The user forbids bolt
  consumption → **Docker App wins**.

## 3. Free plan ("Always Free") limits

Two versions appear in Altare's own pages (plan changed 2026-11-21):

- **New teams (current):** 4 GB RAM, 125% CPU (1.25 shared cores), 40 GB disk,
  2 server slots — per team, as a single shared pool. No trial, no expiry, no
  payment details required.
  Source: https://altare.gg/en/help/billing/free-package-limits and
  https://altare.gg/en/help/getting-started/free-package (both updated
  2026-11-21)
- **Older/grandfathered teams:** 6 GB RAM, 150% CPU, 10 GB disk, 4 servers —
  still printed on the Plans doc page.
  Source: https://docs.altare.gg/platform/plans

The user's console (checked 2026-12-07 by the main agent) showed
**4 GiB RAM, 125% CPU, 15 GiB disk, 1 app slot, 100 bolts** — i.e. the new-team
package, though the console's disk figure (15 GiB) differs from the help page's
40 GB. Trust the console.

Also included free: 1 port allocation per server, 3 snapshot slots per team,
U3 object storage 10 GB / 5 buckets, KV 5 namespaces / 1 GB.

### Idle / sleep behaviour
- "Apps, bots and servers stay online around the clock on every plan."
  (https://altare.gg/en/platform/compute FAQ)
- App Hosting: "stays online around the clock, with **no idle sleep**."
  (https://altare.gg/en/products/app-hosting)
- So no keep-alive hacks are needed; a long-running MCP server process is the
  intended shape.

## 4. Bolts

- Bolts are Altare's in-platform currency (250 bolts = $1). Used **only** for
  one-time permanent store upgrades and a few extras: +1 GB RAM 222.75,
  +10 GB disk 222.75, +50% CPU 148.5, +1 server slot 123.75, +1 extra port
  11.25, +1 snapshot slot 18, automatic daily snapshots 1.67/day.
- **You never need bolts to run a server.** If the balance hits zero, servers
  keep running; only new purchases and automatic daily snapshots pause.
- Earned free via daily rewards (~13.33/day + streak), AFK earnings (up to
  30/day), referrals; or bought via Stripe.
- Sources: https://altare.gg/en/help/billing/what-are-credits and
  https://altare.gg/en/help/billing/free-package-limits
- Design consequence: this project must consume **zero** bolts → use exactly
  the one included port of one Docker App, no extra ports, no paid snapshots,
  no store upgrades.

## 5. FastMCP — remote server + auth

- FastMCP serves Streamable HTTP (the current MCP remote transport; the old
  HTTP+SSE transport is deprecated) via `mcp.run(transport="streamable-http",
  host="0.0.0.0", port=...)` or as an ASGI app under Uvicorn. The MCP endpoint
  path defaults to `/mcp`. For deployed servers, stateless mode is an option
  to consider; with a single stateful browser behind it, the default session
  mode is fine on a single instance.
  Sources: https://blog.jztan.com/how-to-deploy-a-python-mcp-server/ and
  https://ownkube.io/blog/host-an-mcp-server
- **Static bearer auth** is built in:
  ```python
  from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
  verifier = StaticTokenVerifier(
      tokens={os.environ["MCP_TOKEN"]: {"client_id": "chatgpt",
                                          "scopes": ["gemini:use"]}},
      required_scopes=["gemini:use"],
  )
  mcp = FastMCP("gemini-remote", auth=verifier)
  ```
  Clients then send `Authorization: Bearer <token>`. Never hardcode the token;
  read it from the environment. (FastMCP docs note StaticTokenVerifier stores
  tokens in plaintext in memory — fine for a single-user personal server.)
  Source: https://blog.jztan.com/how-to-deploy-a-python-mcp-server/

## 6. How ChatGPT connects to a remote MCP server

- ChatGPT connects to remote MCP servers only via **developer mode**
  (Settings → Apps & Connectors → Advanced settings → Developer mode),
  available on Plus/Pro/Business/Enterprise/Edu (web). Only remote,
  HTTPS-reachable servers work.
- In the connector form you give a name + MCP server URL; for **Authentication
  ChatGPT's UI offers OAuth** — it discovers the OAuth authorization server
  via `/.well-known/oauth-authorization-server`, does dynamic client
  registration, and walks the user through a login. Multiple independent MCP
  vendors document that **ChatGPT's connector UI does not offer a field for a
  static API-key/bearer header** (unlike Claude's connector UI / CLI clients,
  which accept custom headers).
  Sources: https://docs.heymilo.ai/api-reference/mcp/getting-started,
  https://docs.taketheme.com/api/mcp, https://docs.fiber.ai/build/mcp
- **Consequence / open risk:** a bearer-token-only server works immediately
  with generic MCP clients (Claude, Cursor, FastMCP client, `mcp-remote`),
  but ChatGPT may insist on an OAuth 2.1 flow. FastMCP supports OAuth
  providers (OIDC proxy / JWT verification against an external IdP), so the
  upgrade path exists, but wiring a minimal self-hosted OAuth front for a
  single user is extra work that must be decided at deploy time. The skeleton
  ships bearer auth (per the task spec) and flags this clearly.

## 7. Recommendation summary

- **Docker App** on Altare, one app, one port, data folder `/data` holding the
  Playwright persistent profile; image built from this repo's Dockerfile and
  pushed to GHCR (or Docker Hub), auto-update OFF.
- Env vars in the console: `MCP_TOKEN`, `PROFILE_DIR=/data/profile`,
  `PORT` (injected by Altare), optional `NOVNC_*` if the handover UI is added.
- Zero bolts consumed; server runs 24/7 (no idle sleep on any plan).
- Login handover: the profile starts empty. First Google login must be done by
  the user through a headed-browser handover (noVNC plan in README) — never
  by typing credentials into automation.
