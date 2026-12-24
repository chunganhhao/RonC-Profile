"""Ordering and multi-tag metadata use fixtures only, never browser identity files."""

import json
import unicodedata
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.dependencies import get_browser_launcher, get_event_bus, get_profile_manager
from src.api.routes import profiles as profiles_route
from src.api.routes.profiles import router
from src.models.profile import (
    Profile,
    extract_backup_code_tokens,
    normalize_backup_codes,
    normalize_tags,
)
from src.services.profile import manager as pm_mod
from src.services.profile import transfer
from src.services.profile.transfer import export_to_zip, import_from_zip


@pytest.fixture
def pm(tmp_path, monkeypatch):
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(tmp_path / "data"))
    return pm_mod.ProfileManager()


def update(pm, name, **extra):
    p = pm.profiles[name]
    return pm.update_profile(name, name, p.proxy or "", p.os_type, p.timezone, p.locale, **extra)


@pytest.mark.parametrize("operation", ["create", "rename", "import", "rename_without_data"])
@pytest.mark.parametrize(
    "original,equivalent",
    [
        pytest.param("Mẫu", unicodedata.normalize("NFD", "MẪU"), id="vietnamese"),
        pytest.param("Μαΐου", "ΜΑΪ́ΟΥ", id="greek"),
    ],
)
def test_unicode_profile_name_conflict(pm, tmp_path, monkeypatch, operation, original, equivalent):
    app = FastAPI()
    app.include_router(router)
    app.state.container = SimpleNamespace(
        profile_manager=pm,
        browser_launcher=SimpleNamespace(is_running=lambda _: False),
        event_bus=SimpleNamespace(emit=lambda: None),
    )
    monkeypatch.setattr(profiles_route.chrome_prefetch, "start", lambda: None)
    client = TestClient(app)
    assert client.post("/profiles", json={"name": original, "engine": "chrome"}).status_code == 201
    data = Path(pm_mod.DATA_DIR)
    marker = data / original / "marker.txt"
    marker.write_text("keep")
    if operation == "create":
        result = client.post("/profiles", json={"name": equivalent, "engine": "chrome"})
        assert result.status_code == 409
    elif operation in ("rename", "rename_without_data"):
        assert pm.add_profile("Other", "", "macos", engine="chrome")
        if operation == "rename_without_data":
            marker.unlink()
            (data / original).rmdir()
        result = client.patch("/profiles/Other", json={"name": equivalent})
        assert result.status_code == 409
        assert pm.profiles["Other"].name == "Other"
    else:
        path = tmp_path / "incoming.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("profile.json", json.dumps({"name": equivalent, "engine": "chrome"}))
        success, error = pm.import_profile(str(path))
        assert not success
        assert isinstance(error, pm_mod.ProfileImportConflict)
    assert {p.name for p in pm.list_profiles()} == (
        {original, "Other"} if operation.startswith("rename") else {original}
    )
    if operation != "rename_without_data":
        assert marker.read_text() == "keep"


def test_import_overwrite_rejects_normalized_only_name_match(pm, tmp_path):
    original = "Mẫu"
    equivalent = unicodedata.normalize("NFD", original)
    assert pm.add_profile(original, "", "macos", engine="chrome", notes="keep")
    marker = Path(pm_mod.DATA_DIR) / original / "marker.txt"
    marker.write_text("keep")
    path = tmp_path / "incoming.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "profile.json",
            json.dumps({"name": equivalent, "engine": "chrome", "notes": "replace"}),
        )

    success, error = pm.import_profile(str(path), overwrite=True)

    assert not success
    assert isinstance(error, pm_mod.ProfileImportConflict)
    assert list(pm.profiles) == [original]
    assert pm.profiles[original].notes == "keep"
    assert marker.read_text() == "keep"


def test_legacy_canonically_equivalent_profile_rows_load_unchanged(pm):
    names = ("Mẫu", unicodedata.normalize("NFD", "Mẫu"))
    path = Path(pm.profiles_file)
    store = json.dumps({name: {"name": name} for name in names})
    path.write_text(store)
    assert tuple(pm_mod.ProfileManager().profiles) == names
    assert path.read_text() == store


def test_creation_refuses_an_existing_data_directory_without_a_profile(pm):
    existing = Path(pm_mod.DATA_DIR) / "Unregistered"
    existing.mkdir()
    marker = existing / "marker.txt"
    marker.write_text("keep")
    assert not pm.add_profile("Unregistered", "", "macos", engine="chrome")
    assert not pm.profiles
    assert marker.read_text() == "keep"


def test_rename_without_source_refuses_an_existing_data_directory(pm):
    assert pm.add_profile("Source", "", "macos", engine="chrome")
    data = Path(pm_mod.DATA_DIR)
    (data / "Source").rmdir()
    (data / "Unregistered").mkdir()
    assert not pm.patch_profile("Source", name="Unregistered")
    assert list(pm.profiles) == ["Source"]


