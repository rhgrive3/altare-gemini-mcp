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
# interactive Google login; the noVNC tarball provides static client
# files only — the WebSocket relay lives in server.py, so no websockify
# daemon (and no second port) is needed.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        xvfb x11vnc curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL \
        https://github.com/novnc/noVNC/archive/refs/tags/v1.5.0.tar.gz \
        -o /tmp/novnc.tar.gz \
    && echo "6a73e41f98388a5348b7902f54b02d177cb73b7e5eb0a7a0dcf688cc2c79b42a  /tmp/novnc.tar.gz" | sha256sum -c - \
    && mkdir -p /opt/novnc \
    && tar xzf /tmp/novnc.tar.gz -C /opt/novnc --strip-components=1 \
    && rm -rf /tmp/novnc.tar.gz \
        /opt/novnc/tests /opt/novnc/docs /opt/novnc/po \
        /opt/novnc/snap /opt/novnc/.github

COPY server.py gemini_driver.py ./

# Chromium in a 4 GiB container: keep the browser's footprint small.
ENV CHROMIUM_FLAGS="--disable-dev-shm-usage"

VOLUME ["/data"]
EXPOSE 8000

# Single process: the FastMCP server owns the one browser context.
CMD ["python", "server.py"]
