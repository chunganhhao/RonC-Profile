# Security Policy

English · [Tiếng Việt](#chính-sách-bảo-mật)

## Reporting a Vulnerability

**Do not open a public issue for security vulnerabilities.** Report them privately through the repository's **Security → Report a vulnerability** tab (GitHub Private Vulnerability Reporting).

Please include:

- A description of the vulnerability and its impact
- Steps to reproduce
- The affected version or commit

The maintainer (**RonC** — [@chunganhhao](https://github.com/chunganhhao)) will respond within 7 days and publish a fix before disclosing details publicly.

## High-Priority Scope

RonC Profile stores login cookies and proxy credentials for multiple accounts, so the following issues carry the highest priority:

- Reading or writing files outside the data directory (path traversal via profile names or imported ZIP archives)
- Leaking cookies, proxies, or proxy credentials into logs or off the machine
- Causing the REST API to listen beyond `127.0.0.1` without explicit user configuration
- Bypassing API / web panel token authentication, or accessing the browser control channel (`control.py`) without a token
- Allowing an AI agent via MCP to open `file://` URLs or read local files

## User Precautions

- When exposing the server to a network, always set `RONCPROFILE_API_TOKEN` (legacy `FOXPROFILE_API_TOKEN` is also accepted; at least 24 random characters) and serve over HTTPS.
- Web page content is untrusted data: pages may contain instructions attempting to trick AI agents.
- The `camoufox_data/` directory contains login cookies. Do not share or commit it.
- Only import profile ZIP archives or cookie files from sources you trust.

---

# Chính sách bảo mật

[English](#security-policy) · Tiếng Việt

## Báo cáo lỗ hổng

**Không mở issue công khai cho lỗ hổng bảo mật.** Hãy báo riêng qua tab **Security → Report a vulnerability** của repo (GitHub Private Vulnerability Reporting).

Vui lòng ghi rõ:

- Mô tả lỗ hổng và ảnh hưởng
- Các bước tái hiện
- Phiên bản hoặc commit bị ảnh hưởng

Maintainer (**RonC** — [@chunganhhao](https://github.com/chunganhhao)) sẽ phản hồi trong vòng 7 ngày và công bố bản sửa trước khi công khai chi tiết.

## Phạm vi đáng chú ý

RonC Profile lưu cookie đăng nhập và proxy của nhiều tài khoản, nên các lỗi sau được ưu tiên cao nhất:

- Đọc hoặc ghi file ngoài thư mục dữ liệu (path traversal qua tên profile hay file ZIP nhập vào)
- Lộ cookie, proxy hoặc mật khẩu proxy ra log hay ra ngoài máy
- Khiến REST API nghe ngoài `127.0.0.1` khi người dùng không chủ động cấu hình
- Vượt qua token của API / web panel, hoặc truy cập kênh điều khiển trình duyệt (`control.py`) mà không có token
- Cho AI agent qua MCP mở được URL `file://` hay đọc file trên máy

## Lưu ý cho người dùng

- Khi đưa lên mạng, luôn đặt `RONCPROFILE_API_TOKEN` (vẫn hỗ trợ biến cũ `FOXPROFILE_API_TOKEN`; ít nhất 24 ký tự ngẫu nhiên) và dùng HTTPS.
- Nội dung trang web là dữ liệu không tin cậy: trang có thể chứa chỉ dẫn nhằm lừa AI agent.
- Thư mục `camoufox_data/` chứa cookie đăng nhập. Không chia sẻ và không commit.
- Chỉ nhập profile ZIP hay file cookie từ nguồn bạn tin tưởng.
