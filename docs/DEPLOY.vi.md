# Triển khai RonC Profile lên VPS (Ubuntu 24.04)

[English](DEPLOY.md) · Tiếng Việt

Chạy RonC Profile ở chế độ server (API, web panel, MCP) phía sau nginx có HTTPS, dưới một user hệ thống riêng. Cổng 8000 chỉ nghe trên `127.0.0.1`; mọi truy cập từ ngoài đi qua nginx và cần API token.

## 1. Gói hệ thống và user riêng

```bash
apt-get update
apt-get install -y git python3-venv xvfb libgtk-3-0t64 libx11-xcb1 libasound2t64 \
  libdbus-glib-1-2 certbot python3-certbot-nginx
useradd --system --create-home --home-dir /opt/ronc-profile --shell /usr/sbin/nologin roncprofile
```

Ubuntu 22.04: dùng `libgtk-3-0` và `libasound2` (không có hậu tố `t64`).

## 2. Code, thư viện, trình duyệt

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

## 3. Cấu hình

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

## 4. Service

```bash
cp deploy/ronc-profile.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now ronc-profile
curl -s http://127.0.0.1:8000/api/v1/info    # "headless":"virtual", "auth_required":true
```

## 5. nginx + HTTPS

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

```bash
runuser -u roncprofile -- git -C /opt/ronc-profile/app pull
systemctl restart ronc-profile
```

Chạy `git` bằng root trên thư mục của user `roncprofile` sẽ bị từ chối ("dubious ownership"), nên luôn dùng `runuser`.

## Lưu ý về IP của VPS

IP của VPS thuộc dải datacenter. Cloudflare và nhiều trang khác nhận ra điều này, nên dù vân tay sạch và múi giờ khớp IP, Turnstile thường vẫn hiện checkbox thay vì tự qua. Profile chạy trên VPS nên dùng proxy residential hoặc 4G; nút **Kiểm tra IP** trong hộp thoại profile sẽ cảnh báo khi IP bị gắn nhãn datacenter/hosting.
