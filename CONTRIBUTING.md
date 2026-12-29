# Contributing to RonC Profile

English · [Tiếng Việt](#đóng-góp-cho-ronc-profile)

Thank you for wanting to contribute! Every kind of contribution is welcome: bug reports, feature requests, documentation, translations, and code.

## Bug Reports and Feature Requests

- **Bugs:** open a [new issue](../../issues/new/choose) using the **Bug report** template. Include your OS, Python version, reproduction steps, and relevant excerpts from `logs/`.
- **Features:** use the **Feature request** template. Open an issue to discuss large changes before writing code so effort is not wasted.
- **Security issues:** do not open a public issue. See [SECURITY.md](SECURITY.md).

> ⚠️ Remove cookies, proxy passwords, and any account data before attaching logs or files.

## Pull Request Workflow

1. **Fork** the repository to your account and clone it locally.
2. **Create a branch** from `main`, named by change type:
   - `feat/<description>`: new feature
   - `fix/<description>`: bug fix
   - `docs/<description>`: documentation
   - `refactor/<description>`, `test/<description>`, `chore/<description>`
3. **Set up the dev environment:**
   ```bash
   python -m venv .venv
   .venv\Scripts\activate          # Windows
   source .venv/bin/activate       # Linux/macOS
   pip install -r requirements-dev.txt
   python -m camoucat fetch        # only needed to actually launch profiles
   ```
4. **Write code and tests.** Bug fixes should include a regression test. New features should include tests for their logic.
5. **Run checks before pushing:**
   ```bash
   ruff check conftest.py src tests chrome_engine native
   ruff format --check conftest.py src tests chrome_engine native
   pytest
   ```
6. **Commit** using [Conventional Commits](https://www.conventionalcommits.org/):
   ```text
   feat(cookies): export cookies as Netscape cookies.txt
   fix(api): report failed launches with status 502
   docs: add proxy format examples
   ```
7. **Open a Pull Request** against `main` and fill in the PR template. CI runs lint and tests on Windows, Linux, and macOS. PRs are merged once CI is green and at least one maintainer approves.

## Code Conventions

- Python ≥ 3.10 with type hints for new functions.
- Lint and format with `ruff` (configured in `pyproject.toml`).
- **Do not hardcode UI strings.** Add keys to `src/core/strings.py` for **both** `en` and `vi`, then call `get_string("key")`. Tests fail if a key is missing in either language.
- Always pass profile names through `validate_profile_name` before using them in file paths.
- Never commit `profiles.json`, `camoufox_data/`, `logs/`, or `.env`: they contain real cookies and proxies.

## Directory Layout

```text
src/
  api/          REST API (FastAPI): routes, schemas, token auth, /mcp over HTTP
  mcp_server/   MCP tools (client of the REST API; stdio entry: ronc_profile_mcp.py)
  web/          web panel (one HTML file, no build step)
  server.py     server mode entry point (API + panel, no desktop UI)
  core/         configuration, logging, i18n strings
  models/       Profile dataclass
  services/
    browser/    Camoufox/Chrome launching, fingerprints, cookies, page control (control.py)
    profile/    profile storage and ZIP export/import
    proxy/      proxy checking and Check IP (GeoIP cross-check)
  webview_app.py  pywebview desktop window + browser fallback
  utils/        name validation, proxy parsing
tests/          pytest suite
```

## Releasing

1. Update the version in both `src/core/version.py` (`APP_VERSION`) and `pyproject.toml` (`version`).
2. Move release notes from `Unreleased` into `## X.Y.Z - YYYY-MM-DD` in **both** `CHANGELOG.md` and `CHANGELOG.vi.md`, commit, and merge to `main`.
3. Push a stable tag `git tag vX.Y.Z && git push ronc vX.Y.Z`.
   - `.github/workflows/release.yml` verifies tag/version parity, extracts bilingual notes via `scripts/release_notes.py`, and creates the GitHub Release.
   - `.github/workflows/docker-publish.yml` builds, smoke-tests, and publishes `ghcr.io/chunganhhao/ronc-profile:X.Y.Z`.

## License

By submitting a contribution, you agree that it will be released under the project's [MIT License](LICENSE).

All participants are expected to follow the [Code of Conduct](CODE_OF_CONDUCT.md).

---

# Đóng góp cho RonC Profile

[English](#contributing-to-ronc-profile) · Tiếng Việt

Cảm ơn bạn đã muốn đóng góp! Mọi đóng góp đều được chào đón: báo lỗi, đề xuất tính năng, sửa tài liệu, dịch thuật hay viết code.

## Báo lỗi và đề xuất

- **Lỗi:** mở [issue mới](../../issues/new/choose) theo mẫu "Báo lỗi". Ghi rõ hệ điều hành, phiên bản Python, các bước tái hiện và trích đoạn log trong `logs/`.
- **Tính năng:** dùng mẫu "Đề xuất tính năng". Nên mở issue thảo luận trước khi viết code cho thay đổi lớn, để tránh làm xong mà không được nhận.
- **Lỗ hổng bảo mật:** đừng mở issue công khai. Xem [SECURITY.md](SECURITY.md).

> ⚠️ Trước khi đính kèm log hay file, hãy xóa cookie, proxy có mật khẩu và mọi thông tin tài khoản.

## Quy trình gửi Pull Request

1. **Fork** repo về tài khoản của bạn, rồi clone về máy.
2. **Tạo nhánh** từ `main`, đặt tên theo loại thay đổi:
   - `feat/<mô-tả>`: tính năng mới
   - `fix/<mô-tả>`: sửa lỗi
   - `docs/<mô-tả>`: tài liệu
   - `refactor/<mô-tả>`, `test/<mô-tả>`, `chore/<mô-tả>`
3. **Cài môi trường dev:**
   ```bash
   python -m venv .venv
   .venv\Scripts\activate          # Windows
   source .venv/bin/activate       # Linux/macOS
   pip install -r requirements-dev.txt
   python -m camoucat fetch        # chỉ cần nếu muốn chạy thử app
   ```
4. **Viết code và test.** Sửa lỗi thì thêm test tái hiện lỗi đó. Thêm tính năng thì thêm test cho phần logic.
5. **Kiểm tra trước khi đẩy lên:**
   ```bash
   ruff check conftest.py src tests chrome_engine native
   ruff format --check conftest.py src tests chrome_engine native
   pytest
   ```
6. **Commit** theo chuẩn [Conventional Commits](https://www.conventionalcommits.org/):
   ```text
   feat(cookies): export cookies as Netscape cookies.txt
   fix(api): report failed launches with status 502
   docs: add proxy format examples
   ```
7. **Mở Pull Request** vào nhánh `main` và điền đủ mẫu PR. CI sẽ tự chạy lint và test trên Windows, Linux và macOS. PR chỉ được merge khi CI xanh và có ít nhất một maintainer duyệt.

## Quy ước code

- Python ≥ 3.10, có type hint cho hàm mới.
- Định dạng và lint bằng `ruff` (cấu hình trong `pyproject.toml`).
- **Chữ hiển thị trên giao diện không viết cứng** mà thêm vào `src/core/strings.py` ở **cả** `en` và `vi`, rồi gọi `get_string("key")`. Test sẽ báo lỗi nếu thiếu khóa ở một trong hai ngôn ngữ.
- Tên profile luôn phải đi qua `validate_profile_name` trước khi dùng làm đường dẫn.
- Không commit `profiles.json`, `camoufox_data/`, `logs/` hay file `.env`: chúng chứa cookie và proxy thật.

## Cấu trúc thư mục

```text
src/
  api/          REST API (FastAPI): routes, schemas, token auth, /mcp over HTTP
  mcp_server/   MCP tools (client of the REST API; stdio entry: ronc_profile_mcp.py)
  web/          web panel (one HTML file, no build step)
  server.py     server mode entry point (API + panel, no desktop UI)
  core/         cấu hình, log, chuỗi đa ngôn ngữ
  models/       dataclass Profile
  services/
    browser/    khởi chạy Camoufox/Chrome, vân tay, cookie, điều khiển trang (control.py)
    profile/    lưu, xuất/nhập profile
    proxy/      kiểm tra proxy, Kiểm tra IP (đối chiếu GeoIP)
  webview_app.py  cửa sổ desktop pywebview + fallback trình duyệt
  utils/        kiểm tra tên, phân tích proxy
tests/          pytest
```

## Quy trình phát hành

1. Cập nhật phiên bản ở cả `src/core/version.py` (`APP_VERSION`) và `pyproject.toml` (`version`).
2. Chuyển ghi chú từ `Unreleased` sang `## X.Y.Z - YYYY-MM-DD` trong **cả** `CHANGELOG.md` và `CHANGELOG.vi.md`, commit rồi merge vào `main`.
3. Đẩy tag ổn định `git tag vX.Y.Z && git push ronc vX.Y.Z`.
   - `.github/workflows/release.yml` kiểm khớp version, trích release notes song ngữ qua `scripts/release_notes.py` và tạo GitHub Release.
   - `.github/workflows/docker-publish.yml` build, smoke-test và đẩy `ghcr.io/chunganhhao/ronc-profile:X.Y.Z`.

## Giấy phép

Khi gửi đóng góp, bạn đồng ý để đóng góp đó được phát hành theo [giấy phép MIT](LICENSE) của dự án.

Mọi người tham gia cần tuân theo [Quy tắc ứng xử](CODE_OF_CONDUCT.md).
