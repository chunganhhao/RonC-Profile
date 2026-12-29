# Deploying RonC Profile on a VPS (Ubuntu 24.04)

English · [Tiếng Việt](DEPLOY.vi.md)

Run RonC Profile in server mode (REST API, web panel, MCP) behind nginx with HTTPS. Choose Docker Compose (recommended) or a native systemd install. In both setups, port `8000` is reachable only on `127.0.0.1`; all external traffic goes through nginx and requires an API token.

## Option A — Docker Compose (recommended)

Requires an x86_64 Linux host with Docker Engine and the Compose plugin. The image uses Debian 13 slim with Python, Xvfb, and browser libraries, and runs as non-root UID 1000. The pinned Camoucat browser, GeoIP database, and `fpgen` model are downloaded into the persistent `/data` volume on first start (not baked into the image), so the image stays small, builds are fast, and container recreates reuse the cached assets. Profiles, Vault files (`totp_vault.json`, `secrets_vault.json`), core staging/backups, and logs also live inside `/data`. Reserve a few GB of disk for the data volume.

```bash
apt-get update
apt-get install -y git curl docker.io docker-compose-v2 nginx certbot python3-certbot-nginx
git clone https://github.com/chunganhhao/RonC-Profile.git /opt/ronc-profile
cd /opt/ronc-profile
cp docker-compose.example.yml docker-compose.yml
TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
cat > .env <<EOF
FOXPROFILE_API_TOKEN=$TOKEN
# Optional: pass a personal access token (no repo scopes needed) to avoid
# GitHub API HTTP 403 rate limits during the first-start Camoucat download.
# GITHUB_TOKEN=<token>
EOF
chmod 600 .env
docker compose build
docker compose up -d
docker compose ps
curl -s http://127.0.0.1:8000/api/v1/info    # "headless":"virtual", "auth_required":true
echo "Token: $TOKEN"   # store in a password manager
```

The example binds port `8000` to `127.0.0.1` only, keeps profiles, logs, Vault files, and browser caches in the `ronc-data` volume mounted at `/data`, and raises `/dev/shm` for browsers. `docker compose up -d` returns while the first start downloads the Camoucat browser (~1.3 GB), `fpgen` model, and GeoIP database; follow progress with `docker compose logs -f` and wait for `docker compose ps` to report `healthy`. `FOXPROFILE_HEADLESS` defaults to `virtual`; override it under `environment` in `docker-compose.yml`.

Prebuilt images are published to GHCR by the `Docker image` workflow: `:latest` and `:main` are updated only on pushes to `main`, while `vX.Y.Z` release tags publish `:X.Y.Z` and `:X.Y` without overwriting `:latest`. To deploy without building on the VPS, set `image: ghcr.io/chunganhhao/ronc-profile:latest` in `docker-compose.yml`, remove the `build:` block, then run `docker compose pull && docker compose up -d`. If the package is private, run `docker login ghcr.io` first or make it public in the repository's Packages settings.

The `ronc-data` volume survives rebuilds and `docker compose down`, while `docker compose down -v` deletes profiles, Vault data, and cached assets; normal restarts and image upgrades reuse `/data`. To use a host directory instead, change the volume line to `./data:/data` and run `mkdir -p data && chown -R 1000:1000 data` first.

### Security notes (sandboxing & Vault loopback)

- **Default `seccomp` / `AppArmor` stay enabled:** `docker-compose.example.yml` sets only `no-new-privileges:true` and does **not** weaken Docker's default `seccomp` or `AppArmor` profiles. This works out of the box for Camoucat. If you opt into the Chrome/Chromium engine on a host whose kernel/AppArmor policy blocks unprivileged user namespaces (for example Ubuntu 24.04), configure the required user-namespace profile separately instead of disabling `seccomp`/`AppArmor` globally for every deployment.
- **Vault routes are loopback-only by design:** `/api/v1/vault*` and paired `/api/v1/totp*` strictly require a loopback peer IP and loopback `Host` header. Requests sent across Docker bridge NAT (including `http://127.0.0.1:8000` published from a bridge container) or through a public HTTPS reverse proxy intentionally return `403`. Use Vault from the host via a native local install, or — on Linux when intentionally exposing only loopback — with `network_mode: host` and `FOXPROFILE_API_HOST=127.0.0.1` (never over the public internet).

### Browser profile locks after a restart

When a container is killed or rolled out, Chromium can leave `SingletonLock -> <old-hostname>-<pid>` (plus `SingletonCookie` and `SingletonSocket`) in `/data/camoufox_data/<profile>`. After a restart the container gets a new hostname, so Chromium fails to launch the profile (exit code 21, `Profile in use` / `on another computer`). Firefox/Camoucat can similarly leave a stale `lock` symlink.

The Docker entrypoint recovers automatically before the API starts:

1. It takes an exclusive `flock` on `$FOXPROFILE_DATA_DIR/.ronc-profile-owner.lock` and keeps it open for the container's lifetime (inherited across `exec`).
2. As the sole owner, it removes only the root-level runtime **symlinks** `SingletonLock`, `SingletonCookie`, `SingletonSocket` (Chromium/Fury) and `lock` (Firefox/Camoucat) in each profile directory. It never follows symlinks and preserves profile data, regular files named like a lock, `.parentlock`, and reserved in-progress import/delete/rename directories.
3. It then starts the server normally.

**Keep one running container per profile data root.** Do not scale to multiple replicas or mount `ronc-data` into another live container; a second container on the same root refuses to start with `profile data root ... is held by another running container` until the first exits. In Kubernetes use `strategy.type: Recreate` (or a `ReadWriteOncePod` PVC) with one replica. The kernel releases the lock automatically even if a container is force-killed.

To inspect startup logs:

```bash
docker compose logs | grep -E '\[entrypoint\]|\[profile-locks\]'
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
FOXPROFILE_API_TOKEN=$TOKEN
FOXPROFILE_HEADLESS=virtual
FOXPROFILE_API_HOST=127.0.0.1
FOXPROFILE_API_PORT=8000
EOF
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
docker compose up -d
```

Docker Compose (prebuilt GHCR image):

```bash
cd /opt/ronc-profile
docker compose pull
docker compose up -d
```

Native install:

```bash
runuser -u roncprofile -- git -C /opt/ronc-profile/app pull
systemctl restart ronc-profile
```

Running `git` as `root` inside the `roncprofile` user's directory triggers a "dubious ownership" error, so always use `runuser` for the native install.

## Note on VPS IP Reputation

VPS IPs belong to datacenter ranges. Cloudflare and many websites detect this, so even with a clean fingerprint and matching timezone, Turnstile often shows a checkbox instead of auto-passing. Use residential or mobile (4G/5G) proxies for VPS profiles; the **Check IP** button in the profile dialog warns when an exit IP is flagged as datacenter/hosting.
