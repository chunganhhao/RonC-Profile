"""Comprehensive tests for the built-in 2FA Authenticator Vault (OTP, migration, QR, crypto, autofill, API, UI)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import time
import urllib.parse
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import flet as ft
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.core.container import Container
from src.models.profile import Profile
from src.services.browser.control import ControlError, PageController
from src.services.browser.launcher import BrowserControlError
from src.services.totp.vault import (
    TotpVaultService,
    VaultCorruptionError,
    VaultLockedError,
    VaultPassphraseError,
)
from src.ui.components.content_area import build_content_area
from src.ui.components.sidebar import build_sidebar
from src.ui.dialogs.totp_vault import open_totp_vault_dialog
from src.utils.qr_decode import (
    MAX_QR_IMAGE_BYTES,
    QRNotFoundError,
    decode_qr_image_bytes,
)
from src.utils.totp import (
    MAX_HOTP_COUNTER,
    build_otpauth_uri,
    format_otp_code,
    generate_otp,
    normalize_base32_secret,
    parse_external_2fa_json,
    parse_google_migration_uri,
    parse_import_payload,
    parse_otpauth_uri,
)
from src.utils.totp_icons import resolve_service_badge

# --- Protobuf encoder helper (tests only) -------------------------------------


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    v = value
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _encode_bytes_field(field_num: int, data: bytes) -> bytes:
    tag = (field_num << 3) | 2
    return _encode_varint(tag) + _encode_varint(len(data)) + data


def _encode_varint_field(field_num: int, value: int) -> bytes:
    tag = (field_num << 3) | 0
    return _encode_varint(tag) + _encode_varint(value)


def _make_ga_migration_uri(entries: list[dict], *, replace_plus_with_space: bool = False) -> str:
    outer = bytearray()
    for e in entries:
        inner = bytearray()
        inner += _encode_bytes_field(1, e["secret_bytes"])
        if e.get("name"):
            inner += _encode_bytes_field(2, e["name"].encode("utf-8"))
        if e.get("issuer"):
            inner += _encode_bytes_field(3, e["issuer"].encode("utf-8"))
        if "algorithm" in e:
            inner += _encode_varint_field(4, e["algorithm"])
        if "digits" in e:
            inner += _encode_varint_field(5, e["digits"])
        if "type" in e:
            inner += _encode_varint_field(6, e["type"])
        if "counter" in e:
            inner += _encode_varint_field(7, e["counter"])
        outer += _encode_bytes_field(1, bytes(inner))
    b64 = base64.b64encode(bytes(outer)).decode("ascii")
    if replace_plus_with_space:
        return f"otpauth-migration://offline?data={b64.replace('+', ' ')}"
    return f"otpauth-migration://offline?data={urllib.parse.quote(b64, safe='')}"


# --- Step 1: OTP vectors, URI, Google Migration, Aegis/2FAS JSON --------------


def test_rfc6238_and_rfc4226_vectors():
    s20 = base64.b32encode(b"12345678901234567890").decode("ascii").rstrip("=")
    s32 = base64.b32encode(b"12345678901234567890123456789012").decode("ascii").rstrip("=")
    s64 = (
        base64.b32encode(b"1234567890123456789012345678901234567890123456789012345678901234")
        .decode("ascii")
        .rstrip("=")
    )

    assert generate_otp(s20, algorithm="SHA1", digits=8, now=59) == ("94287082", 1)
    assert generate_otp(s20, algorithm="SHA1", digits=6, now=59) == ("287082", 1)
    assert generate_otp(s32, algorithm="SHA256", digits=8, now=59) == ("46119246", 1)
    assert generate_otp(s64, algorithm="SHA512", digits=8, now=59) == ("90693936", 1)
    assert generate_otp(s20, period=60, digits=6, now=59)[1] == 1

    # RFC 4226 HOTP
    assert generate_otp(s20, otp_type="hotp", counter=0) == ("755224", None)
    assert generate_otp(s20, otp_type="hotp", counter=1) == ("287082", None)
    assert generate_otp(s20, otp_type="hotp", counter=2) == ("359152", None)

    assert format_otp_code("123456") == "123 456"
    assert format_otp_code("12345678") == "1234 5678"
    assert normalize_base32_secret("jbsw-y3dp ehpk 3pxp==") == "JBSWY3DPEHPK3PXP"
    assert generate_otp("BAD!", now=0) is None
    assert generate_otp(s20, period=5) is None
    assert generate_otp(s20, digits=7) is None


def test_parse_and_build_otpauth_roundtrip():
    uri = (
        "otpauth://totp/GitHub%3Aalice%40example.com"
        "?secret=JBSWY3DPEHPK3PXP&issuer=GitHub&algorithm=SHA256&digits=8&period=45"
    )
    parsed = parse_otpauth_uri(uri)
    assert parsed is not None
    assert parsed.issuer == "GitHub"
    assert parsed.account == "alice@example.com"
    assert parsed.algorithm == "SHA256"
    assert parsed.digits == 8
    assert parsed.period == 45
    assert parsed.otp_type == "totp"

    rebuilt = build_otpauth_uri(parsed)
    reparsed = parse_otpauth_uri(rebuilt)
    assert reparsed == parsed

    # Query issuer takes precedence over label prefix
    p2 = parse_otpauth_uri("otpauth://totp/Old:bob@example.com?secret=JBSWY3DPEHPK3PXP&issuer=New")
    assert p2 is not None and p2.issuer == "New" and p2.account == "bob@example.com"

    # HOTP
    hotp = parse_otpauth_uri("otpauth://hotp/Token:user1?secret=JBSWY3DPEHPK3PXP&counter=7")
    assert hotp is not None and hotp.otp_type == "hotp" and hotp.counter == 7
    assert parse_otpauth_uri(build_otpauth_uri(hotp)) == hotp

    # Reject invalid
    assert parse_otpauth_uri("https://example.com/?secret=JBSWY3DPEHPK3PXP") is None
    assert parse_otpauth_uri("otpauth://totp/NoSecret?issuer=X") is None
    assert parse_otpauth_uri("otpauth://totp/Bad?secret=JBSWY3DPEHPK3PXP&algorithm=MD5") is None
    assert parse_otpauth_uri("otpauth://totp/Bad?secret=JBSWY3DPEHPK3PXP&digits=5") is None


def test_google_authenticator_migration_decoder():
    uri = _make_ga_migration_uri(
        [
            {
                "secret_bytes": b"Hello!\xde\xad\xbe\xef",
                "name": "Google:alice@example.com",
                "issuer": "Google",
                "algorithm": 1,  # SHA1
                "digits": 1,  # 6
                "type": 2,  # TOTP
            },
            {
                "secret_bytes": b"12345678901234567890",
                "name": "Corp:bob",
                "issuer": "",
                "algorithm": 2,  # SHA256
                "digits": 2,  # 8
                "type": 1,  # HOTP
                "counter": 42,
            },
        ],
        replace_plus_with_space=True,
    )
    entries = parse_google_migration_uri(uri)
    assert len(entries) == 2
    assert entries[0].issuer == "Google"
    assert entries[0].account == "alice@example.com"
    assert entries[0].otp_type == "totp"
    assert entries[0].algorithm == "SHA1"
    assert entries[0].digits == 6
    assert entries[0].secret == base64.b32encode(b"Hello!\xde\xad\xbe\xef").decode().rstrip("=")

    assert entries[1].issuer == "Corp"
    assert entries[1].account == "bob"
    assert entries[1].otp_type == "hotp"
    assert entries[1].algorithm == "SHA256"
    assert entries[1].digits == 8
    assert entries[1].counter == 42

    with pytest.raises(ValueError):
        parse_google_migration_uri("otpauth-migration://offline?data=%%%")
    with pytest.raises(ValueError):
        parse_google_migration_uri("otpauth-migration://offline")


def test_external_2fa_json_and_mixed_import():
    aegis = json.dumps(
        {
            "version": 1,
            "db": {
                "entries": [
                    {
                        "type": "totp",
                        "name": "a@example.com",
                        "issuer": "GitHub",
                        "info": {
                            "secret": "JBSWY3DPEHPK3PXP",
                            "algo": "SHA1",
                            "digits": 6,
                            "period": 30,
                        },
                    }
                ]
            },
        }
    )
    twofas = json.dumps(
        {
            "services": [
                {
                    "name": "Stripe",
                    "secret": "JBSWY3DPEHPK3PXP",
                    "otp": {
                        "account": "ops@example.com",
                        "issuer": "Stripe",
                        "digits": 8,
                        "period": 30,
                        "algorithm": "SHA256",
                        "tokenType": "TOTP",
                    },
                }
            ]
        }
    )
    parsed_aegis = parse_external_2fa_json(aegis)
    assert len(parsed_aegis) == 1 and parsed_aegis[0].issuer == "GitHub"

    parsed_twofas = parse_external_2fa_json(twofas)
    assert (
        len(parsed_twofas) == 1
        and parsed_twofas[0].issuer == "Stripe"
        and parsed_twofas[0].digits == 8
        and parsed_twofas[0].algorithm == "SHA256"
    )

    with pytest.raises(ValueError):
        parse_external_2fa_json('{"hello": "world"}')

    mixed = "\n".join(
        [
            "# comment",
            "otpauth://totp/Cloudflare:ops@example.com?secret=JBSWY3DPEHPK3PXP&issuer=Cloudflare",
            "Binance | trader@example.com | MFRGGZDFMZTWQ2LK",
            "bad-line",
        ]
    )
    ok_items, errs = parse_import_payload(mixed)
    assert len(ok_items) == 2
    assert len(errs) == 1


def test_service_badges_offline():
    g = resolve_service_badge("Google Workspace", "alice@gmail.com")
    assert g["glyph"] == "G" and g["label"] == "Google"
    op = resolve_service_badge("1password.eu", "chunganhhao@gmail.com")
    assert op["glyph"] == "1P" and op["label"] == "1Password"
    tl = resolve_service_badge("Too Lost", "chunganhhao@gmail.com")
    assert tl["glyph"] == "TL" and tl["label"] == "Too Lost"
    gh = resolve_service_badge("GitHub", "dev@outlook.com")
    assert gh["glyph"] == "GH" and gh["label"] == "GitHub"
    fb_email = resolve_service_badge("", "alice@gmail.com")
    assert fb_email["glyph"] == "G" and fb_email["label"] == "Google"
    unknown = resolve_service_badge("Custom Vendor", "user@custom.test")
    assert len(unknown["glyph"]) == 2 and unknown["bg"].startswith("#")


# --- Step 2: QR image decoding ------------------------------------------------


def test_qr_decode_limits_and_macos_roundtrip():
    with pytest.raises(ValueError):
        decode_qr_image_bytes(b"")
    with pytest.raises(ValueError):
        decode_qr_image_bytes(b"x" * (MAX_QR_IMAGE_BYTES + 1))

    if sys.platform != "darwin":
        pytest.skip("macOS Vision QR generator roundtrip runs on darwin")

    payload = "otpauth://totp/Google:alice@example.com?secret=JBSWY3DPEHPK3PXP&issuer=Google"
    gen_script = r"""
ObjC.import("CoreImage");
ObjC.import("AppKit");
ObjC.import("Foundation");
function run(argv) {
  var data = $.NSString.stringWithString(argv[0]).dataUsingEncoding($.NSUTF8StringEncoding);
  var f = $.CIFilter.filterWithName("CIQRCodeGenerator");
  f.setValueForKey(data, "inputMessage");
  var ci = f.outputImage.imageByApplyingTransform($.CGAffineTransformMakeScale(10, 10));
  var rep = $.NSBitmapImageRep.alloc.initWithCIImage(ci);
  var png = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $.NSDictionary.dictionary);
  return ObjC.unwrap(png.base64EncodedStringWithOptions(0));
}
"""
    proc = subprocess.run(
        ["osascript", "-l", "JavaScript", "-e", gen_script, payload],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    png_bytes = base64.b64decode(proc.stdout.strip())
    assert decode_qr_image_bytes(png_bytes) == [payload]

    # Blank white 100x100 PNG should raise QRNotFoundError
    blank_script = r"""
