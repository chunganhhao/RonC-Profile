# Deploying RonC Profile on a VPS (Ubuntu 24.04)

English · [Tiếng Việt](DEPLOY.vi.md)

Run the REST API, panel and MCP behind nginx with HTTPS. Publish only on host loopback. The panel, health and info are public; protected operations require an API token.

## Option A — Docker Compose

Use a clean checkout on Ubuntu 24.04 x86_64 with Docker Engine and Compose v2 supporting `up --wait`. The Debian 13 image runs as UID 1000. Reserve several GB on a private local volume for profiles, Vault files, core staging/backups, logs and browser caches. On first start the entrypoint downloads Camoucat (~1.3 GB), the pinned fpgen model and GeoIP data. It checks the executable, model hashes and database metadata before serving the API.

Run this block only for a new installation. On retry, preserve `.env` and `docker-compose.yml`, verify that `.env` is a private regular file you own with mode `0600`, then resume at build or pull.

```bash
apt-get update
apt-get install -y git curl python3 docker.io docker-buildx docker-compose-v2 nginx certbot python3-certbot-nginx
git clone https://github.com/chunganhhao/RonC-Profile.git /opt/ronc-profile || exit 1
cd /opt/ronc-profile || exit 1
python3 - <<'PY' || exit 1
import os, secrets
os.umask(0o077)
with open(".env", "x") as env:
    print("RONCPROFILE_API_TOKEN=" + secrets.token_urlsafe(32), file=env)
PY
cp -n docker-compose.example.yml docker-compose.yml || exit 1
docker compose build
docker compose up -d --pull never --wait --wait-timeout 1200 || { docker compose logs --tail 60; exit 1; }
endpoint=$(docker compose port ronc-profile 8000)
curl -fsS "http://$endpoint/api/v1/info"    # "headless":"virtual", "auth_required":true
# Store the API token from .env in your password manager.
```

Compose publishes `127.0.0.1:${RONCPROFILE_PORT:-${FOXPROFILE_PORT:-8000}}`; match nginx's upstream to that port. Inside the bridge the API listens on `0.0.0.0:8000`. The health check allows 15 minutes for cold startup. Use `docker compose logs -f` if it times out. A healthy API is not a browser launch test.

For a GitHub API rate limit only, stop the service. With a dedicated short-lived, no-repository-scope token supplied securely in a temporary shell as `GITHUB_TOKEN`, run `docker compose run --rm --no-deps -e GITHUB_TOKEN ronc-profile /bin/true` to warm the cache without starting the API. Close that shell, then repeat the wait command. Never store this token in the project or the long-running service.

For a prebuilt image, before building replace `image:` with `image: ghcr.io/chunganhhao/ronc-profile:latest`, remove the entire `build:` block and use `docker compose pull` instead of `docker compose build`. Log in to GHCR first if the package is private. Only pushes still at the main tip update `:main` and `:latest`. Stable `vX.Y.Z` tags publish only `:X.Y.Z`. Switch any `:X.Y` references to exact versions; minor tags are not updated. PRs and manual runs never publish.

The named volume `ronc-data:/data` survives `docker compose down`; **`down -v` destroys it**. For a fresh bind mount instead, create a new private directory with `install -d -m 700 -o 1000 -g 1000 data` and mount `./data:/data`. Never share this directory with a native instance or an external writer. Keep `HOME=/data`, `RONCPROFILE_DATA_DIR=/data/camoufox_data` and the default cache paths. Do not redirect them through symlinks.

### Security notes (sandboxing & Vault loopback)

- Keep Docker’s default seccomp/AppArmor and the browser sandbox. Validate Xvfb and each engine on your host. If user namespaces are restricted, configure a narrow host policy for Chromium; do not disable confinement globally.
- Vault and paired TOTP require a loopback peer, one loopback Host and loopback Origins when present. The default bridge and a public HTTPS proxy normally return 403 even with a token. Use a native loopback-only install for local Vault access; do not switch this Compose service to host networking. Unpaired TOTP still requires API authorization and applicable session checks. Linux QR import uses zxing-cpp and Pillow.

### Browser profile locks after a restart

When a container is killed or rolled out, Chromium can leave `SingletonLock -> <old-hostname>-<pid>` (plus `SingletonCookie` and `SingletonSocket`) in `/data/camoufox_data/<profile>`. A replacement container can get a new hostname, so Chromium fails to launch the profile (exit code 21, `Profile in use` / `on another computer`). Firefox/Camoucat can similarly leave a stale `lock` symlink.

The Docker entrypoint recovers automatically before the API starts:

1. It takes an exclusive `flock` on `$RONCPROFILE_DATA_DIR/.ronc-profile-owner.lock` and keeps it open for the container's lifetime (inherited across `exec`).
2. As the sole owner, it removes only the root-level runtime **symlinks** `SingletonLock`, `SingletonCookie`, `SingletonSocket` (Chromium/Fury) and `lock` (Firefox/Camoucat) in each profile directory. It never follows symlinks and preserves profile data, regular files named like a lock, `.parentlock`, and reserved in-progress import/delete/rename directories.
3. It checks the persistent assets and retries missing downloads once. If an installed build has a broken executable or missing/invalid pinned `application.ini`, stop the service, back up the volume, move only the reported broken build directory outside the browser cache and restart online. Never delete the volume to repair a cache.