@pytest.mark.parametrize(
    "language,message",
    [
        ("en", "The startup URL port must be a number from 1 to 65535."),
        ("vi", "Cổng trong URL mở mặc định phải là số từ 1 đến 65535."),
    ],
)
def test_startup_url_rejects_invalid_ports(pm, monkeypatch, language, message):
    from src.core.strings import current_language, set_language

    app = FastAPI()
    app.include_router(router)
    app.state.container = SimpleNamespace(
        profile_manager=pm,
        browser_launcher=SimpleNamespace(is_running=lambda _: False),
        event_bus=SimpleNamespace(emit=lambda: None),
    )
    monkeypatch.setattr(profiles_route.chrome_prefetch, "start", lambda: None)
    monkeypatch.setattr(profiles_route.chrome_prefetch, "unsupported_reason", lambda: None)
    previous = current_language()
    set_language(language)
    try:
        client = TestClient(app)
        body = {"name": "Scout", "engine": "chrome", "os_type": "macos"}
        url = "https://example.test:65536/"
        bad = client.post("/profiles", json={**body, "start_url": url})
        assert (bad.status_code, bad.json().get("detail")) == (400, message)
        assert pm.get_profile("Scout") is None
        good = client.post("/profiles", json={**body, "start_url": "https://example.test:8443/"})
        assert good.status_code == 201
        bad = client.patch("/profiles/Scout", json={"start_url": "https://example.test:nope/"})
        assert (bad.status_code, bad.json().get("detail")) == (400, message)
        assert pm.get_profile("Scout").start_url == "https://example.test:8443/"
        assert client.patch("/profiles/Scout", json={"start_url": ""}).json()["start_url"] is None
    finally:
        set_language(previous)


def test_load_start_url_keeps_backslash_after_valid_port(pm):
    url = r"https://example.test:8443\path"
    Path(pm.profiles_file).write_text(
        json.dumps({"Scout": {"name": "Scout", "start_url": url}}), encoding="utf-8"
    )

    assert pm_mod.ProfileManager().profiles["Scout"].start_url == url


def test_panel_profile_list_sees_fingerprint_updates_and_reset(pm, tmp_path, monkeypatch):
    monkeypatch.setattr(profiles_route, "DATA_DIR", str(tmp_path / "data"))
    assert pm.add_profile(
        "Hardware",
        "",
        "linux",
        engine="chrome",
        initial_fingerprint={"platform": "linux", "seed": 100000020, "hardware_concurrency": 16},
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_profile_manager] = lambda: pm
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(
        is_running=lambda _: False
    )
    app.dependency_overrides[get_event_bus] = lambda: SimpleNamespace(emit=lambda: None)
    with TestClient(app) as client:
        assert "fingerprint" not in client.get("/profiles").json()["profiles"][0]
        url = "/profiles?panel=true"
        assert client.get(url).json()["profiles"][0]["fingerprint"]["hardware_concurrency"] == 16
        response = client.patch(
            "/profiles/Hardware", json={"initial_fingerprint": {"hardware_concurrency": 8}}
        )
        assert response.status_code == 200
        assert client.get(url).json()["profiles"][0]["fingerprint"]["hardware_concurrency"] == 8
        profiles_route.fingerprint.reset(str(tmp_path / "data" / "Hardware"))
        assert client.get(url).json()["profiles"][0]["fingerprint"] is None


def test_panel_profile_list_omits_only_invalid_fingerprint(pm, tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setattr(profiles_route, "DATA_DIR", str(data_dir))
    for name in ("Invalid", "Valid"):
        assert pm.add_profile(
            name,
            "",
            "linux",
            engine="chrome",
            initial_fingerprint={"platform": "linux", "hardware_concurrency": 16},
        )
    persona = data_dir / "Invalid" / profiles_route.fingerprint.CHROME_PERSONA_FILE
    saved = json.loads(persona.read_text(encoding="utf-8"))
    saved["hardware_concurrency"] = "not a number"
    persona.write_text(json.dumps(saved), encoding="utf-8")

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_profile_manager] = lambda: pm
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(
        is_running=lambda _: False
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/profiles?panel=true")
    assert response.status_code == 200
    result = response.json()
    assert result["total"] == 2
    by_name = {profile["name"]: profile["fingerprint"] for profile in result["profiles"]}
    assert by_name["Invalid"] is None
    assert by_name["Valid"]["hardware_concurrency"] == 16


@pytest.mark.parametrize(
    ("proxy", "display"),
    [
        ("http://192.0.2.23:80", "http://192.0.2.23:80"),
        ("http://192.0.2.23:8080", "http://192.0.2.23:8080"),
        ("https://user:pass@[2001:db8::1]:443", "https://[2001:db8::1]:443"),
        ("192.0.2.23:80:user:p@ss", "http://192.0.2.23:80"),
        ("", ""),
    ],
)
def test_panel_proxy_display_keeps_port_without_credentials(pm, proxy, display):
    assert pm.add_profile("Proxy", proxy, "linux", engine="chrome")
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_profile_manager] = lambda: pm
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(
        is_running=lambda _: False
    )
    with TestClient(app) as client:
        profile = client.get("/profiles?panel=true").json()["profiles"][0]
    assert profile["proxy_display"] == display


def test_tags_normalize_and_legacy_group_survives_reload(pm):
    assert pm.add_profile("old", "", "macos", group="Gmail")
    assert pm.profiles["old"].effective_tags == ["Gmail"]
    assert update(pm, "old", tags=[" Gmail ", "AGY", "gmail", ""])
    assert pm.profiles["old"].effective_tags == ["Gmail", "AGY"]
    assert update(pm, "old", group="Gemini")
    assert pm_mod.ProfileManager().profiles["old"].effective_tags == ["Gemini", "AGY"]
    assert update(pm, "old", notes="only this field")
    assert pm.profiles["old"].group == "Gemini"
    assert pm.profiles["old"].tags == ["Gemini", "AGY"]
    assert update(pm, "old", tags=[])
    loaded = pm_mod.ProfileManager().profiles["old"]
    assert loaded.effective_tags == [] and loaded.group is None