ObjC.import("CoreImage");
ObjC.import("AppKit");
ObjC.import("Foundation");
var img = $.CIImage.imageWithColor($.CIColor.whiteColor).imageByCroppingToRect($.CGRectMake(0, 0, 100, 100));
var rep = $.NSBitmapImageRep.alloc.initWithCIImage(img);
var png = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $.NSDictionary.dictionary);
ObjC.unwrap(png.base64EncodedStringWithOptions(0));
"""
    blank_proc = subprocess.run(
        ["osascript", "-l", "JavaScript", "-e", blank_script],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    blank_bytes = base64.b64decode(blank_proc.stdout.strip())
    with pytest.raises(QRNotFoundError):
        decode_qr_image_bytes(blank_bytes)


# --- Step 3: Encrypted TotpVaultService ---------------------------------------


def test_vault_crud_dedup_encryption_and_backups(tmp_path):
    vault_path = str(tmp_path / "vault.json")
    vault = TotpVaultService(vault_path)
    assert vault.status() == {
        "encrypted": False,
        "locked": False,
        "entry_count": 0,
        "groups": [],
    }

    e1 = vault.add_entry(
        secret="JBSW Y3DP EHPK 3PXP",
        issuer="GitHub",
        account="dev@example.com",
        group="Work",
        profile_name="Profile-1",
    )
    e2 = vault.add_entry(
        secret="otpauth://hotp/Token:ops?secret=MFRGGZDFMZTWQ2LK&counter=3",
        group="Infra",
    )
    assert e2.otp_type == "hotp" and e2.counter == 3

    # Permissions 0600 on POSIX
    if os.name != "nt":
        assert (os.stat(vault_path).st_mode & 0o777) == 0o600

    # list_entries NEVER exposes secret
    listed = vault.list_entries(now=0)
    assert len(listed) == 2
    assert all("secret" not in row for row in listed)
    gh = next(r for r in listed if r["id"] == e1.id)
    assert gh["code"] == "282760"
    assert gh["formatted_code"] == "282 760"

    # Explicit secret reveal
    sec = vault.get_entry_secret(e1.id)
    assert sec["secret"] == "JBSWY3DPEHPK3PXP"
    assert sec["otpauth_uri"].startswith("otpauth://totp/")

    # HOTP increment
    next_hotp = vault.increment_hotp(e2.id)
    assert next_hotp["counter"] == 4
    assert next_hotp["remaining"] is None

    # Deduplication on import
    imp = vault.import_text(
        f"otpauth://totp/GitHub:dev@example.com?secret={e1.secret}&issuer=GitHub\n"
        "Stripe|billing@example.com|KRSXG5CTMVRXEZLU"
    )
    assert imp["imported"] == 1 and imp["skipped"] == 1

    # Sync from profiles
    fake_pm = SimpleNamespace(
        list_profiles=lambda: [
            Profile(
                name="Acc1",
                group="Gmail",
                account_uid="acc1@example.com",
                two_fa_secret="JBSWY3DPEHPK3PXP",  # already in vault
            ),
            Profile(
                name="Acc2",
                group="Facebook",
                account_uid="fb@example.com",
                two_fa_secret="NB2HI4DTHIXS6Y3P",  # new
            ),
        ]
    )
    assert vault.count_unsynced_profiles(fake_pm) == 1
    sync_res = vault.import_from_profiles(fake_pm)
    assert sync_res["imported"] == 1 and sync_res["skipped"] == 1
    assert vault.count_unsynced_profiles(fake_pm) == 0

    # Plain vault cannot be locked
    with pytest.raises(ValueError):
        vault.lock()

    # Enable AES-256-GCM + Scrypt encryption
    vault.set_master_password("StrongMaster#1")
    with open(vault_path, encoding="utf-8") as fh:
        raw_disk = fh.read()
    assert "JBSWY3DPEHPK3PXP" not in raw_disk
    assert "ciphertext" in raw_disk

    # Lock & reject access
    vault.lock()
    assert vault.status()["locked"] is True
    assert vault.status()["entry_count"] == 4
    with pytest.raises(VaultLockedError):
        vault.list_entries()

    # Wrong password rejected
    with pytest.raises(VaultPassphraseError):
        vault.unlock("WrongPass")

    # Unlock succeeds
    assert vault.unlock("StrongMaster#1") == 4

    # Export encrypted backup
    backup = vault.export_encrypted_backup("BackupPass#99")
    assert backup["format"] == "ronc-totp-backup" and backup["entry_count"] == 4
    assert "JBSWY3DPEHPK3PXP" not in json.dumps(backup)

    # Import into a fresh vault
    vault2 = TotpVaultService(str(tmp_path / "vault2.json"))
    with pytest.raises(VaultPassphraseError):
        vault2.import_encrypted_backup(backup, "WrongBackupPass")

    tampered = dict(backup)
    ct_bytes = bytearray(base64.b64decode(tampered["ciphertext"]))
    ct_bytes[0] ^= 0xFF
    tampered["ciphertext"] = base64.b64encode(bytes(ct_bytes)).decode("ascii")
    with pytest.raises(VaultPassphraseError):
        vault2.import_encrypted_backup(tampered, "BackupPass#99")

    with pytest.raises(VaultCorruptionError):
        vault2.import_encrypted_backup('{"format": "wrong"}', "BackupPass#99")

    bk_imp = vault2.import_encrypted_backup(backup, "BackupPass#99")
    assert bk_imp == {"imported": 4, "skipped": 0, "total": 4}

    # Re-key and remove password
    with pytest.raises(VaultPassphraseError):
        vault.set_master_password("NewPass#2", current_password="bad")
    vault.set_master_password("NewPass#2", current_password="StrongMaster#1")
    vault.lock()
    assert vault.unlock("NewPass#2") == 4
    vault.remove_master_password("NewPass#2")
    assert vault.status()["encrypted"] is False

    # External salt change triggers auto-lock on reload
    vault.set_master_password("PassA#123")
    other = TotpVaultService(vault_path)
    other.unlock("PassA#123")
    other.set_master_password("PassB#456", current_password="PassA#123")
    assert vault.status()["locked"] is True

    # Write transaction rollback must NOT restore stale unlocked key after external re-key
    vault.unlock("PassB#456")
    other.set_master_password("PassC#789", current_password="PassB#456")
    with pytest.raises(VaultLockedError):
        vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Stale")
    assert vault.status()["locked"] is True

    # Scrypt memory cap & corrupt KDF params rejected as VaultCorruptionError
    bad_mem = {
        "format": "ronc-totp-backup",
        "version": 1,
        "encrypted": True,
        "kdf": {
            "name": "scrypt",
            "n": 1 << 20,
            "r": 64,
            "p": 1,
            "salt": base64.b64encode(b"0" * 16).decode("ascii"),
        },
        "nonce": base64.b64encode(b"0" * 12).decode("ascii"),
        "ciphertext": base64.b64encode(b"0" * 32).decode("ascii"),
    }
    with pytest.raises(VaultCorruptionError):
        vault2.import_encrypted_backup(bad_mem, "BackupPass#99")

    bad_kdf = dict(bad_mem)
    bad_kdf["kdf"] = {**bad_mem["kdf"], "n": "not-an-int"}
    with pytest.raises(VaultCorruptionError):
        vault2.import_encrypted_backup(bad_kdf, "BackupPass#99")

    # Delete entry
    assert vault2.delete_entry(e1.id) is True
    assert vault2.delete_entry("missing") is False


# --- Step 4: PageController.fill_otp ------------------------------------------


def test_page_controller_fill_otp():
    async def run():
        page = MagicMock()
        page.is_closed.return_value = False
        page.url = "https://example.com/2fa"
        page.title = AsyncMock(return_value="2FA")
        locator = MagicMock()
        locator.first = locator
        locator.click = AsyncMock()
        locator.fill = AsyncMock()
        page.locator.return_value = locator
        page.keyboard = MagicMock()
        page.keyboard.type = AsyncMock()
        page.keyboard.press = AsyncMock()

        ctx = MagicMock()
        ctx.pages = [page]
        ctrl = PageController(ctx)

        # Invalid code / submit rejected
        with pytest.raises(ControlError):
            await ctrl.fill_otp("abc")
        with pytest.raises(ControlError):
            await ctrl.fill_otp("12")
        with pytest.raises(ControlError):
            await ctrl.fill_otp("123456", submit="yes")  # type: ignore[arg-type]

        # No target found
        page.evaluate = AsyncMock(return_value=None)
        with pytest.raises(ControlError):
            await ctrl.fill_otp("123456")

        # Single input with submit
        page.evaluate = AsyncMock(
            side_effect=[{"mode": "single", "strategy": "autocomplete"}, ["654321"], None]
        )
        res = await ctrl.fill_otp("654321", submit=True)
        assert res["filled"] is True and res["mode"] == "single"
        assert "654321" not in json.dumps(res)
        locator.fill.assert_awaited_once_with("654321", timeout=5_000)
        page.keyboard.press.assert_awaited_once_with("Enter")

        # Split OTP group uses keyboard.type
        page.keyboard.press.reset_mock()
        page.evaluate = AsyncMock(
            side_effect=[{"mode": "split", "strategy": "split_group"}, list("123456"), None]
        )
        res2 = await ctrl.fill_otp("123456", submit=False)
        assert res2["filled"] is True and res2["mode"] == "split"
        page.keyboard.type.assert_awaited_once_with("123456", delay=20)
        page.keyboard.press.assert_not_awaited()

        # Verify cleanup evaluate was invoked (detect, read_values, cleanup)
        assert page.evaluate.await_count == 3

        # Failed verification raises ControlError, never presses Enter, still cleans up
        page.keyboard.press.reset_mock()
        page.evaluate = AsyncMock(
            side_effect=[{"mode": "single", "strategy": "autocomplete"}, ["654"], None]
        )
        with pytest.raises(ControlError):
            await ctrl.fill_otp("654321", submit=True)
        page.keyboard.press.assert_not_awaited()
        assert page.evaluate.await_count == 3

    asyncio.run(run())


# --- Step 5: REST API tests ---------------------------------------------------


def test_totp_rest_api_end_to_end(tmp_path, monkeypatch):
    import src.api.app as app_mod
    import src.api.auth as auth_mod
    import src.core.config as cfg

    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(tmp_path / "vault.json"))
    monkeypatch.setattr(cfg, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(auth_mod, "API_TOKEN", "")
    monkeypatch.setattr(app_mod, "API_TOKEN", "")
    container = Container()
    app = create_app(container)

    # Mock browser launcher for autofill tests
    container.browser_launcher.running_profile_names = Mock(return_value={"Work1"})
    container.browser_launcher.is_running = Mock(side_effect=lambda n: n == "Work1")
    container.browser_launcher.control = Mock(
        return_value={"filled": True, "mode": "single", "strategy": "focused", "url": "https://x"}
    )

    client = TestClient(app, base_url="http://127.0.0.1:8000")

    st_res = client.get("/api/v1/totp/status")
    assert st_res.status_code == 200, st_res.text
    assert st_res.json()["entry_count"] == 0

    created = client.post(
        "/api/v1/totp/entries",
        json={
            "secret": "JBSWY3DPEHPK3PXP",
            "issuer": "GitHub",
            "account": "alice@example.com",
            "group": "Dev",
            "profile_name": "Work1",
        },
    )
    assert created.status_code == 201
    entry = created.json()
    assert "secret" not in entry
    eid = entry["id"]

    # List & reveal secret
    lst = client.get("/api/v1/totp/entries").json()
    assert lst["total"] == 1 and lst["running_profiles"] == ["Work1"]
    assert "secret" not in lst["entries"][0]
    sec = client.get(f"/api/v1/totp/entries/{eid}/secret").json()
    assert sec["secret"] == "JBSWY3DPEHPK3PXP"

    # Autofill
    af = client.post(f"/api/v1/totp/entries/{eid}/autofill", json={"submit": False})
    assert af.status_code == 200 and af.json()["filled"] is True
    assert af.json()["profile_name"] == "Work1"
    container.browser_launcher.control.assert_called_once()

    # No-CDP header preserved
    container.browser_launcher.control.side_effect = BrowserControlError(
        "No-CDP mode", status=409, error_code="no_cdp_mode"
    )
    af_err = client.post(f"/api/v1/totp/entries/{eid}/autofill", json={})
    assert af_err.status_code == 409
    assert af_err.headers.get("X-Browser-Error-Code") == "no_cdp_mode"

    # Missing entry 404
    assert client.delete("/api/v1/totp/entries/nope").status_code == 404

    # Lock / Unlock / 423 / 403
    assert (
        client.post("/api/v1/totp/password", json={"new_password": "VaultPass!1"}).status_code
        == 200
    )
    assert client.post("/api/v1/totp/lock").json()["locked"] is True
    assert client.get("/api/v1/totp/entries").status_code == 423
    assert client.post("/api/v1/totp/unlock", json={"password": "wrong"}).status_code == 403
    assert client.post("/api/v1/totp/unlock", json={"password": "VaultPass!1"}).status_code == 200

    # Backup export + import
    exp = client.post("/api/v1/totp/backup/export", json={"passphrase": "BackupPassword!1"})
    assert exp.status_code == 200
    bk = exp.json()["backup"]
    imp = client.post(
        "/api/v1/totp/backup/import",
        json={"backup": json.dumps(bk), "passphrase": "BackupPassword!1"},
    )
    assert imp.status_code == 200 and imp.json()["skipped"] == 1

    # Import Google migration URI via API
    ga_uri = _make_ga_migration_uri(
        [{"secret_bytes": b"12345678901234567890", "name": "Okta:dev", "issuer": "Okta"}]
    )
    ga_res = client.post("/api/v1/totp/import", json={"text": ga_uri})
    assert ga_res.status_code == 200 and ga_res.json()["imported"] == 1

    # Auth enforcement when API_TOKEN is set
    monkeypatch.setattr(auth_mod, "API_TOKEN", "test-secret-token-value-123456")
    assert client.get("/api/v1/totp/status").status_code == 401
    assert (
        client.get(
            "/api/v1/totp/status",
            headers={"Authorization": "Bearer test-secret-token-value-123456"},
        ).status_code
        == 200
    )


def test_mcp_exposes_safe_totp_tools():
    from src.mcp_server.server import mcp

    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert {"list_totp_entries", "autofill_totp"} <= names


# --- Step 7: Flet UI smoke tests ----------------------------------------------


def test_flet_sidebar_and_content_area_accept_totp_kwargs():
    sb = build_sidebar(
        ft.Text("0"),
        ft.Text("0"),
        ft.Text(""),
        ft.Container(),
        ft.TextButton("Log"),
        on_new_profile=lambda _: None,
        on_import=lambda _: None,
        on_export=lambda _: None,
        on_toggle_log=lambda _: None,
        on_mcp=lambda _: None,
        on_fullscreen_log=lambda _: None,
        on_open_totp_vault=lambda _: None,
        totp_vault_count=3,
    )
    assert sb is not None
    area = build_content_area(
        ft.Text(""),
        ft.Column(),
        ft.IconButton(),
        ft.IconButton(),
        ft.Text(""),
        on_open_totp_vault=lambda _: None,
    )
    assert area is not None


def test_flet_totp_vault_dialog_lifecycle(tmp_path):
    vault = TotpVaultService(str(tmp_path / "vault.json"))
    vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="GitHub", account="alice@example.com")
    pm = SimpleNamespace(list_profiles=lambda: [Profile(name="P1", os_type="macos")])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())

    shown: list[ft.AlertDialog] = []
    page = SimpleNamespace(
        width=1280,
        height=800,
        services=[],
        on_keyboard_event=None,
        on_resize=None,
        show_dialog=lambda dlg: shown.append(dlg),
        pop_dialog=lambda: shown.pop() if shown else None,
        update=lambda: None,
    )
    stop = open_totp_vault_dialog(page, vault, pm, bl)  # type: ignore[arg-type]
    assert len(shown) == 1
    assert callable(stop)
    shown[0].on_dismiss(None)
    stop()


# --- Codex R1 §6 Regression Suite (P1.2–P1.8, P2.2–P2.6) ----------------------


def _walk_controls(root):
    if root is None:
        return
    yield root
    content = getattr(root, "content", None)
    if content is not None:
        yield from _walk_controls(content)
    for child in getattr(root, "controls", None) or []:
        yield from _walk_controls(child)


def test_codex_p1_2_and_p2_6_flet_copy_lock_clears_feedback_and_detects_failure(tmp_path):
    from src.core.strings import get_string

    vault = TotpVaultService(str(tmp_path / "vault.json"))
    e = vault.add_entry(
        secret="otpauth://hotp/GitHub:alice@example.com?secret=JBSWY3DPEHPK3PXP&counter=5",
        issuer="GitHub",
    )
    vault.set_master_password("VaultPass!1")
    live_code, _ = vault.get_entry_code(e.id)
    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    logs: list[str] = []
    copied: list[str] = []

    cb = SimpleNamespace(set=AsyncMock(side_effect=lambda t: copied.append(t)))
    shown: list[ft.AlertDialog] = []
    page = SimpleNamespace(
        width=1280,
        height=800,
        services=[],
        on_keyboard_event=None,
        on_resize=None,
        show_dialog=lambda dlg: shown.append(dlg),
        pop_dialog=lambda: shown.pop() if shown else None,
        update=lambda: None,
    )
    stop = open_totp_vault_dialog(
        page,
        vault,
        pm,
        bl,
        clipboard=cb,
        log_fn=logs.append,  # type: ignore[arg-type]
    )
    try:
        dlg = shown[0]
        copy_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.IconButton) and c.tooltip == get_string("totp_copy_btn")
        )
        # Copy success: feedback_text (outside row code display) must NOT contain OTP code or log it
        asyncio.run(copy_btn.on_click(None))
        assert copied == [live_code]
        feedback_ctrl = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Text)
            and c.visible
            and c.value
            and c.value == get_string("totp_copied_toast", issuer="GitHub")
        )
        assert live_code not in feedback_ctrl.value
        assert format_otp_code(live_code) not in feedback_ctrl.value
        assert all(live_code not in t for t in logs)

        # Lock wipes feedback immediately even for HOTP
        lock_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.OutlinedButton) and c.content == get_string("totp_lock_btn")
        )
        lock_btn.on_click(None)
        assert vault.status()["locked"] is True
        all_texts = [
            c.value
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Text) and c.visible and c.value
        ]
        assert all(
            live_code not in t and "Copied OTP" not in t and "Đã copy" not in t for t in all_texts
        )

        # Late copy callback after lock does nothing
        copied.clear()
        asyncio.run(copy_btn.on_click(None))
        assert copied == []

        # Copy failure (raising clipboard) shows error without OTP & no copied state
        vault.unlock("VaultPass!1")
        stop()
        shown.clear()
        fail_cb = SimpleNamespace(set=AsyncMock(side_effect=RuntimeError("clipboard denied")))
        stop = open_totp_vault_dialog(
            page,
            vault,
            pm,
            bl,
            clipboard=fail_cb,
            log_fn=logs.append,  # type: ignore[arg-type]
        )
        dlg2 = shown[0]
        copy_btn2 = next(
            c
            for c in _walk_controls(dlg2.content)
            if isinstance(c, ft.IconButton) and c.tooltip == get_string("totp_copy_btn")
        )
        asyncio.run(copy_btn2.on_click(None))
        visible_texts = [
            c.value
            for c in _walk_controls(dlg2.content)
            if isinstance(c, ft.Text) and c.visible and c.value
        ]
        assert get_string("totp_copy_failed") in visible_texts
        assert all(live_code not in t for t in visible_texts)
        assert not any(
            isinstance(c, ft.IconButton) and c.icon == ft.Icons.CHECK_ROUNDED
            for c in _walk_controls(dlg2.content)
        )
    finally:
        stop()


def test_codex_p1_3_flet_linked_entry_never_auto_redirects_to_other_profile(tmp_path):
    from src.core.strings import get_string

    vault = TotpVaultService(str(tmp_path / "vault.json"))
    vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="LinkedSvc", profile_name="ProfileA")
    vault.add_entry(secret="MFRGGZDFMZTWQ2LK", issuer="FreeSvc", profile_name=None)
    pm = SimpleNamespace(
        list_profiles=lambda: [
            Profile(name="ProfileA", os_type="macos"),
            Profile(name="ProfileB", os_type="macos"),
        ]
    )
    bl = SimpleNamespace(
        running_profile_names=lambda: {"ProfileB"},
        control=Mock(return_value={"filled": True}),
    )
    shown: list[ft.AlertDialog] = []
    page = SimpleNamespace(
        width=1280,
        height=800,
        services=[],
        on_keyboard_event=None,
        on_resize=None,
        show_dialog=lambda dlg: shown.append(dlg),
        pop_dialog=lambda: shown.pop() if shown else None,
        update=lambda: None,
    )
    stop = open_totp_vault_dialog(page, vault, pm, bl)  # type: ignore[arg-type]
    try:
        autofill_btns = [
            c
            for c in _walk_controls(shown[0].content)
            if isinstance(c, ft.IconButton) and c.tooltip == get_string("totp_autofill_btn")
        ]
        assert len(autofill_btns) == 2
        # Click linked entry (ProfileA stopped, only ProfileB running): MUST NOT call bl.control
        autofill_btns[1].on_click(None) if "Free" in str(shown[0].content) else None
        # Find row order deterministically by checking issuer text in each row
        rows = [
            c
            for c in _walk_controls(shown[0].content)
            if isinstance(c, ft.Container) and getattr(c, "border_radius", None) == 9
        ]
        linked_row = next(
            r
            for r in rows
            if any(getattr(t, "value", "") == "LinkedSvc" for t in _walk_controls(r))
        )
        linked_btn = next(
            c
            for c in _walk_controls(linked_row)
            if isinstance(c, ft.IconButton) and c.tooltip == get_string("totp_autofill_btn")
        )
        linked_btn.on_click(None)
        bl.control.assert_not_called()
        picker_texts = [
            c.value
            for c in _walk_controls(shown[0].content)
            if isinstance(c, ft.Text) and c.value and "ProfileA" in c.value
        ]
        assert any("ProfileA" in t and "LinkedSvc" in t for t in picker_texts)
    finally:
        stop()


def test_codex_p1_5_mcp_list_totp_entries_strips_codes_and_notes():
    from src.mcp_server import server as mcp_srv

    rest_sample = {
        "entries": [
            {
                "id": "abc123",
                "issuer": "GitHub",
                "account": "dev@example.com",
                "otp_type": "totp",
                "algorithm": "SHA1",
                "digits": 6,
                "period": 30,
                "counter": 0,
                "group": "Work",
                "profile_name": "P1",
                "notes": "private recovery note",
                "favorite": True,
                "code": "123456",
                "formatted_code": "123 456",
                "remaining": 17,
            },
            {
                "id": "hotp99",
                "issuer": "Hardware",
                "account": "ops@example.com",
                "otp_type": "hotp",
                "algorithm": "SHA256",
                "digits": 8,
                "period": 30,
                "counter": 9,
                "group": "Infra",
                "profile_name": None,
                "notes": "hotp note",
                "favorite": False,
                "code": "98765432",
                "formatted_code": "9876 5432",
                "remaining": None,
            },
        ],
        "total": 2,
        "locked": False,
        "groups": ["Infra", "Work"],
        "running_profiles": ["P1"],
    }
    orig = mcp_srv._arequest
    mcp_srv._arequest = AsyncMock(return_value=rest_sample)
    try:
        out = asyncio.run(mcp_srv.list_totp_entries())
    finally:
        mcp_srv._arequest = orig

    assert out["total"] == 2
    assert out["locked"] is False
    assert out["groups"] == ["Infra", "Work"]
    assert out["running_profiles"] == ["P1"]
    for row in out["entries"]:
        assert "code" not in row
        assert "formatted_code" not in row
        assert "secret" not in row
        assert "notes" not in row
    assert out["entries"][0]["issuer"] == "GitHub"
    assert out["entries"][0]["remaining"] == 17
    assert out["entries"][1]["otp_type"] == "hotp"
    assert out["entries"][1]["digits"] == 8
    # Original REST payload untouched
    assert rest_sample["entries"][0]["code"] == "123456"


def test_codex_p1_6_backup_preserves_profile_links_and_hotp_counter(tmp_path):
    src = TotpVaultService(str(tmp_path / "src.json"))
    src.add_entry(
        secret="JBSWY3DPEHPK3PXP",
        issuer="Shared",
        account="team@example.com",
        profile_name="ProfileA",
    )
    src.add_entry(
        secret="JBSWY3DPEHPK3PXP",
        issuer="Shared",
        account="team@example.com",
        profile_name="ProfileB",
    )
    h = src.add_entry(
        secret="otpauth://hotp/Token:ops?secret=MFRGGZDFMZTWQ2LK&counter=2",
        issuer="Token",
    )
    backup = src.export_encrypted_backup("StrongBackupPass1")
    assert backup["entry_count"] == 3

    dst = TotpVaultService(str(tmp_path / "dst.json"))
    r1 = dst.import_encrypted_backup(backup, "StrongBackupPass1")
    assert r1 == {"imported": 3, "skipped": 0, "total": 3}
    r2 = dst.import_encrypted_backup(backup, "StrongBackupPass1")
    assert r2 == {"imported": 0, "skipped": 3, "total": 3}

    # Advance HOTP counter and re-import backup — counter must NOT regress
    dst.increment_hotp(h.id)
    dst.increment_hotp(h.id)
    assert dst.get_entry(h.id).counter == 4
    r3 = dst.import_encrypted_backup(backup, "StrongBackupPass1")
    assert r3 == {"imported": 0, "skipped": 3, "total": 3}
    assert dst.get_entry(h.id).counter == 4


def test_codex_p1_7_hotp_counter_bounds_and_p2_4_422_redaction(tmp_path, monkeypatch):
    import src.api.app as app_mod
    import src.api.auth as auth_mod
    import src.core.config as cfg

    vault_file = tmp_path / "vault.json"
    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(vault_file))
    monkeypatch.setattr(cfg, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(auth_mod, "API_TOKEN", "")
    monkeypatch.setattr(app_mod, "API_TOKEN", "")
    client = TestClient(create_app(Container()), base_url="http://127.0.0.1:8000")

    # Valid upper bound MAX_HOTP_COUNTER creates and lists cleanly
    ok = client.post(
        "/api/v1/totp/entries",
        json={
            "secret": "JBSWY3DPEHPK3PXP",
            "issuer": "MaxHOTP",
            "otp_type": "hotp",
            "counter": MAX_HOTP_COUNTER,
        },
    )
    assert ok.status_code == 201, ok.text
    eid = ok.json()["id"]
    assert client.get("/api/v1/totp/entries").status_code == 200
    # Increment at MAX_HOTP_COUNTER rejected with 400 and unchanged
    inc = client.post(f"/api/v1/totp/entries/{eid}/hotp-next")
    assert inc.status_code == 400
    assert client.get("/api/v1/totp/entries").json()["entries"][0]["counter"] == MAX_HOTP_COUNTER

    before = vault_file.read_bytes()
    over = MAX_HOTP_COUNTER + 1
    assert (
        client.post(
            "/api/v1/totp/entries",
            json={
                "secret": "JBSWY3DPEHPK3PXP",
                "issuer": "Overflow",
                "otp_type": "hotp",
                "counter": over,
            },
        ).status_code
        == 422
    )
    assert client.patch(f"/api/v1/totp/entries/{eid}", json={"counter": over}).status_code == 422
    assert (
        client.post(
            "/api/v1/totp/entries",
            json={"secret": f"otpauth://hotp/Ov:a?secret=JBSWY3DPEHPK3PXP&counter={over}"},
        ).status_code
        == 400
    )
    assert vault_file.read_bytes() == before
    assert client.get("/api/v1/totp/entries").status_code == 200

    # P2.4: 422 validation errors MUST redact passphrase / secret / body
    bk_pw_marker = "SH0RT!"
    r_bk = client.post("/api/v1/totp/backup/export", json={"passphrase": bk_pw_marker})
    assert r_bk.status_code == 422
    assert bk_pw_marker not in r_bk.text

    secret_marker = "JBSWY3DPEHPK3PXP_LEAK_CHECK"
    r_bad = client.post("/api/v1/totp/entries", json={"wrong_field": secret_marker})
    assert r_bad.status_code == 422
    assert secret_marker not in r_bad.text


def test_codex_p1_8_corrupt_vault_preserves_bytes_and_desktop_starts(tmp_path):
    from src.ui.app import App

    cases = [
        {"format": "ronc-totp-vault", "version": 1, "encrypted": False, "entries": [{"id": "a"}]},
        {
            "format": "ronc-totp-vault",
            "version": 1,
            "encrypted": False,
            "entries": [
                {"id": "dup", "secret": "JBSWY3DPEHPK3PXP", "issuer": "A", "account": ""},
                {"id": "dup", "secret": "JBSWY3DPEHPK3PXP", "issuer": "B", "account": ""},
            ],
        },
        {"format": "ronc-totp-vault", "version": 99, "encrypted": False, "entries": []},
        {
            "format": "ronc-totp-vault",
            "version": 1,
            "encrypted": False,
            "entries": [
                {
                    "id": "badts",
                    "secret": "JBSWY3DPEHPK3PXP",
                    "issuer": "A",
                    "account": "",
                    "created_at": "not-a-number",
                }
            ],
        },
    ]
    for idx, payload in enumerate(cases):
        vp = tmp_path / f"corrupt_{idx}.json"
        raw = json.dumps(payload).encode("utf-8")
        vp.write_bytes(raw)
        vault = TotpVaultService(str(vp))
        st = vault.status()
        assert st.get("corrupted") is True
        with pytest.raises(VaultCorruptionError):
            vault.list_entries()
        with pytest.raises(VaultCorruptionError):
            vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="New")
        assert vp.read_bytes() == raw

    # App construction & badge tolerate a corrupt vault
    bad_container = SimpleNamespace(
        profile_manager=SimpleNamespace(),
        browser_launcher=SimpleNamespace(),
        proxy_service=SimpleNamespace(),
        proxy_pool=SimpleNamespace(),
        extension_service=SimpleNamespace(),
        warming_scheduler=SimpleNamespace(),
        event_bus=SimpleNamespace(subscribe=lambda _: None),
        totp_vault=TotpVaultService(str(tmp_path / "corrupt_3.json")),
    )
    app_ui = App(bad_container)  # type: ignore[arg-type]
    assert app_ui._totp_badge_label() == "!"


def test_codex_p2_2_edit_with_otpauth_uri_preserves_uri_params(tmp_path):
    vault = TotpVaultService(str(tmp_path / "vault.json"))
    e = vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Old", account="old@ex.com")
    uri = "otpauth://hotp/NewSvc:new@ex.com?secret=MFRGGZDFMZTWQ2LK&algorithm=SHA256&digits=8&counter=7"

    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    shown: list[ft.AlertDialog] = []
    page = SimpleNamespace(
        width=1280,
        height=800,
        services=[],
        on_keyboard_event=None,
        on_resize=None,
        show_dialog=lambda dlg: shown.append(dlg),
        pop_dialog=lambda: shown.pop() if shown else None,
        update=lambda: None,
    )
    from src.core.strings import get_string

    stop = open_totp_vault_dialog(page, vault, pm, bl)  # type: ignore[arg-type]
    try:
        edit_btn = next(
            c
            for c in _walk_controls(shown[0].content)
            if isinstance(c, ft.IconButton) and c.tooltip == get_string("totp_edit_tooltip")
        )
        edit_btn.on_click(None)
        secret_field = next(
            c
            for c in _walk_controls(shown[0].content)
            if isinstance(c, ft.TextField) and c.hint_text == get_string("totp_secret_keep_hint")
        )
        secret_field.value = uri
        secret_field.on_change(None)
        save_btn = next(
            c
            for c in _walk_controls(shown[0].content)
            if isinstance(c, ft.Button) and c.content == get_string("totp_update_btn")
        )
        save_btn.on_click(None)

        updated = vault.get_entry(e.id)
        assert updated.otp_type == "hotp"
        assert updated.algorithm == "SHA256"
        assert updated.digits == 8
        assert updated.counter == 7
    finally:
        stop()


def test_codex_p2_3_qr_10mib_clipboard_and_desktop_limits(tmp_path, monkeypatch):
    from src.core.strings import get_string
    from src.utils import qr_decode

    # Clipboard JXA returning too_large raises ValueError
    fake_proc = subprocess.CompletedProcess(
        args=["osascript"],
        returncode=0,
        stdout=json.dumps({"kind": "too_large", "size": MAX_QR_IMAGE_BYTES + 1, "payloads": []}),
        stderr="",
    )
    monkeypatch.setattr(qr_decode.sys, "platform", "darwin")
    monkeypatch.setattr(qr_decode.subprocess, "run", lambda *a, **kw: fake_proc)
    with pytest.raises(ValueError, match="10 MB"):
        qr_decode.decode_qr_from_clipboard_macos()

    # Desktop QR picker reads at most MAX_QR_IMAGE_BYTES + 1 bytes
    big_file = tmp_path / "big.png"
    big_file.write_bytes(b"\x89PNG" + b"\x00" * (MAX_QR_IMAGE_BYTES + 1024))
    picker = SimpleNamespace(
        pick_files=AsyncMock(return_value=[SimpleNamespace(path=str(big_file))])
    )
    vault = TotpVaultService(str(tmp_path / "vault.json"))
    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    shown: list[ft.AlertDialog] = []
    page = SimpleNamespace(
        width=1280,
        height=800,
        services=[],
        on_keyboard_event=None,
        on_resize=None,
        show_dialog=lambda dlg: shown.append(dlg),
        pop_dialog=lambda: shown.pop() if shown else None,
        update=lambda: None,
    )
    stop = open_totp_vault_dialog(
        page,
        vault,
        pm,
        bl,
        file_picker=picker,  # type: ignore[arg-type]
    )
    try:
        add_tab = next(
            c
            for c in _walk_controls(shown[0].content)
            if isinstance(c, ft.Container)
            and isinstance(getattr(c, "content", None), ft.Text)
            and c.content.value == get_string("totp_tab_add")
        )
        add_tab.on_click(None)
        qr_btn = next(
            c
            for c in _walk_controls(shown[0].content)
            if isinstance(c, ft.OutlinedButton) and c.content == get_string("totp_import_qr_btn")
        )
        asyncio.run(qr_btn.on_click(None))
        texts = [
            c.value
            for c in _walk_controls(shown[0].content)
            if isinstance(c, ft.Text) and c.visible and c.value
        ]
        assert any("10 MB" in t for t in texts)
    finally:
        stop()


def test_codex_p2_5_kdf_strict_int_validation(tmp_path):
    src = TotpVaultService(str(tmp_path / "src.json"))
    src.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="GitHub")
    backup = src.export_encrypted_backup("StrongBackupPass1")
    dst = TotpVaultService(str(tmp_path / "dst.json"))

    for bad_n in ("32768", 32768.5, True, None):
        tampered = json.loads(json.dumps(backup))
        tampered["kdf"]["n"] = bad_n
        with pytest.raises(VaultCorruptionError):
            dst.import_encrypted_backup(tampered, "StrongBackupPass1")


# --- Codex R2 §8 Regression Suite (Round 3: P1.1, P1.3, P1.8, P2.2, P2.3, P2.6) ---


def _fake_page(shown: list[ft.AlertDialog]):
    return SimpleNamespace(
        width=1280,
        height=800,
        services=[],
        on_keyboard_event=None,
        on_resize=None,
        show_dialog=lambda dlg: shown.append(dlg),
        pop_dialog=lambda: shown.pop() if shown else None,
        update=lambda: None,
    )


def _click_tab(root, label: str) -> None:
    tab = next(
        c
        for c in _walk_controls(root)
        if isinstance(c, ft.Container)
        and isinstance(getattr(c, "content", None), ft.Text)
        and c.content.value == label
    )
    tab.on_click(None)


def test_codex_r2_p1_1_flet_lock_clears_import_and_password_fields(tmp_path):
    from src.core.strings import get_string

    vault = TotpVaultService(str(tmp_path / "vault.json"))
    vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="GitHub")
    vault.set_master_password("VaultPass!1")
    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    shown: list[ft.AlertDialog] = []
    stop = open_totp_vault_dialog(_fake_page(shown), vault, pm, bl)  # type: ignore[arg-type]
    try:
        dlg = shown[0]
        _click_tab(dlg.content, get_string("totp_tab_add"))
        import_box = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.hint_text == get_string("totp_import_hint")
        )
        import_box.value = "otpauth://totp/Leak:a@ex.com?secret=JBSWY3DPEHPK3PXP"

        _click_tab(dlg.content, get_string("totp_tab_security"))
        pw_fields = [
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.password is True
        ]
        assert len(pw_fields) == 4
        for idx, pf in enumerate(pw_fields):
            pf.value = f"SecretMarker!{idx}"

        lock_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.OutlinedButton) and c.content == get_string("totp_lock_btn")
        )
        lock_btn.on_click(None)
        assert vault.status()["locked"] is True
        assert import_box.value == ""
        assert all(pf.value == "" for pf in pw_fields)

        # Unlock and re-verify drafts and password fields stayed empty
        unlock_in = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.password is True
        )
        unlock_in.value = "VaultPass!1"
        unlock_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Button) and c.content == get_string("totp_unlock_btn")
        )
        unlock_btn.on_click(None)
        _click_tab(dlg.content, get_string("totp_tab_add"))
        import_after = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.hint_text == get_string("totp_import_hint")
        )
        assert import_after.value == ""
        _click_tab(dlg.content, get_string("totp_tab_security"))
        pw_after = [
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.password is True
        ]
        assert len(pw_after) == 4
        assert all(pf.value == "" for pf in pw_after)
    finally:
        stop()


def test_codex_r2_p1_3_flet_edit_preserves_missing_linked_profile(tmp_path):
    from src.core.strings import get_string

    vault = TotpVaultService(str(tmp_path / "vault.json"))
    e = vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="LinkedSvc", profile_name="ProfileA")
    # ProfileA is absent (e.g. restored before recreating ProfileA); only ProfileB exists
    pm = SimpleNamespace(list_profiles=lambda: [Profile(name="ProfileB", os_type="macos")])
    bl = SimpleNamespace(running_profile_names=lambda: {"ProfileB"}, control=Mock())
    shown: list[ft.AlertDialog] = []
    stop = open_totp_vault_dialog(_fake_page(shown), vault, pm, bl)  # type: ignore[arg-type]
    try:
        dlg = shown[0]
        edit_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.IconButton) and c.tooltip == get_string("totp_edit_tooltip")
        )
        edit_btn.on_click(None)
        dds = [c for c in _walk_controls(dlg.content) if isinstance(c, ft.Dropdown)]
        prof_dd = next(d for d in dds if any(opt.key == "ProfileB" for opt in d.options))
        assert prof_dd.value == "ProfileA"
        assert any(opt.key == "ProfileA" for opt in prof_dd.options)

        notes_in = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.multiline and c.max_lines == 2
        )
        notes_in.value = "updated note only"
        save_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Button) and c.content == get_string("totp_update_btn")
        )
        save_btn.on_click(None)
        saved = vault.get_entry(e.id)
        assert saved is not None
        assert saved.profile_name == "ProfileA"
        assert saved.notes == "updated note only"

        # Explicitly selecting Standalone unlinks ProfileA
        edit_btn2 = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.IconButton) and c.tooltip == get_string("totp_edit_tooltip")
        )
        edit_btn2.on_click(None)
        prof_dd2 = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Dropdown) and any(opt.key == "ProfileB" for opt in c.options)
        )
        prof_dd2.value = ""
        save_btn2 = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Button) and c.content == get_string("totp_update_btn")
        )
        save_btn2.on_click(None)
        assert vault.get_entry(e.id).profile_name is None
    finally:
        stop()


def test_codex_r2_p1_8_strict_schema_count_and_timestamp_overflow(tmp_path, monkeypatch):
    import src.api.app as app_mod
    import src.api.auth as auth_mod
    import src.core.config as cfg

    monkeypatch.setattr(cfg, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(auth_mod, "API_TOKEN", "")
    monkeypatch.setattr(app_mod, "API_TOKEN", "")

    # 1. HOTP missing 'counter'
    vp1 = tmp_path / "hotp_no_counter.json"
    s1 = TotpVaultService(str(vp1))
    s1.add_entry(
        secret="otpauth://hotp/Tok:u@ex.com?secret=JBSWY3DPEHPK3PXP&counter=10",
        issuer="Tok",
    )
    data1 = json.loads(vp1.read_text("utf-8"))
    del data1["entries"][0]["counter"]
    raw1 = json.dumps(data1).encode("utf-8")
    vp1.write_bytes(raw1)

    # 2. entry_count mismatch after removing a record
    vp2 = tmp_path / "count_mismatch.json"
    s2 = TotpVaultService(str(vp2))
    s2.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="One")
    s2.add_entry(secret="MFRGGZDFMZTWQ2LK", issuer="Two")
    data2 = json.loads(vp2.read_text("utf-8"))
    data2["entries"].pop()
    raw2 = json.dumps(data2).encode("utf-8")
    vp2.write_bytes(raw2)

    # 3. Huge integer timestamp causing float() OverflowError
    vp3 = tmp_path / "ts_overflow.json"
    s3 = TotpVaultService(str(vp3))
    s3.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="BigTS")
    data3 = json.loads(vp3.read_text("utf-8"))
    data3["entries"][0]["created_at"] = 10**350
    raw3 = json.dumps(data3).encode("utf-8")
    vp3.write_bytes(raw3)

    for vp, raw in ((vp1, raw1), (vp2, raw2), (vp3, raw3)):
        monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(vp))
        client = TestClient(create_app(Container()), base_url="http://127.0.0.1:8000")
        st_res = client.get("/api/v1/totp/status")
        assert st_res.status_code == 200
        assert st_res.json().get("corrupted") is True
        wr_res = client.post(
            "/api/v1/totp/entries", json={"secret": "JBSWY3DPEHPK3PXP", "issuer": "New"}
        )
        assert wr_res.status_code == 400
        assert vp.read_bytes() == raw

    # 4. Encrypted backup with tampered entry_count
    src = TotpVaultService(str(tmp_path / "bk_src.json"))
    src.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="GitHub")
    backup = src.export_encrypted_backup("StrongBackupPass1")
    backup["entry_count"] = 2
    dst = TotpVaultService(str(tmp_path / "bk_dst.json"))
    with pytest.raises(VaultCorruptionError):
        dst.import_encrypted_backup(backup, "StrongBackupPass1")


def test_codex_r2_p2_2_flet_dropdown_on_select_overrides_uri_edit_and_create(tmp_path):
    from src.core.strings import get_string

    vault = TotpVaultService(str(tmp_path / "vault.json"))
    e = vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Old", account="old@ex.com")
    uri = "otpauth://hotp/NewSvc:new@ex.com?secret=MFRGGZDFMZTWQ2LK&algorithm=SHA256&digits=8&counter=7"
    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    shown: list[ft.AlertDialog] = []
    stop = open_totp_vault_dialog(_fake_page(shown), vault, pm, bl)  # type: ignore[arg-type]
    try:
        dlg = shown[0]
        # Edit mode: paste URI (SHA256), actively select SHA512 via on_select, save -> SHA512
        edit_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.IconButton) and c.tooltip == get_string("totp_edit_tooltip")
        )
        edit_btn.on_click(None)
        secret_field = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.hint_text == get_string("totp_secret_keep_hint")
        )
        secret_field.value = uri
        secret_field.on_change(None)

        algo_dd = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Dropdown) and any(opt.key == "SHA512" for opt in c.options)
        )
        assert callable(algo_dd.on_select)
        algo_dd.value = "SHA512"
        algo_dd.on_select(None)

        save_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Button) and c.content == get_string("totp_update_btn")
        )
        save_btn.on_click(None)
        updated = vault.get_entry(e.id)
        assert updated is not None
        assert updated.otp_type == "hotp"
        assert updated.algorithm == "SHA512"
        assert updated.digits == 8
        assert updated.counter == 7

        # Create mode: paste URI (SHA256), select SHA512 via on_select, save -> SHA512 & counter 7
        _click_tab(dlg.content, get_string("totp_tab_add"))
        secret_create = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.hint_text == get_string("totp_secret_hint")
        )
        secret_create.value = uri
        secret_create.on_change(None)
        algo_create = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Dropdown) and any(opt.key == "SHA512" for opt in c.options)
        )
        assert callable(algo_create.on_select)
        algo_create.value = "SHA512"
        algo_create.on_select(None)
        create_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Button) and c.content == get_string("totp_save_btn")
        )
        create_btn.on_click(None)
        created = next(x for x in vault.list_entries() if x["id"] != e.id)
        assert created["otp_type"] == "hotp"
        assert created["algorithm"] == "SHA512"
        assert created["digits"] == 8
        assert created["counter"] == 7
    finally:
        stop()


def test_codex_r2_p2_3_flet_clipboard_oversize_shows_error_without_fallback(tmp_path, monkeypatch):
    from src.core.strings import get_string
    from src.ui.dialogs import totp_vault as tv_dlg

    monkeypatch.setattr(tv_dlg.sys, "platform", "darwin")
    monkeypatch.setattr(
        tv_dlg,
        "decode_qr_from_clipboard_macos",
        Mock(side_effect=ValueError("Image exceeds 10 MB limit")),
    )
    cb = SimpleNamespace(
        set=AsyncMock(),
        get=AsyncMock(return_value="otpauth://totp/Fallback:u@ex.com?secret=JBSWY3DPEHPK3PXP"),
    )
    vault = TotpVaultService(str(tmp_path / "vault.json"))
    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    shown: list[ft.AlertDialog] = []
    stop = open_totp_vault_dialog(
        _fake_page(shown),
        vault,
        pm,
        bl,
        clipboard=cb,  # type: ignore[arg-type]
    )
    try:
        dlg = shown[0]
        _click_tab(dlg.content, get_string("totp_tab_add"))
        clip_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.OutlinedButton) and c.content == get_string("totp_import_clip_btn")
        )
        asyncio.run(clip_btn.on_click(None))
        cb.get.assert_not_called()
        import_box = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.hint_text == get_string("totp_import_hint")
        )
        assert import_box.value == ""
        texts = [
            c.value
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Text) and c.visible and c.value
        ]
        assert any("10 MB" in t for t in texts)
    finally:
        stop()


def test_codex_r2_p2_6_flet_clears_copied_check_on_hotp_next_fail_and_expiry(tmp_path, monkeypatch):
    from src.core.strings import get_string

    vault = TotpVaultService(str(tmp_path / "vault.json"))
    vault.add_entry(
        secret="otpauth://hotp/Token:ops@ex.com?secret=JBSWY3DPEHPK3PXP&counter=0",
        issuer="Token",
    )
    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    cb_state = {"fail": False}

    async def _cb_set(_text: str) -> None:
        if cb_state["fail"]:
            raise RuntimeError("denied")

    cb = SimpleNamespace(set=_cb_set)
    shown: list[ft.AlertDialog] = []
    captured: list = []

    fake_page = Mock(spec=ft.Page)
    fake_page.width = 1280
    fake_page.height = 800
    fake_page.services = []
    fake_page.on_keyboard_event = None
    fake_page.on_resize = None
    fake_page.show_dialog = lambda dlg: shown.append(dlg)
    fake_page.pop_dialog = lambda: shown.pop() if shown else None
    fake_page.update = lambda: None
    fake_page.run_task = lambda coro_fn, *args, **kwargs: (captured.append(coro_fn), None)[1]
    stop = open_totp_vault_dialog(
        fake_page,
        vault,
        pm,
        bl,
        clipboard=cb,  # type: ignore[arg-type]
    )
    try:
        dlg = shown[0]

        def _copy_btn():
            return next(
                c
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.IconButton) and c.tooltip == get_string("totp_copy_btn")
            )

        # 1. Copy #0 succeeds -> CHECK_ROUNDED; HOTP +1 clears CHECK_ROUNDED
        asyncio.run(_copy_btn().on_click(None))
        assert _copy_btn().icon == ft.Icons.CHECK_ROUNDED
        next_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.OutlinedButton) and c.content == get_string("totp_hotp_next")
        )
        next_btn.on_click(None)
        assert _copy_btn().icon == ft.Icons.COPY_ROUNDED

        # 2. Copy #1 succeeds -> failing copy clears CHECK_ROUNDED and shows error
        asyncio.run(_copy_btn().on_click(None))
        assert _copy_btn().icon == ft.Icons.CHECK_ROUNDED
        cb_state["fail"] = True
        asyncio.run(_copy_btn().on_click(None))
        assert _copy_btn().icon == ft.Icons.COPY_ROUNDED
        texts = [
            c.value
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Text) and c.visible and c.value
        ]
        assert get_string("totp_copy_failed") in texts

        # 3. Copy #1 succeeds -> tick loop resets CHECK_ROUNDED after expiry
        cb_state["fail"] = False
        asyncio.run(_copy_btn().on_click(None))
        assert _copy_btn().icon == ft.Icons.CHECK_ROUNDED
        assert len(captured) == 1
        tick_fn = captured[0]

        orig_mono = time.monotonic
        ticks = {"n": 0}

        async def _fast_sleep(_sec):
            ticks["n"] += 1
            if ticks["n"] > 1:
                raise asyncio.CancelledError

        monkeypatch.setattr("src.ui.dialogs.totp_vault.asyncio.sleep", _fast_sleep)
        monkeypatch.setattr("src.ui.dialogs.totp_vault.time.monotonic", lambda: orig_mono() + 5.0)
        asyncio.run(tick_fn())
        assert _copy_btn().icon == ft.Icons.COPY_ROUNDED
    finally:
        stop()


def test_codex_r3_p2_2_api_create_uri_with_explicit_override_preserves_uint64_and_rejects_bad_counters(
    tmp_path, monkeypatch
):
    import src.api.app as app_mod
    import src.api.auth as auth_mod
    import src.core.config as cfg
    from src.core.strings import get_string

    vault_file = tmp_path / "vault.json"
    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(vault_file))
    monkeypatch.setattr(cfg, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(auth_mod, "API_TOKEN", "")
    monkeypatch.setattr(app_mod, "API_TOKEN", "")
    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1:8000")

    def _uri(counter_val: int) -> str:
        return (
            "otpauth://hotp/Svc:u@ex.com"
            f"?secret=JBSWY3DPEHPK3PXP&algorithm=SHA256&digits=8&counter={counter_val}"
        )

    # REST API: raw URI + explicit algorithm override preserves exact uint64 and rejects bad counters
    for expected in (7, MAX_HOTP_COUNTER):
        r = client.post(
            "/api/v1/totp/entries",
            json={"secret": _uri(expected), "algorithm": "SHA512"},
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["otp_type"] == "hotp"
        assert body["algorithm"] == "SHA512"
        assert body["digits"] == 8
        assert body["counter"] == expected
        stored = container.totp_vault.get_entry(body["id"])
        assert stored is not None and stored.counter == expected

    count_ok = len(container.totp_vault.list_entries())
    assert count_ok == 2
    for bad in (-1, MAX_HOTP_COUNTER + 1):
        r = client.post(
            "/api/v1/totp/entries",
            json={"secret": _uri(bad), "algorithm": "SHA512"},
        )
        assert r.status_code == 400, r.text
        assert len(container.totp_vault.list_entries()) == count_ok

    # Flet Desktop Create mode: same 3 edge counters with SHA512 on_select override
    flet_vault = TotpVaultService(str(tmp_path / "flet_vault.json"))
    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    shown: list[ft.AlertDialog] = []
    stop = open_totp_vault_dialog(_fake_page(shown), flet_vault, pm, bl)  # type: ignore[arg-type]
    try:
        dlg = shown[0]
        _click_tab(dlg.content, get_string("totp_tab_add"))
        secret_in = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.hint_text == get_string("totp_secret_hint")
        )
        algo_dd = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Dropdown) and any(opt.key == "SHA512" for opt in c.options)
        )
        save_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Button) and c.content == get_string("totp_save_btn")
        )

        # Max uint64 succeeds with SHA512 and exact counter
        secret_in.value = _uri(MAX_HOTP_COUNTER)
        secret_in.on_change(None)
        algo_dd.value = "SHA512"
        algo_dd.on_select(None)
        save_btn.on_click(None)
        entries = flet_vault.list_entries()
        assert len(entries) == 1
        assert entries[0]["algorithm"] == "SHA512"
        assert entries[0]["otp_type"] == "hotp"
        assert entries[0]["digits"] == 8
        assert entries[0]["counter"] == MAX_HOTP_COUNTER

        # -1 and MAX_HOTP_COUNTER + 1 are rejected without adding entries
        _click_tab(dlg.content, get_string("totp_tab_add"))
        for bad in (-1, MAX_HOTP_COUNTER + 1):
            secret_in = next(
                c
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.TextField) and c.hint_text == get_string("totp_secret_hint")
            )
            algo_dd = next(
                c
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.Dropdown) and any(opt.key == "SHA512" for opt in c.options)
            )
            save_btn = next(
                c
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.Button) and c.content == get_string("totp_save_btn")
            )
            secret_in.value = _uri(bad)
            secret_in.on_change(None)
            algo_dd.value = "SHA512"
            algo_dd.on_select(None)
            save_btn.on_click(None)
            assert len(flet_vault.list_entries()) == 1
    finally:
        stop()


def test_flet_add_tab_progressive_disclosure_and_stretch_layout(tmp_path):
    from src.core.strings import get_string

    vault = TotpVaultService(str(tmp_path / "vault_ux.json"))
    e_default = vault.add_entry(
        secret="JBSWY3DPEHPK3PXP", issuer="DefaultSvc", account="def@ex.com"
    )
    e_custom = vault.add_entry(
        secret="otpauth://hotp/CustomSvc:cus@ex.com?secret=MFRGGZDFMZTWQ2LK&algorithm=SHA256&digits=8&counter=3",
        issuer="CustomSvc",
    )
    assert e_default.id != e_custom.id
    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    shown: list[ft.AlertDialog] = []
    stop = open_totp_vault_dialog(_fake_page(shown), vault, pm, bl)  # type: ignore[arg-type]
    try:
        dlg = shown[0]
        _click_tab(dlg.content, get_string("totp_tab_add"))

        adv_panel = next(
            c for c in _walk_controls(dlg.content) if getattr(c, "key", None) == "totp_adv_panel"
        )
        adv_toggle = next(
            c for c in _walk_controls(dlg.content) if getattr(c, "key", None) == "totp_adv_toggle"
        )
        algo_dd = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Dropdown) and any(opt.key == "SHA512" for opt in c.options)
        )
        secret_in = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.hint_text == get_string("totp_secret_hint")
        )
        # Collapsed by default, dropdown stays mounted and stretched
        assert adv_panel.visible is False
        assert algo_dd.expanded_insets == ft.Padding.all(0)
        summary_texts = [
            c.value for c in _walk_controls(adv_toggle) if isinstance(c, ft.Text) and c.value
        ]
        assert get_string("totp_adv_default_summary") in summary_texts

        # Outer Add column and card inner columns use CrossAxisAlignment.STRETCH
        stretched_cols = [
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Column) and c.horizontal_alignment == ft.CrossAxisAlignment.STRETCH
        ]
        assert len(stretched_cols) >= 3

        # Clicking toggle expands then collapses
        adv_toggle.on_click(None)
        assert adv_panel.visible is True
        adv_toggle.on_click(None)
        assert adv_panel.visible is False

        # Pasting non-default otpauth:// URI auto-expands and updates summary
        secret_in.value = (
            "otpauth://hotp/AutoSvc:a@ex.com"
            "?secret=MFRGGZDFMZTWQ2LK&algorithm=SHA256&digits=8&counter=1"
        )
        secret_in.on_change(None)
        assert adv_panel.visible is True
        summary_after = [
            c.value for c in _walk_controls(adv_toggle) if isinstance(c, ft.Text) and c.value
        ]
        assert any("HOTP" in s and "SHA256" in s for s in summary_after)

        # Switching to Codes and editing default entry stays collapsed
        _click_tab(dlg.content, get_string("totp_tab_codes"))
        edit_btns = [
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.IconButton) and c.tooltip == get_string("totp_edit_tooltip")
        ]
        assert len(edit_btns) == 2
        edit_btns[1].on_click(None)  # DefaultSvc (sorted alphabetically: CustomSvc, DefaultSvc)
        adv_panel = next(
            c for c in _walk_controls(dlg.content) if getattr(c, "key", None) == "totp_adv_panel"
        )
        assert adv_panel.visible is False

        # Editing non-default entry auto-expands
        _click_tab(dlg.content, get_string("totp_tab_codes"))
        edit_btns = [
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.IconButton) and c.tooltip == get_string("totp_edit_tooltip")
        ]
        edit_btns[0].on_click(None)  # CustomSvc
        adv_panel = next(
            c for c in _walk_controls(dlg.content) if getattr(c, "key", None) == "totp_adv_panel"
        )
        assert adv_panel.visible is True

        # Cancel edit collapses back to default
        cancel_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.OutlinedButton) and c.content == get_string("totp_cancel_edit_btn")
        )
        cancel_btn.on_click(None)
        adv_panel = next(
            c for c in _walk_controls(dlg.content) if getattr(c, "key", None) == "totp_adv_panel"
        )
        assert adv_panel.visible is False

        # Non-default period="0" uses localized digits label and reports 0s; clearing resets default
        adv_toggle = next(
            c for c in _walk_controls(dlg.content) if getattr(c, "key", None) == "totp_adv_toggle"
        )
        adv_panel = next(
            c for c in _walk_controls(dlg.content) if getattr(c, "key", None) == "totp_adv_panel"
        )
        period_in = next(
            c for c in _walk_controls(adv_panel) if isinstance(c, ft.TextField) and c.value == "30"
        )
        period_in.value = "0"
        period_in.on_change(None)
        summary_zero = [
            c.value for c in _walk_controls(adv_toggle) if isinstance(c, ft.Text) and c.value
        ]
        assert f"TOTP, {get_string('totp_digits_short', n=6)}, 0s" in summary_zero
        assert not any("6d" in s for s in summary_zero)

        period_in.value = ""
        period_in.on_change(None)
        summary_empty = [
            c.value for c in _walk_controls(adv_toggle) if isinstance(c, ft.Text) and c.value
        ]
        assert get_string("totp_adv_default_summary") in summary_empty
    finally:
        stop()


def test_flet_qr_and_backup_picker_use_with_data_and_handle_bytes_and_eperm(tmp_path, monkeypatch):
    from src.core.strings import get_string
    from src.ui.dialogs import totp_vault as tv_dlg

    uri = "otpauth://totp/MacQR:u@ex.com?secret=JBSWY3DPEHPK3PXP&issuer=MacQR"
    monkeypatch.setattr(tv_dlg, "decode_qr_image_bytes", lambda data: [uri])

    # Prepare an encrypted backup payload for backup import test
    src_vault = TotpVaultService(str(tmp_path / "src_bk.json"))
    src_vault.add_entry(secret="MFRGGZDFMZTWQ2LK", issuer="BackupSvc", account="bk@ex.com")
    bk_bytes = json.dumps(src_vault.export_encrypted_backup("backup-pass-123")).encode("utf-8")

    # 1. QR import reads f.bytes even when f.path is an unreadable macOS screenshot temp path
    unreadable = "/private/var/folders/69/fake/T/TemporaryItems/NSIRD_screencaptureui_x/s.png"
    picker = SimpleNamespace(
        pick_files=AsyncMock(return_value=[SimpleNamespace(path=unreadable, bytes=b"\x89PNGdata")])
    )
    vault = TotpVaultService(str(tmp_path / "vault.json"))
    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    shown: list[ft.AlertDialog] = []
    stop = open_totp_vault_dialog(
        _fake_page(shown),
        vault,
        pm,
        bl,
        file_picker=picker,  # type: ignore[arg-type]
    )
    try:
        dlg = shown[0]
        _click_tab(dlg.content, get_string("totp_tab_add"))
        qr_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.OutlinedButton) and c.content == get_string("totp_import_qr_btn")
        )
        asyncio.run(qr_btn.on_click(None))
        call_kwargs = picker.pick_files.call_args.kwargs
        assert call_kwargs["with_data"] is True
        assert call_kwargs["file_type"] == ft.FilePickerFileType.CUSTOM
        assert len(vault.list_entries()) == 1
        assert vault.list_entries()[0]["issuer"] == "MacQR"

        # 2. Oversized f.bytes (> 10 MB) is rejected cleanly
        picker.pick_files.return_value = [
            SimpleNamespace(path=None, bytes=b"\x89PNG" + b"\x00" * (MAX_QR_IMAGE_BYTES + 1))
        ]
        _click_tab(dlg.content, get_string("totp_tab_add"))
        qr_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.OutlinedButton) and c.content == get_string("totp_import_qr_btn")
        )
        asyncio.run(qr_btn.on_click(None))
        texts = [
            c.value
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Text) and c.visible and c.value
        ]
        assert any("10 MB" in t for t in texts)

        # 3. Fallback PermissionError (when f.bytes is None) shows friendly guidance
        eperm_file = tmp_path / "blocked.png"
        eperm_file.write_bytes(b"\x89PNG")
        orig_open = open

        def _deny_open(path, *args, **kwargs):
            if str(path) == str(eperm_file):
                raise PermissionError(1, "Operation not permitted", str(path))
            return orig_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", _deny_open)
        picker.pick_files.return_value = [SimpleNamespace(path=str(eperm_file), bytes=None)]
        asyncio.run(qr_btn.on_click(None))
        texts = [
            c.value
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Text) and c.visible and c.value
        ]
        assert any(get_string("totp_qr_permission_err") in t for t in texts)

        # 4. Backup import uses with_data=True and reads f.bytes with f.path=None
        monkeypatch.setattr("builtins.open", orig_open)
        picker.pick_files.reset_mock()
        picker.pick_files.return_value = [SimpleNamespace(path=None, bytes=bk_bytes)]
        _click_tab(dlg.content, get_string("totp_tab_security"))
        pw_fields = [
            c for c in _walk_controls(dlg.content) if isinstance(c, ft.TextField) and c.password
        ]
        pw_fields[-1].value = "backup-pass-123"
        imp_bk_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.OutlinedButton)
            and c.content == get_string("totp_backup_import_btn")
        )
        asyncio.run(imp_bk_btn.on_click(None))
        bk_kwargs = picker.pick_files.call_args.kwargs
        assert bk_kwargs["with_data"] is True
        assert bk_kwargs["file_type"] == ft.FilePickerFileType.CUSTOM
        assert {e["issuer"] for e in vault.list_entries()} == {"MacQR", "BackupSvc"}
    finally:
        stop()


def _resolve_headless_chromium() -> str | None:
    import glob
    import os
    from pathlib import Path

    explicit = os.getenv("FOXPROFILE_CHROME_EXECUTABLE")
    if explicit and os.path.exists(explicit):
        return explicit

    cache_roots = [
        Path.home() / "Library" / "Caches" / "ms-playwright",
        Path.home() / ".cache" / "ms-playwright",
    ]
    local_app_data = os.getenv("LOCALAPPDATA")
    if local_app_data:
        cache_roots.append(Path(local_app_data) / "ms-playwright")

    candidates: list[str] = []
    for root in cache_roots:
        if not root.exists():
            continue
        for pat in (
            "chromium_headless_shell-*/**/chrome-headless-shell",
            "chromium_headless_shell-*/**/chrome-headless-shell.exe",
        ):
            candidates.extend(glob.glob(str(root / pat), recursive=True))
    candidates.sort(reverse=True)
    return next((p for p in candidates if os.path.isfile(p)), None)


def test_codex_r5_p1_4_fill_otp_dom_external_form_deep_divs_and_controls():
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        pytest.skip("playwright is not installed")

    def _wrap_divs(inner: str, count: int) -> str:
        return ("<div>" * count) + inner + ("</div>" * count)

    split_6 = "".join('<input maxlength="1">' for _ in range(6))
    ext_split_6 = "".join('<input form="f" maxlength="1">' for _ in range(6))
    ext_f1_split_6 = "".join('<input form="f1" maxlength="1">' for _ in range(6))

    fixtures = [
        # --- External form="f" + wrapper div (split 6-box, aria-label="Postal code") ---
        (
            "ext_form_postal_split_unfocused_nosubmit",
            f'<form id="f"></form><fieldset form="f" aria-label="Postal code"><div>{ext_split_6}</div></fieldset>',
            "135790",
            False,
            None,
            True,
            None,
            [""] * 6,
            0,
            0,
        ),
        (
            "ext_form_postal_split_unfocused_submit",
            f'<form id="f"></form><fieldset form="f" aria-label="Postal code"><div>{ext_split_6}</div></fieldset>',
            "135790",
            True,
            None,
            True,
            None,
            [""] * 6,
            0,
            0,
        ),
        (
            "ext_form_postal_split_focused_submit",
            f'<form id="f"></form><fieldset form="f" aria-label="Postal code"><div>{ext_split_6}</div></fieldset>',
            "135790",
            True,
            "input",
            True,
            None,
            [""] * 6,
            0,
            0,
        ),
        # --- External form="f" + wrapper div (aria-labelledby="p", focused box 0) ---
        (
            "ext_form_postal_labelledby_focused_submit",
            f'<form id="f"></form><span id="p">Postal code</span><fieldset form="f" aria-labelledby="p"><div>{ext_split_6}</div></fieldset>',
            "135790",
            True,
            "input",
            True,
            None,
            [""] * 6,
            0,
            0,
        ),
        # --- External form="f" + wrapper div (single numeric maxlength="6") ---
        (
            "ext_form_postal_single_numeric_submit",
            '<form id="f"></form><fieldset form="f" aria-label="Postal code"><div><input form="f" inputmode="numeric" maxlength="6"></div></fieldset>',
            "135790",
            True,
            None,
            True,
            None,
            [""],
            0,
            0,
        ),
        # --- Deep nesting inside <form>: 5, 6, 10 nested divs ---
        *[
            (
                f"deep_{depth}divs_postal_{label}",
                f'<form id="f"><fieldset aria-label="Postal code">{_wrap_divs(split_6, depth)}</fieldset></form>',
                "135790",
                submit,
                focus,
                True,
                None,
                [""] * 6,
                0,
                0,
            )
            for depth in (5, 6, 10)
            for label, submit, focus in (
                ("unfocused_nosubmit", False, None),
                ("unfocused_submit", True, None),
                ("focused_submit", True, "input"),
            )
        ],
        # --- Inner <div id="postalCode"> under outer Verification code legend ---
        (
            "inner_div_id_postalCode_unfocused",
            f'<form id="f"><fieldset><legend>Verification code</legend><div id="postalCode">{split_6}</div></fieldset></form>',
            "135790",
            True,
            None,
            True,
            None,
            [""] * 6,
            0,
            0,
        ),
        (
            "inner_div_id_postalCode_focused",
            f'<form id="f"><fieldset><legend>Verification code</legend><div id="postalCode">{split_6}</div></fieldset></form>',
            "135790",
            True,
            "input",
            True,
            None,
            [""] * 6,
            0,
            0,
        ),
        # --- Positive controls & cross-form isolation ---
        (
            "ext_form_otp_split_positive",
            f'<form id="f"></form><fieldset form="f" aria-label="Verification code"><div>{ext_split_6}</div></fieldset>',
            "135790",
            True,
            None,
            False,
            "split_group_heuristic",
            list("135790"),
            None,
            1,
        ),
        (
            "cross_form_ext_3_plus_3",
            '<form id="f1"></form><form id="f2"></form><div>'
            + "".join('<input form="f1" maxlength="1">' for _ in range(3))
            + "".join('<input form="f2" maxlength="1">' for _ in range(3))
            + "</div>",
            "135790",
            True,
            None,
            True,
            None,
            [""] * 6,
            0,
            0,
        ),
        (
            "ext_postal_vs_other_form_otp_label",
            '<form id="f1"></form>'
            f'<fieldset form="f1" aria-label="Postal code"><div>{ext_f1_split_6}</div></fieldset>'
            '<form id="f2"><label>Verification code<input inputmode="numeric" maxlength="6"></label></form>',
            "135790",
            True,
            None,
            False,
            "heuristic",
            [""] * 6 + ["135790"],
            None,
            1,
        ),
        (
            "nested_login_outer_otp_inner",
            f'<form id="f"><fieldset><legend>Account Login</legend><fieldset><legend>Verification code</legend><div>{split_6}</div></fieldset></fieldset></form>',
            "135790",
            True,
            None,
            False,
            "split_group_heuristic",
            list("135790"),
            None,
            1,
        ),
        # --- Prior §12.1 controls ---
        (
            "single_camel_postalCode_numeric",
            '<form id="f"><input name="postalCode" inputmode="numeric" maxlength="6"></form>',
            "135790",
            True,
            None,
            True,
            None,
            [""],
            0,
            0,
        ),
        (
            "nested_verification_outer_postal_inner",
            f'<form id="f"><fieldset><legend>Verification code</legend><fieldset><legend>Postal code</legend><div>{split_6}</div></fieldset></fieldset></form>',
            "135790",
            True,
            None,
            True,
            None,
            [""] * 6,
            0,
            0,
        ),
        (
            "role_group_aria_labelledby_postal",
            f'<span id="pl">Postal code</span><div role="group" aria-labelledby="pl"><div>{split_6}</div></div>',
            "135790",
            True,
            None,
            True,
            None,
            [""] * 6,
            0,
            0,
        ),
        (
            "unlabeled_split_plus_unlabeled_numeric",
            f'<form id="f1"><div>{split_6}</div></form><form id="f2"><input inputmode="numeric" maxlength="6"></form>',
            "135790",
            True,
            None,
            True,
            None,
            [""] * 7,
            0,
            0,
        ),
        # --- R6 §16.1(1): div#postalCode with extra neutral wrapper div ---
        *[
            (
                f"div_id_postalCode_wrapped_{label}",
                f'<form id="f"><div id="postalCode"><div>{split_6}</div></div></form>',
                "135790",
                submit,
                focus,
                True,
                None,
                [""] * 6,
                0,
                0,
            )
            for label, submit, focus in (
                ("unfocused_nosubmit", False, None),
                ("unfocused_submit", True, None),
                ("focused_nosubmit", False, "input"),
                ("focused_submit", True, "input"),
            )
        ],
        *[
            (
                f"legend_otp_div_id_postalCode_wrapped_{label}",
                f'<form id="f"><fieldset><legend>Verification code</legend><div id="postalCode"><div>{split_6}</div></div></fieldset></form>',
                "135790",
                submit,
                focus,
                True,
                None,
                [""] * 6,
                0,
                0,
            )
            for label, submit, focus in (
                ("unfocused_nosubmit", False, None),
                ("unfocused_submit", True, None),
                ("focused_nosubmit", False, "input"),
                ("focused_submit", True, "input"),
            )
        ],
        *[
            (
                f"div_id_postalCode_wrapped_numeric_{label}",
                '<form id="f"><div id="postalCode"><div><input inputmode="numeric" maxlength="6"></div></div></form>',
                "135790",
                True,
                focus,
                True,
                None,
                [""],
                0,
                0,
            )
            for label, focus in (
                ("unfocused_submit", None),
                ("focused_submit", "input"),
            )
        ],
        # --- R6 §16.1(2): explicit form="f" fieldset nested inside <form id="other"> ---
        *[
            (
                f"foreign_form_wrapped_postal_fieldset_{label}",
                f'<form id="f"></form><form id="other"><fieldset form="f" aria-label="Postal code"><div>{ext_split_6}</div></fieldset></form>',
                "135790",
                submit,
                focus,
                True,
                None,
                [""] * 6,
                0,
                0,
            )
            for label, submit, focus in (
                ("unfocused_nosubmit", False, None),
                ("unfocused_submit", True, None),
                ("focused_nosubmit", False, "input"),
                ("focused_submit", True, "input"),
            )
        ],
        *[
            (
                f"foreign_form_wrapped_unlabeled_fieldset_{label}",
                f'<form id="f"></form><form id="other"><fieldset form="f"><div>{ext_split_6}</div></fieldset></form>',
                "135790",
                True,
                focus,
                True,
                None,
                [""] * 6,
                0,
                0,
            )
            for label, focus in (
                ("unfocused_submit", None),
                ("focused_submit", "input"),
            )
        ],
        (
            "foreign_form_postal_vs_other_otp_label",
            f'<form id="f"></form><form id="other"><fieldset form="f" aria-label="Postal code"><div>{ext_split_6}</div></fieldset><label>Verification code<input inputmode="numeric" maxlength="6"></label></form>',
            "135790",
            True,
            None,
            False,
            "heuristic",
            [""] * 6 + ["135790"],
            None,
            1,
        ),
        (
            "nested_login_div_otp_wrapper_positive",
            f'<form id="f"><fieldset><legend>Account Login</legend><div id="otp-wrapper"><div>{split_6}</div></div></fieldset></form>',
            "135790",
            True,
            None,
            False,
            "split_group_heuristic",
            list("135790"),
            None,
            1,
        ),
        # --- Gatekeeper R7 hardening: ancestor id vs password, foreign fieldset leak, login wrapper ---
        *[
            (
                f"div_mfa_step_password_{label}",
                '<form id="f"><div id="mfa-step"><input type="password"></div></form>',
                "135790",
                True,
                focus,
                True,
                None,
                [""],
                0,
                0,
            )
            for label, focus in (("unfocused", None), ("focused", "input"))
        ],
        (
            "fieldset_mfa_settings_password",
            '<form id="f"><fieldset id="mfa-settings"><input type="password"></fieldset></form>',
            "135790",
            True,
            None,
            True,
            None,
            [""],
            0,
            0,
        ),
        *[
            (
                f"foreign_fieldset_inner_div_otp_leak_{label}",
                '<form id="f"></form><form id="other"><fieldset form="f"><div aria-label="Verification code"><input form="other" inputmode="numeric" maxlength="6"></div></fieldset></form>',
                "135790",
                True,
                focus,
                True,
                None,
                [""],
                0,
                0,
            )
            for label, focus in (("unfocused", None), ("focused", "input"))
        ],
        *[
            (
                f"login_modal_unlabeled_split_positive_{label}",
                f'<div id="login-modal"><div>{split_6}</div></div>',
                "135790",
                True,
                focus,
                False,
                strategy,
                list("135790"),
                None,
                1,
            )
            for label, focus, strategy in (
                ("unfocused", None, "split_group"),
                ("focused", "input", "focused_split"),
            )
        ],
        (
            "login_step_numeric_positive",
            '<form id="f"><div id="login-step"><input inputmode="numeric" maxlength="6"></div></form>',
            "135790",
            True,
            None,
            False,
            "numeric",
            ["135790"],
            None,
            1,
        ),
        (
            "maxlength_leading_zero_postal_rejected",
            '<form id="f"><fieldset aria-label="Postal code"><div>'
            + "".join('<input maxlength="01">' for _ in range(6))
            + "</div></fieldset></form>",
            "135790",
            True,
            "input",
            True,
            None,
            [""] * 6,
            0,
            0,
        ),
    ]

    async def _run() -> None:
        exe = _resolve_headless_chromium()
        launch_kwargs: dict[str, object] = {"headless": True}
        if exe:
            launch_kwargs["executable_path"] = exe
        async with async_playwright() as pw:
            try:
                browser = await pw.chromium.launch(**launch_kwargs)
            except Exception as exc:  # pragma: no cover
                pytest.skip(f"headless Chromium unavailable: {exc}")
            try:
                for (
                    name,
                    body_html,
                    code,
                    submit,
                    focus,
                    expect_raise,
                    expect_strategy,
                    expect_vals,
                    expect_inputs,
                    expect_enters,
                ) in fixtures:
                    ctx = await browser.new_context()
                    page = await ctx.new_page()
                    html = (
                        f"<!doctype html><html><body>{body_html}"
                        "<script>"
                        "window.__inputs = 0; window.__enters = 0;"
                        'document.addEventListener("input", () => { window.__inputs += 1; }, true);'
                        'document.addEventListener("keydown", (e) => {'
                        '  if (e.key === "Enter") { window.__enters += 1; e.preventDefault(); }'
                        "}, true);"
                        'document.addEventListener("submit", (e) => e.preventDefault(), true);'
                        "</script></body></html>"
                    )
                    await page.set_content(html)
                    if focus:
                        await page.locator(focus).first.focus()
                    ctrl = PageController(ctx)
                    raised = False
                    strategy = None
                    try:
                        res = await ctrl.fill_otp(code, submit=submit)
                        strategy = res["strategy"]
                    except ControlError:
                        raised = True
                    vals = await page.evaluate(
                        "() => Array.from(document.querySelectorAll('input')).map(i => i.value)"
                    )
                    inputs = await page.evaluate("() => window.__inputs")
                    enters = await page.evaluate("() => window.__enters")
                    markers = await page.evaluate(
                        "() => document.querySelectorAll('[data-ronc-otp-target],[data-ronc-otp-idx]').length"
                    )
                    await ctx.close()
                    assert raised == expect_raise, f"{name}: raised={raised}"
                    assert vals == expect_vals, f"{name}: vals={vals}"
                    assert enters == expect_enters, f"{name}: enters={enters}"
                    assert markers == 0, f"{name}: markers={markers}"
                    if expect_inputs is not None:
                        assert inputs == expect_inputs, f"{name}: inputs={inputs}"
                    if not expect_raise:
                        assert strategy == expect_strategy, f"{name}: strategy={strategy}"
            finally:
                await browser.close()

    asyncio.run(_run())


def test_codex_r11_2_flet_backup_picker_accepts_exported_10_6mb_and_keeps_10mb_qr_cap(tmp_path):
    """R11 #2 P2: Flet backup picker allows TOTP_BACKUP_MAX_WIRE_BYTES (12 MiB) while QR keeps 10 MiB."""
    from src.core.strings import get_string
    from src.services.totp.vault import TotpEntry
    from src.services.vault.crypto import TOTP_BACKUP_MAX_WIRE_BYTES

    src_path = tmp_path / "r11_src_3500.json"
    src_vault = TotpVaultService(str(src_path))
    now = time.time()
    note = "é" * 1000
    with src_vault._lock:
        for i in range(3500):
            eid = f"e{i:04d}"
            src_vault._entries[eid] = TotpEntry(
                id=eid,
                issuer=f"Svc{i:04d}",
                account=f"u{i:04d}@example.test",
                secret="JBSWY3DPEHPK3PXP",
                notes=note,
                created_at=now,
                updated_at=now,
            )
        src_vault._save_locked(enforce_capacity=True)

    exported_file = tmp_path / "exported_3500.ronc2fa.json"
    save_calls: list[bytes] = []

    async def _save_file(**kwargs):
        data = kwargs["src_bytes"]
        save_calls.append(data)
        exported_file.write_bytes(data)
        return str(exported_file)

    picker = SimpleNamespace(
        save_file=_save_file,
        pick_files=AsyncMock(return_value=[]),
    )
    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    shown: list[ft.AlertDialog] = []
    stop_src = open_totp_vault_dialog(
        _fake_page(shown),
        src_vault,
        pm,
        bl,
        file_picker=picker,  # type: ignore[arg-type]
    )
    try:
        dlg = shown[0]
        _click_tab(dlg.content, get_string("totp_tab_security"))
        # Find the backup password field (last password TextField on the Security tab).
        pw_fields = [
            c for c in _walk_controls(dlg.content) if isinstance(c, ft.TextField) and c.password
        ]
        bk_pw = pw_fields[-1]
        bk_pw.value = "BigBackup!123"
        export_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Button) and c.content == get_string("totp_backup_export_btn")
        )
        asyncio.run(export_btn.on_click(None))
    finally:
        stop_src()

    assert len(save_calls) == 1
    raw_bytes = exported_file.read_bytes()
    assert MAX_QR_IMAGE_BYTES < len(raw_bytes) <= TOTP_BACKUP_MAX_WIRE_BYTES

    # Restore via Flet picker in BOTH bytes and path modes on empty targets.
    for mode in ("bytes", "path"):
        dst_path = tmp_path / f"r11_dst_{mode}.json"
        dst_vault = TotpVaultService(str(dst_path))
        picked = (
            SimpleNamespace(path=None, bytes=raw_bytes)
            if mode == "bytes"
            else SimpleNamespace(path=str(exported_file), bytes=None)
        )
        imp_picker = SimpleNamespace(pick_files=AsyncMock(return_value=[picked]))
        shown_dst: list[ft.AlertDialog] = []
        stop_dst = open_totp_vault_dialog(
            _fake_page(shown_dst),
            dst_vault,
            pm,
            bl,
            file_picker=imp_picker,  # type: ignore[arg-type]
        )
        try:
            dlg = shown_dst[0]
            _click_tab(dlg.content, get_string("totp_tab_security"))
            pw_fields = [
                c for c in _walk_controls(dlg.content) if isinstance(c, ft.TextField) and c.password
            ]
            pw_fields[-1].value = "BigBackup!123"
            imp_btn = next(
                c
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.OutlinedButton)
                and c.content == get_string("totp_backup_import_btn")
            )
            asyncio.run(imp_btn.on_click(None))
        finally:
            stop_dst()
        reopened = TotpVaultService(str(dst_path))
        assert len(reopened._entries) == 3500, mode

    # Oversized backup (> 12 MiB) rejected with "12 MB" in BOTH modes; zero entries added.
    over_bk_file = tmp_path / "over_12mb.ronc2fa.json"
    over_bk_bytes = b"{" + b" " * TOTP_BACKUP_MAX_WIRE_BYTES
    over_bk_file.write_bytes(over_bk_bytes)
    for mode in ("bytes", "path"):
        empty_vault = TotpVaultService(str(tmp_path / f"r11_over_bk_{mode}.json"))
        picked = (
            SimpleNamespace(path=None, bytes=over_bk_bytes)
            if mode == "bytes"
            else SimpleNamespace(path=str(over_bk_file), bytes=None)
        )
        imp_picker = SimpleNamespace(pick_files=AsyncMock(return_value=[picked]))
        shown_over: list[ft.AlertDialog] = []
        stop_over = open_totp_vault_dialog(
            _fake_page(shown_over),
            empty_vault,
            pm,
            bl,
            file_picker=imp_picker,  # type: ignore[arg-type]
        )
        try:
            dlg = shown_over[0]
            _click_tab(dlg.content, get_string("totp_tab_security"))
            pw_fields = [
                c for c in _walk_controls(dlg.content) if isinstance(c, ft.TextField) and c.password
            ]
            pw_fields[-1].value = "BigBackup!123"
            imp_btn = next(
                c
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.OutlinedButton)
                and c.content == get_string("totp_backup_import_btn")
            )
            asyncio.run(imp_btn.on_click(None))
            texts = [
                c.value
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.Text) and c.visible and c.value
            ]
            assert any("12 MB" in t for t in texts), (mode, texts)
            assert empty_vault.list_entries() == []
        finally:
            stop_over()

    # QR picker stays capped at 10 MiB in BOTH modes.
    over_qr_file = tmp_path / "over_10mb.png"
    over_qr_bytes = b"\x89PNG" + b"\x00" * MAX_QR_IMAGE_BYTES
    over_qr_file.write_bytes(over_qr_bytes)
    for mode in ("bytes", "path"):
        qr_vault = TotpVaultService(str(tmp_path / f"r11_over_qr_{mode}.json"))
        picked = (
            SimpleNamespace(path=None, bytes=over_qr_bytes)
            if mode == "bytes"
            else SimpleNamespace(path=str(over_qr_file), bytes=None)
        )
        qr_picker = SimpleNamespace(pick_files=AsyncMock(return_value=[picked]))
        shown_qr: list[ft.AlertDialog] = []
        stop_qr = open_totp_vault_dialog(
            _fake_page(shown_qr),
            qr_vault,
            pm,
            bl,
            file_picker=qr_picker,  # type: ignore[arg-type]
        )
        try:
            dlg = shown_qr[0]
            _click_tab(dlg.content, get_string("totp_tab_add"))
            qr_btn = next(
                c
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.OutlinedButton)
                and c.content == get_string("totp_import_qr_btn")
            )
            asyncio.run(qr_btn.on_click(None))
            texts = [
                c.value
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.Text) and c.visible and c.value
            ]
            assert any("10 MB" in t for t in texts), (mode, texts)
        finally:
            stop_qr()


