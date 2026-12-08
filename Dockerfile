# Gemini-web MCP bridge — sized for Altare Always Free (4 GiB RAM, ~1.25 CPU).
#
# Build:  docker build -t gemini-mcp .
# Push to GHCR/Docker Hub, then create an Altare "Docker App" pointing at
# the image, with:
#   Port        = 8000 (or whatever PORT you set)
#   Data folder = /data        (holds the Playwright profile — REQUIRED,
#                               everything outside it is wiped on redeploy)
#   Variables   = MCP_TOKEN, PROFILE_DIR=/data/profile
#
# The Playwright base image ships Chromium + all system libraries, which is
# much more reliable than installing them on python:slim by hand. It is
# large (~1.5-2 GB unpacked) — fine on the free disk, but keep the app layer
# thin.
FROM mcr.microsoft.com/playwright/python:v1.65.3-jammy

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PROFILE_DIR=/data/profile \
    ACCOUNTS_DIR=/data/profiles \
    UPLOAD_DIR=/data/files \
    JOBS_FILE=/data/jobs.json \
    NOVNC_DIR=/opt/novnc \
    PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

# Login handover (noVNC): TigerVNC's Xvnc — a single process that is
# both the X server and the VNC server — runs the headed browser for
# the interactive Google login. (It replaced an Xvfb + x11vnc pair:
# x11vnc in this container accepted TCP connections but never sent
# the RFB greeting, on our port and on the platform's alike.)
# The noVNC client (v1.5.0, MPL-2.0 — see
# novnc/LICENSE.txt) is VENDORED under novnc/ in this repo: the full
# client (vnc.html + app/) served at /vnc/, the lite client
# (vnc_lite.html) kept as a fallback at /vnc/lite, and the shared
# core/ + vendor/ both need — reference closure machine-verified.
# It is copied, not downloaded, so the build has no extra network
# dependency. Static files only — the WebSocket relay lives in
# server.py, so no websockify daemon (and no second port) is needed.
# DEBIAN_FRONTEND=noninteractive is REQUIRED: the apt layer pulls in
# tzdata, whose postinst otherwise prompts for a geographic area on
# stdin and hangs the build forever (observed: two builds stalled
# ~50 min there).
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive TZ=Etc/UTC \
        apt-get install -y --no-install-recommends \
        tigervnc-standalone-server \
    && rm -rf /var/lib/apt/lists/*

# Real Google Chrome (stable), from Google's official apt repo.
# Google sign-in refuses Playwright's bundled Chromium ("this browser
# or app may not be secure" — the user hit exactly that block in the
# VNC login screen), so gemini_driver launches channel="chrome" for
# BOTH the headed handover and the headless driver: one profile dir
# must never be shared between Chrome and Chromium. The bundled
# Chromium stays in the image as the BROWSER_CHANNEL=chromium
# fallback. Chrome's library dependencies overlap the Playwright
# base's Chromium set almost entirely.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive \
        apt-get install -y --no-install-recommends \
        wget gnupg ca-certificates \
    && wget -q -O - https://dl.google.com/linux/linux_signing_key.pub \
        | gpg --dearmor -o /usr/share/keyrings/google-chrome.gpg \
    && echo "deb [arch=amd64 signed-by=/usr/share/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main" \
        > /etc/apt/sources.list.d/google-chrome.list \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive \
        apt-get install -y --no-install-recommends google-chrome-stable \
    && rm -rf /var/lib/apt/lists/*

COPY server.py gemini_driver.py jobs_ledger.py approvals_log.py pending_approvals.py disk_tools.py watcher.py core_guard.py supervision.py session_activity.py ./
COPY novnc/ /opt/novnc/

# Chromium in a 4 GiB container: keep the browser's footprint small.
ENV CHROMIUM_FLAGS="--disable-dev-shm-usage"

VOLUME ["/data"]
EXPOSE 8000

# Single process: the FastMCP server owns the one browser context.
CMD ["python", "server.py"]
