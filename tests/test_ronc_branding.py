import hashlib
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.api.app import create_app
from src.core.strings import STRINGS
from src.core.version import APP_VERSION


def test_ronc_branding_and_public_logo():
    assets = Path(__file__).resolve().parents[1] / "src" / "assets"
    for language in ("en", "vi"):
        assert STRINGS[language]["app_name"] == "RonC Profile"
        assert STRINGS[language]["window_title"] == "RonC Profile"
    assert (assets / "icon.ico").read_bytes()[:4] == b"\x00\x00\x01\x00"
    assert (
        hashlib.sha256((assets / "icon.png").read_bytes()).digest()
        == hashlib.sha256((assets / "logo.png").read_bytes()).digest()
    )
    # These public routes do not need a profile manager or a running scheduler.
    client = TestClient(create_app(SimpleNamespace()), base_url="http://127.0.0.1")
    info = client.get("/api/v1/info").json()
    assert info["name"] == "RonC Profile"
    assert info["version"] == APP_VERSION
    assert client.get("/openapi.json").json()["info"]["title"] == "RonC Profile API"
    logo = client.get("/assets/icon.png")
    assert logo.status_code == 200
    assert logo.headers["content-type"] == "image/png"
    assert logo.content == (assets / "icon.png").read_bytes()
    assert "<title>RonC Profile</title>" in client.get("/").text
    assert 'href="#fox"' not in client.get("/").text
    assert client.get("/assets/profiles.json").status_code == 404


def test_docs_rebrand_and_fury_attribution():
    root = Path(__file__).resolve().parents[1]

    for new_rel, old_rel in (
        ("ronc_profile_mcp.py", "foxprofile_mcp.py"),
        ("run_ronc_profile.bat", "run_foxprofile.bat"),
        ("deploy/ronc-profile.service", "deploy/foxprofile.service"),
        ("deploy/nginx-ronc-profile.conf", "deploy/nginx-foxprofile.conf"),
    ):
        assert (root / new_rel).is_file()
        assert not (root / old_rel).exists()

    doc_checks = {
        "CONTRIBUTING.md": ("RonC Profile", ("# Đóng góp cho FoxProfile",)),
        "SECURITY.md": ("RonC Profile", ("FoxProfile lưu cookie",)),
        "PRODUCT.md": ("RonC Profile", ("Name: **FoxProfile**",)),
        "DESIGN.md": ("RonC Profile", ("name: FoxProfile", "# Design System: FoxProfile")),
    }
    for rel, (required, forbidden) in doc_checks.items():
        text = (root / rel).read_text(encoding="utf-8")
        assert required in text
        for item in forbidden:
            assert item not in text

    for rel in (
        "THIRD_PARTY_NOTICES.md",
        "README.md",
        "README.vi.md",
        "chrome_engine/README.md",
        "chrome_engine/README.vi.md",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        assert "furyteamtop/fury-antidetect-browser" in text
        assert "AGPL-3.0" in text
        assert "chienbm98/foxprofile" in text

    for paired in (
        "CHANGELOG.md",
        "CHANGELOG.vi.md",
        "docs/DEPLOY.md",
        "docs/DEPLOY.vi.md",
        "chrome_engine/README.md",
        "chrome_engine/README.vi.md",
    ):
        assert (root / paired).is_file()

    for rel, (en_heading, vi_heading) in (
        ("SECURITY.md", ("# Security Policy", "# Chính sách bảo mật")),
        ("CODE_OF_CONDUCT.md", ("# Code of Conduct", "# Quy tắc ứng xử")),
        ("CONTRIBUTING.md", ("# Contributing to RonC Profile", "# Đóng góp cho RonC Profile")),
    ):
        text = (root / rel).read_text(encoding="utf-8")
        assert en_heading in text
        assert vi_heading in text

    for rel in ("THIRD_PARTY_NOTICES.md", "README.md", "README.vi.md"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "daijro/camoucat" in text
        assert "CamouBrowser/camoucore" in text

    for rel in ("LICENSE", "pyproject.toml", "README.md", "README.vi.md"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "RonC (@chunganhhao)" in text
        assert "chienbm98" in text

    assert f'version = "{APP_VERSION}"' in (root / "pyproject.toml").read_text(encoding="utf-8")
    assert not (root / "HANDOFF_CODEX_PONYTAIL_REVIEW.md").exists()

    readme_en = (root / "README.md").read_text(encoding="utf-8")
    assert readme_en.index("## Safe core management") < readme_en.index("## Acknowledgements")
    readme_vi = (root / "README.vi.md").read_text(encoding="utf-8")
    assert readme_vi.index("## Quản lý core an toàn") < readme_vi.index("## Ghi công")