def test_codex_r11_3_flet_delete_paired_refusal_and_stale_confirmation(tmp_path, monkeypatch):
    """R11 #3 P2: Flet delete shows localized refusal on 2FA-only unlock and distinguishes False (already removed) from True."""
    import src.api.app as app_mod
    import src.api.auth as auth_mod
    import src.core.config as cfg
    from src.core.strings import get_string

    sf = tmp_path / "secrets_vault.json"
    tf = tmp_path / "totp_vault.json"
    monkeypatch.setattr(cfg, "SECRETS_VAULT_FILE", str(sf))
    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(tf))
    monkeypatch.setattr(cfg, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(auth_mod, "API_TOKEN", "")
    monkeypatch.setattr(app_mod, "API_TOKEN", "")

    container = Container()
    cli = TestClient(
        create_app(container),
        client=("127.0.0.1", 50000),
        base_url="http://127.0.0.1:8000",
    )
    master_pw = "PairedVault!1"
    tok = cli.post("/api/v1/vault/setup", json={"master_password": master_pw}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    e_demo = cli.post(
        "/api/v1/totp/entries",
        headers=hdr,
        json={"secret": "JBSWY3DPEHPK3PXP", "issuer": "Demo", "account": "demo@example.test"},
    ).json()
    e_first = cli.post(
        "/api/v1/totp/entries",
        headers=hdr,
        json={"secret": "MFRGGZDFMZTWQ2LK", "issuer": "First", "account": "first@example.test"},
    ).json()
    cli.post("/api/v1/vault/lock", headers=hdr)

    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    refresh_fn = Mock()
    shown: list[ft.AlertDialog] = []
    stop = open_totp_vault_dialog(
        _fake_page(shown),
        container.totp_vault,
        pm,
        bl,
        refresh_fn=refresh_fn,
    )
    try:
        dlg = shown[0]
        # 1) Unlock from 2FA dialog ONLY (Secrets remains locked).
        pw_field = next(
            c for c in _walk_controls(dlg.content) if isinstance(c, ft.TextField) and c.password
        )
        pw_field.value = master_pw
        unlock_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Button) and c.content == get_string("totp_unlock_btn")
        )
        unlock_btn.on_click(None)
        refresh_fn.reset_mock()

        def _visible_texts():
            return [
                c.value
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.Text) and c.visible and c.value
            ]

        def _delete_btn_for(issuer: str, *, confirm: bool = False):
            target = (
                get_string(
                    "totp_delete_confirm", issuer=issuer, account=f"{issuer.lower()}@example.test"
                )
                if confirm
                else get_string("totp_delete_tooltip")
            )
            btns = [
                c
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.IconButton) and c.tooltip == target
            ]
            if confirm:
                return btns[0]
            # Locate the row containing issuer text.
            for ctrl in _walk_controls(dlg.content):
                if isinstance(ctrl, ft.Container) and isinstance(ctrl.content, ft.Row):
                    row_texts = [
                        t.value for t in _walk_controls(ctrl) if isinstance(t, ft.Text) and t.value
                    ]
                    if issuer in row_texts:
                        row_del = [
                            b
                            for b in _walk_controls(ctrl)
                            if isinstance(b, ft.IconButton) and b.tooltip == target
                        ]
                        if row_del:
                            return row_del[0]
            raise AssertionError(f"Delete button not found for {issuer}")

        sf_before = sf.read_bytes()
        tf_before = tf.read_bytes()
        _delete_btn_for("Demo").on_click(None)
        _delete_btn_for("Demo", confirm=True).on_click(None)
        assert sf.read_bytes() == sf_before
        assert tf.read_bytes() == tf_before
        assert refresh_fn.call_count == 0
        texts = _visible_texts()
        assert get_string("totp_delete_unlock_full_vault") in texts, texts

        # 2) Full unlock -> two clicks delete "First" cleanly and notify app.
        tok = cli.post("/api/v1/vault/unlock", json={"password": master_pw}).json()["session_token"]
        hdr = {"X-Vault-Session": tok}
        _delete_btn_for("First").on_click(None)
        _delete_btn_for("First", confirm=True).on_click(None)
        assert container.totp_vault.get_entry(e_first["id"]) is None
        assert refresh_fn.call_count == 1
        assert get_string("totp_deleted_toast", issuer="First") in _visible_texts()

        # 3) Stale confirmation: arm delete on "Demo", remove via REST, then confirm in Flet.
        _delete_btn_for("Demo").on_click(None)
        confirm_demo_btn = _delete_btn_for("Demo", confirm=True)
        assert cli.delete(f"/api/v1/totp/entries/{e_demo['id']}", headers=hdr).status_code == 200
        calls_before = refresh_fn.call_count
        confirm_demo_btn.on_click(None)
        assert refresh_fn.call_count == calls_before
        texts_after = _visible_texts()
        assert get_string("totp_already_deleted_toast", issuer="Demo") in texts_after, texts_after
        assert get_string("totp_deleted_toast", issuer="Demo") not in texts_after
        assert container.totp_vault.get_entry(e_demo["id"]) is None
    finally:
        stop()