@pytest.mark.parametrize("tags", ["Gmail", ["a"] * 21, ["a" * 65], [3]])
def test_invalid_tags_do_not_mutate_or_rename(pm, tags):
    assert pm.add_profile("a", "", "macos", group="Gmail")
    before = Path(pm_mod.PROFILES_FILE).read_bytes()
    assert not pm.update_profile("a", "renamed", "", "macos", tags=tags)
    assert Path(pm_mod.PROFILES_FILE).read_bytes() == before
    assert set(pm.profiles) == {"a"}


def test_reorder_moves_position_preserves_identity_and_core(pm, tmp_path):
    for name in ["a", "b", "c"]:
        assert pm.add_profile(name, "", "macos")
        (tmp_path / "data" / name / "session.fixture").write_text(name)
    pm.profiles["b"].core_version = "fixture-core"
    pm.save_profiles()
    assert update(pm, "c", display_order=1)
    assert [p.name for p in pm.list_profiles()] == ["c", "a", "b"]
    assert [p.display_order for p in pm.list_profiles()] == [1, 2, 3]
    assert update(pm, "a", display_order=1)
    assert [p.name for p in pm_mod.ProfileManager().list_profiles()] == ["a", "c", "b"]
    assert update(pm, "a", display_order=1_000_000)
    assert [p.name for p in pm.list_profiles()] == ["c", "b", "a"]
    assert pm.profiles["b"].core_version == "fixture-core"
    for name in ["a", "b", "c"]:
        assert (tmp_path / "data" / name / "session.fixture").read_text() == name
    assert pm.add_profile("d", "", "macos")
    assert [p.name for p in pm.list_profiles()] == ["c", "b", "a", "d"]
    assert pm.delete_profile("b")
    assert [p.name for p in pm.list_profiles()] == ["c", "a", "d"]
    assert [p.display_order for p in pm.list_profiles()] == [1, 2, 3]


@pytest.mark.parametrize("position", [0, -1, True, 1.2, "1", 1_000_001])
def test_invalid_order_rejected(pm, position):
    assert not pm.add_profile("bad", "", "macos", display_order=position)
    assert not pm.profiles


def test_old_and_malformed_optional_metadata_loads_without_loss(pm):
    with open(pm_mod.PROFILES_FILE, "w") as f:
        json.dump(
            {
                "legacy": {"name": "legacy", "group": "Gmail"},
                "bad-optional": {"name": "bad-optional", "tags": 12, "display_order": "oops"},
            },
            f,
        )
    loaded = pm_mod.ProfileManager()
    assert [p.name for p in loaded.list_profiles()] == ["legacy", "bad-optional"]
    assert loaded.profiles["legacy"].effective_tags == ["Gmail"]
    assert loaded.profiles["bad-optional"].display_order is None


def test_metadata_round_trip_export_import(tmp_path):
    p = Profile("fixture", tags=["Gmail", "AGY"], group="Gmail", display_order=3)
    ok, archive = export_to_zip(p, str(tmp_path / "absent"), str(tmp_path), include_data=False)
    assert ok
    ok, loaded = import_from_zip(archive, str(tmp_path / "imported"))
    assert ok and loaded.tags == p.tags and loaded.display_order == 3


def test_exports_in_the_same_second_keep_both_archives(tmp_path, monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 1, 2, 3, 4, 5)

    monkeypatch.setattr(transfer, "datetime", FixedDatetime)
    profile = Profile(name="alice", engine="chrome")
    data = tmp_path / "data"
    preferences = data / "Default" / "Preferences"
    preferences.parent.mkdir(parents=True)

    preferences.write_text('{"backup": 1}', encoding="utf-8")
    ok, first = export_to_zip(profile, str(data), str(tmp_path))
    assert ok, first
    preferences.write_text('{"backup": 2}', encoding="utf-8")
    ok, second = export_to_zip(profile, str(data), str(tmp_path))
    assert ok, second

    assert first != second
    with zipfile.ZipFile(first) as archive:
        assert archive.read("data/Default/Preferences") == b'{"backup": 1}'
    with zipfile.ZipFile(second) as archive:
        assert archive.read("data/Default/Preferences") == b'{"backup": 2}'


def test_patch_metadata_api_validates_and_preserves_credentials(pm):
    assert pm.add_profile(
        "a", "", "macos", account_uid="fixture@example.test", account_password="secret"
    )
    assert pm.add_profile("b", "", "macos")
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_profile_manager] = lambda: pm
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(
        is_running=lambda _: False
    )
    app.dependency_overrides[get_event_bus] = lambda: SimpleNamespace(emit=lambda: None)
    client = TestClient(app)
    r = client.patch("/profiles/a", json={"tags": ["Gmail", "AGY"], "display_order": 2})
    assert r.status_code == 200, r.text
    assert r.json()["tags"] == ["Gmail", "AGY"]
    assert r.json()["group"] == "Gmail"
    assert r.json()["display_order"] == 2
    assert pm.profiles["a"].account_uid == "fixture@example.test"
    assert pm.profiles["a"].account_password == "secret"
    assert client.patch("/profiles/a", json={"tags": ["a" * 65]}).status_code == 400
    assert client.patch("/profiles/a", json={"display_order": True}).status_code == 422
    assert client.patch("/profiles/a", json={"display_order": 0}).status_code == 422
    assert normalize_tags([" AGY ", "agy"]) == ["AGY"]


