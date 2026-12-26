# Deploying RonC Profile on a VPS (Ubuntu 24.04)

English · [Tiếng Việt](DEPLOY.vi.md)

Run RonC Profile in server mode (REST API, web panel, MCP) behind nginx with HTTPS. Choose Docker Compose (recommended) or a native systemd install. In both setups, port `8000` is reachable only on `127.0.0.1`; all external traffic goes through nginx and requires an API token.

## Option A — Docker Compose (recommended)

Requires an x86_64 Linux host with Docker Engine and the Compose plugin. The image uses the Debian 13 slim base with Python, Xvfb and browser libraries, and runs as non-root UID 1000. The pinned Camoucat browser, GeoIP data and fpgen model are downloaded into the `ronc-data` volume on first start, so the image stays small and rebuilds are fast; the Chrome engine downloads its browser on first use. Reserve a few GB of disk for the data volume.

```bash
apt-get update
apt-get install -y docker.io docker-compose-v2 nginx certbot python3-certbot-nginx
git clone https://github.com/chunganhhao/RonC-Profile.git /opt/ronc-profile
cd /opt/ronc-profile
cp docker-compose.example.yml docker-compose.yml
TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
cat > .env <<EOF
FOXPROFILE_API_TOKEN=$TOKEN
EOF
chmod 600 .env
docker compose build
docker compose up -d
docker compose ps
curl -s http://127.0.0.1:8000/api/v1/info    # "headless":"virtual", "auth_required":true
echo "Token: $TOKEN"   # store in a password manager
```

The example binds port `8000` to `127.0.0.1` only, keeps profiles, logs and the browser cache in the `ronc-data` volume mounted at `/data`, and raises `/dev/shm` for the browsers. `docker compose up -d` returns while the first start downloads the Camoucat browser (~1.3 GB); follow it with `docker compose logs -f` and wait for `docker compose ps` to show healthy. `FOXPROFILE_HEADLESS` defaults to `virtual`; override it under `environment` in `docker-compose.yml`. The Chrome engine's Chromium sandbox needs user namespaces, so the example sets `seccomp:unconfined` and `apparmor:unconfined`; remove those two lines if you only use Camoufox profiles.

Prebuilt images are published to GHCR by the `Docker image` workflow: `:latest` and `:main` on pushes to `main`, and `:X.Y.Z` / `:X.Y` on `vX.Y.Z` tags. To deploy without building on the VPS, set `image: ghcr.io/chunganhhao/ronc-profile:latest` in `docker-compose.yml`, remove the `build:` block, then run `docker compose pull && docker compose up -d`. If the package is private, run `docker login ghcr.io` first or make it public in the repository's Packages settings.

Follow the logs with `docker compose logs -f`. The `ronc-data` volume survives rebuilds and `docker compose down`, while `docker compose down -v` deletes profiles and the browser cache; restarts reuse the cached browser. To use a host directory instead, change the volume line to `./data:/data` and run `mkdir -p data && chown -R 1000:1000 data` first.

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

## Updating

Docker Compose:

```bash
cd /opt/ronc-profile
git pull
docker compose build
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
