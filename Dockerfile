# syntax=docker/dockerfile:1

FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/data \
    XDG_CACHE_HOME=/data/.cache \
    FOXPROFILE_API_HOST=0.0.0.0 \
    FOXPROFILE_API_PORT=8000 \
    FOXPROFILE_HEADLESS=virtual \
    FOXPROFILE_PROFILES_FILE=/data/profiles.json \
    FOXPROFILE_PROXY_POOL_FILE=/data/proxies.json \
    FOXPROFILE_WARMING_FILE=/data/warming_tasks.json \
    FOXPROFILE_EXTENSIONS_FILE=/data/extensions.json \
    FOXPROFILE_EXTENSIONS_DIR=/data/extensions_data \
    FOXPROFILE_PREFERENCES_FILE=/data/preferences.json \
    FOXPROFILE_DATA_DIR=/data/camoufox_data \
    FOXPROFILE_LOG_DIR=/data/logs

# Runtime libraries for Camoucat/Firefox, fingerprint-chromium, Xvfb (used by
# FOXPROFILE_HEADLESS=virtual) and software Mesa GL.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        fontconfig \
        fonts-dejavu-core \
        fonts-liberation \
        fonts-noto-color-emoji \
        libasound2t64 \
        libatk-bridge2.0-0t64 \
        libatk1.0-0t64 \
        libatspi2.0-0t64 \
        libavcodec60 \
        libcairo-gobject2 \
        libcairo2 \
        libcups2t64 \
        libdbus-1-3 \
        libdbus-glib-1-2 \
        libdrm2 \
        libegl1 \
        libfontconfig1 \
        libfreetype6 \
        libgbm1 \
        libgdk-pixbuf-2.0-0 \
        libgl1 \
        libgl1-mesa-dri \
        libglib2.0-0t64 \
        libgles2 \
        libglx-mesa0 \
        libgtk-3-0t64 \
        libnss3 \
        libnspr4 \
        libpango-1.0-0 \
        libpangocairo-1.0-0 \
        libx11-6 \
        libx11-xcb1 \
        libxau6 \
        libxcb1 \
        libxcomposite1 \
        libxcursor1 \
        libxdamage1 \
        libxdmcp6 \
        libxext6 \
        libxfixes3 \
        libxi6 \
        libxinerama1 \
        libxkbcommon0 \
        libxrandr2 \
        libxrender1 \
        libxshmfence1 \
        libxss1 \
        libxt6t64 \
        libxtst6 \
        python3 \
        python3-venv \
        tini \
        util-linux \
        xvfb \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN python3 -m venv /app/.venv \
    && /app/.venv/bin/pip install --no-cache-dir -r requirements.txt

# Use the base image's UID/GID 1000 account so a bind-mounted /data owned by
# the usual first VPS user works. Rename it for clarity.
RUN usermod --login ronc --comment "RonC Profile" --home /data \
        --shell /usr/sbin/nologin ubuntu \
    && groupmod --new-name ronc ubuntu \
    && usermod --groups ronc ronc \
    && mkdir -p /data/.cache \
    && chown -R ronc:ronc /data

COPY deploy/docker-entrypoint.sh /usr/local/bin/ronc-profile-entrypoint
RUN chmod 0755 /usr/local/bin/ronc-profile-entrypoint

# camoucat fetch installs fpgen's model into fpgen/data inside site-packages;
# let the runtime user own that data directory, not the rest of the package.
RUN FP_GEN_DATA="$(/app/.venv/bin/python -c 'from camoucore.fpgen_model import fpgen_data_dir; d = fpgen_data_dir(); d.mkdir(parents=True, exist_ok=True); print(d)')" \
    && chown -R ronc:ronc "$FP_GEN_DATA"

USER ronc

# Bake the pinned Camoucat build and GeoIP data into /data/.cache. A fresh
# named volume mounted at /data inherits this cache; the entrypoint handles an
# empty bind mount. The Chrome engine downloads on first use as on bare metal.
RUN /app/.venv/bin/python -m camoucat fetch

COPY . .

EXPOSE 8000
VOLUME ["/data"]

ENTRYPOINT ["tini", "--", "/usr/local/bin/ronc-profile-entrypoint"]
CMD ["/app/.venv/bin/python", "-m", "src.server"]