def test_stale_reorder_cannot_erase_core_binding(pm):
    assert pm.add_profile("a", "", "macos")
    assert pm.add_profile("b", "", "macos")
    other = pm_mod.ProfileManager()
    other.profiles["a"].core_version = "fixture-pinned"
    other.save_profiles()
    with pytest.raises(pm_mod.ProfileStoreChangedError):
        update(pm, "a", display_order=2)
    assert pm_mod.ProfileManager().profiles["a"].core_version == "fixture-pinned"


def test_group_update_deduplicates_against_secondary(pm):
    assert pm.add_profile("a", "", "macos", tags=["Gmail", "AGY"])
    assert update(pm, "a", group="agy")
    assert pm_mod.ProfileManager().profiles["a"].effective_tags == ["agy"]


def test_invalid_import_metadata_never_deletes_existing_data(pm, tmp_path):
    assert pm.add_profile("a", "", "macos")
    marker = tmp_path / "data" / "a" / "session.fixture"
    marker.write_text("preserve")
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as f:
        f.writestr(
            "profile.json", json.dumps({"name": "a", "engine": "chrome", "tags": ["x" * 65]})
        )
    ok, _ = pm.import_profile(str(archive), overwrite=True)
    assert not ok
    assert marker.read_text() == "preserve"


def test_duplicate_imported_ranks_are_stable_until_explicit_move(pm):
    for name in ["a", "b", "c"]:
        assert pm.add_profile(name, "", "macos")
        pm.profiles[name].display_order = 1
    pm.save_profiles()
    assert [p.name for p in pm_mod.ProfileManager().list_profiles()] == ["a", "b", "c"]
    assert update(pm, "c", display_order=1)
    assert [(p.name, p.display_order) for p in pm.list_profiles()] == [("c", 1), ("a", 2), ("b", 3)]


@pytest.mark.parametrize("extra", [{"notes": "new"}, {"display_order": 1}, {"tags": ["AGY"]}])
def test_update_disk_failure_raises_and_restores_metadata(pm, monkeypatch, extra):
    assert pm.add_profile("a", "", "macos", tags=["Gmail"])
    assert pm.add_profile("b", "", "macos")
    before = {name: p.to_dict() for name, p in pm.profiles.items()}
    external_reference = pm.profiles["b"]
    disk = Path(pm_mod.PROFILES_FILE).read_bytes()

    def fail_replace(*_args, **_kwargs):
        raise OSError("fixture disk failure")

    monkeypatch.setattr(pm_mod, "_replace", fail_replace)
    with pytest.raises(OSError, match="fixture disk failure"):
        update(pm, "b", **extra)
    assert {name: p.to_dict() for name, p in pm.profiles.items()} == before
    assert external_reference is pm.profiles["b"]
    assert external_reference.to_dict() == before["b"]
    assert Path(pm_mod.PROFILES_FILE).read_bytes() == disk


def test_delete_disk_failure_preserves_metadata_and_browser_data(pm, tmp_path, monkeypatch):
    for order, name in enumerate(["a", "b", "c"], 1):
        assert pm.add_profile(name, "", "macos", display_order=order)
    data_dir = tmp_path / "data" / "b"
    marker = data_dir / "session.fixture"
    marker.write_text("unchanged")
    profiles = pm.profiles
    original = profiles.copy()
    disk = Path(pm_mod.PROFILES_FILE).read_bytes()

    def fail_replace(*_args):
        raise OSError("fixture disk failure")

    with monkeypatch.context() as patch:
        patch.setattr(pm_mod, "_replace", fail_replace)
        with pytest.raises(OSError, match="fixture disk failure"):
            pm.delete_profile("b")

    assert marker.read_text() == "unchanged"
    assert Path(pm_mod.PROFILES_FILE).read_bytes() == disk
    assert pm.profiles is profiles
    assert list(profiles) == ["a", "b", "c"]
    assert all(profiles[name] is profile for name, profile in original.items())
    assert [p.display_order for p in profiles.values()] == [1, 2, 3]

    assert pm.delete_profile("b")
    assert not data_dir.exists()
    assert [(p.name, p.display_order) for p in pm_mod.ProfileManager().list_profiles()] == [
        ("a", 1),
        ("c", 2),
    ]


def test_failed_rename_commit_restores_directory_and_skips_identity_edit(pm, tmp_path, monkeypatch):
    assert pm.add_profile("old", "", "macos", account_uid="fixed@example.test")
    assert pm.add_profile("second", "", "macos")
    old = tmp_path / "data" / "old"
    marker = old / "session.fixture"
    marker.write_text("unchanged")
    disk = Path(pm_mod.PROFILES_FILE).read_bytes()
    identity_edits = []
    monkeypatch.setattr(pm_mod.fp_service, "reset", lambda *_: identity_edits.append(True))

    def fail_replace(*_args, **_kwargs):
        raise OSError("fixture disk failure")

    monkeypatch.setattr(pm_mod, "_replace", fail_replace)
    with pytest.raises(OSError, match="fixture disk failure"):
        pm.update_profile("old", "new", "", "linux")
    assert marker.read_text() == "unchanged"
    assert not (tmp_path / "data" / "new").exists()
    assert list(pm.profiles) == ["old", "second"]
    assert pm.profiles["old"].account_uid == "fixed@example.test"
    assert pm.profiles["old"].os_type == "macos"
    assert Path(pm_mod.PROFILES_FILE).read_bytes() == disk
    assert identity_edits == []


