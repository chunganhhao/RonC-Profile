# Deploying RonC Profile on a VPS (Ubuntu 24.04)

English · [Tiếng Việt](DEPLOY.vi.md)

Run RonC Profile in server mode (REST API, web panel, MCP) behind nginx with HTTPS under a dedicated system user. Port `8000` binds to `127.0.0.1` only; all external traffic goes through nginx and requires an API token.

## 1. System Packages and Dedicated User

```bash
apt-get update
apt-get install -y git python3-venv xvfb libgtk-3-0t64 libx11-xcb1 libasound2t64 \
  libdbus-glib-1-2 certbot python3-certbot-nginx
useradd --system --create-home --home-dir /opt/ronc-profile --shell /usr/sbin/nologin roncprofile
```

On Ubuntu 22.04, install `libgtk-3-0` and `libasound2` (without the `t64` suffix).

## 2. Source Code, Dependencies, and Browser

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

## 3. Configuration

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

## 4. systemd Service

```bash
cp deploy/ronc-profile.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now ronc-profile
curl -s http://127.0.0.1:8000/api/v1/info    # "headless":"virtual", "auth_required":true
```

## 5. nginx + HTTPS

See [deploy/nginx-ronc-profile.conf](../deploy/nginx-ronc-profile.conf). If nginx already serves other sites on this host, add a separate site file, run `nginx -t` before reloading, and do not enable a firewall without verifying existing services.

Verify:

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://<domain>/                  # 200
curl -s -o /dev/null -w "%{http_code}\n" https://<domain>/api/v1/profiles   # 401
curl -s -m 5 http://<ip>:8000/ || echo "Port 8000 closed to the internet (expected)"
```

## Updating

```bash
runuser -u roncprofile -- git -C /opt/ronc-profile/app pull
systemctl restart ronc-profile
```

Running `git` as `root` inside the `roncprofile` user's directory triggers a "dubious ownership" error, so always use `runuser`.

## Note on VPS IP Reputation

VPS IPs belong to datacenter ranges. Cloudflare and many websites detect this, so even with a clean fingerprint and matching timezone, Turnstile often shows a checkbox instead of auto-passing. Use residential or mobile (4G/5G) proxies for VPS profiles; the **Check IP** button in the profile dialog warns when an exit IP is flagged as datacenter/hosting.
