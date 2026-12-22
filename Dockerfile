# CloudGameManager Multi-Stage Docker Image
# Stage 1: Build Vue 3 + TypeScript + Tailwind CSS Web Console (no Node.js in final image)
# Stage 2: Build cgm-webrtc Go native WebRTC/FFmpeg/Opus sidecar
# Stage 3: Python 3.12 runtime with Chromium, chromium-driver, cgm-webrtc, Git, uv, CJK fonts, OpenCV/ONNX libs & tini

FROM node:24-bookworm-slim AS webui

WORKDIR /build/web
COPY web/package.json web/package-lock.json* ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi
COPY web/ ./
RUN npm run build


FROM golang:1.23-bookworm AS native_sidecar

RUN apt-get update && apt-get install -y --no-install-recommends \
        pkg-config \
        libavcodec-dev \
        libavutil-dev \
        libswscale-dev \
        libopus-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build/native_webrtc
COPY native_webrtc/go.mod native_webrtc/go.sum* ./
RUN go mod download
COPY native_webrtc/ ./
RUN if [ -d ./cmd/cgm-webrtc ]; then \
        CGO_ENABLED=1 go build -o /build/cgm-webrtc ./cmd/cgm-webrtc; \
    else \
        CGO_ENABLED=1 go build -o /build/cgm-webrtc .; \
    fi


FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CGM_HOST=0.0.0.0 \
    CGM_PORT=5070 \
    CGM_DATA_DIR=/app/data \
    CGM_IN_DOCKER=true \
    CGM_BROWSER_HEADLESS=true \
    CGM_BROWSER_PATH=/usr/local/bin/chromium-container \
    TZ=Asia/Shanghai \
    LANG=C.UTF-8 \
    LANGUAGE=zh_CN:zh

# Install shared headless Chromium + driver + Git + CJK fonts + OpenCV/ONNX system libraries + tini
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        git-lfs \
        chromium \
        chromium-driver \
        fonts-noto-cjk \
        libatomic1 \
        libfreetype6 \
        libgl1 \
        libglib2.0-0 \
        libgomp1 \
        libgtk-3-0 \
        libharfbuzz0b \
        libicu72 \
        libjpeg62-turbo \
        libpng16-16 \
        libtiff6 \
        libwebp7 \
        libnss3 \
        libatk1.0-0 \
        libatk-bridge2.0-0 \
        libcups2 \
        libdrm2 \
        libxkbcommon0 \
        libxcomposite1 \
        libxdamage1 \
        libxfixes3 \
        libxrandr2 \
        libgbm1 \
        libasound2 \
        libavcodec59 \
        libavutil57 \
        libswscale6 \
        libopus0 \
        tini \
    && git lfs install --system \
    && rm -rf /var/lib/apt/lists/*

# Wrapper script ensuring container-safe Chromium flags even if a child engine launches Chromium directly
RUN printf '#!/bin/sh\nexec /usr/bin/chromium --no-sandbox --disable-dev-shm-usage "$@"\n' \
        > /usr/local/bin/chromium-container \
    && chmod +x /usr/local/bin/chromium-container

# Install uv for fast isolated per-game virtualenv creation and dependency installation
RUN pip install --no-cache-dir uv

WORKDIR /app

ARG CGM_BUILD_SHA=""

COPY pyproject.toml requirements.txt main.py README.md ./
COPY cloudgame_manager ./cloudgame_manager
RUN pip install --no-cache-dir -r requirements.txt \
    && python -c "import datetime, json, pathlib; pathlib.Path('/app/cloudgame_manager/BUILD_INFO.json').write_text(json.dumps({'commit_sha': '${CGM_BUILD_SHA}', 'built_at': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')}, indent=2), encoding='utf-8')"

# Copy compiled Vue 3 frontend bundle from Stage 1
COPY --from=webui /build/cloudgame_manager/static /app/cloudgame_manager/static

# Copy compiled cgm-webrtc native streaming sidecar from Stage 2
COPY --from=native_sidecar /build/cgm-webrtc /usr/local/bin/cgm-webrtc
RUN chmod +x /usr/local/bin/cgm-webrtc

COPY scripts/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Single unified persistent volume for manager config, rotating logs, browser profiles, and installed games
VOLUME ["/app/data"]

EXPOSE 5070

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