def test_codex_r12_1_flet_delete_stale_version_edit_and_aba_relink(tmp_path, monkeypatch):
    """R12 #1 P1: Flet delete binds confirmation to row version checked inside the delete tx."""
    import src.api.app as app_mod
    import src.api.auth as auth_mod
    import src.core.config as cfg
    from src.core.strings import get_string

    sf = tmp_path / "secrets_vault.json"
    tf = tmp_path / "totp_vault.json"
    monkeypatch.setattr(cfg, "SECRETS_VAULT_FILE", str(sf))
    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(tf))
    monkeypatch.setattr(cfg, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(auth_mod, "API_TOKEN", "")
    monkeypatch.setattr(app_mod, "API_TOKEN", "")

    container = Container()
    cli = TestClient(
        create_app(container),
        client=("127.0.0.1", 50000),
        base_url="http://127.0.0.1:8000",
    )
    master_pw = "PairedVault!1"
    tok = cli.post("/api/v1/vault/setup", json={"master_password": master_pw}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    # Seed Archive and back it up preserving its ID.
    arch = cli.post(
        "/api/v1/totp/entries",
        headers=hdr,
        json={"secret": "JBSWY3DPEHPK3PXP", "issuer": "Archive", "account": "arch@example.test"},
    ).json()
    arch_bk = cli.post(
        "/api/v1/totp/backup/export",
        headers=hdr,
        json={"passphrase": "ArchiveBk!1"},
    ).json()["backup"]
    # Rename Archive -> Draft via REST before Flet opens.
    assert (
        cli.patch(
            f"/api/v1/totp/entries/{arch['id']}",
            headers=hdr,
            json={"issuer": "Draft"},
        ).status_code
        == 200
    )

    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    refresh_fn = Mock()
    shown: list[ft.AlertDialog] = []
    captured_ticks: list = []
    fake_page = Mock(spec=ft.Page)
    fake_page.width = 1280
    fake_page.height = 800
    fake_page.services = []
    fake_page.on_keyboard_event = None
    fake_page.on_resize = None
    fake_page.show_dialog = lambda dlg: shown.append(dlg)
    fake_page.pop_dialog = lambda: shown.pop() if shown else None
    fake_page.update = lambda: None
    fake_page.run_task = lambda coro_fn, *args, **kwargs: (captured_ticks.append(coro_fn), None)[1]

    stop = open_totp_vault_dialog(
        fake_page,
        container.totp_vault,
        pm,
        bl,
        refresh_fn=refresh_fn,
    )
    try:
        dlg = shown[0]

        def _visible_texts():
            return [
                c.value
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.Text) and c.visible and c.value
            ]

        def _del_btn(issuer: str, account: str, *, confirm: bool = False):
            target = (
                get_string("totp_delete_confirm", issuer=issuer, account=account)
                if confirm
                else get_string("totp_delete_tooltip")
            )
            if confirm:
                return next(
                    c
                    for c in _walk_controls(dlg.content)
                    if isinstance(c, ft.IconButton) and c.tooltip == target
                )
            for ctrl in _walk_controls(dlg.content):
                if isinstance(ctrl, ft.Container) and isinstance(ctrl.content, ft.Row):
                    row_texts = [
                        t.value for t in _walk_controls(ctrl) if isinstance(t, ft.Text) and t.value
                    ]
                    if issuer in row_texts:
                        btn = next(
                            (
                                b
                                for b in _walk_controls(ctrl)
                                if isinstance(b, ft.IconButton) and b.tooltip == target
                            ),
                            None,
                        )
                        if btn is not None:
                            return btn
            raise AssertionError(f"Delete button not found for {issuer}")

        # Subcase A: ABA (delete Draft -> restore Archive at same ID -> link login) between clicks.
        _del_btn("Draft", "arch@example.test").on_click(None)
        stale_draft_confirm = _del_btn("Draft", "arch@example.test", confirm=True)
        assert cli.delete(f"/api/v1/totp/entries/{arch['id']}", headers=hdr).status_code == 200
        r_rest = cli.post(
            "/api/v1/totp/backup/import",
            headers=hdr,
            json={"backup": arch_bk, "passphrase": "ArchiveBk!1"},
        )
        assert r_rest.status_code == 200 and r_rest.json()["imported"] == 1
        assert container.totp_vault.get_entry(arch["id"]).issuer == "Archive"
        vault_id = cli.get("/api/v1/vault/vaults", headers=hdr).json()["vaults"][0]["id"]
        login = cli.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={
                "vault_id": vault_id,
                "type": "login",
                "title": "ArchiveLogin",
                "username": "arch@example.test",
                "password": "pw",
                "totp_entry_id": arch["id"],
            },
        )
        assert login.status_code == 201
        login_id = login.json()["id"]

        sf_before = sf.read_bytes()
        tf_before = tf.read_bytes()
        refresh_fn.reset_mock()
        stale_draft_confirm.on_click(None)
        assert sf.read_bytes() == sf_before
        assert tf.read_bytes() == tf_before
        assert container.totp_vault.get_entry(arch["id"]).issuer == "Archive"
        assert (
            cli.get(f"/api/v1/vault/items/{login_id}", headers=hdr).json()["totp_entry_id"]
            == arch["id"]
        )
        assert refresh_fn.call_count == 0
        texts = _visible_texts()
        assert get_string("totp_delete_changed_toast", issuer="Draft") in texts, texts
        assert get_string("totp_deleted_toast", issuer="Draft") not in texts
        # Confirmation cleared & list refreshed to Archive (un-armed).
        assert not any(
            isinstance(c, ft.IconButton)
            and c.tooltip
            == get_string("totp_delete_confirm", issuer="Archive", account="arch@example.test")
            for c in _walk_controls(dlg.content)
        )
        # Fresh two-click delete on Archive now succeeds and unlinks the login.
        _del_btn("Archive", "arch@example.test").on_click(None)
        _del_btn("Archive", "arch@example.test", confirm=True).on_click(None)
        assert container.totp_vault.get_entry(arch["id"]) is None
        assert (
            cli.get(f"/api/v1/vault/items/{login_id}", headers=hdr).json()["totp_entry_id"] is None
        )
        assert refresh_fn.call_count == 1
        assert get_string("totp_deleted_toast", issuer="Archive") in _visible_texts()

        # Subcase B: Edit-in-place (Archive2 -> Active) between clicks.
        arch2 = cli.post(
            "/api/v1/totp/entries",
            headers=hdr,
            json={
                "secret": "MFRGGZDFMZTWQ2LK",
                "issuer": "Archive2",
                "account": "arch2@example.test",
            },
        ).json()
        _click_tab(dlg.content, get_string("totp_tab_security"))
        _click_tab(dlg.content, get_string("totp_tab_codes"))
        _del_btn("Archive2", "arch2@example.test").on_click(None)
        stale_arch2_confirm = _del_btn("Archive2", "arch2@example.test", confirm=True)
        assert (
            cli.patch(
                f"/api/v1/totp/entries/{arch2['id']}",
                headers=hdr,
                json={"issuer": "Active"},
            ).status_code
            == 200
        )
        sf_b2 = sf.read_bytes()
        tf_b2 = tf.read_bytes()
        calls_b2 = refresh_fn.call_count
        stale_arch2_confirm.on_click(None)
        assert sf.read_bytes() == sf_b2 and tf.read_bytes() == tf_b2
        assert container.totp_vault.get_entry(arch2["id"]).issuer == "Active"
        assert refresh_fn.call_count == calls_b2
        texts_b2 = _visible_texts()
        assert get_string("totp_delete_changed_toast", issuer="Archive2") in texts_b2, texts_b2
        assert get_string("totp_deleted_toast", issuer="Archive2") not in texts_b2
        # Fresh two-click delete succeeds.
        _del_btn("Active", "arch2@example.test").on_click(None)
        _del_btn("Active", "arch2@example.test", confirm=True).on_click(None)
        assert container.totp_vault.get_entry(arch2["id"]) is None
        assert refresh_fn.call_count == calls_b2 + 1

        # Subcase C: Already-absent control preserved.
        temp = cli.post(
            "/api/v1/totp/entries",
            headers=hdr,
            json={"secret": "KRSXG5CTMVRXEZLU", "issuer": "Temp", "account": "temp@example.test"},
        ).json()
        _click_tab(dlg.content, get_string("totp_tab_security"))
        _click_tab(dlg.content, get_string("totp_tab_codes"))
        _del_btn("Temp", "temp@example.test").on_click(None)
        stale_temp_confirm = _del_btn("Temp", "temp@example.test", confirm=True)
        assert cli.delete(f"/api/v1/totp/entries/{temp['id']}", headers=hdr).status_code == 200
        calls_c = refresh_fn.call_count
        stale_temp_confirm.on_click(None)
        assert refresh_fn.call_count == calls_c
        assert get_string("totp_already_deleted_toast", issuer="Temp") in _visible_texts()

        # Subcase D: _tick_loop rebuilds stale row and clears armed confirmation on version change.
        tick_row = cli.post(
            "/api/v1/totp/entries",
            headers=hdr,
            json={
                "secret": "GEZDGNBVGY3TQOJQ",
                "issuer": "TickOld",
                "account": "tick@example.test",
            },
        ).json()
        _click_tab(dlg.content, get_string("totp_tab_security"))
        _click_tab(dlg.content, get_string("totp_tab_codes"))
        _del_btn("TickOld", "tick@example.test").on_click(None)
        assert (
            cli.patch(
                f"/api/v1/totp/entries/{tick_row['id']}",
                headers=hdr,
                json={"issuer": "TickNew"},
            ).status_code
            == 200
        )
        assert len(captured_ticks) == 1
        ticks = {"n": 0}

        async def _one_tick(_sec):
            ticks["n"] += 1
            if ticks["n"] > 1:
                raise asyncio.CancelledError

        monkeypatch.setattr("src.ui.dialogs.totp_vault.asyncio.sleep", _one_tick)
        asyncio.run(captured_ticks[0]())
        assert "TickNew" in _visible_texts()
        assert not any(
            isinstance(c, ft.IconButton)
            and c.tooltip
            == get_string("totp_delete_confirm", issuer="TickNew", account="tick@example.test")
            for c in _walk_controls(dlg.content)
        )
    finally:
        stop()


