# syntax=docker/dockerfile:1

FROM debian:13-slim

# shortcut: keep image ENV defaults as lower-precedence FOXPROFILE_* until legacy fallback
# is dropped in a future major release, so both docker run -e RONCPROFILE_* and legacy
# -e FOXPROFILE_* override them cleanly while docker exec / --entrypoint /bin/sh keep /data/* paths.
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
    FOXPROFILE_TOTP_VAULT_FILE=/data/totp_vault.json \
    FOXPROFILE_SECRETS_VAULT_FILE=/data/secrets_vault.json \
    FOXPROFILE_PREFERENCES_FILE=/data/preferences.json \
    FOXPROFILE_DATA_DIR=/data/camoufox_data \
    FOXPROFILE_LOG_DIR=/data/logs \
    FOXPROFILE_CHROME_HOME=/data/.cache/foxprofile/chrome \
    FOXPROFILE_CORE_HOME=/data/core-staging \
    FOXPROFILE_CORE_BACKUP_HOME=/data/core-backups \
    FOXPROFILE_TUNNEL_HOME=/data/tunnels

# Runtime libraries for Camoucat/Firefox, fingerprint-chromium/Fury, Xvfb
# (used by RONCPROFILE_HEADLESS=virtual), and software Mesa GL.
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
        libavcodec61 \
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

# Stable UID/GID 1000 so a bind-mounted /data owned by the usual first VPS
# user works.
RUN groupadd --gid 1000 ronc \
    && useradd --uid 1000 --gid 1000 --comment "RonC Profile" --no-create-home \
        --home-dir /data --shell /usr/sbin/nologin ronc \
    && mkdir -p /data/.cache/fpgen \
    && chown -R ronc:ronc /data

COPY deploy/docker-entrypoint.sh /usr/local/bin/ronc-profile-entrypoint
COPY deploy/clean-profile-locks.sh /usr/local/bin/clean-profile-locks.sh
COPY deploy/check-browser-assets.py /usr/local/bin/check-browser-assets.py
RUN chmod 0755 /usr/local/bin/ronc-profile-entrypoint /usr/local/bin/clean-profile-locks.sh \
    && chmod 0644 /usr/local/bin/check-browser-assets.py

# Persist fpgen's pinned model inside /data so container recreates reuse it
# instead of re-downloading into /app/.venv on every upgrade.
RUN FP_GEN_DATA="$(/app/.venv/bin/python -c 'from camoucore.fpgen_model import fpgen_data_dir; print(fpgen_data_dir())')" \
    && rm -rf "$FP_GEN_DATA" \
    && ln -s /data/.cache/fpgen "$FP_GEN_DATA"

# Keep application files root-owned and world-readable (even if built from a
# umask 077 checkout). Only /data and private temp space need writes by ronc.
COPY LICENSE THIRD_PARTY_NOTICES.md ronc_profile_mcp.py ./
COPY chrome_engine/ ./chrome_engine/
COPY src/ ./src/
RUN chmod -R a+rX /app/LICENSE /app/THIRD_PARTY_NOTICES.md /app/ronc_profile_mcp.py /app/chrome_engine /app/src

USER ronc

EXPOSE 8000
VOLUME ["/data"]

ENTRYPOINT ["tini", "--", "/usr/local/bin/ronc-profile-entrypoint"]
CMD ["/app/.venv/bin/python", "-m", "src.server"]