def test_rename_keeps_legacy_row_position_and_identity(pm, tmp_path):
    assert pm.add_profile("first", "", "macos", account_uid="fixed@example.test")
    assert pm.add_profile("second", "", "macos")
    pm.profiles["first"].core_version = "fixture-core"
    pm.save_profiles()
    (tmp_path / "data" / "first" / "session.fixture").write_text("unchanged")
    assert pm.update_profile("first", "renamed", "", "macos")
    assert [p.name for p in pm.list_profiles()] == ["renamed", "second"]
    assert [p.name for p in pm_mod.ProfileManager().list_profiles()] == ["renamed", "second"]
    assert pm.profiles["renamed"].account_uid == "fixed@example.test"
    assert pm.profiles["renamed"].core_version == "fixture-core"
    assert (tmp_path / "data" / "renamed" / "session.fixture").read_text() == "unchanged"


def test_backup_codes_parse_persist_api_and_zip_round_trip(pm, tmp_path, monkeypatch):
    import asyncio

    from src.api.app import create_app
    from src.core import config as app_config
    from src.core.container import Container
    from src.mcp_server import server as mcp_srv

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr("src.core.container.LOG_DIR", str(tmp_path / "logs"))

    sheet = (
        "FIXTURE BACKUP CODES\n"
        "Synthetic verification sheet for automated tests.\n\n"
        "1. 1111 0001        6. 1111 0006\n"
        "2. 1111 0002        7. 1111 0007\n"
        "3. 1111 0003        8. 1111 0008\n"
        "4. 1111 0004        9. 1111 0009\n"
        "5. 1111 0005       10. 1111 0010\n\n"
        "(fixture-user@example.test)"
    )
    canary = "1111 0001"
    tokens = extract_backup_code_tokens(sheet)
    assert tokens == [
        "1111 0001",
        "1111 0006",
        "1111 0002",
        "1111 0007",
        "1111 0003",
        "1111 0008",
        "1111 0004",
        "1111 0009",
        "1111 0005",
        "1111 0010",
    ]
    assert normalize_backup_codes("  1. 1111 0001\r\n2. 1111 0002  ") == (
        "1. 1111 0001\n2. 1111 0002"
    )
    with pytest.raises(ValueError, match="4096"):
        normalize_backup_codes("x" * 4097)

    assert pm.add_profile("bkp", "", "macos", backup_codes=sheet)
    assert pm.profiles["bkp"].backup_codes == sheet
    reloaded = pm_mod.ProfileManager()
    assert reloaded.profiles["bkp"].backup_codes == sheet

    # ZIP round-trip preserves backup_codes even when browser data is excluded
    ok, archive = export_to_zip(
        reloaded.profiles["bkp"], str(tmp_path / "absent"), str(tmp_path), include_data=False
    )
    assert ok
    ok_imp, imported = import_from_zip(archive, str(tmp_path / "imported"))
    assert ok_imp and imported.backup_codes == sheet

    # Authenticated REST & MCP metadata must NOT expose raw backup codes;
    # only the dedicated authenticated GET /{name}/backup-codes route returns them with no-store.
    container = Container()
    monkeypatch.setattr("src.api.app.API_TOKEN", "fixture-secret-token")
    monkeypatch.setattr("src.api.auth.API_TOKEN", "fixture-secret-token")
    app = create_app(container)
    app.dependency_overrides[get_profile_manager] = lambda: pm
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(
        is_running=lambda _: False, running_profile_names=lambda: set()
    )
    app.dependency_overrides[get_event_bus] = lambda: SimpleNamespace(emit=lambda: None)
    client = TestClient(app, base_url="http://127.0.0.1")
    auth = {"Authorization": "Bearer fixture-secret-token"}

    assert client.get("/api/v1/profiles/bkp/backup-codes").status_code == 401
    res_list = client.get("/api/v1/profiles", headers=auth)
    assert res_list.status_code == 200
    assert canary not in res_list.text
    list_item = next(item for item in res_list.json()["profiles"] if item["name"] == "bkp")
    assert list_item["has_backup_codes"] is True
    assert "backup_codes" not in list_item

    res_get = client.get("/api/v1/profiles/bkp", headers=auth)
    assert res_get.status_code == 200
    assert canary not in res_get.text
    assert res_get.json()["has_backup_codes"] is True
    assert "backup_codes" not in res_get.json()

    res_post = client.post(
        "/api/v1/profiles",
        headers=auth,
        json={"name": "bkp-post", "os_type": "macos", "backup_codes": "1. 3333 0001"},
    )
    assert res_post.status_code == 201
    assert "3333 0001" not in res_post.text
    assert res_post.json()["has_backup_codes"] is True

    # MCP metadata tools forward REST metadata without exposing backup codes or adding a secret tool
    tool_names = set(mcp_srv.mcp._tool_manager._tools.keys())
    assert not any("backup" in t_name for t_name in tool_names)

    async def _fake_arequest(method, path, payload=None):
        resp = client.request(method, f"/api/v1{path}", json=payload, headers=auth)
        return resp.json()

    monkeypatch.setattr(mcp_srv, "_arequest", _fake_arequest)
    mcp_list = asyncio.run(mcp_srv.list_profiles())
    mcp_detail = asyncio.run(mcp_srv.get_profile("bkp"))
    assert canary not in json.dumps(mcp_list)
    assert canary not in json.dumps(mcp_detail)

    # Explicit on-demand backup-codes endpoint returns no-store + secret
    res_bkp = client.get("/api/v1/profiles/bkp/backup-codes", headers=auth)
    assert res_bkp.status_code == 200
    assert res_bkp.headers.get("cache-control") == "no-store"
    assert res_bkp.json() == {"name": "bkp", "has_backup_codes": True, "backup_codes": sheet}

    # Notes-only PATCH omitting backup_codes preserves sheet; PATCH with "" clears it
    res_notes_only = client.patch(
        "/api/v1/profiles/bkp", headers=auth, json={"notes": "updated note"}
    )
    assert res_notes_only.status_code == 200
    assert canary not in res_notes_only.text
    assert pm.profiles["bkp"].backup_codes == sheet

    res_patch = client.patch(
        "/api/v1/profiles/bkp", headers=auth, json={"backup_codes": "1. 2222 0001"}
    )
    assert res_patch.status_code == 200
    assert "2222 0001" not in res_patch.text
    assert pm.profiles["bkp"].backup_codes == "1. 2222 0001"

    res_bad = client.patch("/api/v1/profiles/bkp", headers=auth, json={"backup_codes": "x" * 4097})
    assert res_bad.status_code == 400
    assert pm.profiles["bkp"].backup_codes == "1. 2222 0001"

    res_clear = client.patch("/api/v1/profiles/bkp", headers=auth, json={"backup_codes": ""})
    assert res_clear.status_code == 200
    assert res_clear.json()["has_backup_codes"] is False
    assert pm.profiles["bkp"].backup_codes is None