def test_codex_r13_1_flet_delete_stale_on_new_login_link_and_identical_restore(
    tmp_path, monkeypatch
):
    """R13 #1 P1: Flet delete binds confirmation to paired store state token checked in delete tx."""
    import src.api.app as app_mod
    import src.api.auth as auth_mod
    import src.core.config as cfg
    from src.core.strings import get_string

    sf = tmp_path / "secrets_vault.json"
    tf = tmp_path / "totp_vault.json"
    monkeypatch.setattr(cfg, "SECRETS_VAULT_FILE", str(sf))
    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(tf))
    monkeypatch.setattr(cfg, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(auth_mod, "API_TOKEN", "")
    monkeypatch.setattr(app_mod, "API_TOKEN", "")

    container = Container()
    cli = TestClient(
        create_app(container),
        client=("127.0.0.1", 50000),
        base_url="http://127.0.0.1:8000",
    )
    master_pw = "PairedVault!1"
    tok = cli.post("/api/v1/vault/setup", json={"master_password": master_pw}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    vault_id = cli.get("/api/v1/vault/vaults", headers=hdr).json()["vaults"][0]["id"]

    arch = cli.post(
        "/api/v1/totp/entries",
        headers=hdr,
        json={"secret": "JBSWY3DPEHPK3PXP", "issuer": "Archive", "account": "arch@example.test"},
    ).json()
    arch_bk = cli.post(
        "/api/v1/totp/backup/export",
        headers=hdr,
        json={"passphrase": "ArchiveBk!1"},
    ).json()["backup"]

    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    refresh_fn = Mock()
    shown: list[ft.AlertDialog] = []
    stop = open_totp_vault_dialog(
        _fake_page(shown),
        container.totp_vault,
        pm,
        bl,
        refresh_fn=refresh_fn,
    )
    try:
        dlg = shown[0]

        def _visible_texts():
            return [
                c.value
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.Text) and c.visible and c.value
            ]

        def _del_btn(issuer: str, account: str, *, confirm: bool = False):
            target = (
                get_string("totp_delete_confirm", issuer=issuer, account=account)
                if confirm
                else get_string("totp_delete_tooltip")
            )
            if confirm:
                return next(
                    c
                    for c in _walk_controls(dlg.content)
                    if isinstance(c, ft.IconButton) and c.tooltip == target
                )
            for ctrl in _walk_controls(dlg.content):
                if (
                    isinstance(ctrl, ft.Container)
                    and isinstance(ctrl.content, ft.Row)
                    and any(
                        isinstance(t, ft.Text) and t.value == issuer for t in _walk_controls(ctrl)
                    )
                ):
                    btn = next(
                        (
                            b
                            for b in _walk_controls(ctrl)
                            if isinstance(b, ft.IconButton) and b.tooltip == target
                        ),
                        None,
                    )
                    if btn is not None:
                        return btn
            raise AssertionError(f"Delete button not found for {issuer}")

        # Case A: New login link added after click #1 (row content untouched).
        _del_btn("Archive", "arch@example.test").on_click(None)
        stale_confirm_a = _del_btn("Archive", "arch@example.test", confirm=True)
        login_a = cli.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={
                "vault_id": vault_id,
                "type": "login",
                "title": "LinkA",
                "username": "arch@example.test",
                "password": "pw",
                "totp_entry_id": arch["id"],
            },
        )
        assert login_a.status_code == 201
        login_a_id = login_a.json()["id"]
        sf_a, tf_a = sf.read_bytes(), tf.read_bytes()
        refresh_fn.reset_mock()
        stale_confirm_a.on_click(None)
        assert sf.read_bytes() == sf_a and tf.read_bytes() == tf_a
        assert container.totp_vault.get_entry(arch["id"]) is not None
        assert (
            cli.get(f"/api/v1/vault/items/{login_a_id}", headers=hdr).json()["totp_entry_id"]
            == arch["id"]
        )
        assert refresh_fn.call_count == 0
        assert get_string("totp_delete_changed_toast", issuer="Archive") in _visible_texts()
        # Fresh two-click delete succeeds and unlinks login.
        _del_btn("Archive", "arch@example.test").on_click(None)
        _del_btn("Archive", "arch@example.test", confirm=True).on_click(None)
        assert container.totp_vault.get_entry(arch["id"]) is None
        assert (
            cli.get(f"/api/v1/vault/items/{login_a_id}", headers=hdr).json()["totp_entry_id"]
            is None
        )
        assert refresh_fn.call_count == 1

        # Case B: Delete -> restore identical Archive backup -> link new login between clicks.
        assert (
            cli.post(
                "/api/v1/totp/backup/import",
                headers=hdr,
                json={"backup": arch_bk, "passphrase": "ArchiveBk!1"},
            ).status_code
            == 200
        )
        _click_tab(dlg.content, get_string("totp_tab_security"))
        _click_tab(dlg.content, get_string("totp_tab_codes"))
        _del_btn("Archive", "arch@example.test").on_click(None)
        stale_confirm_b = _del_btn("Archive", "arch@example.test", confirm=True)
        assert cli.delete(f"/api/v1/totp/entries/{arch['id']}", headers=hdr).status_code == 200
        assert (
            cli.post(
                "/api/v1/totp/backup/import",
                headers=hdr,
                json={"backup": arch_bk, "passphrase": "ArchiveBk!1"},
            ).status_code
            == 200
        )
        login_b = cli.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={
                "vault_id": vault_id,
                "type": "login",
                "title": "LinkB",
                "username": "arch@example.test",
                "password": "pw",
                "totp_entry_id": arch["id"],
            },
        )
        assert login_b.status_code == 201
        login_b_id = login_b.json()["id"]
        sf_b, tf_b = sf.read_bytes(), tf.read_bytes()
        calls_b = refresh_fn.call_count
        stale_confirm_b.on_click(None)
        assert sf.read_bytes() == sf_b and tf.read_bytes() == tf_b
        assert container.totp_vault.get_entry(arch["id"]) is not None
        assert (
            cli.get(f"/api/v1/vault/items/{login_b_id}", headers=hdr).json()["totp_entry_id"]
            == arch["id"]
        )
        assert refresh_fn.call_count == calls_b
        assert get_string("totp_delete_changed_toast", issuer="Archive") in _visible_texts()
        _del_btn("Archive", "arch@example.test").on_click(None)
        _del_btn("Archive", "arch@example.test", confirm=True).on_click(None)
        assert container.totp_vault.get_entry(arch["id"]) is None
        assert (
            cli.get(f"/api/v1/vault/items/{login_b_id}", headers=hdr).json()["totp_entry_id"]
            is None
        )
        assert refresh_fn.call_count == calls_b + 1

        # Case C: Unchanged linked row control deletes cleanly on normal two clicks.
        assert (
            cli.post(
                "/api/v1/totp/backup/import",
                headers=hdr,
                json={"backup": arch_bk, "passphrase": "ArchiveBk!1"},
            ).status_code
            == 200
        )
        login_c = cli.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={
                "vault_id": vault_id,
                "type": "login",
                "title": "LinkC",
                "username": "arch@example.test",
                "password": "pw",
                "totp_entry_id": arch["id"],
            },
        )
        assert login_c.status_code == 201
        login_c_id = login_c.json()["id"]
        _click_tab(dlg.content, get_string("totp_tab_security"))
        _click_tab(dlg.content, get_string("totp_tab_codes"))
        calls_c = refresh_fn.call_count
        _del_btn("Archive", "arch@example.test").on_click(None)
        _del_btn("Archive", "arch@example.test", confirm=True).on_click(None)
        assert container.totp_vault.get_entry(arch["id"]) is None
        assert (
            cli.get(f"/api/v1/vault/items/{login_c_id}", headers=hdr).json()["totp_entry_id"]
            is None
        )
        assert refresh_fn.call_count == calls_c + 1
    finally:
        stop()

    # Case D: Coordinated unpaired locked 2FA store still raises VaultLockedError on delete_entry.
    solo_dir = tmp_path / "r13_solo_locked"
    solo_dir.mkdir()
    monkeypatch.setattr(cfg, "SECRETS_VAULT_FILE", str(solo_dir / "secrets_vault.json"))
    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(solo_dir / "totp_vault.json"))
    solo_c = Container()
    solo_entry = solo_c.totp_vault.add_entry(
        secret="JBSWY3DPEHPK3PXP", issuer="Solo", account="solo@example.test"
    )
    solo_c.totp_vault.set_master_password("SoloPass!1")
    solo_c.totp_vault.lock()
    assert solo_c.vault_coordinator.is_paired_on_disk() is False
    with pytest.raises(VaultLockedError):
        solo_c.totp_vault.delete_entry(solo_entry.id)