**Keep one running container per profile data root.** Do not scale to multiple replicas or mount `ronc-data` into another live container; a second container on the same root refuses to start with `profile data root ... is held by another running container` until the first exits. In Kubernetes use `strategy.type: Recreate` (or a `ReadWriteOncePod` PVC) with one replica. The kernel releases the lock automatically even if a container is force-killed.

To inspect startup logs:

```bash
docker compose logs --tail 100
```

## Option B — Native install (systemd)

### 1. System Packages and Dedicated User

```bash
apt-get update
apt-get install -y git python3-venv xvfb libgtk-3-0t64 libx11-xcb1 libasound2t64 \
  libdbus-glib-1-2 nginx certbot python3-certbot-nginx
useradd --system --create-home --home-dir /opt/ronc-profile --shell /usr/sbin/nologin roncprofile
```

On Ubuntu 22.04, install `libgtk-3-0` and `libasound2` (without the `t64` suffix).

### 2. Source Code, Dependencies, and Browser

```bash
runuser -u roncprofile -- bash -c '
cd /opt/ronc-profile
git clone https://github.com/chunganhhao/RonC-Profile.git app
cd app
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m camoucat fetch
'
```

On shared VPS/cloud IPs, anonymous GitHub API requests can hit `HTTP 403 rate limit exceeded` during `camoucat fetch`. Pass a personal access token (no repository scopes required) to avoid rate limits:

```bash
GITHUB_TOKEN=<token> .venv/bin/python -m camoucat fetch
```

### 3. Configuration

```bash
TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
cat > /opt/ronc-profile/app/.env <<EOF
RONCPROFILE_API_TOKEN=$TOKEN
RONCPROFILE_HEADLESS=virtual
RONCPROFILE_API_HOST=127.0.0.1
RONCPROFILE_API_PORT=8000
EOF
# Legacy FOXPROFILE_* variable names remain supported as fallback.
chown roncprofile:roncprofile /opt/ronc-profile/app/.env && chmod 600 /opt/ronc-profile/app/.env
chmod 750 /opt/ronc-profile
echo "Token: $TOKEN"   # store in a password manager
```

### 4. systemd Service

```bash
cp deploy/ronc-profile.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now ronc-profile
curl -s http://127.0.0.1:8000/api/v1/info    # "headless":"virtual", "auth_required":true
```

## nginx + HTTPS

See [deploy/nginx-ronc-profile.conf](../deploy/nginx-ronc-profile.conf). If nginx already serves other sites on this host, add a separate site file, run `nginx -t` before reloading, and do not enable a firewall without verifying existing services.

Verify:

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://<domain>/                  # 200
curl -s -o /dev/null -w "%{http_code}\n" https://<domain>/api/v1/profiles   # 401
curl -s -m 5 http://<ip>:8000/ || echo "Port 8000 closed to the internet (expected)"
```

## Running the Native Desktop Window on Linux (Optional)

If you want the native `pywebview` desktop window (`python -m src.webview_app`) instead of headless server mode, install GTK 3 and WebKitGTK bindings and create the virtualenv with system site packages:

```bash
apt-get install -y python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1 dbus-x11
python3 -m venv --system-site-packages .venv
```

If `.venv` uses a different Python minor version than the system `python3` (for example, Python 3.12 on Ubuntu 22.04 where system `python3-gi` targets 3.10), install the GI/Cairo build headers and build `PyGObject` + `pycairo` inside `.venv`:

```bash
apt-get install -y libgirepository1.0-dev libcairo2-dev python3-gi-cairo
.venv/bin/pip install PyGObject pycairo
```

To register the **RonC Profile** icon and name in the Linux app menu and X11/Wayland dock:

```bash
.venv/bin/python -m src.desktop_shortcut
```

## Updating

Docker Compose (built from source):

```bash
cd /opt/ronc-profile
git pull
docker compose build
docker compose up -d --pull never --wait --wait-timeout 1200 || { docker compose logs --tail 60; exit 1; }
```

Docker Compose (prebuilt GHCR image):

```bash
cd /opt/ronc-profile
docker compose pull
docker compose up -d --pull never --wait --wait-timeout 1200 || { docker compose logs --tail 60; exit 1; }
```

Native install:

```bash
runuser -u roncprofile -- git -C /opt/ronc-profile/app pull
systemctl restart ronc-profile
```

Running `git` as `root` inside the `roncprofile` user's directory triggers a "dubious ownership" error, so always use `runuser` for the native install.

## Note on VPS IP Reputation

VPS IPs belong to datacenter ranges. Cloudflare and many websites detect this, so even with a clean fingerprint and matching timezone, Turnstile often shows a checkbox instead of auto-passing. Use residential or mobile (4G/5G) proxies for VPS profiles; the **Check IP** button in the profile dialog warns when an exit IP is flagged as datacenter/hosting.
