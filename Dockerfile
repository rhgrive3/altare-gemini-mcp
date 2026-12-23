# Gemini-web MCP bridge — sized for Altare Always Free (4 GiB RAM, ~1.25 CPU).
#
# Build:  docker build -t gemini-mcp .
# Push to GHCR/Docker Hub, then create an Altare "Docker App" pointing at
# the image, with:
#   Port        = 8000 (or whatever PORT you set)
#   Data folder = /data        (holds the browser profile — REQUIRED,
#                               everything outside it is wiped on redeploy)
#   Variables   = MCP_TOKEN, PROFILE_DIR=/data/profile
#
# Slim base (python:3.12-slim-bookworm), NOT the Playwright base image:
# the fat base made a ~1.3 GB image whose 817 MB base layer and 222 MB
# Chrome layer repeatedly failed to download on Altare's redeploy pull
# ("couldn't download layer 9", HTTP/2 stream reset — two installs
# failed while the previous digest kept serving). Nothing from the fat
# base is actually needed: the Playwright Python wheel bundles its own
# driver, and production always launches channel="chrome" (the system
# Google Chrome installed below) — there is NO `playwright install`
# step and NO bundled Chromium in this image. Consequence: the
# BROWSER_CHANNEL=chromium fallback no longer exists; if BROWSER_CHANNEL
# is set to anything but chrome the launch will fail, by design.
# Everything the fat base silently provided is installed explicitly
# below: Chrome's libraries arrive via google-chrome-stable's own
# Depends, Xvnc via tigervnc-standalone-server, and fonts/tzdata/
# ca-certificates are named in the apt layer. (The Python sources were
# audited for shell-outs: the only external command is Xvnc — the
# zombie sweep reads /proc + os.kill, disk tools are shutil/os, the
# core guard is the resource module — so no procps/coreutils extras
# are required.)
FROM python:3.12-slim-bookworm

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
# fonts-noto-cjk + fonts-liberation replace the font set the fat
# Playwright base used to provide: without them Chrome renders CJK
# (the Gemini UI is Japanese for these accounts) and Latin text as
# tofu boxes in screenshots and the VNC handover.
# The lib* packages are google-chrome-stable's Depends (taken from
# the Chrome repo's Packages index, v159, 2026-12-09), pre-installed
# in THIS layer so the Chrome layer below stays small: Altare's pull
# died on a 222 MB layer, so no layer should approach that size. If a
# future Chrome adds a dependency, its own install below still pulls
# it — correctness holds, only the split point shifts.
# libatomic1 + libstdc++6 are NOT for Chrome: the Playwright wheel's
# bundled Node driver needs libatomic.so.1, which the fat base used
# to provide silently and python:slim does not — without it every
# browser launch died at driver start (observed live 2026-12-09:
# "error while loading shared libraries: libatomic.so.1").
# Split into three layers (2026-12-23): after a 10-day gap since the
# previous build, the unpinned base + Chrome had both moved, so nearly
# every layer was a fresh download and Altare's image install failed
# repeatedly with no installer output. Keeping each layer well under
# the 222 MB size its pull died on before (see header) makes a fresh
# install pull several small layers instead of a few large ones.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive TZ=Etc/UTC \
        apt-get install -y --no-install-recommends \
        tigervnc-standalone-server \
        tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive TZ=Etc/UTC \
        apt-get install -y --no-install-recommends \
        fonts-noto-cjk fonts-liberation \
    && rm -rf /var/lib/apt/lists/*
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive TZ=Etc/UTC \
        apt-get install -y --no-install-recommends \
        libasound2 libatk-bridge2.0-0 libatk1.0-0 libatspi2.0-0 \
        libcairo2 libcups2 libcurl3-gnutls libdbus-1-3 libexpat1 \
        libgbm1 libglib2.0-0 libgtk-3-0 libnspr4 libnss3 \
        libpango-1.0-0 libudev1 libvulkan1 libx11-6 libxcb1 \
        libatomic1 libstdc++6 \
        libxcomposite1 libxdamage1 libxext6 libxfixes3 \
        libxkbcommon0 libxrandr2 xdg-utils \
    && rm -rf /var/lib/apt/lists/*

# Real Google Chrome (stable), from Google's official apt repo.
# Google sign-in refuses Playwright's bundled Chromium ("this browser
# or app may not be secure" — the user hit exactly that block in the
# VNC login screen), so gemini_driver launches channel="chrome" for
# BOTH the headed handover and the headless driver: one profile dir
# must never be shared between two different browser builds. There is
# no bundled Chromium in this slim image (see the header), so Chrome
# is the only browser. Its library dependencies are pre-installed in
# the apt layer above (keeping this layer small); the install below
# pulls anything still missing.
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

# Optional WARP egress client: usque (unofficial Cloudflare WARP
# client speaking MASQUE; warp.py supervises it when
# WARP_ENABLED=1 so Chrome's egress can leave via WARP instead of
# the node's region-walled direct IP). Version AND sha256 are
# pinned — the build fails if the download does not match the
# pin (sha256 from the release's checksums.txt for
# usque_4.2.1_linux_amd64.zip). ~13 MB installed. The binary is
# inert without an account; the free WARP account is registered
# at RUNTIME into /data/warp (see warp.py) — never baked into
# this image, never committed to the repo.
ARG USQUE_VERSION=4.2.1
ARG USQUE_SHA256=4117e20695078af9c11edecd1a826c009bbc7ea0b7f64458612b4198910bc313
RUN wget -q -O /tmp/usque.zip \
        "https://github.com/Diniboy1123/usque/releases/download/v${USQUE_VERSION}/usque_${USQUE_VERSION}_linux_amd64.zip" \
    && echo "${USQUE_SHA256}  /tmp/usque.zip" | sha256sum -c - \
    && python3 -c "import zipfile; zipfile.ZipFile('/tmp/usque.zip').extractall('/tmp/usque')" \
    && install -m 0755 /tmp/usque/usque /usr/local/bin/usque \
    && rm -rf /tmp/usque /tmp/usque.zip

COPY server.py gemini_driver.py jobs_ledger.py approvals_log.py pending_approvals.py disk_tools.py watcher.py core_guard.py supervision.py session_activity.py warp.py ./
COPY novnc/ /opt/novnc/

# Chromium in a 4 GiB container: keep the browser's footprint small.
ENV CHROMIUM_FLAGS="--disable-dev-shm-usage"

VOLUME ["/data"]
EXPOSE 8000

# Single process: the FastMCP server owns the one browser context.
CMD ["python", "server.py"]