def test_codex_r13_3_flet_tick_loop_refreshes_empty_restore_filters_and_header_count(
    tmp_path, monkeypatch
):
    """R13 #3 P2: _tick_loop polls even when empty, respects filters, compares ID sets both ways, and updates header count."""
    import src.api.app as app_mod
    import src.api.auth as auth_mod
    import src.core.config as cfg
    from src.core.strings import get_string

    sf = tmp_path / "secrets_vault.json"
    tf = tmp_path / "totp_vault.json"
    monkeypatch.setattr(cfg, "SECRETS_VAULT_FILE", str(sf))
    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(tf))
    monkeypatch.setattr(cfg, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(auth_mod, "API_TOKEN", "")
    monkeypatch.setattr(app_mod, "API_TOKEN", "")

    container = Container()
    cli = TestClient(
        create_app(container),
        client=("127.0.0.1", 50000),
        base_url="http://127.0.0.1:8000",
    )
    tok = cli.post("/api/v1/vault/setup", json={"master_password": "PairedVault!1"}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    arch = cli.post(
        "/api/v1/totp/entries",
        headers=hdr,
        json={"secret": "JBSWY3DPEHPK3PXP", "issuer": "Archive", "account": "arch@example.test"},
    ).json()
    arch_bk = cli.post(
        "/api/v1/totp/backup/export",
        headers=hdr,
        json={"passphrase": "ArchiveBk!1"},
    ).json()["backup"]

    pm = SimpleNamespace(list_profiles=lambda: [])
    bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
    shown: list[ft.AlertDialog] = []
    captured_ticks: list = []
    fake_page = Mock(spec=ft.Page)
    fake_page.width = 1280
    fake_page.height = 800
    fake_page.services = []
    fake_page.on_keyboard_event = None
    fake_page.on_resize = None
    fake_page.show_dialog = lambda dlg: shown.append(dlg)
    fake_page.pop_dialog = lambda: shown.pop() if shown else None
    fake_page.update = lambda: None
    fake_page.run_task = lambda coro_fn, *args, **kwargs: (captured_ticks.append(coro_fn), None)[1]

    stop = open_totp_vault_dialog(fake_page, container.totp_vault, pm, bl)
    try:
        dlg = shown[0]

        def _texts():
            return [
                c.value
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.Text) and c.visible and c.value
            ]

        def _run_one_tick():
            n = {"i": 0}

            async def _sleep(_sec):
                n["i"] += 1
                if n["i"] > 1:
                    raise asyncio.CancelledError

            monkeypatch.setattr("src.ui.dialogs.totp_vault.asyncio.sleep", _sleep)
            asyncio.run(captured_ticks[0]())

        # Case A: 1 -> 0 -> 1 with NO manual tab switch.
        assert get_string("totp_subtitle", count=1) in _texts()
        assert cli.delete(f"/api/v1/totp/entries/{arch['id']}", headers=hdr).status_code == 200
        _run_one_tick()
        assert get_string("totp_empty_hint") in _texts()
        assert get_string("totp_subtitle", count=0) in _texts()
        assert (
            cli.post(
                "/api/v1/totp/backup/import",
                headers=hdr,
                json={"backup": arch_bk, "passphrase": "ArchiveBk!1"},
            ).status_code
            == 200
        )
        _run_one_tick()
        assert "Archive" in _texts()
        assert get_string("totp_subtitle", count=1) in _texts()

        # Case B: 2 -> 1 -> 2 with NO manual tab switch.
        cli.post(
            "/api/v1/totp/entries",
            headers=hdr,
            json={"secret": "MFRGGZDFMZTWQ2LK", "issuer": "Beta", "account": "beta@example.test"},
        )
        _run_one_tick()
        assert "Archive" in _texts() and "Beta" in _texts()
        assert get_string("totp_subtitle", count=2) in _texts()
        assert cli.delete(f"/api/v1/totp/entries/{arch['id']}", headers=hdr).status_code == 200
        _run_one_tick()
        assert "Archive" not in _texts() and "Beta" in _texts()
        assert get_string("totp_subtitle", count=1) in _texts()
        assert (
            cli.post(
                "/api/v1/totp/backup/import",
                headers=hdr,
                json={"backup": arch_bk, "passphrase": "ArchiveBk!1"},
            ).status_code
            == 200
        )
        _run_one_tick()
        assert "Archive" in _texts() and "Beta" in _texts()
        assert get_string("totp_subtitle", count=2) in _texts()

        # Case C: Active search filter ("Arch"): total store count tracks 2 -> 1 -> 2 while Beta stays hidden.
        search_field = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.hint_text == get_string("totp_search_hint")
        )
        search_field.value = "Arch"
        search_field.on_change(None)
        assert "Archive" in _texts() and "Beta" not in _texts()
        assert get_string("totp_subtitle", count=2) in _texts()
        assert cli.delete(f"/api/v1/totp/entries/{arch['id']}", headers=hdr).status_code == 200
        _run_one_tick()
        assert get_string("totp_no_matches") in _texts()
        assert get_string("totp_subtitle", count=1) in _texts()
        assert (
            cli.post(
                "/api/v1/totp/backup/import",
                headers=hdr,
                json={"backup": arch_bk, "passphrase": "ArchiveBk!1"},
            ).status_code
            == 200
        )
        _run_one_tick()
        assert "Archive" in _texts() and "Beta" not in _texts()
        assert get_string("totp_subtitle", count=2) in _texts()
    finally:
        stop()