def test_profile_password_and_totp_code_endpoints(pm, tmp_path, monkeypatch):
    from src.api.app import create_app
    from src.core import config as app_config
    from src.core.container import Container
    from src.mcp_server import server as mcp_srv

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr("src.core.container.LOG_DIR", str(tmp_path / "logs"))

    pw_canary = "SuperSecretPw!987"
    totp_secret = "JBSWY3DPEHPK3PXP"
    assert pm.add_profile(
        "cred",
        "",
        "macos",
        account_password=pw_canary,
        two_fa_secret=totp_secret,
    )
    assert pm.add_profile("empty", "", "macos")
    assert pm.add_profile("bad2fa", "", "macos")
    pm.profiles["bad2fa"].two_fa_secret = "NOT-VALID!!!"

    container = Container()
    monkeypatch.setattr("src.api.app.API_TOKEN", "fixture-secret-token")
    monkeypatch.setattr("src.api.auth.API_TOKEN", "fixture-secret-token")
    app = create_app(container)
    app.dependency_overrides[get_profile_manager] = lambda: pm
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(
        is_running=lambda _: False, running_profile_names=lambda: set()
    )
    app.dependency_overrides[get_event_bus] = lambda: SimpleNamespace(emit=lambda: None)
    client = TestClient(app, base_url="http://127.0.0.1")
    auth = {"Authorization": "Bearer fixture-secret-token"}

    # Unauthenticated calls must be rejected
    assert client.get("/api/v1/profiles/cred/password").status_code == 401
    assert client.get("/api/v1/profiles/cred/totp-code").status_code == 401

    # List/detail endpoints must never leak raw password or 2FA secret
    res_list = client.get("/api/v1/profiles", headers=auth)
    assert res_list.status_code == 200
    assert pw_canary not in res_list.text
    assert totp_secret not in res_list.text
    cred_item = next(x for x in res_list.json()["profiles"] if x["name"] == "cred")
    assert cred_item["has_password"] is True
    assert cred_item["has_2fa"] is True
    assert "account_password" not in cred_item
    assert "two_fa_secret" not in cred_item

    res_detail = client.get("/api/v1/profiles/cred", headers=auth)
    assert res_detail.status_code == 200
    assert pw_canary not in res_detail.text
    assert totp_secret not in res_detail.text

    # MCP tools must not expose password or 2FA secret retrieval helpers
    tool_names = set(mcp_srv.mcp._tool_manager._tools.keys())
    assert not any("password" in t_name for t_name in tool_names)
    assert not any("totp_secret" in t_name or "2fa_secret" in t_name for t_name in tool_names)

    # On-demand password endpoint returns no-store + exact value
    res_pw = client.get("/api/v1/profiles/cred/password", headers=auth)
    assert res_pw.status_code == 200
    assert res_pw.headers.get("cache-control") == "no-store"
    assert res_pw.json() == {
        "name": "cred",
        "has_password": True,
        "account_password": pw_canary,
    }

    res_pw_empty = client.get("/api/v1/profiles/empty/password", headers=auth)
    assert res_pw_empty.status_code == 200
    assert res_pw_empty.json() == {
        "name": "empty",
        "has_password": False,
        "account_password": None,
    }

    # On-demand totp-code endpoint returns ephemeral code without exposing raw secret
    res_otp = client.get("/api/v1/profiles/cred/totp-code", headers=auth)
    assert res_otp.status_code == 200
    assert res_otp.headers.get("cache-control") == "no-store"
    assert totp_secret not in res_otp.text
    otp_body = res_otp.json()
    assert otp_body["name"] == "cred"
    assert otp_body["has_2fa"] is True
    assert isinstance(otp_body["code"], str) and len(otp_body["code"]) == 6
    assert otp_body["code"].isdigit()
    assert 1 <= otp_body["remaining"] <= 30

    res_otp_empty = client.get("/api/v1/profiles/empty/totp-code", headers=auth)
    assert res_otp_empty.status_code == 200
    assert res_otp_empty.json() == {
        "name": "empty",
        "has_2fa": False,
        "code": None,
        "remaining": None,
    }

    assert client.get("/api/v1/profiles/bad2fa/totp-code", headers=auth).status_code == 400
    assert client.get("/api/v1/profiles/missing/password", headers=auth).status_code == 404
    assert client.get("/api/v1/profiles/missing/totp-code", headers=auth).status_code == 404


