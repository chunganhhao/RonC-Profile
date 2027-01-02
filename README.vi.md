<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="src/assets/icon.png" />
    <source media="(prefers-color-scheme: light)" srcset="src/assets/logo-light.png" />
    <img src="src/assets/icon.png" width="104" alt="RonC Profile logo" />
  </picture>

  <h1>RonC Profile</h1>
  <p><strong>Quản lý nhiều profile trình duyệt chống phát hiện — miễn phí, mã nguồn mở, hai engine</strong></p>
  <p>
    Fingerprint thiết bị cố định, cookie &amp; proxy riêng · <strong>Camoufox / Camoucat (Firefox 159)</strong> &amp; <strong>Chrome (Fury / fingerprint-chromium)</strong><br />
    Kho Mật khẩu &amp; 2FA hợp nhất · Giao diện Obra Nova Sáng / Tối (EN / VI) · Desktop Native, VPS Panel, REST API &amp; 31 Tool MCP
  </p>

  <p>
    <a href="https://github.com/chunganhhao/RonC-Profile/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/chunganhhao/RonC-Profile/ci.yml?branch=main&style=flat-square&label=CI" alt="CI" /></a>
    <a href="https://github.com/chunganhhao/RonC-Profile/releases/latest"><img src="https://img.shields.io/github/v/release/chunganhhao/RonC-Profile?style=flat-square&label=release&color=2563eb" alt="Release" /></a>
    <img src="https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+" />
    <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Windows%20%7C%20Linux-475569?style=flat-square" alt="macOS | Windows | Linux" />
    <a href="LICENSE"><img src="https://img.shields.io/github/license/chunganhhao/RonC-Profile?style=flat-square&color=059669" alt="MIT License" /></a>
  </p>

  <p><a href="README.md">English</a> · <strong>Tiếng Việt</strong></p>
  <p>
    <a href="#giao-diện-sáng--tối">Xem giao diện</a> ·
    <a href="#tính-năng">Tính năng</a> ·
    <a href="#bắt-đầu-nhanh">Bắt đầu nhanh</a> ·
    <a href="#kho-hợp-nhất--2fa-authenticator">Kho &amp; 2FA</a> ·
    <a href="#mcp-cho-ai-điều-khiển-trình-duyệt">MCP</a> ·
    <a href="#rest-api">REST API</a> ·
    <a href="#đóng-góp">Đóng góp</a>
  </p>
</div>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/main.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/images/main-light.png" />
    <img src="docs/images/main.png" alt="Giao diện RonC Profile Obra Nova" width="100%" />
  </picture>
</p>

