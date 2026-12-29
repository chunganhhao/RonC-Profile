# Triển khai RonC Profile lên VPS (Ubuntu 24.04)

[English](DEPLOY.md) · Tiếng Việt

Chạy RonC Profile ở chế độ server (REST API, web panel, MCP) phía sau nginx có HTTPS. Chọn Docker Compose (khuyến nghị) hoặc cài native bằng systemd. Ở cả hai cách, cổng `8000` chỉ nghe trên `127.0.0.1`; mọi truy cập từ ngoài đi qua nginx và cần API token.

## Cách A — Docker Compose (khuyến nghị)

Cần VPS Linux x86_64 có Docker Engine và Compose plugin. Image dựng trên nền Debian 13 slim kèm Python, Xvfb và thư viện trình duyệt, chạy bằng user không phải root (UID 1000). Bản Camoucat cố định, cơ sở dữ liệu GeoIP và model `fpgen` được tải vào volume bền vững `/data` ở lần khởi động đầu tiên (không bake sẵn vào image) nên image gọn, build nhanh và khi tạo lại container vẫn dùng lại cache cũ. Profile, file Vault (`totp_vault.json`, `secrets_vault.json`), core staging/backups và log cũng nằm trong `/data`. Nên chừa vài GB ổ đĩa cho volume dữ liệu.

```bash
apt-get update
apt-get install -y git curl docker.io docker-compose-v2 nginx certbot python3-certbot-nginx
git clone https://github.com/chunganhhao/RonC-Profile.git /opt/ronc-profile
cd /opt/ronc-profile
cp docker-compose.example.yml docker-compose.yml
TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
cat > .env <<EOF
FOXPROFILE_API_TOKEN=$TOKEN
# Tùy chọn: personal access token (không cần cấp scope repo) để tránh lỗi
# GitHub API HTTP 403 rate limit khi tải Camoucat ở lần chạy đầu.
# GITHUB_TOKEN=<token>
EOF
chmod 600 .env
docker compose build
docker compose up -d
docker compose ps
curl -s http://127.0.0.1:8000/api/v1/info    # "headless":"virtual", "auth_required":true
echo "Token: $TOKEN"   # lưu vào trình quản lý mật khẩu
```

Ví dụ này chỉ mở cổng `8000` trên `127.0.0.1`, giữ profile, log, file Vault và cache trình duyệt trong volume `ronc-data` gắn vào `/data`, và tăng `/dev/shm` cho trình duyệt. Lệnh `docker compose up -d` trả về ngay trong khi lần khởi động đầu tải bản Camoucat (~1,3 GB), model `fpgen` và dữ liệu GeoIP; theo dõi bằng `docker compose logs -f` và chờ `docker compose ps` báo `healthy`. `FOXPROFILE_HEADLESS` mặc định là `virtual`; có thể đổi trong `environment` của `docker-compose.yml`.

Image dựng sẵn được workflow `Docker image` phát hành lên GHCR: `:latest` và `:main` chỉ cập nhật khi push lên `main`, còn các tag release `vX.Y.Z` phát hành `:X.Y.Z` và `:X.Y` mà không ghi đè `:latest`. Muốn triển khai không cần build trên VPS, đặt `image: ghcr.io/chunganhhao/ronc-profile:latest` trong `docker-compose.yml`, bỏ khối `build:`, rồi chạy `docker compose pull && docker compose up -d`. Nếu package còn private, chạy `docker login ghcr.io` trước hoặc chuyển sang public trong mục Packages của repository.

Volume `ronc-data` vẫn còn sau khi build lại và sau `docker compose down`; chỉ `docker compose down -v` mới xóa profile, dữ liệu Vault và cache. Khởi động lại bình thường hoặc nâng cấp image đều dùng lại `/data`. Nếu muốn dùng thư mục trên host thay cho volume, đổi dòng volume thành `./data:/data` và chạy trước `mkdir -p data && chown -R 1000:1000 data`.

### Lưu ý bảo mật (sandbox & Vault loopback)

- **Giữ nguyên `seccomp` / `AppArmor` mặc định:** `docker-compose.example.yml` chỉ bật `no-new-privileges:true`, **không** tắt `seccomp` hay `AppArmor` mặc định của Docker. Cấu hình này chạy tốt với Camoucat. Nếu bạn dùng thêm engine Chrome/Chromium trên host chặn unprivileged user namespaces (ví dụ Ubuntu 24.04), hãy cấu hình profile user-namespace riêng thay vì hạ bảo mật mặc định cho mọi bản triển khai.
- **Route Vault chỉ cho phép loopback theo thiết kế:** `/api/v1/vault*` và `/api/v1/totp*` khi đã ghép đôi bắt buộc peer IP là loopback và `Host` header là loopback. Yêu cầu đi qua cầu mạng Docker bridge (kể cả `http://127.0.0.1:8000` được publish từ container bridge) hoặc qua reverse proxy HTTPS công khai sẽ chủ động trả về `403`. Hãy dùng Vault ở bản cài native trên máy local, hoặc trên Linux (khi chủ đích chỉ mở loopback) dùng `network_mode: host` và `FOXPROFILE_API_HOST=127.0.0.1` (tuyệt đối không mở ra Internet).

### Khóa profile trình duyệt sau khi khởi động lại

Khi container bị kill hoặc rollout, Chromium có thể để lại `SingletonLock -> <hostname-cũ>-<pid>` (cùng `SingletonCookie` và `SingletonSocket`) trong `/data/camoufox_data/<profile>`. Khi khởi động lại container nhận hostname mới nên Chromium báo `Profile in use` / `on another computer` (exit code 21). Firefox/Camoucat cũng có thể để lại symlink `lock` cũ.