def test_parse_account_fingerprint_options_and_proxy_pool_routes(pm, tmp_path, monkeypatch):
    from src.api.app import create_app
    from src.api.dependencies import get_proxy_pool, get_proxy_service
    from src.core import config as app_config
    from src.core.container import Container
    from src.services.proxy.pool import ProxyPoolService

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr("src.core.container.LOG_DIR", str(tmp_path / "logs"))

    pool = ProxyPoolService(str(tmp_path / "proxies.json"))

    class FakeProxySvc:
        def check_proxy_sync(self, proxy, timeout=10):
            if "dead" in proxy:
                return False, "unreachable"
            return True, "203.0.113.42"

    container = Container()
    monkeypatch.setattr("src.api.app.API_TOKEN", "fixture-secret-token")
    monkeypatch.setattr("src.api.auth.API_TOKEN", "fixture-secret-token")
    app = create_app(container)
    app.dependency_overrides[get_profile_manager] = lambda: pm
    app.dependency_overrides[get_proxy_pool] = lambda: pool
    app.dependency_overrides[get_proxy_service] = lambda: FakeProxySvc()
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(
        is_running=lambda _: False, running_profile_names=lambda: set()
    )
    app.dependency_overrides[get_event_bus] = lambda: SimpleNamespace(emit=lambda: None)
    client = TestClient(app, base_url="http://127.0.0.1")
    auth = {"Authorization": "Bearer fixture-secret-token"}

    # Quick Paste parse endpoint (no-store + lone surrogate 400 + 422 without echoing input)
    res_parse = client.post(
        "/api/v1/profiles/parse-account",
        headers=auth,
        json={"text": "alice@gmail.com|Sec!99|JBSWY3DPEHPK3PXP|rec@gmail.com VIP note"},
    )
    assert res_parse.status_code == 200
    assert res_parse.headers.get("cache-control") == "no-store"
    body_parse = res_parse.json()
    assert body_parse["account_uid"] == "alice@gmail.com"
    assert body_parse["account_password"] == "Sec!99"
    assert body_parse["two_fa_secret"] == "JBSWY3DPEHPK3PXP"
    assert body_parse["recovery_email"] == "rec@gmail.com"
    assert "VIP note" in body_parse["notes"]

    res_bad_uni = client.post(
        "/api/v1/profiles/parse-account",
        headers={**auth, "Content-Type": "application/json"},
        content=json.dumps({"text": "MARKER_SEC_400\ud800"}, ensure_ascii=True),
    )
    assert res_bad_uni.status_code == 400
    assert "MARKER_SEC_400" not in res_bad_uni.text

    res_bad_type = client.post(
        "/api/v1/profiles/parse-account",
        headers=auth,
        json={"text": ["MARKER_SEC_422"]},
    )
    assert res_bad_type.status_code == 422
    assert "MARKER_SEC_422" not in res_bad_type.text

    # Fingerprint options endpoint lives outside /profiles/{name} so profile names never collide
    res_opts = client.get("/api/v1/fingerprint-options", headers=auth)
    assert res_opts.status_code == 200
    os_opts = res_opts.json()["os_options"]
    assert "macos" in os_opts and "windows" in os_opts and "linux" in os_opts
    assert "auto" in os_opts["macos"]["screens"]

    res_coll = client.post(
        "/api/v1/profiles",
        headers=auth,
        json={"name": "fingerprint-options", "os_type": "macos"},
    )
    assert res_coll.status_code == 201
    res_coll_get = client.get("/api/v1/profiles/fingerprint-options", headers=auth)
    assert res_coll_get.status_code == 200
    assert res_coll_get.json()["name"] == "fingerprint-options"
    assert "os_options" not in res_coll_get.json()

    # Proxy Pool import, check-all, check single, clear dead (route order check!)
    res_imp = client.post(
        "/api/v1/proxy/pool/bulk",
        headers=auth,
        json={"text": "http://u:p@good.example:8080|US\nhttp://u:p@dead.example:8080|Dead"},
    )
    assert res_imp.status_code == 200
    assert res_imp.json()["added"] == 2

    res_check_all = client.post("/api/v1/proxy/pool/check-all", headers=auth)
    assert res_check_all.status_code == 200
    statuses = {x["label"]: x["status"] for x in res_check_all.json()["proxies"]}
    assert statuses == {"US": "working", "Dead": "dead"}

    good_id = next(x["id"] for x in res_check_all.json()["proxies"] if x["label"] == "US")
    res_check_one = client.post(f"/api/v1/proxy/pool/{good_id}/check", headers=auth)
    assert res_check_one.status_code == 200
    assert res_check_one.json()["status"] == "working"
    assert res_check_one.json()["exit_ip"] == "203.0.113.42"

    assert client.post("/api/v1/proxy/pool/missing/check", headers=auth).status_code == 404

    res_clear_dead = client.delete("/api/v1/proxy/pool/dead", headers=auth)
    assert res_clear_dead.status_code == 200
    assert res_clear_dead.json() == {"removed": 1, "total": 1}


