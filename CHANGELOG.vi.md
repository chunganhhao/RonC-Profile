# Changelog

[English](CHANGELOG.md) · Tiếng Việt

Định dạng theo [Keep a Changelog](https://keepachangelog.com/vi/1.1.0/); phiên bản theo [Semantic Versioning](https://semver.org/lang/vi/).

## Unreleased

## 2.7.0 - 2027-01-02

### Thêm

- **VPN Tunnel tích hợp (`usque` + `wireproxy`, #115):** quản lý VPN tunnel theo từng profile kèm phân tích/che giấu cấu hình WireGuard, khung IPC proxy nguyên tử 4096 byte qua stdin riêng, xác minh SHA-256 cho binary, fallback GeoIP qua proxy HTTPS, điều kiện chống xung đột định tuyến, và cô lập phiên / tắt browser–tunnel an toàn.
- **Browser Cores UX, staging core bất đồng bộ & Recovery Key X25519 (#113, #117):** thiết kế lại modal Browser Cores và hướng dẫn lần đầu, bổ sung Recovery Key X25519 kèm Emergency Kit và safe archive reset, API staging core nền (`/api/v1/cores/stage/*`) với thanh trạng thái cố định (`#core-status-dock`), asset Camoucat xác minh SHA-256 đa nền tảng và migration an toàn cho profile cũ `158 -> 159` chưa gắn core.
- Thêm Docker Compose cho Linux amd64. Chỉ đưa mã và tài nguyên cần thiết vào image; giữ seccomp/AppArmor mặc định. Một container giữ khóa trên volume riêng, dọn symlink khóa cũ và kiểm tra Camoucat, fpgen, GeoIP trước khi mở API. Xem [hướng dẫn](docs/DEPLOY.vi.md).
- CI kiểm tra từng layer, chạy thử API và nạp lại image đã lưu trên PR. Chạy thủ công không phát hành. Chỉ commit hiện tại của main cập nhật `:main` và `:latest` trên GHCR; bản ổn định `vX.Y.Z` chỉ phát hành `:X.Y.Z`, không cập nhật tag chung cho cả dòng minor. Đồng tác giả với `@haiphamhoang` (PR #102).
- **Tự động phát hành theo tag & thông báo cập nhật chỉ đọc (#116):** nguồn phiên bản runtime duy nhất (`src/core/version.py`), công cụ xuất release notes song ngữ (`scripts/release_notes.py`), workflow `.github/workflows/release.yml` tách quyền và thông báo cập nhật chỉ đọc.
- **Trải nghiệm desktop & gợi ý an toàn trong editor profile (#111, #119):** cài shortcut và icon desktop 1-click đa nền tảng, kèm gợi ý trực tiếp chọn Chrome (Fury) vs Camoufox và kiểm tra an toàn hệ điều hành host.

### Thay đổi

- Nâng phiên bản phát hành lên `2.7.0` (`pyproject.toml`, `src/core/version.py`).
- Chuyển tiền tố biến môi trường chính sang `RONCPROFILE_*` trên cấu hình runtime, entrypoint server/desktop, service browser/core/tunnel, cấu hình MCP, Docker/Compose và tài liệu, đồng thời giữ fallback tương thích ngược đầy đủ sang biến cũ `FOXPROFILE_*` qua `src/core/env.py` (đường dẫn dữ liệu/cache và khóa `localStorage` giữ nguyên).
- Cập nhật ảnh minh họa README (Obra Nova sáng/tối, #112) và bổ sung bước CI cô lập biến môi trường nhiễu giả lập, guardrail AST biến môi trường và Compose POSIX, `scripts/ci_watch.sh` cùng bộ tài liệu đóng góp (`CODING_STANDARDS.md`, `GLOSSARY.md`, ADR-0001, #144).

### Sửa

- Dọn an toàn các transient lock symlink của Camoufox trên Linux (`lock`, `SingletonLock`, `SingletonCookie`, `SingletonSocket`) dưới profile lease độc quyền, đồng thời giữ nguyên cơ chế fail-closed cho symlinked root, symlink ngoài danh sách cho phép và kiểm tra active-lock khi backup/migration (#138).
- Áp dụng đường dẫn extended-length (`\\?\`) vượt giới hạn `MAX_PATH` (>260 ký tự) trên Windows cho xóa profile tạm (staged delete), khôi phục rollback, dọn thư mục staging rỗng và phát hiện staging cũ (#139).
- Xử lý giới hạn sandbox unprivileged user-namespace trên Ubuntu 24.04 / Linux (`apparmor_restrict_unprivileged_userns=1` / `unprivileged_userns_clone=0`), giữ nguyên `--no-sandbox` khi `sandbox=False`, bổ sung thông báo lỗi sandbox Linux có hướng dẫn xử lý rõ ràng và biến môi trường tùy chọn `RONCPROFILE_CHROME_SANDBOX` kèm fallback cũ `FOXPROFILE_CHROME_SANDBOX` (#140).
- Tuần tự hóa bộ nạp import `_Alias` khi khởi động lạnh `camoucat` để loại bỏ lỗi race condition `ModuleNotFoundError` / HTTP 500 đa luồng trên `GET /api/v1/cores`, đồng thời giữ cơ chế discovery chỉ đọc và kiểm tra phiên bản `application.ini` fail-closed (#141).
- Sửa lỗi khóa nhầm khi kéo thả/dán QR TOTP và hỗ trợ giải mã QR đa nền tảng (#109), icon app và tên bundle macOS gốc cho `pywebview` (#110), cầu nối clipboard gốc `pywebview` cho thông tin mật kèm fallback `WKWebView` (#118), dọn `_DesktopBridge` cùng tài liệu deploy Linux (#108), và ổn định tải `camoucat` trên CI (#134).

## 2.6.1 - 2026-12-28

### Thay đổi

- Nâng phiên bản phát hành lên `2.6.1` (`pyproject.toml`, `src/api/app.py`, `src/core/strings.py`, `tests/test_ronc_branding.py`).

### Sửa

- Sửa deadlock máy chủ AB-BA mức P0 giữa `GET /api/v1/totp/status` (giữ `multi_store_lease` qua `paired_gate()`) và các thao tác ghi hồ sơ đồng thời (`POST`/`PATCH`/`DELETE /api/v1/profiles` giữ `ProfileManager._lock -> store_lease(PROFILES_FILE)`) bằng cách thay `_STORE_MUTEX` toàn cục trong `src/services/browser/lease.py` bằng `RLock` có đếm tham chiếu theo từng khóa store được lấy theo thứ tự sắp xếp cố định, đồng thời đưa lời gọi `ProfileManager.list_profiles()` ra ngoài `paired_gate()` / `TotpVaultService._lock` trong `VaultCoordinator.get_totp_status`, `TotpVaultService` và các route `/api/v1/totp/*`.
- Cập nhật `.github/workflows/web-e2e.yml` để tải lên trace E2E cả khi lượt chạy bị `cancelled()` bên cạnh `failure()`.

## 2.6.0 - 2026-12-28

### Thêm

- **Unified Secrets Vault V1** (`secrets_vault.json`): middleware `VaultSecurityMiddleware` chỉ cho phép loopback kèm `Cache-Control: no-store`, quản lý tài khoản/bí mật mã hóa theo thư mục, ghép đôi và nâng cấp 2FA Vault cũ, xuất/nhập bản sao lưu mã hóa có xem trước và gộp, tự khóa khi rảnh, tự xóa bảng tạm (kèm cầu nối `NSPasteboard` riêng trên macOS), và bộ kiểm thử Live E2E bằng Playwright (`RONC_LIVE_E2E=1`).
- **2FA Authenticator Vault V1**: kho mã TOTP/HOTP tích hợp xuyên suốt Web UI, REST API, MCP server, giải mã QR và tự động điền trên trình duyệt.
- **Giao diện Obra Nova & shell desktop `pywebview`**: hợp nhất về một giao diện web chạy trong cửa sổ `pywebview` gốc kèm live screencast viewer, lưu tùy chọn giao diện vào `preferences.json` (theme, accent, ngôn ngữ, số dòng/trang), launcher 1-click (`run_ronc_profile.command` / `run_ronc_profile.bat`), và kiểm tra WebView2 trên Windows kèm fallback sang Chromium `--app` hoặc trình duyệt mặc định.
- Script kiểm tra fingerprint đa nền tảng (`fp_audit.py`), tài liệu/hướng dẫn/mẫu cộng đồng song ngữ EN/VI, hướng dẫn Copilot và cấu hình Codespaces devcontainer.

### Thay đổi

- Gỡ bỏ hoàn toàn giao diện desktop Flet cũ (`src/ui/` và phụ thuộc `flet`); khởi chạy desktop nay đi thẳng qua `src.webview_app` (`pywebview` kèm fallback trình duyệt).
- Nâng phiên bản phát hành lên `2.6.0` (`pyproject.toml`, `src/api/app.py`, `src/core/strings.py`, `tests/test_ronc_branding.py`).
- Bổ sung ghi công và giấy phép cho `cryptography` trong `THIRD_PARTY_NOTICES.md`.
- Cập nhật tài liệu kiến trúc và đóng góp (`README.md`, `README.vi.md`, `CLAUDE.md`, `CONTRIBUTING.md`, `PRODUCT.md`, `DESIGN.md`) theo kiến trúc `pywebview` và `src/web/index.html`.

### Sửa

- Gia cố cầu nối lưu/xuất tệp trên desktop với ghi nguyên tử `0o600`, hỏi xác nhận ghi đè trên GTK, chuẩn hóa thông báo lỗi không rỗng, hàng rào chặn ghi bảng tạm sau khi đóng cửa sổ, và kiểm tra sống của luồng server trong `_run_browser_server_loop` (kể cả thoát sớm trước khi mở trình duyệt fallback nếu server thread đã dừng).
- Sửa tách JSON khi giải mã QR bằng JXA nếu marker xuất hiện bên trong dữ liệu payload (`raw.split(_JXA_JSON_MARKER, 1)`).
- Xử lý triệt để các lỗi tranh chấp khóa phiên, chuyển tab, khóa ô nhập và xuất/nhập đồng thời trong Kho Vault và hộp thoại 2FA độc lập.
- Ổn định CI đa nền tảng, kiểm thử Web E2E viewer (`tests/viewer.e2e.ts`) và kiểm thử launcher desktop (`tests/test_vault_desktop.py`).
- Sửa deadlock khởi động Camoufox trên Windows trong `watch_launcher` bằng cách thay `os.read(0)` chặn trên pipe đồng bộ bằng polling không chặn `PeekNamedPipe` của Win32 trên handle nhân bản không kế thừa (gỡ bỏ `xfail` trên `win32` cho `test_runner_releases_profile_after_launcher_is_killed[camoufox]`), đồng thời mở rộng tìm nhị phân Chromium đa nền tảng cho Live Vault E2E (`PLAYWRIGHT_BROWSERS_PATH` và cache mặc định trên Windows/Linux/macOS).
- Bổ sung cơ chế tắt an toàn khi nhận `SIGTERM`/`SIGINT` trên desktop (`_native_signal_shutdown` dùng `GLib.unix_signal_add` trên Linux/GTK, `PyObjCTools.MachSignals` trên macOS và luồng theo dõi dự phòng không chặn) kèm bảo vệ chống deadlock `@_shown_call` khi tín hiệu đến sớm trong `src.webview_app` để luôn dọn bảng tạm, máy chủ HTTP và tiến trình trình duyệt; loại bỏ race condition trong `tests/test_vault_live_e2e.py` và `tests/warming.e2e.ts`.

## 2.5.0 - 2026-12-22

### Thêm

- Bổ sung ghi công đầy đủ cho **[Fury](https://github.com/furyteamtop/fury-antidetect-browser)** (`furyteamtop`, AGPL-3.0) trong `THIRD_PARTY_NOTICES.md`, `README.md`, `README.vi.md` và `chrome_engine/README.md`.
- Bổ sung tệp [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) và cập nhật ghi công đầy đủ các nguồn upstream, tác giả, bản vá, font và thư viện phụ thuộc trong `LICENSE`, `README.md`, `README.vi.md`, `pyproject.toml`, `native/chromium-148/README.md` và `chrome_engine/README.md`.

### Thay đổi

- Chuẩn hóa tên maintainer/bản quyền thành `RonC (@chunganhhao)` (`LICENSE`, `pyproject.toml`, `CODE_OF_CONDUCT.md`, `README.md`, `README.vi.md`) và đồng bộ phiên bản phát hành `2.5.0` (`pyproject.toml`, `src/api/app.py`).
- Cập nhật ghi công `camoucat` / `camoucore`, `Fury 0.10.3 (159)` và `mcp` (Model Context Protocol / LF Projects, LLC) trong `THIRD_PARTY_NOTICES.md`, `README.md`, `README.vi.md` và `chrome_engine/README.md`.
- Dọn tài liệu handoff nội bộ (`HANDOFF_CODEX_PONYTAIL_REVIEW.md`) khỏi thư mục gốc repo, mở rộng `.gitignore` cho `HANDOFF_CODEX_*.md`, đưa mục Quản lý core an toàn ra đúng cấp tiêu đề trong `README.md`/`README.vi.md`, và cập nhật lệnh `camoucat fetch` trong `docs/DEPLOY.md`.

- Nâng cấp stack Camoufox lên `camoucat[geoip]==0.5.12`, `camoucore==0.8.3`, `playwright==1.62.0` và bản phát hành trình duyệt Firefox `v159.0-beta.48` (giữ nguyên định danh lưu trữ `engine="camoufox"`, `camoufox_data/` và định dạng ZIP backup).
- Tắt mặc định telemetry (`telemetry=False`) trên toàn bộ 6 điểm khởi chạy (`runner.py`, `cookie_tool.py`, và 4 script E2E Python).
- Bổ sung kiểm chứng nguồn gốc `compatibility.ini` nghiêm ngặt, trình phân giải đường dẫn chỉ đọc thống nhất (tránh thư mục bóng `~/Library/Caches/camoucat` rỗng và xử lý đúng biến môi trường `CAMOUCAT_EXECUTABLE_PATH=""`), khóa `profile_lease` cho cả hai engine trong `cookie_tool.py`, `require_store=True` cho managed launcher/cookie tool, khóa liên tiến trình không phụ thuộc `TMPDIR` (hỗ trợ `FOXPROFILE_LEASE_DIR`), biên nhận `recovery.json` 11 trường và quy tắc dọn dẹp trùng lặp chính xác 11-tuple trong `prune_unused()`.
- Sửa lỗi giới hạn `screen.availLeft`/`availTop` trên Linux, đồng bộ lại bước sửa zoom DPR trong chế độ cửa sổ gọn (`_apply_compact_camoufox_window`), đồng bộ phiên bản xem trước UA theo từng profile trên Desktop dialog, từ chối locale `zz-ZZ` (fail-closed) và timezone `Factory`.
- Hoàn tất đồng bộ thương hiệu **RonC Profile** trong các tài liệu/cấu hình (`CONTRIBUTING.md`, `SECURITY.md`, `PRODUCT.md`, `DESIGN.md`, `CLAUDE.md`, `docs/DEPLOY.md`, `.env.example`), đổi tên `foxprofile_mcp.py` → `ronc_profile_mcp.py`, `run_foxprofile.bat` → `run_ronc_profile.bat`, `deploy/foxprofile.service` → `deploy/ronc-profile.service`, `deploy/nginx-foxprofile.conf` → `deploy/nginx-ronc-profile.conf`, và key server MCP thành `ronc-profile` (vẫn giữ tương thích biến môi trường `FOXPROFILE_*`).
- Chụp lại toàn bộ 12 ảnh giao diện **RonC Profile** (EN + VI) trong `docs/images/`, đồng bộ mô tả nhãn trạng thái trong `README.md` / `README.vi.md`, và dọn các comment `PionLogin` cũ trong mã nguồn giao diện.

### Sửa

- Nâng MCP SDK lên `mcp>=2.3.0,<3` (`FastMCP` → `MCPServer`, Streamable HTTP `/mcp` dùng API công khai của SDK); danh sách tool, xác thực token và hành vi không đổi.
- Web panel trả tiêu điểm về nút Giao diện khi nhấn Esc, đóng danh sách ngôn ngữ cùng bảng Giao diện và giữ tiêu điểm ở nút chọn ngôn ngữ sau khi chọn.
- App desktop: ô nhập và dropdown dùng `border=OutlineInputBorder(...)` theo từng trạng thái thay cho `border_color` / `focused_border_color` / `border_radius` đã bị Flet 1.x đánh dấu deprecated (sẽ bị gỡ ở Flet 1.3); giao diện giữ nguyên. Nâng yêu cầu tối thiểu `flet>=1.1.4`, `fastapi>=0.162.5`, `httpx>=0.29.0`, `ruff>=0.17.7` và `actions/download-artifact@v8`.
- Tác vụ ngâm dùng tên profile mới khi profile được đổi tên từ tiến trình khác.
- Hàng đợi ngâm trên desktop và web panel không còn báo đang chạy khi tiến trình thực thi đã thoát.
- Web panel giữ tiêu điểm bàn phím trên nút Cài đặt của extension sau khi lưu.
- Hiển thị tác vụ ngâm từ kho dùng chung, cho phép chạy thủ công, dừng hoặc xóa tác vụ do tiến trình khác tạo, và không bỏ sót profile mới được tiến trình khác tạo khi chạy tác vụ.
- Chấp nhận mật khẩu chứa `://` khi nhập proxy theo định dạng `host:port:user:pass`.
- API không còn lỗi 500 với token hoặc `Origin` có ký tự lạ, từ chối văn bản profile chứa Unicode hỏng thay vì lưu rồi làm hỏng danh sách profile, trả lời ngay lệnh launch đang chờ khi trình duyệt bị dừng trước lúc sẵn sàng, và kênh điều khiển trang không còn đi qua proxy của hệ thống.
- API trả lỗi 400 khi nhận giá trị `preset` không được hỗ trợ thay vì âm thầm dùng mẫu ngâm mặc định.
- Chặn mở chồng hộp thoại bất đồng bộ (Browser cores, MCP, Extensions), trả tiêu điểm về nút mở khi nhấn Esc, và giữ tiêu điểm bàn phím khi đổi chip MCP, xóa tag hoặc bật/xóa extension trên web panel.
- Giữ tiêu điểm bàn phím trên nút Hiện kết quả Mail khôi phục khi danh sách profile trên app desktop tự cập nhật.
- Giữ tiêu điểm bàn phím trên nút Hiện hoặc Ẩn khi bật hoặc tắt kết quả khớp Mail khôi phục trên app desktop.
- Tìm profile theo tên trên app desktop và web panel nhận các cách viết Unicode tương đương, kể cả khi khác chữ hoa/thường.
- Sửa nút Tải lại trong trình xem để tải lại tab đang mở, giữ tiêu điểm bàn phím khi thao tác hàng loạt hoặc trên tác vụ ngâm, và dịch tên kịch bản, số bước và số hồ sơ trong hàng đợi ngâm trên desktop và web.
- Web panel giữ tiêu điểm bàn phím trên nút sao chép, nút mở/dừng và nút sửa sau khi đổi tên profile.
- Web panel hiển thị trạng thái ngâm tài khoản bằng ngôn ngữ đang chọn ngay cả khi chưa có kết quả đã lưu.
- Web panel trả tiêu điểm bàn phím về đúng nút của profile sau khi đóng hoặc lưu hộp thoại, kể cả khi danh sách đã được cập nhật.
- Hiển thị kết quả ngâm tài khoản bằng ngôn ngữ đang chọn trên app desktop và web panel, không thay đổi dữ liệu đã lưu.
- Web panel hướng dẫn mở lại profile từ web panel hoặc API để xem màn hình khi profile được mở từ app desktop, thay vì báo nhầm là trình duyệt đã dừng.
- Khôi phục bước kiểm tra định dạng Ruff trong CI cho thay đổi cửa sổ trình duyệt; không đổi hành vi.
- Test `test_ready_publish_and_exit_race_never_returns_502_after_owner_bound` không còn lỗi ngẫu nhiên trên CI: test chờ mốc dừng được ghi xong vào kho rồi mới đọc lại; không đổi hành vi.
- Trên macOS, các cách viết Unicode tương đương của cùng một đường dẫn dùng chung khóa cho profile và kho dữ liệu.
- Giữ thời điểm dừng của phiên trình duyệt trước nếu lần mở lại profile thất bại trước khi trình duyệt sẵn sàng.
- Bỏ qua bài kiểm thử Fury dùng shell POSIX và truyền file descriptor khi chạy CI trên Windows.
- Không đưa thư mục WidevineCdm vào tệp ZIP của profile dù tên khác chữ hoa/thường; xác minh bản sao lưu khi đổi core theo cùng quy tắc.
- Cho phép hủy cài đặt core khi kết nối tải xuống bị treo ở bước bắt tay TLS.
- Trình xem giữ tiêu điểm khi chọn tab và đồng bộ URL, tab với trang đang hiển thị; thông báo lỗi khi kiểm tra proxy từ danh sách profile dùng ngôn ngữ đã chọn.
- Khi mở trình xem từ web panel, giữ tiêu điểm bàn phím bên trong và trả về nút Xem màn hình khi đóng.
- Chấp nhận URL khởi động dạng `host:cổng?truy_vấn` hoặc `host:cổng#đoạn` mà không cần thêm dấu gạch chéo.
- Sau khi nhấn Enter để điều hướng trong trình xem, hiển thị URL đích sau chuyển hướng mà không ghi đè nội dung đang nhập.
- Khi nhập ZIP của profile đang chạy, app desktop hiện thông báo lỗi yêu cầu dừng trình duyệt thay vì mã lỗi hệ thống.
- Web panel giữ bản nháp khi mở Quản lý Tiện ích từ trình sửa profile và cho phép chọn lại cùng một tệp để nhập cookie.
- Khi tạo, đổi tên hoặc nhập profile, chặn tên Unicode tương đương trỏ vào cùng thư mục; app desktop báo trùng tên ngay trong hộp thoại.
- Màn hình xem trên web panel cập nhật tab đang mở và URL ngay cả khi thao tác trùng lúc đang lấy ảnh màn hình.
- Web panel giữ tiêu điểm bàn phím trên nút phân trang và ô chọn số dòng khi bảng tải lại.

- App desktop lấy dữ liệu profile mới nhất khi xuất ZIP và báo ngay trong hộp thoại nếu profile đã bị xóa.
- API và app desktop từ chối URL mở mặc định có cổng không hợp lệ và hiển thị lỗi theo ngôn ngữ đang dùng.
- Web panel bỏ qua ảnh đến muộn sau khi đóng màn hình xem và không để ảnh cũ ảnh hưởng lần mở sau.
- Nhật ký hoạt động trên thanh bên desktop hiển thị cả dòng cuối khi nhiều dòng đến liên tiếp.

- Trình sửa profile trên desktop và web panel không ghi đè các trường vừa được cập nhật ở nơi khác; web panel giữ tiêu điểm ô Chọn tất cả và vị trí cuộn ngang khi bảng tải lại.

- Desktop và web panel tự trở về bộ lọc Tất cả khi tag đang chọn không còn trên profile nào; web panel giữ tiêu điểm khi chọn bộ lọc bằng bàn phím.

- Web panel: Ngâm tài khoản yêu cầu chọn ít nhất một profile để lưu hoặc chạy chiến dịch, không tự chọn profile đầu tiên.

- Web panel: giữ tên chiến dịch ngâm tài khoản khi đổi profile, hiện đúng trạng thái khi chạy lại, giữ tiêu điểm khi chọn kịch bản bằng bàn phím và không để tên dài lấn các nút trong danh sách tác vụ.

- App desktop: cuộn được toàn bộ biểu mẫu và danh sách tác vụ đã lưu trong hộp thoại Ngâm tài khoản ở cửa sổ 900 × 600, kể cả khi mở trình nhập kịch bản.

- App desktop: hộp thoại ngâm tài khoản điền sẵn tên chiến dịch theo ngôn ngữ đang dùng (“Ngâm 2 hồ sơ” trong tiếng Việt), hiển thị trọn gợi ý giờ chạy và gợi ý nhãn mặc định trong Kho Proxy không còn bị cắt.

- App desktop đóng sáu hộp thoại bằng phím Esc, hiển thị trọn nhãn trường khi sửa nhanh profile và dùng “Giao diện” thay cho “Theme” trong phần cài đặt tiếng Việt.

- App desktop nhớ ngôn ngữ, giao diện sáng/tối, màu nhấn, số dòng mỗi trang cùng kích thước và vị trí cửa sổ sau khi thoát và mở lại (vị trí chỉ khôi phục khi còn nằm trên một màn hình); bộ lọc profile vẫn trở về Tất cả.

- App desktop đồng bộ số lịch ngâm tài khoản, không đoán DPR khi Chromium dùng cấu hình tự động và tách số proxy được thêm/cập nhật khi nhập; web xóa token bị từ chối mà không ảnh hưởng lần đăng nhập mới.

- API giữ đủ các thay đổi khi nhiều yêu cầu PATCH sửa các trường khác nhau của cùng một profile; phím `/` không chuyển tiêu điểm ra sau hộp thoại web; số tiện ích trên thanh bên desktop cập nhật ngay sau khi cài hoặc xóa.

- App desktop: bỏ màn hình chưa xác định khỏi dòng fingerprint và giữ nguyên vị trí các profile khi chọn hoặc bỏ chọn.

- App desktop: giảm tải CPU khi đổi kích thước cửa sổ ở trang có nhiều profile.

- App desktop: cập nhật trạng thái lịch ngâm tài khoản ngay trong hộp thoại đang mở và hiển thị lại hướng dẫn, đoạn cấu hình cùng nút sao chép trong phần kết nối MCP.

- App desktop: vô hiệu hóa nút khi đang dừng profile, hiển thị lỗi do kho profile bận theo ngôn ngữ đang dùng và hướng dẫn giải phóng dung lượng khi giải nén core bị đầy ổ.

- App desktop: dừng hàng loạt hiển thị đúng “Đang dừng”, mở nhiều profile không còn lỗi do tranh chấp khóa ngắn khi đọc dữ liệu, và Quản lý core hướng dẫn giải phóng dung lượng khi ổ đĩa đầy.

- App desktop: nhấn Esc để đóng hộp thoại quản lý và sửa profile, nhấp đúp bút chì chỉ mở một hộp thoại, và nhấn Enter trong ô tên để tạo hoặc lưu profile.

- App desktop: cập nhật đồng thời số lượng Kho Proxy ở thanh bên và chân trang, giữ nội dung dài trong cột, cho phép hủy xác nhận xóa bằng Esc và giữ các nút đứng yên khi hiện thông báo lưu.

- Sau khi app hoặc server bị buộc tắt, Chromium tự đóng an toàn để có thể mở lại, dừng hoặc xoá profile sau khi khởi động lại mà không mất dữ liệu.

- Nhiều tiến trình dùng chung dữ liệu: hai lần sửa tiện ích cùng lúc không còn mất một thay đổi; Dừng ngâm tài khoản từ tiến trình khác thật sự dừng lượt chạy, tiến trình khác không chạy trùng tác vụ đang chạy; `GET /profiles/<name>` và MCP `get_profile` thấy ngay profile tiến trình khác vừa tạo. Thanh thao tác hàng loạt cho biết số profile đã chọn đang bị bộ lọc ẩn, và menu Giao diện/Ngôn ngữ trên web vừa màn hình 320 px.

- Xuất ZIP profile Chromium đang chạy không còn vướng file khoá hay để lại bản sao lưu dở; các tiến trình không ghi đè proxy của nhau; cookie Netscape giữ nguyên giá trị rỗng; bộ tạo cũ và ô chọn CPU dùng số nhân phù hợp với GPU Apple Silicon.

- Không chạy lịch ngâm tài khoản đã bị xoá từ tiến trình khác; web giữ ghi chú nhiều dòng và tiêu điểm ô chọn, đồng thời chỉ tải lại danh sách một lần khi mở hoặc dừng nhiều profile.

- Tác vụ ngâm tài khoản giữ đúng profile khi đổi tên và không treo ở trạng thái đang chạy khi không lưu được; web cập nhật fingerprint theo danh sách, hiển thị đúng cổng proxy và cho phép sửa URL mở mặc định.

- Profile Chrome mới mặc định theo hệ điều hành của máy; lỗi mở trình duyệt hiển thị lý do dễ hiểu bằng đúng ngôn ngữ trên desktop và web, tooltip giữ lý do thất bại và nhãn phân trang rõ ràng hơn. Trên macOS, mặc định tắt Impeller để tooltip không bị lỗi chữ, vẫn giữ giá trị `FLET_NO_IMPELLER` do người dùng đặt.

- Chromium 148: phát hiện patch bị thiếu khi bỏ qua chuỗi patch đã áp dụng và đối chiếu font được bảo vệ với danh sách cài trên máy, tránh bỏ sót font bị ẩn ở cả hai seed.
- Hộp thoại tiện ích hiển thị trạng thái trống, GPU Chrome khớp fingerprint đã lưu, bảng màu không tràn khi mở menu ngôn ngữ và hộp thoại Cookie co vừa nội dung.
- Bố cục desktop tự xuống dòng khi thu nhỏ cửa sổ, giữ tìm kiếm, thao tác profile và phân trang luôn trong khung nhìn.
- Hộp thoại Ngâm TK hiển thị và ghi log lỗi khi không lưu được tác vụ, không chạy tác vụ hay để lại lịch chưa lưu trong bộ nhớ.
- Cảnh báo engine Chromium trong hộp thoại tạo profile giờ đọc được ở giao diện tối sau khi đổi giao diện.
- Import/export cookie của profile Chrome dùng core đã gắn với profile và giữ `profile_lease`, không yêu cầu cài thêm core mặc định.
- Lưu cài đặt tiện ích thất bại sẽ khôi phục cấu hình cũ và hiển thị lỗi, không còn báo đã lưu nhầm.
- Cài lại tiện ích thất bại khi lưu sẽ giữ nguyên phiên bản và dữ liệu tiện ích trước đó.
- Cài nhiều tiện ích trên desktop hiển thị kết quả từng file, không còn che mất lỗi khi có file cài thành công.
- Gán proxy từ pool chỉ báo thành công sau khi lưu profile (`strict=True`); nếu ghi thất bại, khôi phục proxy cũ trong bộ nhớ và hiển thị lỗi trên giao diện thay vì crash.
- File ZIP xuất profile không còn chứa chính nó khi lưu trong thư mục dữ liệu của profile.
- Import ZIP kiểm tra `profile.json` là JSON object và `os_type` là chuỗi hợp lệ trước khi lưu, tránh làm lỗi danh sách profile.
- App desktop: ô chọn số dòng mỗi trang trong danh sách profile hiển thị đầy đủ số đã chọn.
- App desktop: Import proxy vào pool khi không ghi được file proxy hiện lỗi ngay trong hộp thoại, giữ nguyên danh sách nhập và pool như trước thay vì im lặng không báo gì.
- App desktop: Lỗi nhập profile trùng tên và JSON cookie sai định dạng hiển thị đúng ngôn ngữ giao diện, không lộ chi tiết bộ phân tích JSON.
- Ngâm TK: Khi không lưu được thao tác xoá hoặc dừng tác vụ, giữ nguyên danh sách và trạng thái tác vụ, đồng thời hiển thị lỗi trong hộp thoại.
- Khởi động trình duyệt chỉ đếm các tab khôi phục thành công; nếu tất cả đều lỗi, mở URL khởi động đã cấu hình và không để lại tab trống thừa.
- API: PATCH profile với notes, account_uid, start_url hoặc tags là null sẽ xoá giá trị đã lưu; trường không gửi vẫn được giữ nguyên.
- Gán tiện ích không còn ghi đè tiện ích vừa lưu khi sửa profile; cửa sổ desktop khi mở trên macOS nằm giữa và vừa vùng hiển thị.
- App desktop: giữ nguyên thứ tự profile khi lưu ID không đổi trong danh sách đã lọc.

## 2.4.0 - 2026-10-30

### Thay đổi
- Engine Chrome không còn là thử nghiệm: bỏ nhãn "experimental"/"thử nghiệm" trong app, web panel, API và MCP. README có mục "Giới hạn đã biết" (font lấy từ máy, kích thước màn hình thật khi chạy có cửa sổ, không có Widevine, ghim bản 148, WebRTC khi có proxy).
- Locale tự động được chọn một lần cho mỗi quốc gia rồi giữ cố định theo profile (file `geo_locale.json` trong thư mục profile), trên cả Camoufox và Chrome. Trước đây locale bị chọn lại ngẫu nhiên ở mỗi lần mở, nên cùng một tài khoản có thể hôm nay là `en-US`, hôm sau là `es-US`. Locale này đi kèm khi xuất profile và bị xoá khi tạo fingerprint mới.
- Kiểm tra IP không còn cảnh báo "locale ngẫu nhiên"; khi kiểm tra theo profile (`/profiles/{name}/ip-check`, MCP `check_profile_ip`) kết quả hiện locale mà profile đang giữ.
- Ngôn ngữ giao diện mặc định của app desktop và web panel là English; đặt `FOXPROFILE_LANG=vi` (hoặc bấm "Tiếng Việt" trong app) để dùng tiếng Việt.

### Sửa
- App desktop: nút "Launch" không còn bị gãy chữ thành hai dòng khi dùng giao diện English.
- Proxy dạng `host:port:user:pass` có `@` hoặc `:` trong mật khẩu không còn bị bỏ qua (trước đây profile mở mà không qua proxy). Chấp nhận proxy IPv6 dạng `[2001:db8::1]`; host proxy tối đa 253 ký tự.
- Tên profile không phân biệt hoa thường: "Demo" và "demo" không còn tạo được hai profile dùng chung một thư mục dữ liệu trên Windows/macOS. Đổi tên chỉ khác hoa thường vẫn giữ nguyên dữ liệu; tên chứa ký tự điều khiển bị từ chối.
- Đổi tên profile sang tên có thư mục dữ liệu sót lại trả về lỗi 409 thay vì làm hỏng danh sách profile. `profiles.json` được ghi nguyên tử, và các thao tác đồng thời (API, MCP, app) không còn ghi đè lẫn nhau, gây lỗi 500 hay xoá nhầm thư mục của profile vừa tạo lại.
- Proxy không vào được mạng báo lỗi dễ hiểu ("no internet connection through proxy host:port") thay vì chuỗi lỗi nội bộ; chi tiết vẫn có trong log.
- MCP `update_profile(proxy="")` xoá được proxy.
- Điều khiển trang từ chối cả scheme bị mã hoá phần trăm (`%66ile:`) và URL hỏng như `[::1`.
- Web panel: xác nhận "New fingerprint" không còn đóng luôn hộp thoại cookie; Esc đóng màn hình xem trực tiếp và đúng hộp thoại trên cùng; hiện lỗi kèm nút Thử lại khi không kết nối được server thay vì trang trắng; nút Lưu và các thao tác cookie bị khoá khi đang chạy; lỗi 422 hiển thị dễ đọc.
- App desktop: hỏi xác nhận trước khi tạo fingerprint mới; ô chọn ở tiêu đề bảng không còn bỏ chọn các profile ở trang khác; rail hiện số profile và số trình duyệt đang chạy; hộp thoại xoá nói rõ cookie và dữ liệu sẽ mất vĩnh viễn.

## 2.3.1 - 2026-10-09

### Sửa
- Web panel: bảng profile không còn tràn mất cột thao tác (Mở/Dừng) khi cửa sổ trình duyệt hẹp hơn khoảng 1460px; bảng giờ đổi bố cục theo bề rộng thực của chính nó.
- Profile không còn kẹt ở trạng thái "Đang mở" trên app desktop khi cùng lúc được mở qua API hoặc MCP; hai lệnh mở đồng thời cho cùng một profile không còn khởi chạy hai trình duyệt.

## 2.3.0 - 2026-10-09

### Thay đổi
- Thiết kế lại giao diện app desktop và web panel theo một hệ thống chung (xem `DESIGN.md`): nền giấy sáng, rail xanh, bảng profile thẳng cột với cột Thiết bị / Proxy / Timezone · Locale, và "dấu" trạng thái (đang chạy, đang mở, lỗi) phân biệt bằng cả hình dạng lẫn màu. Font Be Vietnam Pro và JetBrains Mono được đóng gói sẵn (OFL), chạy được không cần mạng.
- Thêm bộ lọc profile kèm số đếm (tất cả, đang chạy, có/không proxy, engine Chrome) trên cả hai giao diện; web panel có thêm thao tác hàng loạt và hộp thoại xác nhận riêng; app desktop đổi được Tiếng Việt / English ngay khi đang chạy.
- Thuật ngữ chuyên ngành giữ tiếng Anh trong giao diện tiếng Việt (fingerprint, engine, timezone, locale).

### Thêm
- Nhân **Chrome (thử nghiệm)** bên cạnh Camoufox, dựa trên fingerprint-chromium: chọn khi tạo profile trên app, web panel, REST API (`"engine": "chrome"`) và MCP (`create_profile(engine="chrome")`). Nhân cố định sau khi tạo. Cookie, fingerprint, điều khiển trang, mở lại tab và Kiểm tra IP dùng được như profile Camoufox. Bản trình duyệt được tự tải ở nền khi tạo profile Chrome đầu tiên, hoặc lúc mở profile nếu chưa có (cũng tải tay được bằng `python -m chrome_engine fetch`).
- Proxy dạng `host:port:user:pass` (định dạng thường gặp của nhà bán proxy) được chấp nhận ở mọi nơi nhập proxy, kể cả có tiền tố `socks5://`.
- Mở lại các tab đang mở khi profile được dừng (lưu vào `camoufox_data/<profile>/tabs.json` mỗi 2 giây khi tab thay đổi, chỉ `http`/`https`, tối đa 30 tab). Tắt bằng `FOXPROFILE_RESTORE_TABS=false`.

### Sửa
- Rò rỉ DNS khi dùng proxy `socks5://`/`socks4://`: việc tra IP đi ra lúc mở profile và nút **Kiểm tra IP** từng phân giải tên miền bằng DNS của máy (lộ nhà mạng thật). Nay chuyển sang `socks5h://`/`socks4a://` để proxy phân giải. Bản thân trình duyệt không bị ảnh hưởng.
- Chế độ `HEADLESS=virtual` (server Linux) không còn bỏ sót tiến trình Xvfb khi profile mở lỗi (ví dụ proxy không vào được) hoặc khi runner bị kill cứng/crash. Runner tự quản lý màn hình ảo và ghi lại Xvfb nó đã bật (theo PID và thời điểm khởi động, trong thư mục tạm riêng của user) để launcher, hoặc lần mở sau, tắt đúng Xvfb đó.

## 2.2.0 - 2026-10-08

### Thêm
- Đặt cố định múi giờ (IANA) và ngôn ngữ (`vi-VN`) cho từng profile; để trống vẫn tự động theo IP.
- Nút **Kiểm tra IP**: đối chiếu IP đi ra với Cloudflare, ipinfo và ip-api, cảnh báo lệch quốc gia/múi giờ, IP datacenter, proxy dual-stack và ngôn ngữ ngẫu nhiên. Có trên app, web panel, REST API (`GET /profiles/{name}/ip-check`, `POST /proxy/geo-check`) và MCP (`check_profile_ip`).
- Hướng dẫn triển khai lên server Linux (`docs/DEPLOY.md`, `deploy/`) và các script e2e thủ công (`tests/e2e/`).

## 2.1.0 - 2026-10-08

### Thêm
- MCP server (27 tool) cho AI agent, qua stdio và qua HTTP tại `/mcp`.
- Web panel có token bảo vệ, xem và điều khiển màn hình trình duyệt từ xa.
- Server mode chạy ẩn trình duyệt (`python -m src.server`).
- Hộp thoại hướng dẫn kết nối MCP cho Claude Code, Cursor, VS Code và Claude Desktop.

### Sửa
- Server mode đọc đúng `FOXPROFILE_HEADLESS` từ `.env`.

## 2.0.0 - 2026-10-08

Phát hành đầu tiên của FoxProfile: vân tay cố định theo profile, proxy riêng, xuất/nhập cookie (JSON và Netscape), REST API, giao diện tiếng Việt/tiếng Anh.
