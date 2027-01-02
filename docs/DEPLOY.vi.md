# Triển khai RonC Profile lên VPS (Ubuntu 24.04)

[English](DEPLOY.md) · Tiếng Việt

Chạy REST API, web panel và MCP sau nginx có HTTPS. Chỉ mở cổng trên loopback của host. Web panel, health và info là công khai; thao tác được bảo vệ cần API token.

## Cách A — Docker Compose

Dùng bản clone sạch trên Ubuntu 24.04 x86_64 với Docker Engine và Compose v2 hỗ trợ `up --wait`. Image Debian 13 chạy bằng UID 1000. Dành vài GB trên volume riêng để lưu profile, Vault, core staging/backup, log và cache trình duyệt. Lần đầu, entrypoint tải Camoucat (~1,3 GB), model fpgen cố định và GeoIP. Trước khi mở API, nó kiểm tra file thực thi, mã băm model và metadata cơ sở dữ liệu.

Chỉ chạy khối sau khi cài mới. Nếu thử lại, giữ nguyên `.env` và `docker-compose.yml`, kiểm tra `.env` là file thường riêng của bạn với quyền `0600`, rồi tiếp tục từ bước build hoặc pull.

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
# Lưu API token trong .env vào trình quản lý mật khẩu.
```

Compose mở cổng `127.0.0.1:${RONCPROFILE_PORT:-${FOXPROFILE_PORT:-8000}}`; đặt upstream nginx theo cổng đó. Trong mạng bridge, API nghe tại `0.0.0.0:8000`. Health check dành 15 phút cho lần tải đầu. Nếu quá hạn, xem `docker compose logs -f`. API báo healthy chưa chứng minh trình duyệt khởi chạy được.

Chỉ khi gặp giới hạn GitHub API: dừng service. Trong shell tạm có biến `GITHUB_TOKEN` riêng, ngắn hạn, không cấp quyền repo, chạy `docker compose run --rm --no-deps -e GITHUB_TOKEN ronc-profile /bin/true` để tải cache mà không mở API. Đóng shell đó rồi chạy lại lệnh chờ healthy. Không lưu token này trong dự án hoặc service dài hạn.

Muốn dùng image dựng sẵn, trước khi build hãy đổi dòng `image:` thành `image: ghcr.io/chunganhhao/ronc-profile:latest`, bỏ toàn bộ khối `build:` và thay `docker compose build` bằng `docker compose pull`. Đăng nhập GHCR trước nếu package là private. Chỉ push còn trùng với commit hiện tại của main mới cập nhật `:main` và `:latest`. Tag ổn định `vX.Y.Z` chỉ phát hành `:X.Y.Z`. Nếu đang dùng `:X.Y`, hãy chuyển sang phiên bản đầy đủ vì tag minor không còn được cập nhật. PR và chạy thủ công không phát hành.

Volume `ronc-data:/data` vẫn còn sau `docker compose down`; **`down -v` xóa volume này**. Nếu muốn dùng bind mount mới, tạo thư mục riêng bằng `install -d -m 700 -o 1000 -g 1000 data` rồi gắn `./data:/data`. Không cho bản native hay tiến trình khác ghi chung. Giữ `HOME=/data`, `RONCPROFILE_DATA_DIR=/data/camoufox_data` và cache mặc định. Không chuyển hướng bằng symlink.

### Lưu ý bảo mật (sandbox & Vault loopback)

- Giữ seccomp/AppArmor mặc định và sandbox của trình duyệt. Kiểm tra Xvfb và từng engine trên host. Nếu user namespace bị hạn chế, cấu hình chính sách riêng cho Chromium; không tắt bảo vệ toàn hệ thống.
- Vault và TOTP đã ghép đôi yêu cầu peer loopback, đúng một Host loopback và mọi Origin gửi kèm cũng phải là loopback. Qua bridge mặc định hoặc proxy HTTPS công khai thường nhận 403 dù có token. Muốn dùng Vault cục bộ, dùng bản native chỉ nghe trên loopback; không đổi service Compose này sang mạng host. TOTP chưa ghép đôi vẫn cần API token và phiên hợp lệ theo từng route. Nhập QR trên Linux dùng zxing-cpp và Pillow.

### Khóa profile trình duyệt sau khi khởi động lại

Khi container bị kill hoặc rollout, Chromium có thể để lại `SingletonLock -> <hostname-cũ>-<pid>` (cùng `SingletonCookie` và `SingletonSocket`) trong `/data/camoufox_data/<profile>`. Khi tạo lại, container có thể nhận hostname mới nên Chromium báo `Profile in use` / `on another computer` (exit code 21). Firefox/Camoucat cũng có thể để lại symlink `lock` cũ.

Entrypoint Docker tự khắc phục trước khi API chạy:

1. Giữ `flock` độc quyền trên `$RONCPROFILE_DATA_DIR/.ronc-profile-owner.lock` suốt vòng đời container (kế thừa qua `exec`).
2. Khi đã giữ quyền sở hữu duy nhất, chỉ xóa các **symlink** runtime `SingletonLock`, `SingletonCookie`, `SingletonSocket` (Chromium/Fury) và `lock` (Firefox/Camoucat) ở thư mục gốc của từng profile. Không đi theo symlink, giữ nguyên dữ liệu profile, tệp thường trùng tên khóa, `.parentlock` và các thư mục import/xóa/đổi tên đang dở.
3. Entrypoint kiểm tra cache và thử tải một lần nếu thiếu dữ liệu. Nếu file thực thi bị hỏng hoặc `application.ini` bị thiếu, lỗi hay sai phiên bản, dừng service, sao lưu volume, chuyển riêng thư mục bản lỗi ghi trong log ra ngoài cache trình duyệt rồi khởi động lại khi có mạng. Không xóa volume để sửa cache.

**Chỉ chạy một container cho mỗi thư mục dữ liệu profile.** Không scale nhiều replica hoặc gắn `ronc-data` vào container khác đang chạy; container thứ hai trên cùng thư mục sẽ từ chối chạy với lỗi `profile data root ... is held by another running container` cho tới khi container đầu thoát. Trên Kubernetes dùng `strategy.type: Recreate` (hoặc PVC `ReadWriteOncePod`) với 1 replica. Kernel tự nhả khóa ngay cả khi container bị force-kill.

Kiểm tra log khởi động:

```bash
docker compose logs --tail 100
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
RONCPROFILE_API_TOKEN=$TOKEN
RONCPROFILE_HEADLESS=virtual
RONCPROFILE_API_HOST=127.0.0.1
RONCPROFILE_API_PORT=8000
EOF
# Biến cũ FOXPROFILE_* vẫn được hỗ trợ làm fallback.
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
docker compose up -d --pull never --wait --wait-timeout 1200 || { docker compose logs --tail 60; exit 1; }
```

Docker Compose (dùng image dựng sẵn từ GHCR):

```bash
cd /opt/ronc-profile
docker compose pull
docker compose up -d --pull never --wait --wait-timeout 1200 || { docker compose logs --tail 60; exit 1; }
```

Cài native:

```bash
runuser -u roncprofile -- git -C /opt/ronc-profile/app pull
systemctl restart ronc-profile
```

Chạy `git` bằng root trên thư mục của user `roncprofile` sẽ bị từ chối ("dubious ownership"), nên với bản cài native luôn dùng `runuser`.

## Lưu ý về IP của VPS

IP của VPS thuộc dải datacenter. Cloudflare và nhiều trang khác nhận ra điều này, nên dù vân tay sạch và múi giờ khớp IP, Turnstile thường vẫn hiện checkbox thay vì tự qua. Profile chạy trên VPS nên dùng proxy residential hoặc 4G; nút **Kiểm tra IP** trong hộp thoại profile sẽ cảnh báo khi IP bị gắn nhãn datacenter/hosting.