def test_profile_two_fa_secret_and_idle_timestamps(pm, tmp_path, monkeypatch):
    from src.api.app import create_app
    from src.core import config as app_config
    from src.core.container import Container

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr("src.core.container.LOG_DIR", str(tmp_path / "logs"))

    totp_secret = "JBSWY3DPEHPK3PXP"
    pm.add_profile("sec", "", "macos", two_fa_secret=totp_secret)
    pm.add_profile("plain", "", "macos")
    pm.profiles["sec"].last_launched_at = 1700000100.0
    pm.profiles["sec"].last_stopped_at = 1700000500.0

    container = Container()
    monkeypatch.setattr("src.api.app.API_TOKEN", "fixture-secret-token")
    monkeypatch.setattr("src.api.auth.API_TOKEN", "fixture-secret-token")
    app = create_app(container)
    app.dependency_overrides[get_profile_manager] = lambda: pm
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(
        is_running=lambda _: False, running_profile_names=lambda: set()
    )
    app.dependency_overrides[get_event_bus] = lambda: SimpleNamespace(emit=lambda: None)
    client = TestClient(app, base_url="http://127.0.0.1")
    auth = {"Authorization": "Bearer fixture-secret-token"}

    # Auth required
    assert client.get("/api/v1/profiles/sec/two-fa-secret").status_code == 401

    # List/detail expose timestamps + boolean flags, NEVER raw two_fa_secret
    res_list = client.get("/api/v1/profiles?panel=true", headers=auth)
    assert res_list.status_code == 200
    by_name = {item["name"]: item for item in res_list.json()["profiles"]}
    assert "two_fa_secret" not in by_name["sec"]
    assert by_name["sec"]["has_2fa"] is True
    assert by_name["sec"]["last_launched_at"] == 1700000100.0
    assert by_name["sec"]["last_stopped_at"] == 1700000500.0
    assert by_name["plain"]["last_launched_at"] is None
    assert by_name["plain"]["last_stopped_at"] is None

    res_detail = client.get("/api/v1/profiles/sec", headers=auth)
    assert res_detail.status_code == 200
    assert "two_fa_secret" not in res_detail.json()
    assert res_detail.json()["last_stopped_at"] == 1700000500.0

    # Dedicated on-demand endpoint returns raw secret with Cache-Control: no-store
    res_secret = client.get("/api/v1/profiles/sec/two-fa-secret", headers=auth)
    assert res_secret.status_code == 200
    assert res_secret.headers.get("cache-control") == "no-store"
    assert res_secret.json() == {
        "name": "sec",
        "has_2fa": True,
        "two_fa_secret": totp_secret,
    }

    res_plain = client.get("/api/v1/profiles/plain/two-fa-secret", headers=auth)
    assert res_plain.status_code == 200
    assert res_plain.json() == {
        "name": "plain",
        "has_2fa": False,
        "two_fa_secret": None,
    }

    assert client.get("/api/v1/profiles/missing/two-fa-secret", headers=auth).status_code == 404


def test_proxy_check_returns_geo_location_and_handles_failure(pm, tmp_path, monkeypatch):
    from src.api.app import create_app
    from src.api.dependencies import get_proxy_service
    from src.core import config as app_config
    from src.core.container import Container

    monkeypatch.setattr(app_config, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(app_config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_config, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr("src.core.container.LOG_DIR", str(tmp_path / "logs"))

    geo_calls = []

    def fake_lookup(message, *, allow_remote=False):
        geo_calls.append((message, allow_remote))
        return ("199.7.142.171", "US", "America/Los_Angeles", "en-US", "Los Angeles")

    monkeypatch.setattr("src.api.routes.proxy.lookup_proxy_geo_hint", fake_lookup)

    class FakeProxyService:
        def check_proxy_sync(self, proxy, timeout=10):
            if "good" in proxy:
                return True, "Proxy working. IP: 199.7.142.171"
            return False, "Connection refused"

    container = Container()
    monkeypatch.setattr("src.api.app.API_TOKEN", "fixture-secret-token")
    monkeypatch.setattr("src.api.auth.API_TOKEN", "fixture-secret-token")
    app = create_app(container)
    app.dependency_overrides[get_profile_manager] = lambda: pm
    app.dependency_overrides[get_proxy_service] = lambda: FakeProxyService()
    app.dependency_overrides[get_browser_launcher] = lambda: SimpleNamespace(
        is_running=lambda _: False, running_profile_names=lambda: set()
    )
    app.dependency_overrides[get_event_bus] = lambda: SimpleNamespace(emit=lambda: None)
    client = TestClient(app, base_url="http://127.0.0.1")
    auth = {"Authorization": "Bearer fixture-secret-token"}

    ok_resp = client.post("/api/v1/proxy/check", headers=auth, json={"proxy": "http://good:8080"})
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["success"] is True
    assert body["ip"] == "199.7.142.171"
    assert body["country"] == "US"
    assert body["city"] == "Los Angeles"
    assert body["timezone"] == "America/Los_Angeles"
    assert body["locale"] == "en-US"
    assert body["location"] == "US · Los Angeles · en-US"
    assert "199.7.142.171" in body["geo_tooltip"]
    assert "America/Los_Angeles" in body["geo_tooltip"]
    assert geo_calls == [("Proxy working. IP: 199.7.142.171", True)]

    fail_resp = client.post("/api/v1/proxy/check", headers=auth, json={"proxy": "http://dead:8080"})
    assert fail_resp.status_code == 200
    fail_body = fail_resp.json()
    assert fail_body["success"] is False
    for field in ("ip", "country", "city", "timezone", "locale", "location", "geo_tooltip"):
        assert fail_body[field] is None
    assert len(geo_calls) == 1