Entrypoint Docker tự khắc phục trước khi API chạy:

1. Giữ `flock` độc quyền trên `$FOXPROFILE_DATA_DIR/.ronc-profile-owner.lock` suốt vòng đời container (kế thừa qua `exec`).
2. Khi đã giữ quyền sở hữu duy nhất, chỉ xóa các **symlink** runtime `SingletonLock`, `SingletonCookie`, `SingletonSocket` (Chromium/Fury) và `lock` (Firefox/Camoucat) ở thư mục gốc của từng profile. Không đi theo symlink, giữ nguyên dữ liệu profile, tệp thường trùng tên khóa, `.parentlock` và các thư mục import/xóa/đổi tên đang dở.
3. Sau đó khởi động server như bình thường.

**Chỉ chạy một container cho mỗi thư mục dữ liệu profile.** Không scale nhiều replica hoặc gắn `ronc-data` vào container khác đang chạy; container thứ hai trên cùng thư mục sẽ từ chối chạy với lỗi `profile data root ... is held by another running container` cho tới khi container đầu thoát. Trên Kubernetes dùng `strategy.type: Recreate` (hoặc PVC `ReadWriteOncePod`) với 1 replica. Kernel tự nhả khóa ngay cả khi container bị force-kill.

Kiểm tra log khởi động:

```bash
docker compose logs | grep -E '\[entrypoint\]|\[profile-locks\]'
```

## Cách B — Cài native (systemd)

### 1. Gói hệ thống và user riêng

```bash
apt-get update
apt-get install -y git python3-venv xvfb libgtk-3-0t64 libx11-xcb1 libasound2t64 \
  libdbus-glib-1-2 nginx certbot python3-certbot-nginx
useradd --system --create-home --home-dir /opt/ronc-profile --shell /usr/sbin/nologin roncprofile
```

Ubuntu 22.04: dùng `libgtk-3-0` và `libasound2` (không có hậu tố `t64`).

### 2. Code, thư viện, trình duyệt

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

Trên IP VPS/cloud dùng chung, lệnh `camoucat fetch` có thể bị giới hạn quota GitHub API ẩn danh (`HTTP 403 rate limit exceeded`). Truyền thêm một personal access token (không cần cấp scope repo nào) để tránh rate limit:

```bash
GITHUB_TOKEN=<token> .venv/bin/python -m camoucat fetch
```

### 3. Cấu hình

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
echo "Token: $TOKEN"   # lưu vào trình quản lý mật khẩu
```

### 4. Service

```bash
cp deploy/ronc-profile.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now ronc-profile
curl -s http://127.0.0.1:8000/api/v1/info    # "headless":"virtual", "auth_required":true
```

## nginx + HTTPS

Xem [deploy/nginx-ronc-profile.conf](../deploy/nginx-ronc-profile.conf). Nếu máy đã có nginx phục vụ site khác, chỉ thêm file site mới, chạy `nginx -t` trước khi reload, và không bật firewall khi chưa kiểm tra các dịch vụ đang chạy.

Kiểm tra:

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://<domain>/                  # 200
curl -s -o /dev/null -w "%{http_code}\n" https://<domain>/api/v1/profiles   # 401
curl -s -m 5 http://<ip>:8000/ || echo "8000 đóng với Internet (đúng)"
```

## Chạy cửa sổ desktop native trên Linux (Tùy chọn)

Nếu muốn chạy cửa sổ desktop `pywebview` native (`python -m src.webview_app`) thay vì chế độ server headless, cài thêm gói GTK 3 + WebKitGTK và tạo `.venv` với `--system-site-packages`:

```bash
apt-get install -y python3-gi gir1.2-gtk-3.0 gir1.2-webkit2-4.1 dbus-x11
python3 -m venv --system-site-packages .venv
```

Nếu `.venv` dùng phiên bản Python khác với `python3` hệ thống (ví dụ Python 3.12 trên Ubuntu 22.04 khi `python3-gi` mặc định đi với 3.10), cài thêm build headers và build `PyGObject` + `pycairo` trong `.venv`:

```bash
apt-get install -y libgirepository1.0-dev libcairo2-dev python3-gi-cairo
.venv/bin/pip install PyGObject pycairo
```

Để hiện đúng tên **RonC Profile** và logo RC trong app menu và Dock X11/Wayland:

```bash
.venv/bin/python -m src.desktop_shortcut
```

## Cập nhật

Docker Compose (build từ mã nguồn):

```bash
cd /opt/ronc-profile
git pull
docker compose build
docker compose up -d
```

Docker Compose (dùng image dựng sẵn từ GHCR):

```bash
cd /opt/ronc-profile
docker compose pull
docker compose up -d
```

Cài native:

```bash
runuser -u roncprofile -- git -C /opt/ronc-profile/app pull
systemctl restart ronc-profile
```

Chạy `git` bằng root trên thư mục của user `roncprofile` sẽ bị từ chối ("dubious ownership"), nên với bản cài native luôn dùng `runuser`.

## Lưu ý về IP của VPS

IP của VPS thuộc dải datacenter. Cloudflare và nhiều trang khác nhận ra điều này, nên dù vân tay sạch và múi giờ khớp IP, Turnstile thường vẫn hiện checkbox thay vì tự qua. Profile chạy trên VPS nên dùng proxy residential hoặc 4G; nút **Kiểm tra IP** trong hộp thoại profile sẽ cảnh báo khi IP bị gắn nhãn datacenter/hosting.
