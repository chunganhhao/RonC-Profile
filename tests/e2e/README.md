# End-to-end scripts

Chạy thủ công với một RonC Profile thật (không thuộc `pytest`/CI vì cần trình duyệt và mạng).

| Script | Cần gì | Kiểm tra |
| --- | --- | --- |
| `api_e2e.py` | API đang chạy | vân tay cố định, cookie JSON/Netscape, launch thành công/thất bại |
| `control_e2e.py` | không (tự chạy launcher, headless) | điều khiển trang: navigate, snapshot, click, tab, chặn `file://` |
| `mcp_stdio_e2e.py` | API đang chạy | MCP qua stdio (`python -m src.mcp_server`, chạy bằng chính Python đang gọi script) |
| `mcp_http_e2e.py` | API đang chạy | MCP qua HTTP tại `/mcp`, 401 khi thiếu token |
| `panel_e2e.py` | API + web panel | đăng nhập, tạo/sửa profile, xem màn hình từ xa |
| `mcp_guide_e2e.py` | API + web panel | hộp thoại "Kết nối AI (MCP)" |
| `detection_e2e.py headless headed` | mạng | so headless/có cửa sổ trên các trang kiểm tra bot |
| `python -m chrome_engine.e2e.sharedworker_cleanup --out artifacts/worker-cleanup` | Google Chrome cục bộ | ChromeEngine + DOM: cleanup port qua iframe hai chiều, sibling còn hoạt động, không replay close; profile tạm, không tài khoản |

Biến môi trường:

```bash
RONCPROFILE_URL=http://127.0.0.1:8000     # địa chỉ RonC Profile
RONCPROFILE_API_TOKEN=...                 # nếu server có token
RONCPROFILE_DATA_DIR=camoufox_data        # api_e2e đọc fingerprint.json ở đây
E2E_OUT=e2e-output                       # nơi lưu ảnh chụp
E2E_ENGINE=chrome                        # engine cho mcp_*_e2e: chrome (mặc định) hoặc camoufox
E2E_OS_TYPE=macos                        # persona cho mcp_*_e2e; mặc định theo hệ điều hành của máy
```

Các script tạo profile tên `e2e-*`, `mcp-demo`, `http-demo`, `panel-demo`, `ctl-test`; nên chạy với một thư mục dữ liệu riêng (`RONCPROFILE_DATA_DIR`, `RONCPROFILE_PROFILES_FILE`) thay vì dữ liệu thật. Biến cũ `FOXPROFILE_*` vẫn được hỗ trợ làm fallback.
