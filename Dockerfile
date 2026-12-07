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
    UPLOAD_DIR=/data/files \
    NOVNC_DIR=/opt/novnc \
    PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

# Login handover (noVNC): Xvfb + x11vnc run the headed browser for the
# interactive Google login. The noVNC client (v1.5.0, MPL-2.0 — see
# novnc/LICENSE.txt) is VENDORED under novnc/ in this repo: only the
# files vnc_lite.html actually needs (vnc_lite.html, core/, vendor/).
# It is copied, not downloaded, so the build has no extra network
# dependency. Static files only — the WebSocket relay lives in
# server.py, so no websockify daemon (and no second port) is needed.
# DEBIAN_FRONTEND=noninteractive is REQUIRED: x11vnc pulls in tzdata,
# whose postinst otherwise prompts for a geographic area on stdin and
# hangs the build forever (observed: two builds stalled ~50 min there).
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive TZ=Etc/UTC \
        apt-get install -y --no-install-recommends \
        xvfb x11vnc \
    && rm -rf /var/lib/apt/lists/*

COPY server.py gemini_driver.py ./
COPY novnc/ /opt/novnc/

# Chromium in a 4 GiB container: keep the browser's footprint small.
ENV CHROMIUM_FLAGS="--disable-dev-shm-usage"

VOLUME ["/data"]
EXPOSE 8000

# Single process: the FastMCP server owns the one browser context.
CMD ["python", "server.py"]