def test_codex_r14_2_3_4_flet_lock_transition_group_reset_and_idle_poll(tmp_path, monkeypatch):
    """R14 #2 P2, #3 P3, #4 P3: Flet reconciles lock->unlock->lock shell, resets vanished group filter, skips idle state-token polls."""
    import src.api.app as app_mod
    import src.api.auth as auth_mod
    import src.core.config as cfg
    from src.core.strings import get_string
    from src.ui.theme import COLORS

    def _make_dialog(sub_name: str, seed_entries: list[dict]):
        d = tmp_path / sub_name
        d.mkdir()
        monkeypatch.setattr(cfg, "SECRETS_VAULT_FILE", str(d / "secrets_vault.json"))
        monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(d / "totp_vault.json"))
        monkeypatch.setattr(cfg, "PROFILES_FILE", str(d / "profiles.json"))
        monkeypatch.setattr(auth_mod, "API_TOKEN", "")
        monkeypatch.setattr(app_mod, "API_TOKEN", "")

        container = Container()
        cli = TestClient(
            create_app(container),
            client=("127.0.0.1", 50000),
            base_url="http://127.0.0.1:8000",
        )
        tok = cli.post("/api/v1/vault/setup", json={"master_password": "PairedVault!1"}).json()[
            "session_token"
        ]
        hdr = {"X-Vault-Session": tok}
        created = []
        for payload in seed_entries:
            resp = cli.post("/api/v1/totp/entries", headers=hdr, json=payload)
            assert resp.status_code == 201
            created.append(resp.json())

        pm = SimpleNamespace(list_profiles=lambda: [])
        bl = SimpleNamespace(running_profile_names=lambda: set(), control=Mock())
        shown: list[ft.AlertDialog] = []
        captured_ticks: list = []
        fake_page = Mock(spec=ft.Page)
        fake_page.width = 1280
        fake_page.height = 800
        fake_page.services = []
        fake_page.on_keyboard_event = None
        fake_page.on_resize = None
        fake_page.show_dialog = lambda dlg: shown.append(dlg)
        fake_page.pop_dialog = lambda: shown.pop() if shown else None
        fake_page.update = lambda: None
        fake_page.run_task = lambda coro_fn, *args, **kwargs: (
            captured_ticks.append(coro_fn),
            None,
        )[1]

        stop = open_totp_vault_dialog(fake_page, container.totp_vault, pm, bl)
        dlg = shown[0]

        def _texts():
            return [
                c.value
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.Text) and c.visible and c.value
            ]

        def _pw_fields():
            return [
                c
                for c in _walk_controls(dlg.content)
                if isinstance(c, ft.TextField) and c.password and c.visible
            ]

        def _run_ticks(count: int = 1):
            n = {"i": 0}

            async def _sleep(_sec):
                n["i"] += 1
                if n["i"] > count:
                    raise asyncio.CancelledError

            monkeypatch.setattr("src.ui.dialogs.totp_vault.asyncio.sleep", _sleep)
            asyncio.run(captured_ticks[0]())

        return container, cli, hdr, created, dlg, stop, _texts, _pw_fields, _run_ticks

    # #2 (P2): lock -> unlock -> lock across browser/REST client with 0 and 2 rows.
    two_rows = [
        {"secret": "JBSWY3DPEHPK3PXP", "issuer": "Alpha", "account": "a@example.test"},
        {"secret": "MFRGGZDFMZTWQ2LK", "issuer": "Beta", "account": "b@example.test"},
    ]
    for n_rows, seed in ((0, []), (2, two_rows)):
        _c, cli, hdr, _created, dlg, stop, _texts, _pw_fields, _run_ticks = _make_dialog(
            f"r14_lock_{n_rows}", seed
        )
        try:
            assert get_string("totp_subtitle", count=n_rows) in _texts()
            assert get_string("totp_locked_title") not in _texts()
            assert _pw_fields() == []

            # Lock #1
            assert cli.post("/api/v1/vault/lock", headers=hdr).status_code == 200
            _run_ticks(1)
            t1 = _texts()
            assert get_string("totp_locked_title") in t1
            assert get_string("totp_subtitle_locked", count=n_rows) in t1
            assert get_string("totp_subtitle", count=n_rows) not in t1
            assert len(_pw_fields()) == 1
            assert "Alpha" not in t1 and "Beta" not in t1

            # Unlock via browser/REST
            r_un = cli.post("/api/v1/vault/unlock", json={"password": "PairedVault!1"})
            assert r_un.status_code == 200
            hdr = {"X-Vault-Session": r_un.json()["session_token"]}
            _run_ticks(1)
            t2 = _texts()
            assert get_string("totp_locked_title") not in t2
            assert _pw_fields() == []
            assert get_string("totp_subtitle", count=n_rows) in t2
            assert get_string("totp_subtitle_locked", count=n_rows) not in t2
            if n_rows == 0:
                assert get_string("totp_empty_hint") in t2
            else:
                assert "Alpha" in t2 and "Beta" in t2

            # Lock #2
            assert cli.post("/api/v1/vault/lock", headers=hdr).status_code == 200
            _run_ticks(1)
            t3 = _texts()
            assert get_string("totp_locked_title") in t3
            assert get_string("totp_subtitle_locked", count=n_rows) in t3
            assert get_string("totp_subtitle", count=n_rows) not in t3
            assert len(_pw_fields()) == 1
            assert "Alpha" not in t3 and "Beta" not in t3
        finally:
            stop()

    # #3 (P3): deleting the last member of active group resets scope to All while keeping search.
    group_seed = [
        {
            "secret": "JBSWY3DPEHPK3PXP",
            "issuer": "Archive",
            "account": "arch@example.test",
            "group": "Ops",
        },
        {"secret": "MFRGGZDFMZTWQ2LK", "issuer": "Other", "account": "other@example.test"},
    ]
    _c, cli, hdr, created, dlg, stop, _texts, _pw_fields, _run_ticks = _make_dialog(
        "r14_group_reset", group_seed
    )
    try:
        arch_id = created[0]["id"]
        ops_chip = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Container)
            and isinstance(c.content, ft.Text)
            and c.content.value == "Ops"
            and c.on_click is not None
        )
        ops_chip.on_click(None)
        assert "Archive" in _texts() and "Other" not in _texts()

        assert cli.delete(f"/api/v1/totp/entries/{arch_id}", headers=hdr).status_code == 200
        _run_ticks(1)
        assert "Ops" not in _texts()
        all_chip = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Container)
            and isinstance(c.content, ft.Text)
            and c.content.value == get_string("totp_scope_all")
            and c.on_click is not None
        )
        assert all_chip.bgcolor == COLORS["accent"]
        assert "Other" in _texts()

        # Re-add Ops entry, select Ops + search "Oth", delete Ops entry -> search preserved & Other visible.
        r_arch2 = cli.post("/api/v1/totp/entries", headers=hdr, json=group_seed[0])
        assert r_arch2.status_code == 201
        _run_ticks(1)
        ops_chip2 = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.Container)
            and isinstance(c.content, ft.Text)
            and c.content.value == "Ops"
            and c.on_click is not None
        )
        ops_chip2.on_click(None)
        search_field = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.TextField) and c.hint_text == get_string("totp_search_hint")
        )
        search_field.value = "Oth"
        search_field.on_change(None)
        assert "Other" not in _texts()
        assert (
            cli.delete(f"/api/v1/totp/entries/{r_arch2.json()['id']}", headers=hdr).status_code
            == 200
        )
        _run_ticks(1)
        assert search_field.value == "Oth"
        assert "Other" in _texts()
    finally:
        stop()

    # #4 (P3): idle Codes tab skips paired_state_token() polling; armed delete polls it.
    container, _cli, _hdr, _created, dlg, stop, _texts, _pw_fields, _run_ticks = _make_dialog(
        "r14_idle_poll", two_rows
    )
    try:
        orig_token = container.totp_vault.paired_state_token
        calls = {"n": 0}

        def _counting_token():
            calls["n"] += 1
            return orig_token()

        monkeypatch.setattr(container.totp_vault, "paired_state_token", _counting_token)
        _run_ticks(3)
        assert calls["n"] == 0, f"Expected 0 idle paired_state_token calls, got {calls['n']}"

        del_btn = next(
            c
            for c in _walk_controls(dlg.content)
            if isinstance(c, ft.IconButton) and c.tooltip == get_string("totp_delete_tooltip")
        )
        del_btn.on_click(None)
        calls["n"] = 0
        _run_ticks(1)
        assert calls["n"] >= 1
    finally:
        stop()