RonC Profile giúp quản lý các profile trình duyệt chống phát hiện ngay trên máy cá nhân hoặc VPS — giải pháp tự host thay thế các antidetect browser trả phí như GoLogin, GPM hay MoreLogin. Mỗi profile tách biệt hoàn toàn fingerprint thiết bị, cookie, proxy, timezone, locale và extension Chromium. Engine mặc định chạy trên **Camoufox / Camoucat** ([camoucat](https://github.com/daijro/camoucat) + [camoucore](https://github.com/CamouBrowser/camoucore), Firefox 159) giả lập ở tầng mã nguồn; đồng thời tích hợp sẵn engine **Chrome** dùng [Fury](https://github.com/furyteamtop/fury-antidetect-browser) (Chromium 158 mặc định trên macOS Apple Silicon, 159 đã staging cho macOS &amp; Windows) và [fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium) (Chromium 148, mặc định trên Windows/Linux và legacy).

> [!NOTE]
> RonC Profile được fork từ [FoxProfile](https://github.com/chienbm98/foxprofile) của [chienbm98](https://github.com/chienbm98) (giấy phép MIT). Thông tin tác giả gốc, bản quyền và giấy phép MIT được giữ nguyên; xem [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) để biết đầy đủ các nguồn upstream và license bên thứ ba. Các biến cấu hình cũ (`FOXPROFILE_*` fallback) và đường dẫn dữ liệu vẫn giữ tương thích.

## Mục lục

- [Giao diện Sáng & Tối](#giao-diện-sáng--tối)
- [Tính năng](#tính-năng)
- [Yêu cầu](#yêu-cầu)
- [Bắt đầu nhanh](#bắt-đầu-nhanh)
- [Kho hợp nhất & 2FA Authenticator](#kho-hợp-nhất--2fa-authenticator)
- [Timezone, locale và Kiểm tra IP](#timezone-locale-và-kiểm-tra-ip)
- [Chế độ server, web panel và xem màn hình từ xa](#chế-độ-server-web-panel-và-xem-màn-hình-từ-xa)
- [MCP: cho AI điều khiển trình duyệt](#mcp-cho-ai-điều-khiển-trình-duyệt)
- [Engine Chrome](#engine-chrome)
- [Quản lý core an toàn](#quản-lý-core-an-toàn)
- [Cookie và fingerprint](#cookie-và-fingerprint)
- [Cấu hình](#cấu-hình)
- [REST API](#rest-api)
- [Phát triển](#phát-triển)
- [Đóng góp](#đóng-góp)
- [Lưu ý sử dụng](#lưu-ý-sử-dụng)
- [Giấy phép](#giấy-phép)
- [Ghi công](#ghi-công)

## Giao diện Sáng & Tối

Cả app desktop native (`pywebview`) lẫn web panel VPS đều dùng chung giao diện **Obra Nova** một tệp (`src/web/index.html`, đóng gói sẵn font, không gọi CDN lúc chạy). Đổi trực tiếp giữa giao diện **Tối** và **Sáng**, 4 màu nhấn (**Studio Slate**, **Cobalt Blue**, **Emerald Green**, **Fox Orange**) và **Tiếng Việt / English** — tự lưu vào `preferences.json`.

| Giao diện Tối (Dark Mode) | Giao diện Sáng (Light Mode) |
| --- | --- |
| ![RonC Profile Dark Mode](docs/images/main.png) | ![RonC Profile Light Mode](docs/images/main-light.png) |

## Tính năng

| Nhóm | Khả năng chính |
| --- | --- |
| **Hai engine chống phát hiện** | **Camoufox / Camoucat** (Firefox 159, mặc định) hoặc **Chrome** ([Fury](https://github.com/furyteamtop/fury-antidetect-browser) 158 mặc định trên macOS Apple Silicon / 159 đã staging; [fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium) 148 trên Windows &amp; Linux). Chọn khi tạo profile; tự tải kèm xác thực SHA-256. |
| **Danh tính cố định** | Lần mở đầu lưu lại fingerprint nhất quán (màn hình, GPU, CPU, font, nhiễu canvas/audio) và giữ nguyên ở các lần sau. Chủ động đổi thiết bị bất kỳ lúc nào; lịch sử, cookie và tab đang mở được giữ lại. |
| **Kho hợp nhất & 2FA** | Kho mã hóa cục bộ lưu tài khoản, API key, ghi chú bảo mật liên kết trực tiếp với mã **TOTP / HOTP**, có Watchtower, thư mục, thẻ, tự khóa khi rảnh và kéo thả / dán ảnh QR đa nền tảng (macOS Vision &amp; `zxing-cpp` trên Windows/Linux). |
| **Kho Proxy & Kiểm tra IP** | Hỗ trợ HTTP/HTTPS/SOCKS4/SOCKS5 (kèm `host:port:user:pass`), nhập hàng loạt, kiểm tra sống/chết và nút **Kiểm tra IP** đối chiếu Cloudflare, ipinfo, ip-api để cảnh báo lệch quốc gia/timezone, lệch IPv4/IPv6 và IP datacenter. |
| **Ngâm tài khoản (Warming)** | Bộ lập lịch ngâm profile theo preset độ tin cậy, URL tùy chỉnh hoặc kịch bản nhiều bước, chạy lặp hằng ngày và theo dõi tiến độ trực tiếp. |
| **Quản lý tiện ích Chromium** | Tải lên extension `.zip` cục bộ, tùy chỉnh chế độ ghim toolbar và gán cho từng profile hoặc toàn bộ profile Chrome. |
| **Quản lý core an toàn** | Kiểm kê chỉ đọc, tải staging theo allowlist có kiểm SHA-256, bắt buộc xác nhận riêng **backup** và **áp dụng**, fail-closed khi thiếu runtime — không bao giờ tự nâng ngầm. |
| **Desktop & VPS Panel** | App desktop native đa nền tảng (`pywebview`, tự fallback sang Chromium `--app` / trình duyệt), **bộ cài shortcut &amp; icon 1 lệnh** (`python -m src.desktop_shortcut`), kèm web panel có token và màn hình điều khiển từ xa trực tiếp. |
| **Tự động hóa & AI** | **REST API** đầy đủ kèm Swagger (`/docs`), **Cookie JSON / Netscape `cookies.txt`**, **xuất/nhập ZIP profile**, thao tác hàng loạt, lọc/tìm kiếm và **31 tool MCP** (kể cả liệt kê &amp; tự điền 2FA) cho Claude, Cursor, VS Code. |

## Yêu cầu

- **Python 3.10 trở lên**
- **Windows, macOS hoặc Linux** (CI kiểm thử tự động cả ba hệ điều hành)
- Dung lượng trống: riêng tệp ZIP Camoucat 159 khoảng 1,33–1,35 GB tùy nền tảng. Cần thêm chỗ để giải nén, lưu GeoIP và sao lưu profile, cộng khoảng 110–190 MB nếu tải Chrome.

## Bắt đầu nhanh

```bash
git clone https://github.com/chunganhhao/RonC-Profile.git
cd RonC-Profile

python -m venv .venv
.venv\Scripts\activate          # Windows
source .venv/bin/activate       # Linux / macOS

pip install -r requirements.txt
python -m camoucat fetch
```

`camoucat fetch` tải trình duyệt Camoucat từ GitHub releases. Lần mở profile đầu tiên sẽ tải thêm cơ sở dữ liệu GeoIP (~50 MB).

| Cách chạy | Lệnh / Thao tác |
| --- | --- |
| **App desktop (khuyên dùng)** | `python -m src.webview_app` — cửa sổ `pywebview` native (giao diện Obra Nova + live viewer) |
| **App desktop (alias cũ)** | `python -m src.main` — `pywebview`, tự fallback sang Chromium `--app` hoặc trình duyệt mặc định |
| **Mở 1 chạm (macOS)** | Bấm đúp `run_ronc_profile.command` (ưu tiên `.venv`, tự fallback nếu chưa cài `pywebview`) |
| **Mở 1 chạm (Windows)** | Bấm đúp `run_ronc_profile.bat` (WebView2, tự fallback sang Chromium `--app` / trình duyệt; vẫn nhận cờ `--webview`) |
| **Cài shortcut & icon 1 lệnh** | `python -m src.desktop_shortcut` — cài **RonC Profile** kèm logo RC vào Applications (launcher Mach-O native trên macOS), Start Menu/Desktop (Windows) hoặc app menu Linux (X11 &amp; Wayland) |
| **Chế độ server (VPS / ẩn)** | `python -m src.server` — mặc định `http://127.0.0.1:8000` (tài liệu Swagger tại `/docs`) |

App desktop mở API trên cổng loopback trống ngẫu nhiên (đổi bằng `--port`). Đặt `RONCPROFILE_LANG=vi` để mặc định dùng tiếng Việt.

## Kho hợp nhất & 2FA Authenticator

Mở **Kho Mật khẩu** ở thanh bên trái của app desktop hoặc web panel để quản lý đăng nhập, khóa API, ghi chú bảo mật và mã 2FA liên kết. Thêm `--browser` vào `src.webview_app` / `src.main` nếu muốn mở thẳng bằng cửa sổ Chromium `--app` hoặc trình duyệt mặc định.

| Kho Mật khẩu & Bí mật hợp nhất | Kho 2FA Authenticator (TOTP / HOTP) |
| --- | --- |
| ![Kho Mật khẩu & Bí mật](docs/images/vault.png) | ![Kho 2FA Authenticator](docs/images/totp.png) |

1. **Khởi tạo hoặc nâng cấp.** Trước khi nâng cấp, đóng mọi client và sao lưu ngoại tuyến an toàn tệp `totp_vault.json` cũ (có thể chứa bí mật chưa mã hóa). Nếu được hỏi, nhập mật khẩu 2FA cũ (mật khẩu 6–7 ký tự đời cũ chỉ dùng để xác thực). Đặt và xác nhận Master Password mạnh (tối thiểu 8 ký tự), rồi bấm **Khởi tạo Kho**. Sau khi ghép kho, luôn giữ `secrets_vault.json`, `totp_vault.json` và tệp ẩn `.ronc_vault_paired.json` đi cùng nhau — không trộn tệp giữa các bản sao lưu.
2. **Nhập mã QR 2FA đa nền tảng.** Kéo thả hoặc dán ảnh chụp QR trực tiếp vào hộp thoại **Kho 2FA Authenticator**. Giải mã chạy native qua **macOS Vision** trên macOS và **`zxing-cpp` + Pillow** trên Windows/Linux.
3. **Khóa khi rời máy.** Bấm **Khóa**, đừng chỉ quay lại màn hình trước. Vào **Cài đặt** để đặt thời gian tự khóa (mặc định 15 phút). Sau 30 giây, panel sẽ thử xóa giá trị vừa sao chép khỏi bảng tạm nếu nội dung còn khớp (quyền hệ điều hành hoặc đóng app có thể ngăn bước dọn này).
4. **Sao lưu.** Vào **Sao lưu → Xuất**, giữ chọn **Bao gồm kho 2FA** để mang mã liên kết sang kho mới. Đặt mật khẩu sao lưu riêng (tối thiểu 8 ký tự) và lưu tách biệt với tệp. Bấm **Xuất Backup**, hoàn tất hộp thoại lưu và kiểm tra tệp `.roncvault.json` tồn tại, không rỗng.
5. **Khôi phục.** Khôi phục sẽ nhập gộp chứ không rollback. Hãy sao lưu kho đích trước, mở khóa bằng Master Password của kho đích, chọn tệp trong **Sao lưu → Khôi phục**, nhập **mật khẩu sao lưu** rồi bấm **Xem trước khôi phục**. Kiểm tra `items_to_import`, `totp_to_import`, `conflicts` và `unresolved`. Giữ `reject` trừ khi chủ động muốn giữ cả hai bản ghi xung đột (`keep_both`). Xem trước lại sau mỗi chỉnh sửa trước khi bấm **Khôi phục Backup**, sau đó khóa và mở lại để xác minh. **Không** bấm **Mã +1** để thử HOTP vì sẽ tăng bộ đếm.

## Timezone, locale và Kiểm tra IP

Mỗi lần mở profile, cả hai engine đều tra IP đi ra qua proxy rồi tự đặt timezone, locale và tọa độ địa lý; Camoufox còn báo IP này qua WebRTC.

- **Locale tự động chọn một lần theo quốc gia rồi giữ cố định.** Lần đầu mở từ một nước sẽ chọn theo tỷ lệ ngôn ngữ phổ biến (vd. IP Pháp cho `fr-FR` ~60%, còn lại `en-FR`/`es-FR`) và giữ nguyên cho đến khi proxy đổi quốc gia. Có thể đặt tay nếu muốn cố định; **Fingerprint mới** cũng xoá locale đang giữ.
- **Các cơ sở dữ liệu GeoIP có thể lệch nhau.** Cloudflare và ipinfo đôi khi xếp cùng một IP vào hai nước khác nhau, hoặc Camoufox chọn timezone cùng offset nhưng khác tên (vd. `Asia/Bangkok` thay vì `Asia/Ho_Chi_Minh`).
- **IP datacenter dễ dính captcha.** Với các trang bảo vệ bởi Cloudflare, proxy residential hoặc 4G quan trọng hơn mọi tinh chỉnh trình duyệt khác.

![Hộp thoại chỉnh sửa profile](docs/images/profile-dialog.png)

Để trống **Timezone** (tên IANA, vd. `Asia/Ho_Chi_Minh`) và **Locale** (vd. `vi-VN`) để tự động theo IP. Nút **Kiểm tra IP** đối chiếu Cloudflare, ipinfo và ip-api qua proxy, cảnh báo lệch quốc gia/timezone, IP datacenter và lệch IPv4/IPv6 dual-stack. Khi gọi theo profile (API hoặc MCP `check_profile_ip`), kết quả trả thêm locale mà profile đang giữ.

## Chế độ server, web panel và xem màn hình từ xa

Chạy headless trên VPS, không cần cửa sổ desktop:

```bash
python -m src.server                     # http://127.0.0.1:8000
python -m src.server --host 0.0.0.0      # mở ra mạng: BẮT BUỘC đặt RONCPROFILE_API_TOKEN
```

Truy cập `http://<địa-chỉ>:8000/` để dùng đầy đủ web panel Obra Nova — tạo, sửa, mở/dừng, quản lý cookie/kho mật khẩu/proxy và **điều khiển màn hình trình duyệt chạy ẩn từ xa** (click, gõ, cuộn trang, chuyển tab, giải captcha).

![Xem màn hình từ xa](docs/images/panel-viewer.png)

**Bảo mật:** khi lắng nghe ngoài `127.0.0.1`, server **từ chối khởi động** nếu thiếu `RONCPROFILE_API_TOKEN` (tối thiểu 24 ký tự). Web panel, REST API và MCP dùng chung token này:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Khi chạy VPS, hãy đặt sau reverse proxy HTTPS (Caddy, Nginx) để không gửi token dạng chữ thường. Trên Linux không màn hình, đặt `RONCPROFILE_HEADLESS=virtual` (cần `xvfb`) để chạy trên màn hình ảo thay cho headless thường. Hướng dẫn đầy đủ (Docker Compose, Ubuntu, systemd, nginx, HTTPS, lưu ý GTK/token trên Linux): [docs/DEPLOY.vi.md](docs/DEPLOY.vi.md).

## MCP: cho AI điều khiển trình duyệt

RonC Profile tích hợp sẵn MCP server qua HTTP tại `/mcp` cho Claude Code, Claude Desktop, Cursor và VS Code — dùng được cả local lẫn trên VPS. Bấm **Kết nối AI (MCP)** ở thanh bên trái để sao chép cấu hình có sẵn địa chỉ và token.

![Kết nối AI (MCP)](docs/images/mcp-guide.png)

```bash
# Claude Code (local)
claude mcp add --transport http ronc-profile http://127.0.0.1:8000/mcp

# Claude Code (VPS có token)
claude mcp add --transport http ronc-profile https://vps.cua-ban.com/mcp --header "Authorization: Bearer <token>"
```

```jsonc
// Cursor: ~/.cursor/mcp.json
{ "mcpServers": { "ronc-profile": { "url": "http://127.0.0.1:8000/mcp" } } }
```

Claude Desktop chỉ mở được MCP server cục bộ — dùng `ronc_profile_mcp.py` (cùng máy) hoặc cầu nối `npx mcp-remote` (từ xa). Hộp thoại Kết nối AI sinh sẵn cả hai.

**31 tool MCP chia theo 5 nhóm:**

| Nhóm | Tool |
| --- | --- |
| **Profile** (7) | `list_profiles`, `get_profile`, `create_profile`, `update_profile`, `launch_profile`, `stop_profile`, `running_profiles` |
| **Cookie, fingerprint & IP** (6) | `export_cookies`, `import_cookies`, `get_fingerprint`, `reset_fingerprint`, `check_proxy`, `check_profile_ip` |
| **Tương tác trang** (12) | `browser_navigate`, `browser_back`, `browser_snapshot`, `browser_get_text`, `browser_click`, `browser_click_at`, `browser_type`, `browser_press`, `browser_scroll`, `browser_wait_for`, `browser_screenshot`, `browser_evaluate` |
| **Tab** (4) | `browser_tabs`, `browser_tab_new`, `browser_tab_select`, `browser_tab_close` |
| **2FA / TOTP** (2) | `list_totp_entries`, `autofill_totp` |

MCP chủ đích **không** có tool xóa profile để AI không vô tình xóa mất cookie tài khoản. Chỉ cho phép mở `http`, `https` và `about:blank`; `file://` và `about:config` bị chặn.

## Engine Chrome

> [!IMPORTANT]
> Persona khác hệ điều hành bị từ chối mặc định vì native worker WebGPU có thể lộ GPU thật. Tùy chọn Python `allow_unsupported` chỉ phục vụ chẩn đoán, không phải lớp bảo vệ. Dùng cùng hệ điều hành cũng chưa đảm bảo ẩn danh tuyệt đối: lõi native đang ghim vẫn còn lỗi đã biết về canvas-noise và worker-CSP. Không dùng cho tài khoản nhạy cảm chỉ dựa trên việc pass unit test.

Profile Chrome mới khởi tạo tìm kiếm Google qua chính trình sửa cài đặt của Chromium và không ghi đè lựa chọn sẵn có (chỉnh tay tại `chrome://settings/searchEngines`); không bật dịch vụ gợi ý tìm kiếm.

Ngoài Camoufox/Camoucat (Firefox), profile có thể chạy trên engine **Chrome** (Chromium vá fingerprint ở tầng C++):
- **[Fury](https://github.com/furyteamtop/fury-antidetect-browser)** (AGPL-3.0) — Chromium `158.0.8127.89` mặc định trên macOS Apple Silicon; `159.0.8154.59` đã staging cho macOS arm64 &amp; Windows x64.
- **[fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium)** (BSD-3-Clause) — Chromium `148.0.7778.215` mặc định trên Windows x64, Linux x64 và các profile legacy.

Bản build (~110–190 MB, xác thực SHA-256) tự tải nền khi tạo profile Chrome đầu tiên, hoặc tải trước bằng `python -m chrome_engine fetch`. Chi tiết và kết quả kiểm thử: [chrome_engine/README.vi.md](chrome_engine/README.vi.md).

Giới hạn đã biết:
- **Font lấy từ máy.** Luôn chọn đúng hệ điều hành của máy host; trên macOS, persona Windows còn có scrollbar overlay 0px.
- **Cửa sổ hiện trên màn hình báo kích thước thật.** `fingerprint-chromium` 148 bỏ qua switch giả kích thước khi mở có giao diện (chế độ headless báo `1920x1080`).
- **Không có Widevine DRM.** Dựa trên ungoogled-chromium nên nội dung DRM không phát được và trang web có thể kiểm tra điều này.
- **Ghim chậm hơn Chrome mới nhất.** `fingerprint-chromium` 148 được ghim vì bản 150 bị crash khi vẽ emoji lên canvas.
- **WebRTC sau proxy chặn hoàn toàn UDP.** Chống lộ địa chỉ IP; cuộc gọi WebRTC chỉ chạy qua TURN server TCP.

## VPN Tunnels tích hợp (`usque` + `wireproxy`)

Mở **VPN Tunnels** ở thanh bên để chạy tunnel userspace (không cần root/TUN) cho các profile chưa có proxy riêng:

- **VPN Free nhanh (Cloudflare WARP · `usque` v5.0.0, MIT):** Miễn phí, không cần tài khoản. Đi qua Cloudflare Anycast gần nhất (không chọn được quốc gia; IP datacenter dùng chung). Lần đăng ký đầu yêu cầu xác nhận điều khoản (ToS). Chỉ khuyến nghị trên máy 1 user hoặc container cô lập: upstream `usque` v5.0.0 chỉ nhận xác thực proxy loopback qua cờ CLI `-u`/`-w` (WireGuard `wireproxy` đọc xác thực hoàn toàn từ file cấu hình `0600`).
- **WireGuard `.conf` riêng từng profile (`wireproxy` v1.1.3, ISC):** Nhập file `.conf` từ Proton VPN Free (1 kết nối đồng thời/tài khoản free), Mullvad / Proton Plus / Surfshark / IVPN, hoặc VPS tự host (VD: `wg-easy` / Golden VPN). Mỗi profile mở 1 cổng proxy loopback `127.0.0.1:<port>` có xác thực riêng.

Binary chỉ tải khi **người dùng bấm xác nhận**, kiểm tra SHA-256 ghim cứng (`RONCPROFILE_TUNNEL_HOME`, mặc định `/data/tunnels` trong Docker; giữ thư mục tùy chỉnh ngoài repo git). Trình đọc `.conf` từ chối shell hook (`PreUp`/`PostUp`/`PreDown`/`PostDown`), biến môi trường `$ENV`, và các section ngoài `[Interface]`/`[Peer]`. `PrivateKey` lưu cục bộ (`0600` trên POSIX), API không bao giờ trả lại và luôn bị loại khỏi ZIP export.

## Quản lý core an toàn

Mở **Quản lý core** ở thanh bên. Danh sách kiểm kê chỉ đọc. Tải staging chỉ dùng các bản nằm trong allowlist đã duyệt, kiểm SHA-256 và lưu tách biệt — không tự kích hoạt hay nhận URL/`latest` tùy ý.

Muốn áp dụng cần **profile đã dừng**, core đã staging **cùng engine** và xác nhận riêng **backup cục bộ** lẫn **áp dụng**. App kiểm tra backup trước rồi chỉ đổi trường `core_version` cho lần mở sau; không khởi chạy browser hay reset fingerprint. App từ chối khi profile đang bận, có file khóa, dữ liệu đổi giữa chừng hoặc bạn chọn hạ phiên bản.

Camoufox/Camoucat hỗ trợ tải core trên macOS arm64, Linux x64 và Windows x64. Dùng thư mục `RONCPROFILE_CORE_HOME` riêng cho từng máy. Khi cache đang dùng trống, profile mới chưa gắn phiên bản có thể dùng core mặc định đã xác minh trong thư mục staging. Profile đã gắn `core_version` sẽ không tự chuyển sang bản khác nếu thiếu runtime. **Windows chỉ hỗ trợ xem và tải core** cho đến khi app kiểm tra được quyền riêng tư của bản backup.

**Thiếu Camoufox 158:** Trên macOS/Linux, nếu profile **chưa gắn phiên bản** và `compatibility.ini` ghi nhận `158.0.1-beta.41`, bạn có thể chọn **Backup và áp dụng** để chuyển sang `159.0-beta.48` đã tải, ngay cả khi không còn tệp thực thi cũ. Chỉ tải core thì dữ liệu chưa chuyển. Giữ nguyên dữ liệu đến lần mở đầu tiên. Muốn phục hồi thủ công vẫn cần **snapshot cũ và runtime cũ tương ứng**.

Backup chứa cookie và dữ liệu đăng nhập — tuyệt đối không commit hay tải lên cloud. Đặt backup tách biệt với staging, cache đang dùng và dữ liệu profile. Trên POSIX, thư mục backup có quyền `0700`, tệp có quyền `0600`. Bạn cần khôi phục thủ công.

`RONCPROFILE_CORE_HOME` và `RONCPROFILE_CORE_BACKUP_HOME` cho phép đặt riêng đường dẫn staging và backup. Với đường dẫn chưa đặt, ứng dụng dùng thư mục tương ứng (`core-staging` hoặc `core-backups`) trong `/Volumes/KINGSTON/RonC-Profile-Storage/` nếu chưa đặt `RONCPROFILE_CHROME_HOME` và có quyền ghi vào `/Volumes/KINGSTON`. Nếu không, thư mục đó nằm cạnh cache của engine Chrome. Xem đường dẫn thực tế trong `storage_home` và `backup_home` của `GET /api/v1/cores`.

## Cookie và fingerprint

![Cookie & fingerprint](docs/images/cookies.png)

Bấm nút cookie trên profile đang dừng để mở **Cookie & fingerprint** (RonC Profile mở headless ngắn để đọc/ghi cookie).

- Xuất/nhập **Cookie-Editor / EditThisCookie JSON** (GoLogin, GPM, Multilogin) hoặc **Netscape `cookies.txt`** (`yt-dlp`, `curl`, `wget`).
- Cookie phiên (session) nhập vào được đặt hạn 1 năm để không bị xóa khi đóng trình duyệt.
- **Tạo fingerprint mới** xoá danh tính đã lưu (`fingerprint.json` / `chrome_persona.json` và locale theo IP) để lần mở sau xuất hiện như thiết bị mới; đổi OS cũng tự sinh lại.

## Cấu hình

Mọi biến đều tùy chọn. Sao chép `.env.example` thành `.env` để ghi đè (biến cũ `FOXPROFILE_*` vẫn được hỗ trợ làm fallback):

| Biến | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `RONCPROFILE_LANG` | `en` | Ngôn ngữ giao diện: `en` hoặc `vi` |
| `RONCPROFILE_PROFILES_FILE` | `profiles.json` | Tệp danh sách profile |
| `RONCPROFILE_PREFERENCES_FILE` | `preferences.json` | Tùy chọn giao diện lưu lại (ngôn ngữ, theme, màu nhấn, số dòng/trang, kích thước cửa sổ) |
| `RONCPROFILE_DATA_DIR` | `camoufox_data` | Thư mục gốc chứa dữ liệu từng profile |
| `RONCPROFILE_LOG_DIR` | `logs` | Thư mục log theo ngày |
| `RONCPROFILE_LOG_LEVEL` | `INFO` | Mức log (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `RONCPROFILE_PROXY_TIMEOUT` | `10` | Thời gian chờ kiểm tra proxy (giây) |
| `RONCPROFILE_LAUNCH_TIMEOUT` | `90` | Thời gian chờ trình duyệt mở xong (giây) |
| `RONCPROFILE_HEADLESS` | `false` (`true` ở chế độ server) | `true`, `false` hoặc `virtual` (Linux + Xvfb) |
| `RONCPROFILE_WINDOW_SCALE` | `0.60` | Tỷ lệ thu phóng cửa sổ trình duyệt (`0.45`–`1.0`) |
| `RONCPROFILE_RESTORE_TABS` | `true` | Mở lại các tab của phiên trước |
| `RONCPROFILE_API_TOKEN` | *(trống)* | Token chung cho API, web panel và MCP (bắt buộc khi bind ngoài `127.0.0.1`) |
| `RONCPROFILE_API_HOST` / `RONCPROFILE_API_PORT` | `127.0.0.1` / `8000` | Địa chỉ và cổng API |
| `RONCPROFILE_CORE_HOME` / `RONCPROFILE_CORE_BACKUP_HOME` | *(KINGSTON hoặc cạnh cache engine)* | Đổi vị trí staging và backup riêng tư của core |

**Định dạng proxy:** `host:port`, `http://`, `https://`, `socks4://`, `socks5://` (kèm `user:pass@`), hoặc `host:port:user:pass`. Để trống là kết nối trực tiếp.

```text
profiles.json                                  danh sách profile (tên, engine, proxy, OS, tag, timezone, locale)
preferences.json                               tùy chọn giao diện (theme, màu nhấn, ngôn ngữ, vị trí cửa sổ)
secrets_vault.json / totp_vault.json           kho mật khẩu & 2FA đã mã hóa (+ tệp ẩn .ronc_vault_paired.json)
proxies.json / extensions.json                 kho proxy và danh sách extension Chromium
camoufox_data/<profile>/                       dữ liệu trình duyệt riêng: cookie, lịch sử, localStorage
camoufox_data/<profile>/fingerprint.json       fingerprint Camoufox/Camoucat
camoufox_data/<profile>/chrome_persona.json    fingerprint Chrome
camoufox_data/<profile>/tabs.json              tab lưu để mở lại lần sau
logs/foxprofile_YYYYMMDD.log                   log theo ngày
```

> [!WARNING]
> `camoufox_data/`, `secrets_vault.json`, `totp_vault.json` và `core-backups/` chứa thông tin đăng nhập và cookie nhạy cảm. Không commit hoặc chia sẻ.

## REST API

Tiền tố: `/api/v1` (tài liệu tương tác OpenAPI / Swagger tại `/docs`). Khi đặt `RONCPROFILE_API_TOKEN`, mọi endpoint trừ `/health` và `/info` cần header `Authorization: Bearer <token>`.

```bash
# Tạo profile macOS có proxy (thêm "engine": "chrome" để dùng Chromium; mặc định "camoufox").
curl -X POST http://127.0.0.1:8000/api/v1/profiles \
  -H "Content-Type: application/json" \
  -d '{"name": "tiktok-us-02", "os_type": "macos", "proxy": "socks5://user:pass@203.0.113.10:1080"}'

# Mở trình duyệt và chờ sẵn sàng (thêm ?wait=false để trả 202 ngay).
curl -X POST http://127.0.0.1:8000/api/v1/browser/tiktok-us-02/launch

# Xuất cookie dạng Netscape cookies.txt.
curl "http://127.0.0.1:8000/api/v1/profiles/tiktok-us-02/cookies?format=netscape" -o cookies.txt
```

<details>
<summary><strong>Danh sách đầy đủ endpoint <code>/api/v1</code></strong></summary>

| Nhóm | Method &amp; Đường dẫn | Mô tả |
| --- | --- | --- |
| **Hệ thống** | `GET /health`, `GET /info` | Kiểm tra API và thông tin ứng dụng |
| **Profile** | `GET` / `POST /profiles`, `POST /profiles/parse-account` | Liệt kê/tạo profile, tách chuỗi tài khoản dán nhanh |
| | `GET` / `PATCH` / `DELETE /profiles/{name}` | Xem/sửa/xóa profile (không đổi được `engine`) |
| | `GET /profiles/{name}/data-dir`, `POST /profiles/{name}/export`, `POST /profiles/import` | Đường dẫn dữ liệu và xuất/nhập ZIP |
| | `GET` / `POST /profiles/{name}/cookies`, `GET` / `DELETE /profiles/{name}/fingerprint`, `GET /profiles/{name}/ip-check` | Cookie (`json\|netscape`), fingerprint, kiểm tra Geo/IP |
| **Trình duyệt** | `GET /browser`, `GET /browser/{name}/status`, `POST /browser/{name}/launch`, `POST /browser/{name}/stop` | Danh sách đang chạy, trạng thái, mở, dừng |
| **Trang &amp; Stream** | `POST /browser/{name}/page/{navigate,back,reload,click,click-at,type,keyboard,press,scroll,wait,evaluate}` | Điều khiển trang từ xa |
| | `GET /browser/{name}/page/{snapshot,text,screenshot,stream}` | Cây accessibility, văn bản, PNG/base64, SSE live stream |
| | `GET` / `POST /browser/{name}/page/tabs`, `POST .../tabs/{index}/select`, `DELETE .../tabs/{index}` | Quản lý tab |
| **Kho Proxy** | `POST /proxy/check`, `POST /proxy/geo-check` | Kiểm tra proxy lẻ và Geo/IP chưa lưu |
| | `GET /proxy/pool`, `POST /proxy/pool/{bulk,assign,check-all}`, `POST /proxy/pool/{id}/check`, `DELETE /proxy/pool/{dead,{id}}` | CRUD kho proxy, nhập hàng loạt, gán, kiểm tra |
| **VPN Tunnels** | `GET /tunnels`, `POST /tunnels/binaries/install` | Trạng thái tunnel &amp; cài binary có kiểm SHA-256 |
| | `POST /tunnels/warp/{start,stop,test}` | Vòng đời &amp; kiểm tra IP Cloudflare WARP (`usque`) |
| | `POST /tunnels/wireguard`, `DELETE /tunnels/wireguard/{id}`, `POST /tunnels/wireguard/{id}/test` | Nhập, xóa &amp; kiểm tra `.conf` WireGuard từng profile |
| **Kho Mật khẩu** | `GET /vault/status`, `POST /vault/{setup,unlock,lock,touch,password,resync-totp}`, `PATCH /vault/settings` | Vòng đời kho ghép đôi &amp; tự khóa |
| | `GET` / `POST /vault/items`, `GET` / `PATCH` / `DELETE /vault/items/{id}`, `POST .../restore`, `POST /vault/trash/empty` | Mục lưu trữ &amp; thùng rác |
| | `GET` / `POST /vault/vaults`, `PATCH` / `DELETE /vault/vaults/{id}` | Thư mục kho |
| | `GET /vault/watchtower`, `POST /vault/{generate-password,repair-ids,import,backup/export,backup/import}` | Watchtower, sinh mật khẩu, nhập &amp; backup mã hóa |
| **2FA / TOTP** | `GET /totp/status`, `GET` / `POST /totp/entries`, `PATCH` / `DELETE /totp/entries/{id}`, `GET .../secret` | CRUD mã 2FA |
| | `POST /totp/entries/{id}/{hotp-next,autofill}`, `POST /totp/{import,import-profiles,decode-qr}` | Bước HOTP, tự điền trình duyệt, nhập &amp; giải mã QR |
| | `POST /totp/{lock,unlock,password,password/cancel,backup/export,backup/import}` | Khóa/sao lưu kho 2FA độc lập |
| **Tiện ích** | `GET /extensions`, `POST /extensions/upload`, `PATCH` / `DELETE /extensions/{id}` | Extension Chromium `.zip` cục bộ |
| **Warming** | `GET` / `POST /warming/tasks`, `POST /warming/tasks/{id}/{run,stop}`, `DELETE /warming/tasks/{id}` | Lịch ngâm profile tự động |
| **Core** | `GET /cores`, `POST /cores/{stage,activate,prune}` | Kiểm kê, tải đồng bộ, backup và áp dụng, dọn dẹp |
| **Tải core chạy nền** | `POST /cores/stage/start`, `GET /cores/stage/status`, `POST /cores/stage/cancel` | Dùng cùng nội dung yêu cầu như Stage. Đối chiếu ID khi xem trạng thái và gửi `{"job_id":"<id>"}` để chỉ hủy đúng lượt tải. Nếu bỏ trống nội dung yêu cầu hủy, app sẽ hủy lượt đang chạy, kể cả lượt do tab khác bắt đầu. |
| **MCP** | `GET /mcp/setup?base_url=...` | Cấu hình MCP dán sẵn cho từng AI app |
| **Cập nhật** | `GET /updates?refresh=false` | Kiểm tra bản mới read-only qua GitHub Releases (cache 6h; `RONCPROFILE_UPDATE_CHECK=false` tắt cả tự động lẫn thủ công) |

</details>

## Phát triển

```bash
pip install -r requirements-dev.txt
ruff check conftest.py src tests chrome_engine native
ruff format --check conftest.py src tests chrome_engine native
pytest                  # test trình duyệt thật tự bỏ qua nếu chưa tải binary
```

Cả app desktop (`pywebview`) lẫn web panel đều hiển thị giao diện Obra Nova thống nhất trong `src/web/index.html` theo [DESIGN.md](DESIGN.md). Cấu trúc dự án và quy trình PR: [CONTRIBUTING.md](CONTRIBUTING.md). Nhật ký thay đổi: [CHANGELOG.vi.md](CHANGELOG.vi.md).

## Đóng góp

Mọi đóng góp đều được chào đón — báo lỗi, ý tưởng tính năng, tài liệu, dịch thuật và code.

- Báo lỗi &amp; đề xuất: mở [issue](https://github.com/chunganhhao/RonC-Profile/issues/new/choose) theo mẫu.
- Gửi code: đọc [CONTRIBUTING.md](CONTRIBUTING.md) trước khi mở Pull Request.
- Lỗ hổng bảo mật: **không** mở issue công khai, xem [SECURITY.md](SECURITY.md).
- Quy tắc ứng xử: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

Nếu RonC Profile hữu ích với công việc của bạn, hãy tặng dự án một ⭐ trên GitHub.

## Lưu ý sử dụng

Antidetect browser là công cụ hợp pháp cho quyền riêng tư, kiểm thử web và agency quản lý tài khoản khách hàng. Tuy vậy, dùng nhiều tài khoản trên cùng nền tảng vẫn có thể vi phạm điều khoản của Facebook, TikTok, Google, Shopee... Bạn tự chịu trách nhiệm về cách mình sử dụng.

## Giấy phép

Phát hành theo [giấy phép MIT](LICENSE): `Copyright (c) 2026 chienbm98`; phần chỉnh sửa của RonC Profile `Copyright (c) 2026 RonC (@chunganhhao)`.

Mã nguồn, patch, font và browser engine bên thứ ba giữ nguyên license tương ứng (bao gồm AGPL-3.0 cho lõi trình duyệt Fury tải lúc chạy, BSD-3-Clause trong [`native/chromium-148/LICENSE`](native/chromium-148/LICENSE), SIL Open Font License 1.1 trong `src/assets/fonts/`, MPL-2.0 cho binary Camoufox/Camoucat, Apache-2.0 cho `zxing-cpp`, và BSD-3-Clause cho `fingerprint-chromium` / `ungoogled-chromium`). Xem [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) để đọc toàn bộ danh sách và điều khoản.

## Ghi công

- **[FoxProfile](https://github.com/chienbm98/foxprofile)** của **[chienbm98](https://github.com/chienbm98)** (MIT) — dự án gốc upstream mà RonC Profile được fork từ đó.
- **[Fury](https://github.com/furyteamtop/fury-antidetect-browser)** của **furyteamtop** (AGPL-3.0, [furybrowser.dev](https://furybrowser.dev)) — lõi trình duyệt chống phát hiện Chromium 158 (mặc định trên macOS Apple Silicon) và 159 (đã staging; tải lúc chạy, ghim SHA-256).
- **[Camoucat](https://github.com/daijro/camoucat)** &amp; **[Camoufox](https://github.com/daijro/camoufox)** của **daijro**, đi kèm **[camoucore](https://github.com/CamouBrowser/camoucore)** của **JWriter20** và **daijro** (browser engine MPL-2.0; thư viện Python/launcher MIT; dữ liệu GeoIP tải lúc chạy qua [`daijro/geoip-all-in-one`](https://github.com/daijro/geoip-all-in-one)).
- **[fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium)** của **adryfish** (BSD-3-Clause), bao gồm **[PR #109](https://github.com/adryfish/fingerprint-chromium/pull/109)** của **woolong900** (sửa tính địa chỉ pixel canvas trên patch nhiễu canvas của **[Bromite](https://github.com/bromite/bromite)** do **csagan5** / **Slaviro** viết).
- **[ungoogled-chromium](https://github.com/ungoogled-software/ungoogled-chromium)** và **[ungoogled-chromium-macos](https://github.com/ungoogled-software/ungoogled-chromium-macos)** (BSD-3-Clause), cùng **[Chromium](https://chromium.googlesource.com/chromium/src)** và **[Google Dawn](https://dawn.googlesource.com/dawn)** (BSD-3-Clause).
- Font **[Be Vietnam Pro](https://github.com/bettergui/BeVietnamPro)** và **[JetBrains Mono](https://github.com/JetBrains/JetBrainsMono)**, giấy phép SIL Open Font License 1.1 (`src/assets/fonts/`).
- Hệ sinh thái thư viện Python và tự động hoá cốt lõi (**pywebview**, **Playwright**, **FastAPI**, **Uvicorn**, **aiohttp**, **MCP Python SDK**, **zxing-cpp**, **Pillow**, v.v.) — danh sách đầy đủ trong [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
