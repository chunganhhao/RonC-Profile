"""Phase 2 REST API, outer security middleware, paired TOTP & MCP policy tests."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import uvicorn
from fastapi import Request
from fastapi.testclient import TestClient

from src.api import auth as auth_mod
from src.api.app import create_app
from src.core import config as cfg
from src.core.container import Container
from src.mcp_server import server as mcp_srv
from src.services.totp.vault import TotpVaultService
from src.services.vault import coordinator as coord_mod
from src.services.vault.coordinator import (
    MAX_SESSION_TTL_SECONDS,
    PAIRED_MARKER_NAME,
    VaultCoordinator,
    _UnlockThrottle,
)
from src.services.vault.crypto import (
    TOTP_BACKUP_MAX_DECODED_BYTES,
    TOTP_BACKUP_MAX_ENTRIES,
    TOTP_BACKUP_MAX_WIRE_BYTES,
    VaultPairingError,
    sha256_file,
)
from src.services.vault.secrets_vault import SecretsVaultService

MASTER_PW = "StrongMaster!2026"
ALT_PW = "RotatedMaster!2026"
OLD_TOTP_PW = "OldTotp!2026"
API_TOKEN = "vault-api-token-0123456789-abcdef"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _EmptyProfileManager:
    def list_profiles(self):
        return []

    def get_profile(self, name):
        return None

    def get_running_profiles(self):
        return []


def _make_env(
    tmp_path: Path,
    monkeypatch,
    *,
    token: str = "",
    clock=None,
    throttle: _UnlockThrottle | None = None,
    pm=None,
):
    secrets_file = tmp_path / "secrets_vault.json"
    totp_file = tmp_path / "totp_vault.json"
    monkeypatch.setattr(cfg, "SECRETS_VAULT_FILE", str(secrets_file))
    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(totp_file))
    monkeypatch.setattr(auth_mod, "API_TOKEN", token)
    container = Container()
    sv = SecretsVaultService(str(secrets_file))
    tv = TotpVaultService(str(totp_file))
    vc = VaultCoordinator(
        secrets_vault=sv,
        totp_vault=tv,
        clock=clock if clock is not None else coord_mod.elapsed_clock,
        throttle=throttle if throttle is not None else _UnlockThrottle(),
    )
    container._instances["vc"] = vc
    container._instances["pm"] = pm if pm is not None else _EmptyProfileManager()
    app = create_app(container)
    auth_hdr = {"Authorization": f"Bearer {token}"} if token else {}
    client = TestClient(
        app,
        client=("127.0.0.1", 50000),
        base_url="http://127.0.0.1:8000",
        raise_server_exceptions=False,
        headers=auth_hdr,
    )
    return container, vc, client, secrets_file, totp_file


def _assert_no_store(resp) -> None:
    assert resp.headers.get("cache-control") == "no-store", resp.headers
    assert resp.headers.get("pragma") == "no-cache", resp.headers
    assert resp.headers.get("referrer-policy") == "no-referrer", resp.headers


@pytest.mark.parametrize("token", ["", API_TOKEN], ids=["local-only", "token"])
def test_two_client_session_isolation_vault_and_paired_totp(tmp_path, monkeypatch, token):
    _container, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch, token=token)

    r_setup = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW})
    assert r_setup.status_code == 200, r_setup.text
    _assert_no_store(r_setup)
    tok_a = r_setup.json()["session_token"]
    hdr_a = {"X-Vault-Session": tok_a}

    # Client A creates a secret item & TOTP entry
    r_item = client.post(
        "/api/v1/vault/items",
        headers=hdr_a,
        json={
            "type": "login",
            "title": "GitHub",
            "username": "me",
            "password": "SuperSecretValue1",
        },
    )
    assert r_item.status_code == 201, r_item.text
    item_id = r_item.json()["id"]

    r_totp = client.post(
        "/api/v1/totp/entries",
        headers=hdr_a,
        json={"secret": "JBSWY3DPEHPK3PXP", "issuer": "GitHub", "account": "me"},
    )
    assert r_totp.status_code == 201, r_totp.text
    entry_id = r_totp.json()["id"]

    # Client B (no Vault/Totp session) MUST get 423 session_required on both families
    for method, path, body in (
        ("GET", "/api/v1/vault/items", None),
        ("GET", f"/api/v1/vault/items/{item_id}", None),
        ("POST", "/api/v1/vault/backup/export", {"passphrase": "BackupPassphrase!1"}),
        ("GET", "/api/v1/vault/vaults", None),
        ("POST", "/api/v1/vault/vaults", {"name": "Sneaky"}),
        ("GET", "/api/v1/totp/entries", None),
        ("GET", f"/api/v1/totp/entries/{entry_id}/secret", None),
        ("POST", "/api/v1/totp/password", {"current_password": MASTER_PW, "remove": True}),
    ):
        resp = client.request(method, path, json=body)
        assert resp.status_code == 423, (method, path, resp.status_code, resp.text)
        assert resp.headers.get("x-vault-reason") == "session_required"
        _assert_no_store(resp)

    # X-Totp-Session works on /totp/* but NEVER authorizes /vault/*
    r_totp_unlock = client.post("/api/v1/totp/unlock", json={"password": MASTER_PW})
    assert r_totp_unlock.status_code == 200, r_totp_unlock.text
    totp_tok = r_totp_unlock.json()["totp_session_token"]
    assert (
        client.get("/api/v1/totp/entries", headers={"X-Totp-Session": totp_tok}).status_code == 200
    )
    r_cross = client.get("/api/v1/vault/items", headers={"X-Totp-Session": totp_tok})
    assert r_cross.status_code == 423
    assert r_cross.headers.get("x-vault-reason") == "session_required"


def test_loopback_only_enforcement_even_with_api_token(tmp_path, monkeypatch):
    container, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch, token=API_TOKEN)
    assert (
        client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).status_code == 200
    )

    app = create_app(container)
    auth_hdr = {"Authorization": f"Bearer {API_TOKEN}"}

    # Non-loopback peer IP rejected on BOTH /vault/* and paired /totp/*
    remote = TestClient(
        app,
        client=("192.0.2.50", 12345),
        base_url="http://127.0.0.1:8000",
        headers=auth_hdr,
    )
    for path in ("/api/v1/vault/status", "/api/v1/totp/status"):
        r = remote.get(path)
        assert r.status_code == 403, (path, r.status_code)
        _assert_no_store(r)

    # Non-loopback Host header and cross-origin Origin rejected
    r_host = client.get("/api/v1/vault/status", headers={"Host": "evil.example"})
    assert r_host.status_code == 403
    _assert_no_store(r_host)
    r_origin = client.get("/api/v1/vault/status", headers={"Origin": "https://evil.example"})
    assert r_origin.status_code == 403
    _assert_no_store(r_origin)

    # IPv4-mapped IPv6 ::ffff:127.0.0.1 and ::1 allowed
    for ip in ("::ffff:127.0.0.1", "::1"):
        c = TestClient(app, client=(ip, 50000), base_url="http://127.0.0.1:8000", headers=auth_hdr)
        r = c.get("/api/v1/vault/status")
        assert r.status_code == 200, (ip, r.status_code)
        _assert_no_store(r)


def test_r6_r7_missing_secrets_partner_split_rest_flet_entry(tmp_path, monkeypatch):
    """§22.1 exact test: missing_secrets_partner symmetric status, 423 pre-handler, Flet & 409."""
    container, vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    vc.setup(MASTER_PW)
    vc.totp_vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Svc", account="u")
    vc.lock_all()

    # Delete secrets_vault.json while marker + encrypted totp_vault.json remain.
    sf.unlink()
    before_totp = sha256_file(tf)
    marker = tmp_path / PAIRED_MARKER_NAME
    before_marker = sha256_file(marker)
    assert before_totp is not None and before_marker is not None

    # Restart simulation with fresh coordinator
    vc2 = VaultCoordinator(
        secrets_vault=SecretsVaultService(str(sf)),
        totp_vault=TotpVaultService(str(tf)),
        throttle=_UnlockThrottle(),
    )
    container._instances["vc"] = vc2

    # Two fresh tabs A and B get IDENTICAL coarse locked status (no secrets_missing flag)
    vs_a = client.get("/api/v1/vault/status")
    vs_b = client.get("/api/v1/vault/status")
    ts_a = client.get("/api/v1/totp/status")
    ts_b = client.get("/api/v1/totp/status")
    assert (
        vs_a.json()
        == vs_b.json()
        == {
            "encrypted": True,
            "paired": True,
            "locked": True,
            "unlocked_for_client": False,
            "corrupted": False,
        }
    )
    assert ts_a.json() == ts_b.json()
    assert ts_a.json()["corrupted"] is False
    assert "secrets_missing" not in ts_a.json()
    assert ts_a.json()["groups"] == []

    # Resync returns 423 session_required on both tabs
    for _ in range(2):
        r = client.post(
            "/api/v1/vault/resync-totp",
            json={"master_password": MASTER_PW, "old_totp_password": MASTER_PW},
        )
        assert r.status_code == 423
        assert r.headers.get("x-vault-reason") == "session_required"

    # REST POST /api/v1/totp/password (remove=true) returns 423 BEFORE service/event call!
    with (
        patch.object(vc2.totp_vault, "remove_master_password") as mock_rm,
        patch.object(container.event_bus, "emit") as mock_emit,
    ):
        r_pw = client.post(
            "/api/v1/totp/password",
            json={"current_password": MASTER_PW, "remove": True},
        )
        assert r_pw.status_code == 423
        assert r_pw.headers.get("x-vault-reason") == "session_required"
        assert mock_rm.call_count == 0
        assert mock_emit.call_count == 0

    # Direct Flet remove_master_password() raises VaultPairingError
    with pytest.raises(VaultPairingError):
        vc2.totp_vault.remove_master_password(MASTER_PW)

    # Unauthenticated entry routes fail closed with 409 secrets_missing
    for path, body in (
        ("/api/v1/vault/setup", {"master_password": MASTER_PW}),
        ("/api/v1/vault/unlock", {"password": MASTER_PW}),
        ("/api/v1/totp/unlock", {"password": MASTER_PW}),
    ):
        r = client.post(path, json=body)
        assert r.status_code == 409, (path, r.status_code, r.text)
        assert r.headers.get("x-vault-reason") == "secrets_missing"
        assert "session_token" not in r.json()
        assert "totp_session_token" not in r.json()

    # Zero disk writes across all calls
    assert not sf.exists()
    assert sha256_file(tf) == before_totp
    assert sha256_file(marker) == before_marker


def test_r6_corrupted_missing_totp_and_state_f_matrix(tmp_path, monkeypatch):
    """§20.1 cases 2, 3, and 4 over real REST endpoints."""
    # Case 2: corrupted_or_unreadable
    _c, _vc, client, sf, tf = _make_env(tmp_path / "c2", monkeypatch)
    tok_a = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    sf.write_text("{broken json!", encoding="utf-8")
    before_sf = sf.read_bytes()
    hdr_a = {"X-Vault-Session": tok_a}
    va = client.get("/api/v1/vault/status", headers=hdr_a).json()
    vb = client.get("/api/v1/vault/status").json()
    assert (
        va
        == vb
        == {
            "encrypted": True,
            "paired": True,
            "locked": True,
            "unlocked_for_client": False,
            "corrupted": True,
        }
    )
    ta = client.get("/api/v1/totp/status", headers=hdr_a).json()
    tb = client.get("/api/v1/totp/status").json()
    assert ta == tb and ta["corrupted"] is True and ta["groups"] == []
    assert "broken json" not in json.dumps(ta)
    assert (
        client.post(
            "/api/v1/vault/resync-totp",
            headers=hdr_a,
            json={"master_password": MASTER_PW, "old_totp_password": MASTER_PW},
        ).status_code
        == 423
    )
    assert client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).status_code == 409
    assert (
        client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).status_code == 409
    )
    assert sf.read_bytes() == before_sf

    # Case 3: missing_totp_partner
    _c, vc, client, sf, tf = _make_env(tmp_path / "c3", monkeypatch)
    tok_old = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    tf.unlink()
    # External removal revokes pre-existing session (§20.1, R2 #3); fresh unlock recovers.
    assert (
        client.get("/api/v1/vault/items", headers={"X-Vault-Session": tok_old}).status_code == 423
    )
    tok_a = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_a = {"X-Vault-Session": tok_a}
    va = client.get("/api/v1/vault/status", headers=hdr_a).json()
    vb = client.get("/api/v1/vault/status").json()
    assert va["unlocked_for_client"] is True and va["totp_missing"] is True
    assert va["totp_password_mismatch"] is False
    assert vb["locked"] is True and "totp_missing" not in vb
    r_res = client.post(
        "/api/v1/vault/resync-totp",
        headers=hdr_a,
        json={"master_password": MASTER_PW, "old_totp_password": MASTER_PW},
    )
    assert r_res.status_code == 409 and r_res.headers.get("x-vault-reason") == "totp_missing"
    r_te = client.get("/api/v1/totp/entries", headers=hdr_a)
    assert r_te.status_code == 409 and r_te.headers.get("x-vault-reason") == "totp_missing"
    assert client.get("/api/v1/totp/entries").status_code == 423
    assert not tf.exists()

    # Case 4: Verified State F (totp_password_mismatch)
    _c, vc, client, sf, tf = _make_env(tmp_path / "c4", monkeypatch)
    client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW})
    # Replace totp_vault.json with a valid file encrypted under OLD_TOTP_PW
    alt_tf = tmp_path / "c4_alt" / "totp_vault.json"
    alt_tv = TotpVaultService(str(alt_tf))
    alt_tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="MismatchSvc", account="m", group="Ops")
    alt_tv.set_master_password(OLD_TOTP_PW)
    tf.write_bytes(alt_tf.read_bytes())

    r_un = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert r_un.status_code == 200
    assert r_un.json()["totp_password_mismatch"] is True
    tok_a = r_un.json()["session_token"]
    hdr_a = {"X-Vault-Session": tok_a}

    # Authenticated A sees mismatch on both /vault/status and /totp/status (locked: true on totp)
    assert (
        client.get("/api/v1/vault/status", headers=hdr_a).json()["totp_password_mismatch"] is True
    )
    ts_a = client.get("/api/v1/totp/status", headers=hdr_a).json()
    assert (
        ts_a["locked"] is True and ts_a["totp_password_mismatch"] is True and ts_a["groups"] == []
    )
    assert client.get("/api/v1/totp/entries", headers=hdr_a).status_code == 423
    # Unauthenticated B & X-Totp-Session-only stay coarse locked
    assert "totp_password_mismatch" not in client.get("/api/v1/vault/status").json()
    r_tu = client.post("/api/v1/totp/unlock", json={"password": OLD_TOTP_PW})
    totp_only = r_tu.json()["totp_session_token"]
    assert (
        client.post(
            "/api/v1/vault/resync-totp",
            headers={"X-Totp-Session": totp_only},
            json={"master_password": MASTER_PW, "old_totp_password": OLD_TOTP_PW},
        ).status_code
        == 423
    )

    # A can resync -> then unlocked; repeat returns 409 totp_already_synced
    r_ok = client.post(
        "/api/v1/vault/resync-totp",
        headers=hdr_a,
        json={"master_password": MASTER_PW, "old_totp_password": OLD_TOTP_PW},
    )
    assert r_ok.status_code == 200 and r_ok.json()["resynced"] is True
    ts_after = client.get("/api/v1/totp/status", headers=hdr_a).json()
    assert ts_after["locked"] is False and ts_after["groups"] == ["Ops"]
    assert client.get("/api/v1/totp/entries", headers=hdr_a).status_code == 200
    assert client.get("/api/v1/totp/entries").status_code == 423
    # Pre-existing X-Totp-Session minted with OLD_TOTP_PW MUST be revoked after resync (P2 #2)
    r_old_totp = client.get("/api/v1/totp/entries", headers={"X-Totp-Session": totp_only})
    assert r_old_totp.status_code == 423
    assert r_old_totp.headers.get("x-vault-reason") == "session_required"
    assert (
        client.get("/api/v1/totp/status", headers={"X-Totp-Session": totp_only}).json()["locked"]
        is True
    )
    r_rep = client.post(
        "/api/v1/vault/resync-totp",
        headers=hdr_a,
        json={"master_password": MASTER_PW, "old_totp_password": OLD_TOTP_PW},
    )
    assert r_rep.status_code == 409 and r_rep.headers.get("x-vault-reason") == "totp_already_synced"


def test_rotation_revokes_all_sessions_and_emergency_lock(tmp_path, monkeypatch):
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    r_rot = client.post(
        "/api/v1/vault/password",
        headers={"X-Vault-Session": tok},
        json={"current_password": MASTER_PW, "new_password": ALT_PW},
    )
    assert r_rot.status_code == 200 and r_rot.json()["rotated"] is True
    assert client.get("/api/v1/vault/items", headers={"X-Vault-Session": tok}).status_code == 423
    tok2 = client.post("/api/v1/vault/unlock", json={"password": ALT_PW}).json()["session_token"]
    assert client.get("/api/v1/vault/items", headers={"X-Vault-Session": tok2}).status_code == 200
    # Emergency loopback lock requires NO session header
    assert client.post("/api/v1/vault/lock").status_code == 200
    assert client.get("/api/v1/vault/items", headers={"X-Vault-Session": tok2}).status_code == 423


def test_items_linked_otp_trash_vault_import_and_backup_flow(tmp_path, monkeypatch):
    _c, vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    # Create 8-digit HOTP entry (counter=3)
    r_hotp = client.post(
        "/api/v1/totp/entries",
        headers=hdr,
        json={
            "secret": "JBSWY3DPEHPK3PXP",
            "issuer": "HotpSvc",
            "otp_type": "hotp",
            "digits": 8,
            "counter": 3,
        },
    )
    assert r_hotp.status_code == 201
    hotp_id = r_hotp.json()["id"]

    # Create Work vault + login linked to HOTP + api_key + note
    work = client.post("/api/v1/vault/vaults", headers=hdr, json={"name": "Work"}).json()
    secret_pw = "PlaintextMustNotLeakInList!9"
    api_val = "sk_live_MUST_NOT_LEAK_IN_LIST"
    note_val = "TOP_SECRET_NOTE_BODY"
    login = client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={
            "type": "login",
            "title": "Portal",
            "vault_id": work["id"],
            "username": "alice",
            "password": secret_pw,
            "urls": ["https://github.com/login"],
            "totp_entry_id": hotp_id,
        },
    ).json()
    client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={
            "type": "api_key",
            "title": "OpenAI",
            "vault_id": work["id"],
            "credentials": [{"label": "key", "env_var": "OPENAI_API_KEY", "value": api_val}],
        },
    )
    client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={"type": "note", "title": "Recovery", "content": note_val},
    )

    # List endpoint MUST NOT leak any plaintext secrets or linked OTP codes
    listing_text = client.get("/api/v1/vault/items", headers=hdr).text
    for marker in (secret_pw, api_val, note_val, "linked_totp"):
        assert marker not in listing_text

    # Single-item detail returns full payload + 8-digit HOTP WITHOUT advancing counter
    det = client.get(f"/api/v1/vault/items/{login['id']}", headers=hdr).json()
    assert det["password"] == secret_pw
    assert det["linked_totp"]["digits"] == 8
    assert det["linked_totp"]["otp_type"] == "hotp"
    assert det["linked_totp"]["counter"] == 3
    det2 = client.get(f"/api/v1/vault/items/{login['id']}", headers=hdr).json()
    assert det2["linked_totp"]["counter"] == 3

    # Soft-delete blocks Work vault deletion until moved
    assert client.delete(f"/api/v1/vault/items/{login['id']}", headers=hdr).status_code == 200
    assert client.delete(f"/api/v1/vault/vaults/{work['id']}", headers=hdr).status_code == 409
    personal_id = next(
        v["id"]
        for v in client.get("/api/v1/vault/vaults", headers=hdr).json()["vaults"]
        if v["name"] == "Personal"
    )
    assert (
        client.delete(
            f"/api/v1/vault/vaults/{work['id']}",
            headers=hdr,
            params={"move_to_vault_id": personal_id},
        ).status_code
        == 200
    )

    # .env bulk import dry-run -> commit (and 409 on stale token)
    r_dry = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "env", "text": "DEMO_KEY=val1\n", "dry_run": True},
    )
    assert r_dry.status_code == 200 and r_dry.json()["to_import"] == 1
    ptok = r_dry.json()["preview_token"]
    assert (
        client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={
                "format": "env",
                "text": "DEMO_KEY=val1\n",
                "dry_run": False,
                "preview_token": "bad",
            },
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={
                "format": "env",
                "text": "DEMO_KEY=val1\n",
                "dry_run": False,
                "preview_token": ptok,
            },
        ).status_code
        == 200
    )

    # Verify oversized single CSV field returns redacted 422 (never 500 csv.Error)
    r_csv = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "1password_csv", "text": "A" * 300_000, "dry_run": True},
    )
    assert r_csv.status_code == 422
    _assert_no_store(r_csv)
    assert r_csv.json() == {"detail": [{"code": "invalid_csv", "field": "text"}]}

    # Password generator
    gen = client.post("/api/v1/vault/generate-password", headers=hdr, json={"length": 24}).json()
    assert len(gen["password"]) == 24 and gen["strength_status"] == "scored"

    # Unified backup export -> import dry_run & idempotent commit
    bk = client.post(
        "/api/v1/vault/backup/export",
        headers=hdr,
        json={"passphrase": "BackupStrongPass!1", "include_totp": True},
    ).json()["backup"]
    bk_dry = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": bk, "passphrase": "BackupStrongPass!1", "dry_run": True},
    ).json()
    assert bk_dry["items_to_import"] == 0 and bk_dry["totp_to_import"] == 0
    bk_com = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": bk,
            "passphrase": "BackupStrongPass!1",
            "dry_run": False,
            "preview_token": bk_dry["preview_token"],
        },
    ).json()
    assert bk_com["wrote_disk"] is False

    # Future integer overflow deleted_at (10**309) rejected with redacted 422
    import base64

    from src.services.vault.crypto import (
        UNIFIED_BACKUP_AAD,
        derive_key,
        encrypt_blob,
    )

    bad_payload = (
        '{"vaults":[],"items":[{"id":"x1","type":"note","title":"T",'
        f'"vault_id":"{personal_id}","deleted_at":{10**309}}}],"include_totp":false,"totp_entries":null}}'
    ).encode()
    salt = os.urandom(16)
    k = derive_key("BackupStrongPass!1", salt)
    nonce, ct = encrypt_blob(bad_payload, k, UNIFIED_BACKUP_AAD)
    bad_env = {
        "format": "ronc-unified-backup",
        "version": 1,
        "encrypted": True,
        "kdf": {
            "name": "scrypt",
            "n": 32768,
            "r": 8,
            "p": 1,
            "salt": base64.b64encode(salt).decode(),
        },
        "nonce": nonce,
        "ciphertext": ct,
    }
    r_ovf = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": bad_env, "passphrase": "BackupStrongPass!1", "dry_run": True},
    )
    assert r_ovf.status_code == 422
    assert r_ovf.json() == {
        "detail": [{"code": "invalid_future_deleted_at", "field": "deleted_at"}]
    }


def test_422_redaction_no_store_headers_and_500_fallback(tmp_path, monkeypatch, caplog):
    _c, vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch, token=API_TOKEN)
    secret_marker = "TOPSECRET_MARKER_998877"
    key_marker = "UNKNOWN_KEY_MARKER_554433"

    # 401 carries no-store
    r_401 = client.get("/api/v1/vault/status", headers={"Authorization": "Bearer wrong"})
    assert r_401.status_code == 401
    _assert_no_store(r_401)

    # 422 redacts unknown keys, bad values, and lone surrogates
    with caplog.at_level(logging.DEBUG):
        r_422 = client.post(
            "/api/v1/vault/unlock",
            json={key_marker: secret_marker, "password": 12345},
        )
    assert r_422.status_code == 422
    _assert_no_store(r_422)
    assert secret_marker not in r_422.text and key_marker not in r_422.text
    assert all(set(d.keys()) == {"code", "field"} for d in r_422.json()["detail"])

    # Content-Length over 256 KiB default cap returns 413 with no-store
    big = json.dumps({"password": "x" * (300 * 1024)}).encode()
    r_413 = client.post(
        "/api/v1/vault/unlock",
        content=big,
        headers={"Content-Type": "application/json"},
    )
    assert r_413.status_code == 413
    _assert_no_store(r_413)
    assert "xxx" not in r_413.text

    # Uncaught 500 still returns Cache-Control: no-store and hides secret/body
    with patch.object(vc, "get_vault_status", side_effect=RuntimeError(secret_marker)):
        r_500 = client.get("/api/v1/vault/status")
    assert r_500.status_code == 500
    _assert_no_store(r_500)
    assert secret_marker not in r_500.text
    assert secret_marker not in caplog.text and key_marker not in caplog.text


def test_throttle_and_semaphore_return_429_without_blocking_health(tmp_path, monkeypatch):
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    assert (
        client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).status_code == 200
    )
    # 5 free failures across /vault/unlock and /totp/unlock, then 6th triggers shared 429
    for i in range(5):
        path = "/api/v1/vault/unlock" if i % 2 == 0 else "/api/v1/totp/unlock"
        assert client.post(path, json={"password": "wrong"}).status_code == 403
    r_429 = client.post("/api/v1/totp/unlock", json={"password": "wrong"})
    assert r_429.status_code == 429
    assert int(r_429.headers["retry-after"]) >= 1
    _assert_no_store(r_429)
    assert client.get("/api/v1/health").status_code == 200
    assert client.get("/api/v1/vault/status").status_code == 200

    # Semaphore saturation returns 429 Retry-After: 1
    coord_mod._EXPENSIVE_OP_SEM.acquire()
    coord_mod._EXPENSIVE_OP_SEM.acquire()
    try:
        r_sem = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
        assert r_sem.status_code == 429
        assert r_sem.headers.get("retry-after") == "1"
        _assert_no_store(r_sem)
    finally:
        coord_mod._EXPENSIVE_OP_SEM.release()
        coord_mod._EXPENSIVE_OP_SEM.release()


def test_polling_safe_idle_lock_and_sleep_inclusive_clock(tmp_path, monkeypatch):
    now = [1000.0]
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch, clock=lambda: now[0])
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    assert (
        client.patch(
            "/api/v1/vault/settings", headers=hdr, json={"auto_lock_minutes": 5}
        ).status_code
        == 200
    )

    # Advance 4m50s and poll heavily — MUST NOT extend idle deadline
    now[0] += 290.0
    assert client.get("/api/v1/vault/status", headers=hdr).status_code == 200
    assert (
        client.get("/api/v1/vault/items", headers=hdr, params={"poll": "true"}).status_code == 200
    )
    assert client.get("/api/v1/totp/status", headers=hdr).status_code == 200
    assert client.get("/api/v1/totp/entries", headers=hdr).status_code == 200

    # Cross 5m boundary -> immediately locked!
    now[0] += 15.0
    assert client.get("/api/v1/vault/items", headers=hdr).status_code == 423
    assert client.get("/api/v1/totp/entries", headers=hdr).status_code == 423

    # Verify 12h absolute TTL even when auto_lock_minutes=0
    tok2 = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}
    assert (
        client.patch(
            "/api/v1/vault/settings", headers=hdr2, json={"auto_lock_minutes": 0}
        ).status_code
        == 200
    )
    now[0] += MAX_SESSION_TTL_SECONDS + 1
    assert client.get("/api/v1/vault/items", headers=hdr2).status_code == 423


def test_live_uvicorn_chunked_413_and_mcp_paired_policy(tmp_path, monkeypatch):
    """Live loopback Uvicorn proof: chunked streaming 413 + standalone/paired MCP (stdio & /mcp)."""
    port = _free_port()
    secrets_file = tmp_path / "secrets_vault.json"
    totp_file = tmp_path / "totp_vault.json"
    monkeypatch.setattr(cfg, "SECRETS_VAULT_FILE", str(secrets_file))
    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(totp_file))
    monkeypatch.setattr(auth_mod, "API_TOKEN", "")
    container = Container()
    sv = SecretsVaultService(str(secrets_file))
    tv = TotpVaultService(str(totp_file))
    vc = VaultCoordinator(secrets_vault=sv, totp_vault=tv, throttle=_UnlockThrottle())
    container._instances["vc"] = vc
    tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="StandaloneSvc", account="u", notes="HIDE_ME")

    self_url = f"http://127.0.0.1:{port}"
    app = create_app(container, self_url=self_url)
    config_uv = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config_uv)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        # Wait for server ready
        deadline = time.time() + 10
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        assert server.started

        mcp_srv.configure(self_url, "")
        # Zero new vault MCP tools added
        tool_names = {t.name for t in mcp_srv.mcp._tool_manager.list_tools()}
        assert not any("password" in n or "secret" in n or "vault" in n for n in tool_names)

        # Standalone unpaired MCP works (metadata only, zero secrets/notes/codes)
        standalone = asyncio.run(mcp_srv.list_totp_entries())
        assert standalone["total"] == 1
        assert "HIDE_ME" not in json.dumps(standalone)
        assert "JBSWY3DPEHPK3PXP" not in json.dumps(standalone)

        # Streaming chunked POST without Content-Length exceeding 256 KiB -> 413 + no-store
        async def _chunked_body():
            for _ in range(10):
                yield b"a" * (32 * 1024)

        with httpx.Client(timeout=10.0, trust_env=False) as hc:
            r_chunk = hc.post(
                f"{self_url}/api/v1/vault/unlock",
                content=b'{"password":"' + b"z" * (300 * 1024) + b'"}',
                headers={"Content-Type": "application/json"},
            )
            assert r_chunk.status_code == 413
            assert r_chunk.headers.get("cache-control") == "no-store"

            async def _real_stream():
                async with httpx.AsyncClient(timeout=10.0, trust_env=False) as ahc:
                    return await ahc.post(
                        f"{self_url}/api/v1/vault/unlock",
                        content=_chunked_body(),
                        headers={"Content-Type": "application/json"},
                    )

            r_stream = asyncio.run(_real_stream())
            assert r_stream.status_code == 413
            assert r_stream.headers.get("cache-control") == "no-store"

            # Pair the vault (Client A unlocks)
            r_setup = hc.post(f"{self_url}/api/v1/vault/setup", json={"master_password": MASTER_PW})
            assert r_setup.status_code == 200

            # Paired MCP (both direct stdio tool and /mcp HTTP) MUST fail closed
            paired_list = asyncio.run(mcp_srv.list_totp_entries())
            assert paired_list == {
                "error": "vault_paired_mcp_disabled",
                "locked": True,
                "entries": [],
                "total": 0,
            }
            paired_fill = asyncio.run(mcp_srv.autofill_totp("any-id"))
            assert paired_fill == {"error": "vault_paired_mcp_disabled", "filled": False}

            r_mcp = hc.post(
                f"{self_url}/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "list_totp_entries", "arguments": {}},
                },
            )
            assert r_mcp.status_code == 200, r_mcp.text
            assert "vault_paired_mcp_disabled" in r_mcp.text
            assert "StandaloneSvc" not in r_mcp.text
            assert "HIDE_ME" not in r_mcp.text
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_legacy_4300_entry_backup_roundtrip_and_plus_one_export_refusal(tmp_path, monkeypatch):
    """§14.5: 4,300-entry x 1,000-char legacy backup round-trip 200/200 and +1 byte 413."""
    _c, vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    # Seed 4,300 entries directly on standalone vault for speed
    from src.services.totp.vault import TotpEntry

    now = time.time()
    vc.totp_vault._entries = {
        f"e{i}": TotpEntry(
            id=f"e{i}",
            issuer=f"Issuer{i}",
            account=f"u{i}@example.test",
            secret="JBSWY3DPEHPK3PXP",
            notes="N" * 1000,
            created_at=now,
            updated_at=now,
        )
        for i in range(4300)
    }
    vc.totp_vault._save_locked()
    r_exp = client.post("/api/v1/totp/backup/export", json={"passphrase": "LegacyBackupPass!1"})
    assert r_exp.status_code == 200, r_exp.text
    bk = r_exp.json()["backup"]
    r_imp = client.post(
        "/api/v1/totp/backup/import",
        json={"backup": bk, "passphrase": "LegacyBackupPass!1"},
    )
    assert r_imp.status_code == 200, r_imp.text
    assert r_imp.json()["skipped"] == 4300

    # Verify +1 byte over TOTP_BACKUP_MAX_DECODED_BYTES fails closed with 413
    from src.services.vault.crypto import VaultExportLimitError, check_backup_export_limits

    with pytest.raises(VaultExportLimitError):
        check_backup_export_limits(
            b"x" * (TOTP_BACKUP_MAX_DECODED_BYTES + 1),
            1,
            {"k": 1},
            max_decoded=TOTP_BACKUP_MAX_DECODED_BYTES,
            max_count=TOTP_BACKUP_MAX_ENTRIES,
            max_wire=TOTP_BACKUP_MAX_WIRE_BYTES,
        )


def test_gatekeeper_r1_session_first_before_sem_and_parse(tmp_path, monkeypatch):
    """P1 #1: unauth import/backup/password/resync return 423 before semaphore, parse, or Scrypt."""
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    assert (
        client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).status_code == 200
    )

    # Hold both semaphore slots — unauthenticated callers MUST still get 423 (NOT 429)!
    coord_mod._EXPENSIVE_OP_SEM.acquire()
    coord_mod._EXPENSIVE_OP_SEM.acquire()
    try:
        with (
            patch.object(coord_mod, "parse_import_source", side_effect=AssertionError("parsed!")),
            patch.object(coord_mod, "derive_key", side_effect=AssertionError("scrypt!")),
        ):
            for path, body in (
                ("/api/v1/vault/import", {"format": "env", "text": "K=V", "dry_run": True}),
                (
                    "/api/v1/vault/backup/import",
                    {"backup": {"format": "ronc-unified-backup"}, "passphrase": "Password!1"},
                ),
                ("/api/v1/vault/backup/export", {"passphrase": "Password!1"}),
                (
                    "/api/v1/vault/password",
                    {"current_password": MASTER_PW, "new_password": ALT_PW},
                ),
                (
                    "/api/v1/vault/resync-totp",
                    {"master_password": MASTER_PW, "old_totp_password": OLD_TOTP_PW},
                ),
            ):
                r = client.post(path, json=body)
                assert r.status_code == 423, (path, r.status_code, r.text)
                assert r.headers.get("x-vault-reason") == "session_required"
                _assert_no_store(r)
    finally:
        coord_mod._EXPENSIVE_OP_SEM.release()
        coord_mod._EXPENSIVE_OP_SEM.release()


def test_gatekeeper_r1_multi_header_and_framing_smuggling(tmp_path, monkeypatch):
    """P2 #3: duplicate Origin/Host, conflicting Content-Length, and TE+CL are rejected."""
    container, _vc, _client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    app = create_app(container)

    def _call_raw(method: str, path: str, headers: list[tuple[bytes, bytes]], body: bytes = b""):
        messages: list[dict] = []
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(msg):
            messages.append(msg)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 8000),
            "app": app,
        }
        asyncio.run(app(scope, receive, send))
        start = next(m for m in messages if m["type"] == "http.response.start")
        hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start["headers"]}
        return start["status"], hdrs

    # Duplicate Origin with evil first, loopback second -> 403
    st, hdrs = _call_raw(
        "GET",
        "/api/v1/vault/status",
        [
            (b"host", b"127.0.0.1:8000"),
            (b"origin", b"https://evil.example"),
            (b"origin", b"http://127.0.0.1:8000"),
        ],
    )
    assert st == 403 and hdrs.get("cache-control") == "no-store"

    # Duplicate Host -> 403
    st, hdrs = _call_raw(
        "GET",
        "/api/v1/vault/status",
        [(b"host", b"127.0.0.1:8000"), (b"host", b"127.0.0.1:8000")],
    )
    assert st == 403 and hdrs.get("cache-control") == "no-store"

    # Conflicting Content-Length -> 400
    st, hdrs = _call_raw(
        "POST",
        "/api/v1/vault/unlock",
        [
            (b"host", b"127.0.0.1:8000"),
            (b"content-length", b"10"),
            (b"content-length", b"20"),
        ],
        b"{}",
    )
    assert st == 400 and hdrs.get("cache-control") == "no-store"

    # Simultaneous Transfer-Encoding + Content-Length -> 400
    st, hdrs = _call_raw(
        "POST",
        "/api/v1/vault/unlock",
        [
            (b"host", b"127.0.0.1:8000"),
            (b"content-length", b"2"),
            (b"transfer-encoding", b"chunked"),
        ],
        b"{}",
    )
    assert st == 400 and hdrs.get("cache-control") == "no-store"


def test_gatekeeper_r1_stale_vault_session_falls_back_to_valid_totp_session(tmp_path, monkeypatch):
    """P2 #4: stale X-Vault-Session + valid X-Totp-Session stays consistent on status & entries."""
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    assert (
        client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).status_code == 200
    )
    totp_tok = client.post("/api/v1/totp/unlock", json={"password": MASTER_PW}).json()[
        "totp_session_token"
    ]
    both_hdr = {"X-Vault-Session": "stale-or-invalid", "X-Totp-Session": totp_tok}
    st = client.get("/api/v1/totp/status", headers=both_hdr).json()
    assert st["locked"] is False and st["unlocked_for_client"] is True
    assert client.get("/api/v1/totp/entries", headers=both_hdr).status_code == 200


# ---------------------------------------------------------------------------
# Codex Implementation Review R1 Regression Tests (#3, #6, #10–#12, #16–#19)
# ---------------------------------------------------------------------------


def test_codex_r1_3_repeated_soft_delete_is_idempotent(tmp_path, monkeypatch):
    """#3 P0: two ordinary DELETE requests preserve original deleted_at and stay restorable."""
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    item = client.post(
        "/api/v1/vault/items", headers=hdr, json={"type": "note", "title": "KeepMe", "content": "x"}
    ).json()
    iid = item["id"]

    r1 = client.delete(f"/api/v1/vault/items/{iid}", headers=hdr)
    assert r1.status_code == 200 and r1.json()["permanent"] is False
    d1 = client.get(f"/api/v1/vault/items/{iid}", headers=hdr).json()["deleted_at"]
    assert d1 is not None

    r2 = client.delete(f"/api/v1/vault/items/{iid}", headers=hdr)
    assert r2.status_code == 200 and r2.json()["permanent"] is False
    trash = client.get("/api/v1/vault/items", headers=hdr, params={"trash": "true"}).json()["items"]
    assert len(trash) == 1 and trash[0]["id"] == iid
    d2 = client.get(f"/api/v1/vault/items/{iid}", headers=hdr).json()["deleted_at"]
    assert d2 == d1

    assert client.post(f"/api/v1/vault/items/{iid}/restore", headers=hdr).status_code == 200


def test_codex_r1_6_queued_totp_write_revalidates_session_under_gate(tmp_path, monkeypatch):
    """#6 P1: lock + fresh unlock between early Depends check and handler returns 423."""
    container, vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok_old = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    from src.api.routes import totp as totp_routes
    from src.api.schemas.totp import TotpEntryCreateRequest

    # Simulate early Depends check succeeding for tok_old, THEN lock + fresh unlock, THEN handler runs
    vc.authorize_totp_route(tok_old, None, touch=True)
    vc.lock_all()
    vc.unlock(MASTER_PW)

    emits: list[int] = []
    monkeypatch.setattr(container.event_bus, "emit", lambda: emits.append(1))
    with pytest.raises(Exception) as ei:
        totp_routes.create_totp_entry(
            TotpEntryCreateRequest(secret="JBSWY3DPEHPK3PXP", issuer="Stale"),
            tokens=(tok_old, None),
            _auth=tok_old,
            vault=vc.totp_vault,
            vc=vc,
            eb=container.event_bus,
        )
    assert getattr(ei.value, "status_code", None) == 423
    assert vc.totp_vault.list_entries() == []
    assert emits == []


def test_codex_r1_10_rejected_patch_and_write_failure_never_mutate_ram(tmp_path, monkeypatch):
    """#10 P1: failed PATCH (404 missing vault) or OSError write never persists rejected edits."""
    _c, vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    note = client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={"type": "note", "title": "Original", "content": "a"},
    ).json()
    r_bad = client.patch(
        f"/api/v1/vault/items/{note['id']}",
        headers=hdr,
        json={"title": "Rejected", "vault_id": "nonexistent-folder"},
    )
    assert r_bad.status_code == 404
    assert (
        client.get(f"/api/v1/vault/items/{note['id']}", headers=hdr).json()["title"] == "Original"
    )

    # Unrelated create + lock/unlock must still show Original
    client.post("/api/v1/vault/items", headers=hdr, json={"type": "note", "title": "Other"})
    client.post("/api/v1/vault/lock")
    tok2 = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    assert (
        client.get(f"/api/v1/vault/items/{note['id']}", headers={"X-Vault-Session": tok2}).json()[
            "title"
        ]
        == "Original"
    )

    # Simulated disk write failure leaves RAM untouched
    from src.services.vault import secrets_vault as sv_mod

    with (
        patch.object(sv_mod, "atomic_write_bytes", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
        vc.paired_gate(),
    ):
        vc.secrets_vault.update_item_locked(note["id"], {"title": "ShouldRollback"})
    assert (
        client.get(f"/api/v1/vault/items/{note['id']}", headers={"X-Vault-Session": tok2}).json()[
            "title"
        ]
        == "Original"
    )


def test_codex_r1_11_env_import_rejects_over_limit_without_silent_loss(tmp_path, monkeypatch):
    """#11 P1: 200/32768/120 pass; 201 keys, 32769 value, 121 key name emit preview errors & 422."""
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    # Exact boundary: 200 keys with 120-char name and 32768-char value -> OK
    env_ok = "\n".join(f"K{i}=v" for i in range(199)) + "\n" + ("A" * 120) + "=" + ("x" * 32768)
    r_ok = client.post("/api/v1/vault/import", headers=hdr, json={"format": "env", "text": env_ok})
    assert r_ok.status_code == 200 and r_ok.json()["errors"] == []

    # Over limits: 201 keys, 32769 value, 121 key name -> errors in preview & 422 on commit
    env_bad = (
        "\n".join(f"K{i}=v" for i in range(201))
        + "\nLONG="
        + ("y" * 32769)
        + "\n"
        + ("Z" * 121)
        + "=1"
    )
    r_prev = client.post(
        "/api/v1/vault/import", headers=hdr, json={"format": "env", "text": env_bad}
    )
    assert r_prev.status_code == 200
    codes = {e["code"] for e in r_prev.json()["errors"]}
    assert codes == {
        "credentials_limit_exceeded",
        "credential_value_too_long",
        "credential_name_too_long",
    }
    r_com = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "env",
            "text": env_bad,
            "dry_run": False,
            "preview_token": r_prev.json()["preview_token"],
        },
    )
    assert r_com.status_code == 422


def test_codex_r1_12_and_18_batch_import_single_write_and_default_folder(tmp_path, monkeypatch):
    """#12 P1 & #18 P2: 50-row CSV uses 1 atomic write; rejected cap batch leaves disk untouched; empty folders auto-creates Personal."""
    from src.services.vault import secrets_vault as sv_mod

    _c, _vc, client, sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    # Delete the empty Personal folder (#18)
    vid = client.get("/api/v1/vault/vaults", headers=hdr).json()["vaults"][0]["id"]
    assert client.delete(f"/api/v1/vault/vaults/{vid}", headers=hdr).status_code == 200
    assert client.get("/api/v1/vault/vaults", headers=hdr).json()["vaults"] == []

    # 50-row Chrome CSV import preview + commit in EXACTLY 1 atomic write
    csv_50 = "name,url,username,password,note\n" + "\n".join(
        f"Site{i},https://s{i}.example,u{i},StrongPass!{i}a," for i in range(50)
    )
    p = client.post(
        "/api/v1/vault/import", headers=hdr, json={"format": "chrome_csv", "text": csv_50}
    ).json()
    assert p["to_import"] == 50
    assert client.get("/api/v1/vault/vaults", headers=hdr).json()["vaults"] == []

    real_write = sv_mod.atomic_write_bytes
    writes: list[int] = []

    def counting_write(path, data, **kw):
        writes.append(len(data))
        return real_write(path, data, **kw)

    with patch.object(sv_mod, "atomic_write_bytes", side_effect=counting_write):
        r = client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={
                "format": "chrome_csv",
                "text": csv_50,
                "dry_run": False,
                "preview_token": p["preview_token"],
            },
        )
    assert r.status_code == 200 and r.json()["imported"] == 50
    assert len(writes) == 1
    assert len(client.get("/api/v1/vault/vaults", headers=hdr).json()["vaults"]) == 1

    # Explicit invalid vault_id still returns 404
    r_inv = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "env", "text": "A=1", "vault_id": "missing-id"},
    )
    assert r_inv.status_code == 404

    # Batch exceeding lowered cap leaves disk & RAM unchanged (#12)
    before = sf.read_bytes()
    csv_2 = "name,url,username,password,note\nExtra1,https://e1.ex,a,P!123456,\nExtra2,https://e2.ex,b,P!123456,"
    monkeypatch.setattr(coord_mod, "MAX_SECRETS_ITEMS", 51)
    monkeypatch.setattr(sv_mod, "MAX_SECRETS_ITEMS", 51)
    r_cap = client.post(
        "/api/v1/vault/import", headers=hdr, json={"format": "chrome_csv", "text": csv_2}
    )
    assert r_cap.status_code == 422
    assert sf.read_bytes() == before
    assert len(client.get("/api/v1/vault/items", headers=hdr).json()["items"]) == 50


def test_codex_r1_16_17_19_corrupt_journal_non_ascii_token_and_header_consistency(
    tmp_path, monkeypatch
):
    """#16 P2, #17 P2, #19 P3."""
    _c, _vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    # #17: Non-ASCII preview token returns 409 stale_preview (never 500)
    r_imp = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "env", "text": "A=1", "dry_run": False, "preview_token": "é"},
    )
    assert r_imp.status_code == 409 and r_imp.headers.get("x-vault-reason") == "stale_preview"
    bk = client.post(
        "/api/v1/vault/backup/export", headers=hdr, json={"passphrase": "BackupPassword!1"}
    ).json()["backup"]
    r_bki = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": "é",
        },
    )
    assert r_bki.status_code == 409 and r_bki.headers.get("x-vault-reason") == "stale_preview"

    # #19: X-Totp-Session placed in X-Vault-Session header matches locked status AND 423 entries
    totp_tok = client.post("/api/v1/totp/unlock", json={"password": MASTER_PW}).json()[
        "totp_session_token"
    ]
    wrong_hdr = {"X-Vault-Session": totp_tok}
    st_wrong = client.get("/api/v1/totp/status", headers=wrong_hdr).json()
    assert st_wrong["locked"] is True and st_wrong["unlocked_for_client"] is False
    assert client.get("/api/v1/totp/entries", headers=wrong_hdr).status_code == 423

    # #16: Truncated journal yields 423 on protected routes, 409 vault_corrupted on entry routes
    jpath = tmp_path / ".ronc_vault_tx.json"
    jpath.write_text("{truncated!", encoding="utf-8")
    before_j = jpath.read_bytes()
    assert client.get("/api/v1/vault/status", headers=hdr).json()["corrupted"] is True
    assert client.get("/api/v1/totp/status", headers=hdr).json()["corrupted"] is True
    r_it = client.get("/api/v1/vault/items", headers=hdr)
    assert r_it.status_code == 423 and r_it.headers.get("x-vault-reason") == "session_required"
    r_pw = client.post(
        "/api/v1/totp/password", headers=hdr, json={"current_password": MASTER_PW, "remove": True}
    )
    assert r_pw.status_code == 423 and r_pw.headers.get("x-vault-reason") == "session_required"
    for entry_path, body in (
        ("/api/v1/vault/setup", {"master_password": MASTER_PW}),
        ("/api/v1/vault/unlock", {"password": MASTER_PW}),
        ("/api/v1/totp/unlock", {"password": MASTER_PW}),
    ):
        r_e = client.post(entry_path, json=body)
        assert r_e.status_code == 409 and r_e.headers.get("x-vault-reason") == "vault_corrupted"
    assert jpath.read_bytes() == before_j


def test_codex_r2_1_standalone_corrupt_password_and_save_failure(tmp_path, monkeypatch):
    """R2 #1 P0: cold standalone Container must refuse corrupt /totp/password & rollback failed save."""
    # Case A: truncated 1-entry standalone totp_vault.json (missing final '}')
    d_corrupt = tmp_path / "corrupt"
    d_corrupt.mkdir()
    sf_a = d_corrupt / "secrets_vault.json"
    tf_a = d_corrupt / "totp_vault.json"
    seed = TotpVaultService(str(tf_a))
    seed.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="KeepMe", account="alice")
    raw_valid = tf_a.read_bytes().rstrip()
    assert raw_valid.endswith(b"}")
    truncated = raw_valid[:-1]
    tf_a.write_bytes(truncated)

    monkeypatch.setattr(cfg, "SECRETS_VAULT_FILE", str(sf_a))
    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(tf_a))
    monkeypatch.setattr(auth_mod, "API_TOKEN", "")
    c_a = Container()
    events_a: list[int] = []
    c_a.event_bus.subscribe(lambda: events_a.append(1))
    client_a = TestClient(
        create_app(c_a),
        client=("127.0.0.1", 50000),
        base_url="http://127.0.0.1:8000",
        raise_server_exceptions=False,
    )
    assert client_a.get("/api/v1/totp/status").json()["corrupted"] is True
    r_pw = client_a.post("/api/v1/totp/password", json={"new_password": "NewPassword!99"})
    assert r_pw.status_code == 400
    assert tf_a.read_bytes() == truncated
    assert events_a == []
    assert client_a.get("/api/v1/totp/status").json()["corrupted"] is True

    # Case B: valid plaintext standalone file + injected save failure
    d_fail = tmp_path / "save_fail"
    d_fail.mkdir()
    sf_b = d_fail / "secrets_vault.json"
    tf_b = d_fail / "totp_vault.json"
    seed_b = TotpVaultService(str(tf_b))
    seed_b.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="PlainSvc", account="bob")
    orig_bytes = tf_b.read_bytes()

    monkeypatch.setattr(cfg, "SECRETS_VAULT_FILE", str(sf_b))
    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(tf_b))
    c_b = Container()
    events_b: list[int] = []
    c_b.event_bus.subscribe(lambda: events_b.append(1))
    client_b = TestClient(
        create_app(c_b),
        client=("127.0.0.1", 50000),
        base_url="http://127.0.0.1:8000",
        raise_server_exceptions=False,
    )
    with patch("src.services.totp.vault.replace_file", side_effect=OSError("disk full")):
        r_fail = client_b.post("/api/v1/totp/password", json={"new_password": "NewPassword!99"})
    assert r_fail.status_code == 500
    assert tf_b.read_bytes() == orig_bytes
    assert events_b == []
    assert client_b.get("/api/v1/totp/status").json()["encrypted"] is False


def test_codex_r2_2_failed_totp_patch_preserves_session_and_timer(tmp_path, monkeypatch):
    """R2 #2 P1: failed PATCH 404 keeps 2FA-only session intact and still expires both REST & direct service."""
    now = [3000.0]
    _c, vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch, clock=lambda: now[0])
    tok_v = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    client.post(
        "/api/v1/totp/entries",
        headers={"X-Vault-Session": tok_v},
        json={"secret": "JBSWY3DPEHPK3PXP", "issuer": "StayAlive"},
    )
    client.post("/api/v1/vault/lock")
    tok_t = client.post("/api/v1/totp/unlock", json={"password": MASTER_PW}).json()[
        "totp_session_token"
    ]
    hdr_t = {"X-Totp-Session": tok_t}
    assert client.get("/api/v1/totp/entries", headers=hdr_t).status_code == 200
    assert (
        client.patch(
            "/api/v1/totp/entries/does-not-exist", headers=hdr_t, json={"issuer": "Nope"}
        ).status_code
        == 404
    )
    # Session must stay alive after clean rollback
    assert client.get("/api/v1/totp/entries", headers=hdr_t).status_code == 200
    # Advance past 5m cold fallback idle -> BOTH REST and direct service lock cleanly!
    now[0] += 301.0
    assert client.get("/api/v1/totp/entries", headers=hdr_t).status_code == 423
    assert vc.totp_vault.status()["locked"] is True
    assert vc.totp_vault._master_key is None
    with pytest.raises(Exception, match="locked"):
        vc.totp_vault.add_entry(secret="NB2HI4DTHIXS6Y3P", issuer="Blocked")


def test_codex_r2_6_csv_and_bitwarden_reject_over_limit_without_truncation(tmp_path, monkeypatch):
    """R2 #6 P1: Chrome/1Password/Bitwarden reject over-limit fields/counts without silent truncation."""
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    # Bitwarden: 101 custom fields & 16,385-char concealed value rejected
    bw_bad = {
        "items": [
            {
                "type": 1,
                "name": "BW101Fields",
                "login": {"username": "a", "password": "pw"},
                "fields": [{"name": f"f{i}", "value": "v", "type": 0} for i in range(101)],
            },
            {
                "type": 1,
                "name": "BW16kPlus1",
                "login": {"username": "b", "password": "pw"},
                "fields": [{"name": "tok", "value": "x" * 16_385, "type": 1}],
            },
            {
                "type": 1,
                "name": "BWValid",
                "login": {"username": "ok", "password": "pw"},
                "fields": [
                    {"name": f"f{i}", "value": "v" if i else "y" * 16_384, "type": 1}
                    for i in range(100)
                ],
            },
        ]
    }
    p_bw = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "bitwarden_json", "text": json.dumps(bw_bad), "dry_run": True},
    )
    assert p_bw.status_code == 200
    pd = p_bw.json()
    assert pd["to_import"] == 1
    assert [e["code"] for e in pd["errors"]] == [
        "custom_fields_limit_exceeded",
        "custom_field_value_too_long",
    ]
    # Default commit rejects batch with invalid rows
    r_rej = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "bitwarden_json",
            "text": json.dumps(bw_bad),
            "dry_run": False,
            "preview_token": pd["preview_token"],
        },
    )
    assert r_rej.status_code == 422
    # skip_invalid=True imports only the valid boundary item
    p_skip = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "bitwarden_json",
            "text": json.dumps(bw_bad),
            "dry_run": True,
            "skip_invalid": True,
        },
    ).json()
    r_skip = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "bitwarden_json",
            "text": json.dumps(bw_bad),
            "dry_run": False,
            "skip_invalid": True,
            "preview_token": p_skip["preview_token"],
        },
    )
    assert r_skip.status_code == 200 and r_skip.json()["imported"] == 1

    # Chrome CSV: usernames differing at char 513 do NOT collapse into duplicates
    u_ok = "a" * 512
    u_over1 = "a" * 512 + "1"
    u_over2 = "a" * 512 + "2"
    chrome_csv = (
        f"name,url,username,password,note\n"
        f"OK,https://ex.com,{u_ok},pw,\n"
        f"Over1,https://ex.com,{u_over1},pw,\n"
        f"Over2,https://ex.com,{u_over2},pw,\n"
    )
    pc = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "chrome_csv", "text": chrome_csv, "dry_run": True},
    ).json()
    assert pc["to_import"] == 1 and pc["skipped_duplicates"] == 0
    assert [e["code"] for e in pc["errors"]] == ["username_too_long", "username_too_long"]

    # 1Password CSV: title 201, URL 2049, notes 65,537 rejected
    op_csv = (
        f"title,website,username,password,notes\n"
        f"{'t' * 201},https://a.com,u,pw,\n"
        f"BadUrl,https://{'a' * 2042},u,pw,\n"
        f"BadNote,https://b.com,u,pw,{'n' * 65_537}\n"
        f"{'t' * 200},https://{'b' * 2040},u,pw,{'n' * 65_536}\n"
    )
    po = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "1password_csv", "text": op_csv, "dry_run": True},
    ).json()
    assert po["to_import"] == 1
    assert [e["code"] for e in po["errors"]] == ["title_too_long", "url_too_long", "notes_too_long"]


def test_codex_r2_7_import_preview_commit_parity_and_unified_size_shape(tmp_path, monkeypatch):
    """R2 #7 P2: preview purges expired trash and checks exact JSON size, matching commit."""
    from src.services.vault import coordinator as c_mod
    from src.services.vault import secrets_vault as sv_mod

    _c, vc, client, sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    # Expired 31-day trash row should NOT block preview under cap=1
    with vc.paired_gate():
        vid = next(iter(vc.secrets_vault._vaults))
        old_ts = time.time() - 31 * 86400.0
        iid = vc.secrets_vault.create_item_locked(
            {"type": "note", "title": "Expired", "vault_id": vid, "content": "old"}, now=old_ts
        )["id"]
        vc.secrets_vault.delete_item_locked(iid, now=old_ts)
    monkeypatch.setattr(c_mod, "MAX_SECRETS_ITEMS", 1)
    monkeypatch.setattr(sv_mod, "MAX_SECRETS_ITEMS", 1)
    p1 = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "env", "text": "K=v\n", "dry_run": True},
    )
    assert p1.status_code == 200 and p1.json()["to_import"] == 1
    # Preview must NOT have mutated live RAM
    with vc.paired_gate():
        assert len(vc.secrets_vault._items) == 1
    c1 = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "env",
            "text": "K=v\n",
            "dry_run": False,
            "preview_token": p1.json()["preview_token"],
        },
    )
    assert c1.status_code == 200 and c1.json()["imported"] == 1

    # Size limit parity: preview rejects before commit when serialized JSON exceeds cap
    monkeypatch.setattr(c_mod, "MAX_SECRETS_ITEMS", 100)
    monkeypatch.setattr(sv_mod, "MAX_SECRETS_ITEMS", 100)
    monkeypatch.setattr(sv_mod, "MAX_SECRETS_JSON_BYTES", 500)
    before_sf = sf.read_bytes()
    p_big = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "env", "text": f"BIG={'x' * 600}\n", "dry_run": True},
    )
    assert p_big.status_code == 422
    assert sf.read_bytes() == before_sf

    # Unified backup export/import uses exact {"settings": {"auto_lock_minutes": ...}} shape
    monkeypatch.setattr(sv_mod, "MAX_SECRETS_JSON_BYTES", 16 * 1024 * 1024)
    bk = client.post(
        "/api/v1/vault/backup/export", headers=hdr, json={"passphrase": "BackupPassword!1"}
    ).json()["backup"]
    with vc.paired_gate():
        expected_len = len(
            sv_mod.SecretsVaultService._serialize_payload_bytes(
                vc.secrets_vault._vaults,
                vc.secrets_vault._items,
                vc.secrets_vault._auto_lock_minutes,
            )
        )
    monkeypatch.setattr(sv_mod, "MAX_SECRETS_JSON_BYTES", expected_len)
    pb = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert pb.status_code == 200


# ---------------------------------------------------------------------------
# Codex Implementation Review R3 Regression Tests (#1–#9)
# ---------------------------------------------------------------------------


def test_codex_r3_1_failed_paired_unlock_clears_secrets_ram(tmp_path, monkeypatch):
    """R3 #1 P1: tampered 2FA entry_count during paired unlock must wipe Secrets RAM and timer."""
    now = [4000.0]
    _c, vc, client, _sf, tf = _make_env(tmp_path, monkeypatch, clock=lambda: now[0])
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    assert (
        client.post(
            "/api/v1/totp/entries",
            headers=hdr,
            json={"secret": "JBSWY3DPEHPK3PXP", "issuer": "One"},
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={"type": "note", "title": "Keep", "content": "secret-body"},
        ).status_code
        == 201
    )
    client.post("/api/v1/vault/lock")

    doc = json.loads(tf.read_text(encoding="utf-8"))
    doc["entry_count"] = 2
    tf.write_text(json.dumps(doc, indent=2), encoding="utf-8")

    r_un = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert r_un.status_code == 409
    assert r_un.headers.get("x-vault-reason") == "vault_corrupted"
    assert vc.secrets_vault._master_key is None
    assert vc.secrets_vault._items == {}
    assert vc.secrets_vault._locked is True
    assert vc.totp_vault._master_key is None
    assert vc.totp_vault._entries == {}
    assert vc._vault_sessions == {}
    assert vc._totp_sessions == {}
    assert vc._idle_timer is None
    assert vc._idle_policy_loaded is False

    now[0] += 43_201.0
    assert vc.secrets_vault._master_key is None
    assert vc.secrets_vault._items == {}
    st_after = client.get("/api/v1/vault/status").json()
    assert st_after["locked"] is True and st_after["unlocked_for_client"] is False
    r_un2 = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert r_un2.status_code == 409 and r_un2.headers.get("x-vault-reason") == "vault_corrupted"


def test_codex_r3_3_malformed_csv_quotes_and_column_widths_rejected(tmp_path, monkeypatch):
    """R3 #3 P1: unfinished CSV quotes and wrong column counts are rejected, valid quotes pass."""
    _c, _vc, client, sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    before_sf = sf.read_bytes()

    unclosed = (
        'name,url,username,password,note\nA,https://a.com,u,"unclosed\nB,https://b.com,u2,p2,\n'
    )
    for fmt in ("chrome_csv", "1password_csv"):
        r_bad_q = client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={"format": fmt, "text": unclosed, "dry_run": True},
        )
        assert r_bad_q.status_code == 422
        assert r_bad_q.json()["detail"][0]["code"] == "invalid_csv"

    bad_width_chrome = (
        "name,url,username,password,note\n"
        "Short,https://s.com,u\n"
        "Wide,https://w.com,u,pw,n,extra\n"
        'Good,https://g.com,u,"sec,ret\nline2",ok\n'
    )
    pc = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "chrome_csv", "text": bad_width_chrome, "dry_run": True},
    ).json()
    assert pc["to_import"] == 1
    assert [e["code"] for e in pc["errors"]] == ["invalid_column_count", "invalid_column_count"]
    r_def = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "chrome_csv",
            "text": bad_width_chrome,
            "dry_run": False,
            "preview_token": pc["preview_token"],
        },
    )
    assert r_def.status_code == 422 and sf.read_bytes() == before_sf

    p_skip = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "chrome_csv",
            "text": bad_width_chrome,
            "dry_run": True,
            "skip_invalid": True,
        },
    ).json()
    r_ok = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "chrome_csv",
            "text": bad_width_chrome,
            "dry_run": False,
            "skip_invalid": True,
            "preview_token": p_skip["preview_token"],
        },
    )
    assert r_ok.status_code == 200 and r_ok.json()["imported"] == 1
    items = client.get("/api/v1/vault/items", headers=hdr).json()["items"]
    assert len(items) == 1
    det = client.get(f"/api/v1/vault/items/{items[0]['id']}", headers=hdr).json()
    assert det["password"] == "sec,ret\nline2"


def test_codex_r3_4_emergency_vault_lock_does_not_strand_plaintext_totp(tmp_path, monkeypatch):
    """R3 #4 P2: POST /vault/lock must not strand a standalone plaintext 2FA store."""
    _c, _vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    r_add = client.post(
        "/api/v1/totp/entries",
        json={"secret": "JBSWY3DPEHPK3PXP", "issuer": "PlainRow", "account": "me"},
    )
    assert r_add.status_code == 201
    before_tf = tf.read_bytes()
    assert not sf.exists()

    assert client.post("/api/v1/vault/lock").status_code == 200
    r_list = client.get("/api/v1/totp/entries")
    assert r_list.status_code == 200 and len(r_list.json()["entries"]) == 1
    r_un = client.post("/api/v1/totp/unlock", json={"password": "ignored-plaintext"})
    assert r_un.status_code == 200 and r_un.json()["unlocked_entries"] == 1
    st = client.get("/api/v1/totp/status").json()
    assert st["encrypted"] is False and st["locked"] is False and st["entry_count"] == 1
    assert tf.read_bytes() == before_tf


def test_codex_r3_5_pre_trim_username_and_aligned_title_tag_limits(tmp_path, monkeypatch):
    """R3 #5 P2: pre-trim username checks and aligned title (200) / tag (64) limits across routes."""
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    # CSV username 512 chars vs 512 + trailing space must NOT collapse as duplicate
    u512 = "u" * 512
    csv_u = f"name,url,username,password,note\nA,https://a.com,{u512},pw,\nB,https://a.com,{u512} ,pw,\n"
    pu = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "chrome_csv", "text": csv_u, "dry_run": True},
    ).json()
    assert pu["to_import"] == 1 and pu["skipped_duplicates"] == 0
    assert [e["code"] for e in pu["errors"]] == ["username_too_long"]

    # Create & PATCH note: 200-char title & 64-char tag pass; 201 & 65 return 422
    r_ok = client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={"type": "note", "title": "t" * 200, "tags": ["g" * 64], "content": "ok"},
    )
    assert r_ok.status_code == 201
    iid = r_ok.json()["id"]
    assert (
        client.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={"type": "note", "title": "t" * 201, "content": "bad"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={"type": "note", "title": "badtag", "tags": ["g" * 65], "content": "bad"},
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/api/v1/vault/items/{iid}", headers=hdr, json={"title": "t" * 201}
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/api/v1/vault/items/{iid}", headers=hdr, json={"tags": ["g" * 65]}
        ).status_code
        == 422
    )

    # .env title (200/201) & provider (128/129): preview AND commit at boundary
    p_env = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "env",
            "text": "K=1\n",
            "title": "e" * 200,
            "provider": "p" * 128,
            "dry_run": True,
        },
    )
    assert p_env.status_code == 200
    assert (
        client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={
                "format": "env",
                "text": "K=1\n",
                "title": "e" * 200,
                "provider": "p" * 128,
                "dry_run": False,
                "preview_token": p_env.json()["preview_token"],
            },
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={"format": "env", "text": "K=1\n", "title": "e" * 201, "dry_run": True},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={"format": "env", "text": "K=1\n", "provider": "p" * 129, "dry_run": True},
        ).status_code
        == 422
    )

    # Backup deserializers (VaultFolder.from_dict / SecretItem.from_dict) reject oversized fields
    from src.services.vault.crypto import (
        UNIFIED_BACKUP_AAD,
        VaultValidationError,
        derive_key,
        encrypt_blob,
    )
    from src.services.vault.secrets_vault import SecretItem, VaultFolder

    for bad_folder in (
        {"id": "f1", "name": "n" * 65},
        {"id": "f2", "name": "ok", "icon": "i" * 33},
    ):
        with pytest.raises(VaultValidationError):
            VaultFolder.from_dict(bad_folder)
    with pytest.raises(VaultValidationError):
        SecretItem.from_dict(
            {"id": "i1", "type": "api_key", "title": "ok", "vault_id": "v1", "provider": "p" * 129}
        )
    with pytest.raises(VaultValidationError):
        SecretItem.from_dict({"id": "i2", "type": "note", "title": "t" * 201, "vault_id": "v1"})
    import base64

    bad_payload = {
        "vaults": [{"id": "v1", "name": "Personal"}],
        "items": [
            {
                "id": "i1",
                "type": "api_key",
                "title": "BadProv",
                "vault_id": "v1",
                "provider": "p" * 129,
            }
        ],
        "include_totp": False,
        "totp_entries": None,
    }
    salt = os.urandom(16)
    k = derive_key("BackupPassword!1", salt)
    nonce, ct = encrypt_blob(json.dumps(bad_payload).encode("utf-8"), k, UNIFIED_BACKUP_AAD)
    bad_bk = {
        "format": "ronc-unified-backup",
        "version": 1,
        "encrypted": True,
        "kdf": {
            "name": "scrypt",
            "n": 32768,
            "r": 8,
            "p": 1,
            "salt": base64.b64encode(salt).decode("ascii"),
        },
        "nonce": nonce,
        "ciphertext": ct,
    }
    assert (
        client.post(
            "/api/v1/vault/backup/import",
            headers=hdr,
            json={"backup": bad_bk, "passphrase": "BackupPassword!1", "dry_run": True},
        ).status_code
        == 422
    )


def test_codex_r3_6_unified_restore_purges_expired_trash_and_get_item_filters(
    tmp_path, monkeypatch
):
    """R3 #6 P2: unified restore purges expired local trash before sizing/save; get_item hides expired."""
    from src.services.vault import coordinator as c_mod
    from src.services.vault import secrets_vault as sv_mod

    _c, vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    # Build backup containing 1 live note
    live_note = client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={"type": "note", "title": "Fresh", "content": "live"},
    ).json()
    bk = client.post(
        "/api/v1/vault/backup/export", headers=hdr, json={"passphrase": "BackupPassword!1"}
    ).json()["backup"]
    client.delete(
        f"/api/v1/vault/items/{live_note['id']}", headers=hdr, params={"permanent": "true"}
    )

    # Seed 1 expired (31-day) local trash item
    now = time.time()
    old_ts = now - 31 * 86400.0
    with vc.paired_gate():
        vid = next(iter(vc.secrets_vault._vaults))
        exp_id = vc.secrets_vault.create_item_locked(
            {"type": "note", "title": "ExpiredTrash", "vault_id": vid, "content": "gone"},
            now=old_ts,
        )["id"]
        vc.secrets_vault.delete_item_locked(exp_id, now=old_ts)

    # Expired detail MUST return 404 (consistent with list)
    assert client.get(f"/api/v1/vault/items/{exp_id}", headers=hdr).status_code == 404

    # Under cap=1, unified restore of 1 unrelated note succeeds because expired trash is purged
    monkeypatch.setattr(c_mod, "MAX_SECRETS_ITEMS", 1)
    monkeypatch.setattr(sv_mod, "MAX_SECRETS_ITEMS", 1)
    pv = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert pv.status_code == 200 and pv.json()["items_to_import"] == 1
    cm = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pv.json()["preview_token"],
        },
    )
    assert cm.status_code == 200 and cm.json()["items_imported"] == 1
    with vc.paired_gate():
        assert len(vc.secrets_vault._items) == 1
        assert exp_id not in vc.secrets_vault._items


# ---------------------------------------------------------------------------
# Codex Implementation Review R4 Regression Tests (#1–#8)
# ---------------------------------------------------------------------------


def test_codex_r4_1_confirmed_corruption_persists_until_bytes_change(tmp_path, monkeypatch):
    """R4 #1 P1: confirmed corruption persists across status and unlock calls until bytes change."""
    c, vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    assert (
        client.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={"type": "note", "title": "KeepNote", "content": "secret"},
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/totp/entries",
            headers=hdr,
            json={"secret": "JBSWY3DPEHPK3PXP", "issuer": "Keep2FA"},
        ).status_code
        == 201
    )
    client.post("/api/v1/vault/lock")
    orig_sf = sf.read_bytes()
    orig_tf = tf.read_bytes()

    # Direction A: Secrets item_count tampered 1 -> 2
    s_doc = json.loads(orig_sf.decode("utf-8"))
    s_doc["item_count"] = 2
    bad_sf = json.dumps(s_doc, indent=2).encode("utf-8")
    sf.write_bytes(bad_sf)

    events = [0]
    orig_emit = c.event_bus.emit
    monkeypatch.setattr(
        c.event_bus, "emit", lambda: (events.__setitem__(0, events[0] + 1), orig_emit())
    )

    r_vu = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert r_vu.status_code == 409 and r_vu.headers.get("x-vault-reason") == "vault_corrupted"
    # Immediately attempt 2FA unlock WITHOUT polling status first
    r_tu = client.post("/api/v1/totp/unlock", json={"password": MASTER_PW})
    assert r_tu.status_code == 409 and r_tu.headers.get("x-vault-reason") == "vault_corrupted"
    assert events[0] == 0
    assert vc._vault_sessions == {} and vc._totp_sessions == {}
    assert sf.read_bytes() == bad_sf and tf.read_bytes() == orig_tf

    # Both status endpoints report corrupted: true
    vs = client.get("/api/v1/vault/status").json()
    ts = client.get("/api/v1/totp/status").json()
    assert vs["corrupted"] is True and vs["locked"] is True and vs["unlocked_for_client"] is False
    assert ts["corrupted"] is True and ts["locked"] is True and ts["unlocked_for_client"] is False

    # Protected routes return 423 session_required with unchanged files
    assert client.get("/api/v1/vault/items", headers=hdr).status_code == 423
    assert (
        client.post(
            "/api/v1/vault/resync-totp",
            headers=hdr,
            json={"master_password": MASTER_PW, "old_totp_password": MASTER_PW},
        ).status_code
        == 423
    )
    assert client.get("/api/v1/totp/entries", headers=hdr).status_code == 423
    assert sf.read_bytes() == bad_sf and tf.read_bytes() == orig_tf

    # Repairing exact bytes clears sticky corruption
    sf.write_bytes(orig_sf)
    assert client.get("/api/v1/vault/status").json()["corrupted"] is False
    assert client.get("/api/v1/totp/status").json()["corrupted"] is False
    r_ok = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert r_ok.status_code == 200
    client.post("/api/v1/vault/lock")

    # Direction B: 2FA entry_count tampered 1 -> 2
    t_doc = json.loads(orig_tf.decode("utf-8"))
    t_doc["entry_count"] = 2
    bad_tf = json.dumps(t_doc, indent=2).encode("utf-8")
    tf.write_bytes(bad_tf)
    events[0] = 0

    r_vu_b = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert r_vu_b.status_code == 409 and r_vu_b.headers.get("x-vault-reason") == "vault_corrupted"
    assert client.get("/api/v1/vault/status").json()["corrupted"] is True
    assert client.get("/api/v1/totp/status").json()["corrupted"] is True
    assert client.post("/api/v1/totp/unlock", json={"password": MASTER_PW}).status_code == 409
    assert (
        client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).status_code == 409
    )
    assert client.get("/api/v1/vault/items", headers=hdr).status_code == 423
    assert events[0] == 0
    assert sf.read_bytes() == orig_sf and tf.read_bytes() == bad_tf

    # Repair 2FA bytes -> unlock succeeds
    tf.write_bytes(orig_tf)
    r_ok_b = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert r_ok_b.status_code == 200
    client.post("/api/v1/vault/lock")

    # Separation control: wrong password (403) does not mark corrupt
    assert (
        client.post("/api/v1/vault/unlock", json={"password": "WrongPassword!9"}).status_code == 403
    )
    assert client.get("/api/v1/vault/status").json()["corrupted"] is False
    assert client.get("/api/v1/totp/status").json()["corrupted"] is False

    # Separation control: State F (2FA re-encrypted with different password) stays separate
    other_dir = tmp_path / "state_f_src"
    other_dir.mkdir()
    from src.services.totp.vault import TotpVaultService

    ltv = TotpVaultService(str(other_dir / "totp_vault.json"))
    ltv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Old2FA")
    ltv.set_master_password("OldTotpPass!99")
    tf.write_bytes((other_dir / "totp_vault.json").read_bytes())
    r_sf = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert r_sf.status_code == 200
    assert r_sf.json()["totp_password_mismatch"] is True
    assert r_sf.json()["corrupted"] is False

    # Gatekeeper P2: State F exact-byte recovery clears totp_vault._corrupt_error
    sf_tf_bytes = tf.read_bytes()
    client.post("/api/v1/vault/lock")
    sf_t_doc = json.loads(sf_tf_bytes.decode("utf-8"))
    sf_t_doc["entry_count"] = 2
    tf.write_bytes(json.dumps(sf_t_doc, indent=2).encode("utf-8"))
    assert (
        client.post("/api/v1/totp/unlock", json={"password": "OldTotpPass!99"}).status_code == 409
    )
    assert vc.totp_vault._corrupt_error is not None
    tf.write_bytes(sf_tf_bytes)
    r_sf_rec = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert r_sf_rec.status_code == 200 and r_sf_rec.json()["totp_password_mismatch"] is True
    assert vc.totp_vault._corrupt_error is None
    assert vc.secrets_vault._corrupt_error is None

    # Gatekeeper P2: standalone plaintext 2FA recovers when a dropped corrupt marker is removed
    solo_dir = tmp_path / "solo_marker_rec"
    solo_dir.mkdir()
    _sc, svc_c, solo_client, _s_sf, _s_tf = _make_env(solo_dir, monkeypatch)
    assert (
        solo_client.post(
            "/api/v1/totp/entries",
            json={"secret": "JBSWY3DPEHPK3PXP", "issuer": "SoloKeep"},
        ).status_code
        == 201
    )
    marker = Path(svc_c.marker_path)
    marker.write_bytes(b"{not-valid-json")
    assert svc_c.get_totp_status()["corrupted"] is True
    assert svc_c.totp_vault.status()["corrupted"] is True
    marker.unlink()
    assert svc_c.get_totp_status().get("corrupted", False) is False
    st_solo = svc_c.totp_vault.status()
    assert st_solo.get("corrupted", False) is False and st_solo["entry_count"] == 1
    assert len(svc_c.totp_vault.list_entries()) == 1


def test_codex_r4_2_csv_duplicate_and_missing_headers_rejected(tmp_path, monkeypatch):
    """R4 #2 P1: duplicate normalized CSV headers & missing required columns fail even with skip_invalid."""
    _c, _vc, client, sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    before_sf = sf.read_bytes()

    bad_cases = [
        (
            "chrome_csv",
            "name,url,username,password,Password\nS,https://s.ex,u,,realpw\n",
            "duplicate_csv_header",
        ),
        (
            "1password_csv",
            "title,url,username,password,Password\nS,https://s.ex,u,,realpw\n",
            "duplicate_csv_header",
        ),
        (
            "1password_csv",
            "title,url,website,username,password\nS,https://a.ex,https://b.ex,u,p\n",
            "duplicate_csv_header",
        ),
        (
            "chrome_csv",
            "name,title,url,username,password\nA,B,https://s.ex,u,p\n",
            "duplicate_csv_header",
        ),
        (
            "chrome_csv",
            "name,url,username,password,note,notes\nA,https://s.ex,u,p,x,y\n",
            "duplicate_csv_header",
        ),
        (
            "chrome_csv",
            "name,url,username,passwrod\nS,https://s.ex,u,secret\n",
            "missing_required_csv_columns",
        ),
        ("1password_csv", "title,url,username\nS,https://s.ex,u\n", "missing_required_csv_columns"),
    ]
    for fmt, text, exp_code in bad_cases:
        for skip in (False, True):
            r = client.post(
                "/api/v1/vault/import",
                headers=hdr,
                json={"format": fmt, "text": text, "dry_run": True, "skip_invalid": skip},
            )
            assert r.status_code == 422, f"{fmt} skip={skip}: {r.text}"
            assert r.json()["detail"][0]["code"] == exp_code
    assert sf.read_bytes() == before_sf

    # Valid BOM-prefixed header with an intentionally empty password cell still imports
    bom_csv = "\ufeffname,url,username,password,note\nEmptyPW,https://e.ex,user,,ok\n"
    pv = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "chrome_csv", "text": bom_csv, "dry_run": True},
    )
    assert pv.status_code == 200 and pv.json()["to_import"] == 1 and pv.json()["errors"] == []
    cm = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "chrome_csv",
            "text": bom_csv,
            "dry_run": False,
            "preview_token": pv.json()["preview_token"],
        },
    )
    assert cm.status_code == 200 and cm.json()["imported"] == 1
    items = client.get("/api/v1/vault/items", headers=hdr).json()["items"]
    assert client.get(f"/api/v1/vault/items/{items[0]['id']}", headers=hdr).json()["password"] == ""


def test_codex_r4_3_wrong_type_fields_rejected_and_mixed_backup_preserved(tmp_path, monkeypatch):
    """R4 #3 P1: reject nonempty wrong-type fields on create/PATCH; preserve mixed-type secrets on restore."""
    import base64

    from src.services.vault.crypto import UNIFIED_BACKUP_AAD, derive_key, encrypt_blob

    _c, vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    # Create rejections
    assert (
        client.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={"type": "note", "title": "BadNote", "content": "hi", "password": "oops"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={"type": "login", "title": "BadLogin", "username": "u", "provider": "aws"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={"type": "api_key", "title": "BadKey", "content": "wrong"},
        ).status_code
        == 422
    )

    # Valid app-generated round-trip for all 3 item types
    note = client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={"type": "note", "title": "N1", "content": "body1"},
    )
    assert note.status_code == 201
    login = client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={"type": "login", "title": "L1", "username": "alice", "password": "StrongPassword!1"},
    )
    assert login.status_code == 201
    apikey = client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={
            "type": "api_key",
            "title": "K1",
            "provider": "OpenAI",
            "environment": "staging",
            "credentials": [{"label": "KEY", "env_var": "KEY", "value": "sk-123"}],
        },
    )
    assert apikey.status_code == 201

    # PATCH rejection on existing note
    r_patch = client.patch(
        f"/api/v1/vault/items/{note.json()['id']}",
        headers=hdr,
        json={"password": "should-fail"},
    )
    assert r_patch.status_code == 422
    assert r_patch.json()["detail"][0]["field"] == "password"

    # App-generated backup export -> wipe -> restore -> reopen verifies all 3 items
    bk = client.post(
        "/api/v1/vault/backup/export", headers=hdr, json={"passphrase": "BackupPassword!1"}
    ).json()["backup"]
    for iid in (note.json()["id"], login.json()["id"], apikey.json()["id"]):
        client.delete(f"/api/v1/vault/items/{iid}", headers=hdr, params={"permanent": "true"})
    pv = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": bk, "passphrase": "BackupPassword!1", "dry_run": True},
    ).json()
    assert pv["items_to_import"] == 3 and pv["items_skipped"] == 0
    cm = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pv["preview_token"],
        },
    )
    assert cm.status_code == 200 and cm.json()["items_imported"] == 3
    client.post("/api/v1/vault/lock")
    tok2 = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}
    reopened = {
        i["title"]: i["id"] for i in client.get("/api/v1/vault/items", headers=hdr2).json()["items"]
    }
    assert (
        client.get(f"/api/v1/vault/items/{reopened['N1']}", headers=hdr2).json()["content"]
        == "body1"
    )
    assert (
        client.get(f"/api/v1/vault/items/{reopened['L1']}", headers=hdr2).json()["password"]
        == "StrongPassword!1"
    )
    assert (
        client.get(f"/api/v1/vault/items/{reopened['K1']}", headers=hdr2).json()["environment"]
        == "staging"
    )

    # Legacy/synthetic mixed-type backup: two notes with same title/content but distinct password MUST both import
    with vc.paired_gate():
        vid = next(iter(vc.secrets_vault._vaults))
    mixed_payload = {
        "vaults": [{"id": vid, "name": "Personal"}],
        "items": [
            {
                "id": "m1",
                "type": "note",
                "title": "Mixed",
                "vault_id": vid,
                "content": "same",
                "password": "pwA",
            },
            {
                "id": "m2",
                "type": "note",
                "title": "Mixed",
                "vault_id": vid,
                "content": "same",
                "password": "pwB",
            },
        ],
        "include_totp": False,
        "totp_entries": None,
    }
    salt = os.urandom(16)
    k = derive_key("BackupPassword!1", salt)
    nonce, ct = encrypt_blob(json.dumps(mixed_payload).encode("utf-8"), k, UNIFIED_BACKUP_AAD)
    mixed_bk = {
        "format": "ronc-unified-backup",
        "version": 1,
        "encrypted": True,
        "kdf": {
            "name": "scrypt",
            "n": 32768,
            "r": 8,
            "p": 1,
            "salt": base64.b64encode(salt).decode("ascii"),
        },
        "nonce": nonce,
        "ciphertext": ct,
        "item_count": 2,
        "vault_count": 1,
        "totp_count": 0,
        "include_totp": False,
    }
    mpv = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr2,
        json={"backup": mixed_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    ).json()
    assert mpv["items_to_import"] == 2 and mpv["items_skipped"] == 0
    mcm = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr2,
        json={
            "backup": mixed_bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": mpv["preview_token"],
        },
    ).json()
    assert mcm["items_imported"] == 2 and mcm["items_skipped"] == 0
    all_items = client.get("/api/v1/vault/items", headers=hdr2).json()["items"]
    mixed_pws = sorted(
        client.get(f"/api/v1/vault/items/{i['id']}", headers=hdr2).json()["password"]
        for i in all_items
        if i["title"] == "Mixed"
    )
    assert mixed_pws == ["pwA", "pwB"]


def test_codex_r4_4_env_quoted_trailing_text_rejected(tmp_path, monkeypatch):
    """R4 #4 P1: .env rejects non-comment trailing text after closing quote while preserving valid quotes."""
    _c, _vc, client, sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    before_sf = sf.read_bytes()

    env_text = 'A="one"XYZ\nB="has # hash" # real comment\nC="multi\nline"\nD=plain#value\n'
    pv = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "env", "text": env_text, "dry_run": True},
    ).json()
    assert pv["errors"] == [{"row_index": 1, "code": "invalid_quoted_trailing_text"}]
    r_def = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "env",
            "text": env_text,
            "dry_run": False,
            "preview_token": pv["preview_token"],
        },
    )
    assert r_def.status_code == 422 and sf.read_bytes() == before_sf

    p_skip = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "env", "text": env_text, "dry_run": True, "skip_invalid": True},
    ).json()
    r_skip = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "env",
            "text": env_text,
            "dry_run": False,
            "skip_invalid": True,
            "preview_token": p_skip["preview_token"],
        },
    )
    assert r_skip.status_code == 200 and r_skip.json()["imported"] == 1
    items = client.get("/api/v1/vault/items", headers=hdr).json()["items"]
    creds = {
        c["env_var"]: c["value"]
        for c in client.get(f"/api/v1/vault/items/{items[0]['id']}", headers=hdr).json()[
            "credentials"
        ]
    }
    assert creds == {"B": "has # hash", "C": "multi\nline", "D": "plain#value"}


def test_codex_r4_5_bitwarden_malformed_login_fields_rejected(tmp_path, monkeypatch):
    """R4 #5 P2: non-string/non-object Bitwarden fields produce row errors instead of empty strings."""
    _c, _vc, client, sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    before_sf = sf.read_bytes()

    good_row = {
        "type": 1,
        "name": "Good",
        "login": {"username": None, "password": "", "uris": [{"uri": "https://good.ex"}]},
    }
    bad_rows = [
        (
            {"type": 1, "name": "BadPw", "login": {"username": "u", "password": 0}},
            "invalid_password",
        ),
        (
            {"type": 1, "name": "BadUser", "login": {"username": False, "password": "p"}},
            "invalid_username",
        ),
        ({"type": 1, "name": "BadUriStr", "login": {"uris": ["https://bad.ex"]}}, "invalid_uris"),
        ({"type": 1, "name": "BadUriVal", "login": {"uris": [{"uri": 123}]}}, "invalid_uris"),
        ({"type": 1, "name": "BadLogin", "login": False}, "invalid_login"),
        ({"type": 1, "name": 123, "login": {}}, "invalid_title"),
        ({"type": 2, "name": "BadNotes", "notes": 456}, "invalid_notes"),
    ]
    for bad_row, exp_code in bad_rows:
        payload = json.dumps({"items": [good_row, bad_row]})
        pv = client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={"format": "bitwarden_json", "text": payload, "dry_run": True},
        ).json()
        assert pv["to_import"] == 1
        assert pv["errors"] == [{"row_index": 2, "code": exp_code}]
        r_def = client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={
                "format": "bitwarden_json",
                "text": payload,
                "dry_run": False,
                "preview_token": pv["preview_token"],
            },
        )
        assert r_def.status_code == 422 and sf.read_bytes() == before_sf

    # With skip_invalid=True, only Good survives with null username & empty password preserved
    skip_payload = json.dumps({"items": [good_row, bad_rows[0][0]]})
    ps = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "bitwarden_json",
            "text": skip_payload,
            "dry_run": True,
            "skip_invalid": True,
        },
    ).json()
    rs = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "bitwarden_json",
            "text": skip_payload,
            "dry_run": False,
            "skip_invalid": True,
            "preview_token": ps["preview_token"],
        },
    )
    assert rs.status_code == 200 and rs.json()["imported"] == 1
    det = client.get(
        f"/api/v1/vault/items/{client.get('/api/v1/vault/items', headers=hdr).json()['items'][0]['id']}",
        headers=hdr,
    ).json()
    assert det["username"] == "" and det["password"] == "" and det["urls"] == ["https://good.ex"]


def test_codex_r4_6_remaining_writers_purge_expired_trash_and_skip_noops(tmp_path, monkeypatch):
    """R4 #6 P2: folder create & settings PATCH purge expired trash; no-ops don't write; write errors keep RAM clean."""
    from unittest.mock import patch

    import src.services.vault.secrets_vault as sv_mod

    _c, vc, client, sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    def _seed_live_and_expired():
        now = time.time()
        old_ts = now - 31 * 86400.0
        with vc.paired_gate():
            vid = next(iter(vc.secrets_vault._vaults))
            exp_id = vc.secrets_vault.create_item_locked(
                {"type": "note", "title": "OldTrash", "vault_id": vid, "content": "gone"},
                now=old_ts,
            )["id"]
            vc.secrets_vault.delete_item_locked(exp_id, now=old_ts)
        return exp_id

    client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={"type": "note", "title": "Live", "content": "keep"},
    )
    # 1. Folder create purges expired trash on disk and in backup
    exp1 = _seed_live_and_expired()
    assert (
        client.post("/api/v1/vault/vaults", headers=hdr, json={"name": "Work"}).status_code == 201
    )
    client.post("/api/v1/vault/lock")
    tok = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr = {"X-Vault-Session": tok}
    with vc.paired_gate():
        assert exp1 not in vc.secrets_vault._items and len(vc.secrets_vault._items) == 1
    bk1 = client.post(
        "/api/v1/vault/backup/export", headers=hdr, json={"passphrase": "BackupPassword!1"}
    ).json()["backup"]
    assert bk1["item_count"] == 1

    # 2. Settings PATCH purges expired trash on disk and in backup
    exp2 = _seed_live_and_expired()
    assert (
        client.patch(
            "/api/v1/vault/settings", headers=hdr, json={"auto_lock_minutes": 30}
        ).status_code
        == 200
    )
    client.post("/api/v1/vault/lock")
    tok = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr = {"X-Vault-Session": tok}
    with vc.paired_gate():
        assert exp2 not in vc.secrets_vault._items and len(vc.secrets_vault._items) == 1
    bk2 = client.post(
        "/api/v1/vault/backup/export", headers=hdr, json={"passphrase": "BackupPassword!1"}
    ).json()["backup"]
    assert bk2["item_count"] == 1

    # 3. No-op settings PATCH & no-op vault PATCH write zero bytes
    before_bytes = sf.read_bytes()
    assert (
        client.patch(
            "/api/v1/vault/settings", headers=hdr, json={"auto_lock_minutes": 30}
        ).status_code
        == 200
    )
    work_id = [
        v["id"]
        for v in client.get("/api/v1/vault/vaults", headers=hdr).json()["vaults"]
        if v["name"] == "Work"
    ][0]
    assert (
        client.patch(
            f"/api/v1/vault/vaults/{work_id}", headers=hdr, json={"name": "Work"}
        ).status_code
        == 200
    )
    assert sf.read_bytes() == before_bytes

    # 4. Write failure on create_vault leaves live RAM untouched (expired item still in RAM until write succeeds)
    exp3 = _seed_live_and_expired()
    with (
        patch.object(sv_mod, "atomic_write_bytes", side_effect=OSError("disk full")),
        pytest.raises(OSError),
    ):
        vc.create_vault(tok, "WillFail")
    with vc.paired_gate():
        assert exp3 in vc.secrets_vault._items
        assert all(v.name != "WillFail" for v in vc.secrets_vault._vaults.values())


def test_codex_r4_7_backup_outer_headers_checked_against_decoded_source(tmp_path, monkeypatch):
    """R4 #7 P2: mismatched outer backup counts / include_totp fail with 400; omitted optional headers pass."""
    c, _vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    assert (
        client.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={"type": "note", "title": "InvNote", "content": "x"},
        ).status_code
        == 201
    )
    bk = client.post(
        "/api/v1/vault/backup/export", headers=hdr, json={"passphrase": "BackupPassword!1"}
    ).json()["backup"]
    before_sf, before_tf = sf.read_bytes(), tf.read_bytes()

    events = [0]
    orig_emit = c.event_bus.emit
    monkeypatch.setattr(
        c.event_bus, "emit", lambda: (events.__setitem__(0, events[0] + 1), orig_emit())
    )

    for field, bad_val in (
        ("item_count", 7),
        ("item_count", True),
        ("vault_count", 9),
        ("totp_count", 3),
        ("include_totp", False),
    ):
        bad_bk = {**bk, field: bad_val}
        r = client.post(
            "/api/v1/vault/backup/import",
            headers=hdr,
            json={"backup": bad_bk, "passphrase": "BackupPassword!1", "dry_run": True},
        )
        assert r.status_code == 400, f"{field}={bad_val}: {r.text}"
        assert r.json()["detail"] == "vault_corrupted"
    assert events[0] == 0 and sf.read_bytes() == before_sf and tf.read_bytes() == before_tf

    # Older backup omitting optional outer headers still restores cleanly
    minimal_bk = {
        k: v
        for k, v in bk.items()
        if k not in ("item_count", "vault_count", "totp_count", "include_totp")
    }
    r_ok = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": minimal_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert r_ok.status_code == 200


def test_codex_r4_8_backup_rejects_unknown_environment(tmp_path, monkeypatch):
    """R4 #8 P2: unsupported environment in backup returns 422 invalid_environment; absent defaults to prod."""
    import base64

    from src.services.vault.crypto import UNIFIED_BACKUP_AAD, derive_key, encrypt_blob

    _c, _vc, client, sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    before_sf = sf.read_bytes()

    def _make_env_bk(env_value, *, include_env=True):
        item = {"id": "k1", "type": "api_key", "title": "EnvKey", "vault_id": "v1"}
        if include_env:
            item["environment"] = env_value
        payload = {
            "vaults": [{"id": "v1", "name": "Personal"}],
            "items": [item],
            "include_totp": False,
            "totp_entries": None,
        }
        salt = os.urandom(16)
        k = derive_key("BackupPassword!1", salt)
        nonce, ct = encrypt_blob(json.dumps(payload).encode("utf-8"), k, UNIFIED_BACKUP_AAD)
        return {
            "format": "ronc-unified-backup",
            "version": 1,
            "encrypted": True,
            "kdf": {
                "name": "scrypt",
                "n": 32768,
                "r": 8,
                "p": 1,
                "salt": base64.b64encode(salt).decode("ascii"),
            },
            "nonce": nonce,
            "ciphertext": ct,
            "item_count": 1,
            "vault_count": 1,
            "totp_count": 0,
            "include_totp": False,
        }

    bad_bk = _make_env_bk("test-lab")
    r_bad = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": bad_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert r_bad.status_code == 422
    assert r_bad.json()["detail"][0]["code"] == "invalid_environment"
    assert sf.read_bytes() == before_sf

    # Valid explicit staging
    good_bk = _make_env_bk("staging")
    pg = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": good_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    ).json()
    cg = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": good_bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pg["preview_token"],
        },
    )
    assert cg.status_code == 200 and cg.json()["items_imported"] == 1

    # Absent environment defaults to prod
    absent_bk = _make_env_bk(None, include_env=False)
    pa = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": absent_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    ).json()
    ca = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": absent_bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pa["preview_token"],
        },
    )
    assert ca.status_code == 200 and ca.json()["items_imported"] == 1
    envs = sorted(
        i["environment"] for i in client.get("/api/v1/vault/items", headers=hdr).json()["items"]
    )
    assert envs == ["prod", "staging"]


# ---------------------------------------------------------------------------
# Codex Implementation Review R5 Regression Tests (#1–#8)
# ---------------------------------------------------------------------------


def test_codex_r5_1_temporary_absence_retains_confirmed_corruption(tmp_path, monkeypatch):
    """R5 #1 P1: temporary absence must keep confirmed bad digest; returning same bad bytes stays blocked."""
    _c, vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    assert (
        client.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={"type": "note", "title": "SeedNote", "content": "ok"},
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/totp/entries",
            headers=hdr,
            json={"secret": "JBSWY3DPEHPK3PXP", "issuer": "One"},
        ).status_code
        == 201
    )
    client.post("/api/v1/vault/lock")

    good_sf_bytes = sf.read_bytes()
    s_doc = json.loads(good_sf_bytes.decode("utf-8"))
    s_doc["item_count"] = 2
    bad_sf_bytes = json.dumps(s_doc, indent=2).encode("utf-8")
    sf.write_bytes(bad_sf_bytes)

    r_u = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert r_u.status_code == 409
    assert client.get("/api/v1/vault/status").json()["corrupted"] is True

    # Temporarily move Secrets aside while marker remains, poll status once
    aside = tmp_path / "secrets_aside.json"
    sf.rename(aside)
    gap_st = client.get("/api/v1/vault/status").json()
    assert gap_st["corrupted"] is False
    assert vc._disk_state == "missing_secrets_partner"

    # Returning the EXACT SAME damaged bytes must immediately block again
    aside.rename(sf)
    ret_st = client.get("/api/v1/vault/status").json()
    assert ret_st["corrupted"] is True
    assert client.post("/api/v1/totp/unlock", json={"password": MASTER_PW}).status_code == 409
    assert sf.read_bytes() == bad_sf_bytes

    # Genuine repaired bytes clear corruption and reopen cleanly
    sf.write_bytes(good_sf_bytes)
    assert client.get("/api/v1/vault/status").json()["corrupted"] is False
    r_ok = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert r_ok.status_code == 200
    hdr2 = {"X-Vault-Session": r_ok.json()["session_token"]}
    assert (
        client.post(
            "/api/v1/totp/entries",
            headers=hdr2,
            json={"secret": "NB2HI4DTHIXS6Y3P", "issuer": "Two"},
        ).status_code
        == 201
    )
    assert len(client.get("/api/v1/totp/entries", headers=hdr2).json()["entries"]) == 2

    # Control: unchanged standalone plaintext recovery clears cleanly when bad marker is removed
    c2, _vc2, client2, sf2, tf2 = _make_env(tmp_path / "plain_ctrl", monkeypatch)
    del c2
    marker2 = sf2.parent / ".ronc_vault_paired.json"
    from src.services.totp.vault import TotpVaultService

    plain_tv = TotpVaultService(str(tf2))
    plain_tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="PlainOne")
    plain_bytes = tf2.read_bytes()
    marker2.write_text("{bad-json", encoding="utf-8")
    assert client2.get("/api/v1/vault/status").json()["corrupted"] is True
    marker2.unlink()
    st_p = client2.get("/api/v1/vault/status").json()
    assert st_p["corrupted"] is False and st_p["setup_state"] == "state_a"
    assert len(client2.get("/api/v1/totp/entries").json()["entries"]) == 1
    assert tf2.read_bytes() == plain_bytes


def _wrap_test_unified_backup(payload: dict, passphrase: str = "BackupPassword!1") -> dict:
    import base64

    from src.services.vault.crypto import UNIFIED_BACKUP_AAD, derive_key, encrypt_blob

    salt = os.urandom(16)
    k = derive_key(passphrase, salt)
    nonce, ct = encrypt_blob(json.dumps(payload).encode("utf-8"), k, UNIFIED_BACKUP_AAD)
    vaults = payload.get("vaults")
    items = payload.get("items")
    totp = payload.get("totp_entries")
    inc_totp = bool(payload.get("include_totp", totp is not None))
    return {
        "format": "ronc-unified-backup",
        "version": 1,
        "encrypted": True,
        "kdf": {
            "name": "scrypt",
            "n": 32768,
            "r": 8,
            "p": 1,
            "salt": base64.b64encode(salt).decode("ascii"),
        },
        "nonce": nonce,
        "ciphertext": ct,
        "vault_count": len(vaults) if isinstance(vaults, list) else 0,
        "item_count": len(items) if isinstance(items, list) else 0,
        "totp_count": len(totp) if isinstance(totp, list) else 0,
        "include_totp": inc_totp,
    }


def test_codex_r5_2_env_unquoted_inline_comments(tmp_path, monkeypatch):
    """R5 #2 P1: unquoted .env strips whitespace-delimited '#' comments; preserves literals & no expansion."""
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    env_text = (
        "\ufeffA=alpha # comment\n"
        "B=beta#literal\n"
        'C="gamma # literal" # comment\n'
        "D= # empty comment\n"
        "E=#leading\n"
        "F=$A # keep dollar literal\n"
    )
    pv = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "env", "text": env_text, "title": "EnvComments", "dry_run": True},
    )
    assert pv.status_code == 200 and pv.json()["errors"] == []
    cm = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "env",
            "text": env_text,
            "title": "EnvComments",
            "dry_run": False,
            "preview_token": pv.json()["preview_token"],
        },
    )
    assert cm.status_code == 200 and cm.json()["imported"] == 1
    client.post("/api/v1/vault/lock")
    tok2 = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}
    iid = client.get("/api/v1/vault/items", headers=hdr2).json()["items"][0]["id"]
    creds = {
        c["env_var"]: c["value"]
        for c in client.get(f"/api/v1/vault/items/{iid}", headers=hdr2).json()["credentials"]
    }
    assert creds == {
        "A": "alpha",
        "B": "beta#literal",
        "C": "gamma # literal",
        "D": "",
        "E": "#leading",
        "F": "$A",
    }


def test_codex_r5_3_csv_bom_quoted_headers(tmp_path, monkeypatch):
    """R5 #3 P2: UTF-8 BOM before quoted CSV headers succeeds for both 1Password and Chrome CSV."""
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    for fmt, csv_text, title in (
        (
            "1password_csv",
            '\ufeff"title","url","username","password"\n"OneP","https://1p.test","u1",""\n',
            "OneP",
        ),
        (
            "chrome_csv",
            '\ufeff"name","url","username","password"\n"Chr","https://chr.test","u2",""\n',
            "Chr",
        ),
    ):
        pv = client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={"format": fmt, "text": csv_text, "dry_run": True},
        )
        assert pv.status_code == 200 and pv.json()["errors"] == [], f"{fmt}: {pv.text}"
        cm = client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={
                "format": fmt,
                "text": csv_text,
                "dry_run": False,
                "preview_token": pv.json()["preview_token"],
            },
        )
        assert cm.status_code == 200 and cm.json()["imported"] == 1
        assert any(
            i["title"] == title
            for i in client.get("/api/v1/vault/items", headers=hdr).json()["items"]
        )


def test_codex_r5_4_bitwarden_strict_types_and_note_with_login(tmp_path, monkeypatch):
    """R5 #4 P2: reject note with populated login and non-exact type/favorite/field.type codes."""
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    bw_doc = {
        "items": [
            {
                "type": 2,
                "name": "NoteWithLogin",
                "notes": "body",
                "login": {"username": "u", "password": "secret"},
            },
            {"type": True, "name": "BoolType", "login": {"username": "u", "password": "p"}},
            {"type": 1.0, "name": "FloatType", "login": {"username": "u", "password": "p"}},
            {
                "type": 1,
                "name": "StrFav",
                "favorite": "false",
                "login": {"username": "u", "password": "p"},
            },
            {
                "type": 1,
                "name": "StrFieldType",
                "fields": [{"name": "k", "value": "v", "type": "1"}],
                "login": {"username": "u", "password": "p"},
            },
            {
                "type": 2,
                "name": "ValidNote",
                "notes": "keep me",
                "favorite": None,
                "login": {"username": None, "password": None, "uris": []},
                "fields": [{"name": "f", "value": "v", "type": None}],
            },
        ]
    }
    bw_text = json.dumps(bw_doc)
    pv = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "bitwarden_json", "text": bw_text, "dry_run": True},
    )
    assert pv.status_code == 200
    err_codes = {e["row_index"]: e["code"] for e in pv.json()["errors"]}
    assert err_codes == {
        1: "invalid_login_for_note",
        2: "unsupported_bitwarden_type",
        3: "unsupported_bitwarden_type",
        4: "invalid_favorite",
        5: "invalid_fields",
    }
    # Default commit rejects invalid rows
    r_def = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "bitwarden_json",
            "text": bw_text,
            "dry_run": False,
            "preview_token": pv.json()["preview_token"],
        },
    )
    assert r_def.status_code == 422

    # Explicit skip_invalid imports only the valid row
    pv_s = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "bitwarden_json", "text": bw_text, "dry_run": True, "skip_invalid": True},
    )
    cm_s = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "bitwarden_json",
            "text": bw_text,
            "dry_run": False,
            "skip_invalid": True,
            "preview_token": pv_s.json()["preview_token"],
        },
    )
    assert cm_s.status_code == 200 and cm_s.json()["imported"] == 1
    items = client.get("/api/v1/vault/items", headers=hdr).json()["items"]
    assert [i["title"] for i in items] == ["ValidNote"]


def test_codex_r5_5_password_rotation_purges_expired_trash(tmp_path, monkeypatch):
    """R5 #5 P2: password rotation purges trash >= 30d while keeping 30d - 1s and revoking old session."""
    import src.services.vault.coordinator as c_mod
    from src.services.vault.secrets_vault import TRASH_RETENTION_SECONDS

    _c, vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    t_now = 1_800_000_000.0
    monkeypatch.setattr(c_mod.time, "time", lambda: t_now)
    with vc.paired_gate():
        vid = next(iter(vc.secrets_vault._vaults))
        keep_id = vc.secrets_vault.create_item_locked(
            {"type": "note", "title": "KeepEdge", "vault_id": vid, "content": "a"},
            now=t_now - TRASH_RETENTION_SECONDS - 10,
        )["id"]
        exp_id = vc.secrets_vault.create_item_locked(
            {"type": "note", "title": "ExactExp", "vault_id": vid, "content": "b"},
            now=t_now - TRASH_RETENTION_SECONDS - 10,
        )["id"]
        vc.secrets_vault.delete_item_locked(keep_id, now=t_now - TRASH_RETENTION_SECONDS + 1)
        vc.secrets_vault.delete_item_locked(exp_id, now=t_now - TRASH_RETENTION_SECONDS)

    new_pw = "RotatedMaster!42"
    r_rot = client.post(
        "/api/v1/vault/password",
        headers=hdr,
        json={"current_password": MASTER_PW, "new_password": new_pw},
    )
    assert r_rot.status_code == 200
    assert client.get("/api/v1/vault/items", headers=hdr).status_code == 423

    tok2 = client.post("/api/v1/vault/unlock", json={"password": new_pw}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}
    with vc.paired_gate():
        assert keep_id in vc.secrets_vault._items
        assert exp_id not in vc.secrets_vault._items
    bk = client.post(
        "/api/v1/vault/backup/export", headers=hdr2, json={"passphrase": "BackupPassword!1"}
    ).json()["backup"]
    assert bk["item_count"] == 1


def test_codex_r5_6_backup_rejects_non_list_sections(tmp_path, monkeypatch):
    """R5 #6 P2: non-list supplied backup sections fail 400 vault_corrupted with zero writes/events."""
    c, _vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    before_sf, before_tf = sf.read_bytes(), tf.read_bytes()
    events = [0]
    orig_emit = c.event_bus.emit
    monkeypatch.setattr(
        c.event_bus, "emit", lambda: (events.__setitem__(0, events[0] + 1), orig_emit())
    )
    for bad_payload in (
        {"vaults": [{"id": "f1", "name": "NewF"}], "items": {}, "include_totp": False},
        {"vaults": [{"id": "f1", "name": "NewF"}], "items": False, "include_totp": False},
        {"vaults": [{"id": "f1", "name": "NewF"}], "items": None, "include_totp": False},
        {"vaults": {}, "items": [], "include_totp": False},
    ):
        bk = _wrap_test_unified_backup(bad_payload)
        r = client.post(
            "/api/v1/vault/backup/import",
            headers=hdr,
            json={"backup": bk, "passphrase": "BackupPassword!1", "dry_run": True},
        )
        assert r.status_code == 400, f"{bad_payload}: {r.text}"
        assert r.json()["detail"] == "vault_corrupted"
    assert events[0] == 0 and sf.read_bytes() == before_sf and tf.read_bytes() == before_tf


def test_codex_r5_7_backup_rejects_unknown_source_vault_id(tmp_path, monkeypatch):
    """R5 #7 P2: item referencing unknown source vault_id fails 422 instead of moving to Personal."""
    c, _vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    before_sf, before_tf = sf.read_bytes(), tf.read_bytes()
    events = [0]
    orig_emit = c.event_bus.emit
    monkeypatch.setattr(
        c.event_bus, "emit", lambda: (events.__setitem__(0, events[0] + 1), orig_emit())
    )
    bad_bk = _wrap_test_unified_backup(
        {
            "vaults": [{"id": "f", "name": "Work"}],
            "items": [
                {"id": "k1", "type": "api_key", "title": "OrphanKey", "vault_id": "not-in-source"}
            ],
            "include_totp": False,
        }
    )
    r = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": bad_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert r.status_code == 422
    assert r.json()["detail"] == [{"code": "unknown_source_vault_id", "field": "vault_id"}]
    assert events[0] == 0 and sf.read_bytes() == before_sf and tf.read_bytes() == before_tf

    # Valid folder ID collision remapping still passes
    local_personal_id = client.get("/api/v1/vault/vaults", headers=hdr).json()["vaults"][0]["id"]
    ok_bk = _wrap_test_unified_backup(
        {
            "vaults": [{"id": local_personal_id, "name": "DifferentName"}],
            "items": [
                {"id": "n1", "type": "note", "title": "Remapped", "vault_id": local_personal_id}
            ],
            "include_totp": False,
        }
    )
    pv = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": ok_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert pv.status_code == 200 and pv.json()["items_to_import"] == 1
    cm = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": ok_bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pv.json()["preview_token"],
        },
    )
    assert cm.status_code == 200 and cm.json()["items_imported"] == 1
    vaults_by_id = {
        v["id"]: v["name"] for v in client.get("/api/v1/vault/vaults", headers=hdr).json()["vaults"]
    }
    items = client.get("/api/v1/vault/items", headers=hdr).json()["items"]
    assert vaults_by_id[items[0]["vault_id"]] == "DifferentName"


def test_codex_r5_8_backup_rejects_non_string_and_non_bool_fields(tmp_path, monkeypatch):
    """R5 #8 P2: malformed backup strings/booleans fail 422 before coercion; empty strings & mixed records work."""
    _c, _vc, client, sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    before_sf = sf.read_bytes()

    base_item = {"id": "i1", "type": "login", "title": "Acct", "vault_id": "v1"}
    bad_mutations = [
        ({"password": 0}, "invalid_password"),
        ({"username": False}, "invalid_username"),
        ({"archived": "false"}, "invalid_archived"),
        ({"favorite": "false"}, "invalid_favorite"),
        ({"totp_entry_id": 123}, "invalid_totp_entry_id"),
        ({"custom_fields": [{"name": "k", "value": 99}]}, "invalid_custom_fields"),
        (
            {"custom_fields": [{"name": "k", "value": "v", "concealed": "true"}]},
            "invalid_custom_fields",
        ),
        ({"credentials": [{"label": "k", "env_var": "K", "value": 99}]}, "invalid_credentials"),
        (
            {"credentials": [{"label": "k", "env_var": "K", "value": "v", "concealed": "false"}]},
            "invalid_credentials",
        ),
    ]
    for patch_dict, expected_code in bad_mutations:
        bk = _wrap_test_unified_backup(
            {
                "vaults": [{"id": "v1", "name": "Personal"}],
                "items": [{**base_item, **patch_dict}],
                "include_totp": False,
            }
        )
        r = client.post(
            "/api/v1/vault/backup/import",
            headers=hdr,
            json={"backup": bk, "passphrase": "BackupPassword!1", "dry_run": True},
        )
        assert r.status_code == 422, f"{patch_dict}: {r.text}"
        assert r.json()["detail"][0]["code"] == expected_code
    assert sf.read_bytes() == before_sf

    # Valid empty credentials + two distinct mixed legacy records still both import
    ok_bk = _wrap_test_unified_backup(
        {
            "vaults": [{"id": "v1", "name": "Personal"}],
            "items": [
                {
                    "id": "e1",
                    "type": "login",
                    "title": "EmptyCreds",
                    "vault_id": "v1",
                    "username": "",
                    "password": "",
                    "archived": True,
                },
                {
                    "id": "m1",
                    "type": "note",
                    "title": "Mixed",
                    "vault_id": "v1",
                    "content": "same",
                    "password": "pwA",
                },
                {
                    "id": "m2",
                    "type": "note",
                    "title": "Mixed",
                    "vault_id": "v1",
                    "content": "same",
                    "password": "pwB",
                },
            ],
            "include_totp": False,
        }
    )
    pv = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": ok_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert pv.status_code == 200 and pv.json()["items_to_import"] == 3
    cm = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": ok_bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pv.json()["preview_token"],
        },
    )
    assert cm.status_code == 200 and cm.json()["items_imported"] == 3


def test_codex_r6_1_reject_populated_otp_fields_before_dedup(tmp_path, monkeypatch):
    """R6 #1 P1: populated OTP fields must fail before duplicate detection without echoing URIs."""
    _c, _vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    otp_a = "otpauth://totp/Example:u@example.test?secret=JBSWY3DPEHPK3PXP&issuer=Example"
    otp_b = "otpauth://totp/Example:u@example.test?secret=KRSXG5CTMVRXEZLU&issuer=Example"

    bw_doc = {
        "items": [
            {
                "type": 1,
                "name": "SameLogin",
                "login": {
                    "username": "u@example.test",
                    "password": "pw",
                    "uris": [{"uri": "https://example.test"}],
                    "totp": otp_a,
                },
            },
            {
                "type": 1,
                "name": "SameLogin",
                "login": {
                    "username": "u@example.test",
                    "password": "pw",
                    "uris": [{"uri": "https://example.test"}],
                    "totp": otp_b,
                },
            },
        ]
    }
    cases = [
        ("bitwarden_json", json.dumps(bw_doc)),
        (
            "1password_csv",
            f"title,url,username,password,OTPAuth\n"
            f"SameLogin,https://example.test,u@example.test,pw,{otp_a}\n"
            f"SameLogin,https://example.test,u@example.test,pw,{otp_b}\n",
        ),
        (
            "1password_csv",
            f"title,url,username,password,One-time password\n"
            f"SameLogin,https://example.test,u@example.test,pw,{otp_a}\n"
            f"SameLogin,https://example.test,u@example.test,pw,{otp_b}\n",
        ),
        (
            "chrome_csv",
            f"name,url,username,password,OTPAuth\n"
            f"SameLogin,https://example.test,u@example.test,pw,{otp_a}\n"
            f"SameLogin,https://example.test,u@example.test,pw,{otp_b}\n",
        ),
    ]
    before_sf = sf.read_bytes()
    before_tf = tf.read_bytes()
    for fmt, payload in cases:
        pv = client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={"format": fmt, "text": payload, "dry_run": True},
        )
        assert pv.status_code == 200
        body = pv.json()
        assert body["to_import"] == 0, f"{fmt}: {body}"
        assert body["skipped_duplicates"] == 0, f"{fmt}: {body}"
        assert {e["row_index"]: e["code"] for e in body["errors"]} == {
            1: "unsupported_otp_field",
            2: "unsupported_otp_field",
        }
        assert otp_a not in pv.text and otp_b not in pv.text
        cm = client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={
                "format": fmt,
                "text": payload,
                "dry_run": False,
                "preview_token": body["preview_token"],
            },
        )
        assert cm.status_code == 422
        assert otp_a not in cm.text and otp_b not in cm.text
        assert sf.read_bytes() == before_sf and tf.read_bytes() == before_tf

    # Mixed batch: empty OTP stays valid; non-string Bitwarden login.totp rejected;
    # explicit skip_invalid imports only the valid row.
    mixed_bw = json.dumps(
        {
            "items": [
                {
                    "type": 1,
                    "name": "HasOtp",
                    "login": {"username": "u", "password": "p", "totp": otp_a},
                },
                {
                    "type": 1,
                    "name": "BadTotpType",
                    "login": {"username": "u", "password": "p", "totp": 123},
                },
                {
                    "type": 1,
                    "name": "EmptyTotp",
                    "login": {"username": "u", "password": "p", "totp": "   "},
                },
                {
                    "type": 1,
                    "name": "NullTotp",
                    "login": {"username": "u2", "password": "p", "totp": None},
                },
            ]
        }
    )
    pv_m = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "bitwarden_json", "text": mixed_bw, "dry_run": True, "skip_invalid": True},
    )
    assert pv_m.status_code == 200
    assert pv_m.json()["to_import"] == 2
    assert {e["row_index"]: e["code"] for e in pv_m.json()["errors"]} == {
        1: "unsupported_otp_field",
        2: "invalid_login",
    }
    assert otp_a not in pv_m.text
    cm_m = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "bitwarden_json",
            "text": mixed_bw,
            "dry_run": False,
            "skip_invalid": True,
            "preview_token": pv_m.json()["preview_token"],
        },
    )
    assert cm_m.status_code == 200 and cm_m.json()["imported"] == 2
    assert otp_a not in cm_m.text

    # Dual OTP columns in 1Password CSV must both be checked (not shadowed by first column).
    dual_csv = (
        "title,url,username,password,OTPAuth,One-time password\n"
        f"EmptyOk,https://ok.test,u,p,,\n"
        f"SecondColOtp,https://bad.test,u,p,,{otp_b}\n"
    )
    pv_d = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "1password_csv", "text": dual_csv, "dry_run": True, "skip_invalid": True},
    )
    assert pv_d.status_code == 200
    assert pv_d.json()["to_import"] == 1
    assert {e["row_index"]: e["code"] for e in pv_d.json()["errors"]} == {
        2: "unsupported_otp_field"
    }
    assert otp_b not in pv_d.text
    cm_d = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "1password_csv",
            "text": dual_csv,
            "dry_run": False,
            "skip_invalid": True,
            "preview_token": pv_d.json()["preview_token"],
        },
    )
    assert cm_d.status_code == 200 and cm_d.json()["imported"] == 1

    # Reopen after lock/unlock: only the 3 valid non-OTP logins exist.
    client.post("/api/v1/vault/lock", headers=hdr)
    tok2 = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    titles = sorted(
        i["title"]
        for i in client.get("/api/v1/vault/items", headers={"X-Vault-Session": tok2}).json()[
            "items"
        ]
    )
    assert titles == ["EmptyOk", "EmptyTotp", "NullTotp"]


def test_codex_r6_2_env_cr_crlf_lf_boundaries_and_quoted_newlines(tmp_path, monkeypatch):
    """R6 #2 P1: .env parser must handle CR, CRLF, and LF outside quotes while keeping quoted newlines."""
    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    env_cases = [
        (
            "CRComments",
            "FIRST=one # comment\rSECOND=two\rTHIRD=three\r",
            {"FIRST": "one", "SECOND": "two", "THIRD": "three"},
        ),
        (
            "CRNoComment",
            "X=one\rY=two\r",
            {"X": "one", "Y": "two"},
        ),
        (
            "QuotedCR",
            "Q=\"line1\rline2\" # trailing\rS='a\r\nb'\rNEXT=ok\r",
            {"Q": "line1\rline2", "S": "a\r\nb", "NEXT": "ok"},
        ),
        (
            "CRLFControl",
            "A=1 # c1\r\n# full comment\rB=2\r\n",
            {"A": "1", "B": "2"},
        ),
    ]
    for title, text, _expected in env_cases:
        pv = client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={"format": "env", "title": title, "text": text, "dry_run": True},
        )
        assert pv.status_code == 200 and pv.json()["errors"] == [], f"{title}: {pv.text}"
        cm = client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={
                "format": "env",
                "title": title,
                "text": text,
                "dry_run": False,
                "preview_token": pv.json()["preview_token"],
            },
        )
        assert cm.status_code == 200 and cm.json()["imported"] == 1

    # Quoted trailing junk before standalone CR rejects row 1 while row 2 parses with skip_invalid.
    bad_text = 'BAD="v" junk\rOK=1\r'
    pv_bad = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "env", "title": "BadTailCR", "text": bad_text, "dry_run": True},
    )
    assert pv_bad.status_code == 200
    assert {e["row_index"]: e["code"] for e in pv_bad.json()["errors"]} == {
        1: "invalid_quoted_trailing_text"
    }
    pv_skip = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "env",
            "title": "BadTailCR",
            "text": bad_text,
            "dry_run": True,
            "skip_invalid": True,
        },
    )
    cm_skip = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "env",
            "title": "BadTailCR",
            "text": bad_text,
            "dry_run": False,
            "skip_invalid": True,
            "preview_token": pv_skip.json()["preview_token"],
        },
    )
    assert cm_skip.status_code == 200 and cm_skip.json()["imported"] == 1

    client.post("/api/v1/vault/lock", headers=hdr)
    tok2 = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}
    items = {
        i["title"]: i["id"] for i in client.get("/api/v1/vault/items", headers=hdr2).json()["items"]
    }
    for title, _text, expected in env_cases:
        detail = client.get(f"/api/v1/vault/items/{items[title]}", headers=hdr2).json()
        got = {c["env_var"]: c["value"] for c in detail["credentials"]}
        assert got == expected, f"{title}: {got!r} != {expected!r}"
    bad_detail = client.get(f"/api/v1/vault/items/{items['BadTailCR']}", headers=hdr2).json()
    assert {c["env_var"]: c["value"] for c in bad_detail["credentials"]} == {"OK": "1"}


def test_codex_r6_3_backup_reject_non_single_segment_route_ids(tmp_path, monkeypatch):
    """R6 #3 P2: backups must reject folder/item/TOTP IDs that cannot occupy a single URL segment."""
    _c, _vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    before_sf = sf.read_bytes()
    before_tf = tf.read_bytes()

    bad_cases = [
        (
            {
                "vaults": [{"id": "f-two/parts", "name": "BadFolder"}],
                "items": [
                    {
                        "id": "i-ok",
                        "type": "note",
                        "title": "N",
                        "vault_id": "f-two/parts",
                        "content": "c",
                    }
                ],
                "include_totp": False,
            },
            "invalid_vault_id",
        ),
        (
            {
                "vaults": [{"id": "..", "name": "DotDot"}],
                "items": [],
                "include_totp": False,
            },
            "invalid_vault_id",
        ),
        (
            {
                "vaults": [{"id": "f-bad\\seg", "name": "Backslash"}],
                "items": [],
                "include_totp": False,
            },
            "invalid_vault_id",
        ),
        (
            {
                "vaults": [{"id": "f?x=1", "name": "Query"}],
                "items": [],
                "include_totp": False,
            },
            "invalid_vault_id",
        ),
        (
            {
                "vaults": [{"id": "f-ok", "name": "GoodFolder"}],
                "items": [
                    {
                        "id": "i-two/parts",
                        "type": "note",
                        "title": "BadItem",
                        "vault_id": "f-ok",
                        "content": "c",
                    }
                ],
                "include_totp": False,
            },
            "invalid_item_id",
        ),
        (
            {
                "vaults": [{"id": "f-ok", "name": "GoodFolder"}],
                "items": [
                    {
                        "id": ".",
                        "type": "note",
                        "title": "DotItem",
                        "vault_id": "f-ok",
                        "content": "c",
                    }
                ],
                "include_totp": False,
            },
            "invalid_item_id",
        ),
        (
            {
                "vaults": [{"id": "f-ok", "name": "GoodFolder"}],
                "items": [
                    {
                        "id": "i%2F2",
                        "type": "note",
                        "title": "PctItem",
                        "vault_id": "f-ok",
                        "content": "c",
                    }
                ],
                "include_totp": False,
            },
            "invalid_item_id",
        ),
        (
            {
                "vaults": [{"id": "f-ok", "name": "GoodFolder"}],
                "items": [],
                "totp_entries": [
                    {
                        "id": "t-two/parts",
                        "issuer": "Ex",
                        "account": "u",
                        "secret": "JBSWY3DPEHPK3PXP",
                        "otp_type": "totp",
                        "algorithm": "SHA1",
                        "digits": 6,
                        "period": 30,
                    }
                ],
                "include_totp": True,
            },
            "invalid_entry_id",
        ),
    ]
    for payload, expected_code in bad_cases:
        bk = _wrap_test_unified_backup(payload)
        for dry_run in (True, False):
            r = client.post(
                "/api/v1/vault/backup/import",
                headers=hdr,
                json={"backup": bk, "passphrase": "BackupPassword!1", "dry_run": dry_run},
            )
            assert r.status_code == 422, f"{expected_code} dry={dry_run}: {r.status_code} {r.text}"
            assert r.json()["detail"][0]["code"] == expected_code
        assert sf.read_bytes() == before_sf and tf.read_bytes() == before_tf

    # Valid IDs + collision remapping restore cleanly and remain manageable via REST after reopen.
    good_bk = _wrap_test_unified_backup(
        {
            "vaults": [{"id": "f-ok", "name": "RestoredFolder"}],
            "items": [
                {
                    "id": "i-ok",
                    "type": "note",
                    "title": "RestoredItem",
                    "vault_id": "f-ok",
                    "content": "hello",
                }
            ],
            "totp_entries": [
                {
                    "id": "t-ok",
                    "issuer": "Ex",
                    "account": "u",
                    "secret": "JBSWY3DPEHPK3PXP",
                    "otp_type": "totp",
                    "algorithm": "SHA1",
                    "digits": 6,
                    "period": 30,
                }
            ],
            "include_totp": True,
        }
    )
    pv = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": good_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert pv.status_code == 200
    cm = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": good_bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pv.json()["preview_token"],
        },
    )
    assert cm.status_code == 200 and cm.json()["items_imported"] == 1

    client.post("/api/v1/vault/lock", headers=hdr)
    tok2 = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}
    assert client.get("/api/v1/vault/items/i-ok", headers=hdr2).status_code == 200
    assert (
        client.patch("/api/v1/vault/items/i-ok", headers=hdr2, json={"title": "Edited"}).status_code
        == 200
    )
    assert (
        client.patch(
            "/api/v1/vault/vaults/f-ok", headers=hdr2, json={"name": "Renamed"}
        ).status_code
        == 200
    )
    assert client.delete("/api/v1/vault/items/i-ok?permanent=true", headers=hdr2).status_code == 200
    assert client.delete("/api/v1/vault/vaults/f-ok", headers=hdr2).status_code == 200


def test_codex_r6_4_bitwarden_reject_unsupported_custom_field_codes(tmp_path, monkeypatch):
    """R6 #4 P2: allow only Bitwarden FieldType codes 0..3 and absent/null."""
    _c, _vc, client, sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    bw_doc = {
        "items": [
            {
                "type": 1,
                "name": "ValidCodes",
                "login": {"username": "u", "password": "p"},
                "fields": [
                    {"name": "absent", "value": "v"},
                    {"name": "null", "value": "v", "type": None},
                    {"name": "text", "value": "v", "type": 0, "linkedId": None},
                    {"name": "hidden", "value": "v", "type": 1, "linkedId": None},
                    {"name": "bool", "value": "v", "type": 2},
                ],
            },
            {
                "type": 1,
                "name": "Bad99",
                "login": {"username": "u", "password": "p"},
                "fields": [{"name": "x", "value": "secret", "type": 99}],
            },
            {
                "type": 1,
                "name": "BadNeg1",
                "login": {"username": "u", "password": "p"},
                "fields": [{"name": "x", "value": "secret", "type": -1}],
            },
            {
                "type": 1,
                "name": "Bad4",
                "login": {"username": "u", "password": "p"},
                "fields": [{"name": "x", "value": "secret", "type": 4}],
            },
        ]
    }
    bw_text = json.dumps(bw_doc)
    before_sf = sf.read_bytes()
    pv = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "bitwarden_json", "text": bw_text, "dry_run": True},
    )
    assert pv.status_code == 200
    assert {e["row_index"]: e["code"] for e in pv.json()["errors"]} == {
        2: "invalid_fields",
        3: "invalid_fields",
        4: "invalid_fields",
    }
    r_def = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "bitwarden_json",
            "text": bw_text,
            "dry_run": False,
            "preview_token": pv.json()["preview_token"],
        },
    )
    assert r_def.status_code == 422 and sf.read_bytes() == before_sf

    pv_s = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "bitwarden_json", "text": bw_text, "dry_run": True, "skip_invalid": True},
    )
    cm_s = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "bitwarden_json",
            "text": bw_text,
            "dry_run": False,
            "skip_invalid": True,
            "preview_token": pv_s.json()["preview_token"],
        },
    )
    assert cm_s.status_code == 200 and cm_s.json()["imported"] == 1

    client.post("/api/v1/vault/lock", headers=hdr)
    tok2 = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}
    item_id = client.get("/api/v1/vault/items", headers=hdr2).json()["items"][0]["id"]
    detail = client.get(f"/api/v1/vault/items/{item_id}", headers=hdr2).json()
    flags = {f["name"]: f["concealed"] for f in detail["custom_fields"]}
    assert flags == {
        "absent": False,
        "null": False,
        "text": False,
        "hidden": True,
        "bool": False,
    }


def test_codex_r6_5_env_comment_scan_linear_under_long_padding(tmp_path, monkeypatch):
    """R6 #5 P2: long trailing spaces before EOL or '#' must scan linearly without backtracking."""
    import time

    from src.services.vault.importers import parse_env_text

    pad = " " * 16_384
    cases = [
        (f"K=fixture{pad}\n", "fixture"),
        (f"K=fixture{pad}# comment\n", "fixture"),
        (f"K=a#b{pad}\n", "a#b"),
        (f'K="quoted # val"{pad}# tail\n', "quoted # val"),
    ]
    for raw, expected in cases:
        t0 = time.perf_counter()
        items, errs, _ = parse_env_text(raw)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert not errs
        assert items[0]["credentials"][0]["value"] == expected
        assert elapsed_ms < 50.0, f"slow env parse: {elapsed_ms:.1f} ms"

    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    pv = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "env", "text": f"K=fixture{pad}\n", "dry_run": True},
    )
    assert pv.status_code == 200 and pv.json()["to_import"] == 1 and pv.json()["errors"] == []


def test_codex_r7_1_login_totp_link_write_validation_and_prefix_recovery(tmp_path, monkeypatch):
    """R7 #1 P0: reject bad totp_entry_id on create/PATCH and recover pre-fix persisted bad links."""
    import time

    from src.services.totp.vault import TotpVaultService
    from src.services.vault.coordinator import VaultCoordinator
    from src.services.vault.crypto import SECRETS_VAULT_AAD, derive_key, encrypt_blob
    from src.services.vault.secrets_vault import SecretsVaultService

    c, _vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    # Control note + valid login
    note = client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={"type": "note", "title": "ControlNote", "content": "safe"},
    )
    assert note.status_code == 201
    note_id = note.json()["id"]

    te = client.post(
        "/api/v1/totp/entries",
        headers=hdr,
        json={"issuer": "Ex", "account": "u", "secret": "JBSWY3DPEHPK3PXP"},
    )
    assert te.status_code == 201
    valid_tid = te.json()["id"]

    valid_login = client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={"type": "login", "title": "ValidLogin", "totp_entry_id": valid_tid},
    )
    assert valid_login.status_code == 201
    login_id = valid_login.json()["id"]

    before_sf = sf.read_bytes()
    before_tf = tf.read_bytes()
    events_before = len(c.event_bus._events) if hasattr(c.event_bus, "_events") else None

    for bad_link, exp_code in (
        ("bad/link", "invalid_totp_entry_id"),
        ("..", "invalid_totp_entry_id"),
        ("a?b", "invalid_totp_entry_id"),
        ("a%2Fb", "invalid_totp_entry_id"),
        ("x" * 65, "validation_error"),
    ):
        r_create = client.post(
            "/api/v1/vault/items",
            headers=hdr,
            json={"type": "login", "title": "BadCreate", "totp_entry_id": bad_link},
        )
        assert r_create.status_code == 422, (bad_link, r_create.status_code, r_create.text)
        assert r_create.json()["detail"][0]["code"] == exp_code

        r_patch = client.patch(
            f"/api/v1/vault/items/{login_id}",
            headers=hdr,
            json={"totp_entry_id": bad_link},
        )
        assert r_patch.status_code == 422, (bad_link, r_patch.status_code, r_patch.text)
        assert r_patch.json()["detail"][0]["code"] == exp_code

    assert sf.read_bytes() == before_sf and tf.read_bytes() == before_tf
    if events_before is not None:
        assert len(c.event_bus._events) == events_before

    # Clearing link with None stays valid
    assert (
        client.patch(
            f"/api/v1/vault/items/{login_id}", headers=hdr, json={"totp_entry_id": None}
        ).status_code
        == 200
    )

    # Pre-fix persisted store with invalid totp_entry_id must unlock and allow non-destructive repair
    envelope = json.loads(sf.read_text("utf-8"))
    kdf = envelope["kdf"]
    import base64

    key = derive_key(MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"])
    from src.services.vault.crypto import decrypt_blob

    pt = json.loads(
        decrypt_blob(envelope["nonce"], envelope["ciphertext"], key, SECRETS_VAULT_AAD).decode(
            "utf-8"
        )
    )
    now = time.time()
    vid = pt["vaults"][0]["id"]
    pt["items"].append(
        {
            "id": "legacy-bad-link",
            "type": "login",
            "title": "LegacyBadLink",
            "vault_id": vid,
            "username": "u",
            "password": "p",
            "totp_entry_id": "bad/link",
            "created_at": now,
            "updated_at": now,
        }
    )
    nonce, ct = encrypt_blob(json.dumps(pt).encode("utf-8"), key, SECRETS_VAULT_AAD)
    envelope["nonce"] = nonce
    envelope["ciphertext"] = ct
    envelope["item_count"] = len(pt["items"])
    sf.write_text(json.dumps(envelope), encoding="utf-8")

    # Lock & unlock on existing coordinator
    client.post("/api/v1/vault/lock", headers=hdr)
    st = client.get("/api/v1/vault/status").json()
    assert st["corrupted"] is False
    un = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert un.status_code == 200, un.text
    hdr2 = {"X-Vault-Session": un.json()["session_token"]}

    assert client.get(f"/api/v1/vault/items/{note_id}", headers=hdr2).status_code == 200
    legacy_det = client.get("/api/v1/vault/items/legacy-bad-link", headers=hdr2)
    assert legacy_det.status_code == 200
    assert legacy_det.json()["totp_entry_id"] == "bad/link"
    assert legacy_det.json()["linked_totp"] is None

    # Cold fresh coordinator startup also opens cleanly
    sv_fresh = SecretsVaultService(file_path=str(sf))
    tv_fresh = TotpVaultService(file_path=str(tf), secrets_path=str(sf), auto_load=False)
    vc_fresh = VaultCoordinator(secrets_vault=sv_fresh, totp_vault=tv_fresh)
    fresh_tok = vc_fresh.unlock(MASTER_PW)["session_token"]
    assert vc_fresh.get_item(fresh_tok, note_id)["content"] == "safe"
    vc_fresh.lock_all()

    # Clearing bad link repairs it so backup export & self-restore pass
    assert (
        client.patch(
            "/api/v1/vault/items/legacy-bad-link", headers=hdr2, json={"totp_entry_id": None}
        ).status_code
        == 200
    )
    exp = client.post(
        "/api/v1/vault/backup/export", headers=hdr2, json={"passphrase": "BackupPassword!1"}
    )
    assert exp.status_code == 200
    pv_sr = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr2,
        json={"backup": exp.json()["backup"], "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert pv_sr.status_code == 200, pv_sr.text


def test_codex_r7_2_unified_64_char_id_limit_across_restore_and_editors(tmp_path, monkeypatch):
    """R7 #2 P2: restore and REST editors share one 64-character route-segment ID limit."""
    _c, _vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    f64 = "f" * 64
    t64 = "t" * 64
    i64 = "i" * 64

    # 64-char IDs restore cleanly and remain usable across every editor endpoint after reopen.
    ok_bk = _wrap_test_unified_backup(
        {
            "vaults": [{"id": f64, "name": "Folder64"}],
            "items": [
                {
                    "id": i64,
                    "type": "login",
                    "title": "Login64",
                    "vault_id": f64,
                    "totp_entry_id": t64,
                }
            ],
            "totp_entries": [
                {
                    "id": t64,
                    "issuer": "Ex",
                    "account": "u64",
                    "secret": "JBSWY3DPEHPK3PXP",
                    "otp_type": "totp",
                    "algorithm": "SHA1",
                    "digits": 6,
                    "period": 30,
                }
            ],
            "include_totp": True,
        }
    )
    pv = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": ok_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert pv.status_code == 200, pv.text
    cm = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": ok_bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pv.json()["preview_token"],
        },
    )
    assert cm.status_code == 200, cm.text

    client.post("/api/v1/vault/lock", headers=hdr)
    tok2 = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}

    created = client.post(
        "/api/v1/vault/items",
        headers=hdr2,
        json={"type": "note", "title": "In64", "vault_id": f64, "content": "ok"},
    )
    assert created.status_code == 201
    other = client.post(
        "/api/v1/vault/items",
        headers=hdr2,
        json={"type": "note", "title": "MoveTo64", "content": "mv"},
    )
    assert other.status_code == 201
    assert (
        client.patch(
            f"/api/v1/vault/items/{other.json()['id']}",
            headers=hdr2,
            json={"vault_id": f64},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/vault/import",
            headers=hdr2,
            json={"format": "env", "vault_id": f64, "text": "K=1\n", "dry_run": True},
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"/api/v1/vault/items/{i64}", headers=hdr2, json={"totp_entry_id": None}
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"/api/v1/vault/items/{i64}", headers=hdr2, json={"totp_entry_id": t64}
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/vault/items",
            headers=hdr2,
            json={"type": "login", "title": "SecondLink64", "totp_entry_id": t64},
        ).status_code
        == 201
    )

    # 65-char and 128-char IDs fail closed at restore preview & commit with zero disk writes.
    before_sf = sf.read_bytes()
    before_tf = tf.read_bytes()
    for ln in (65, 128):
        bad_cases = [
            (
                {
                    "vaults": [{"id": "v" * ln, "name": "TooLongV"}],
                    "items": [],
                    "include_totp": False,
                },
                "invalid_vault_id",
            ),
            (
                {
                    "vaults": [{"id": "vf-ok", "name": "Ok"}],
                    "items": [
                        {
                            "id": "i" * ln,
                            "type": "note",
                            "title": "TooLongI",
                            "vault_id": "vf-ok",
                            "content": "x",
                        }
                    ],
                    "include_totp": False,
                },
                "invalid_item_id",
            ),
            (
                {
                    "vaults": [{"id": "vf-ok", "name": "Ok"}],
                    "items": [
                        {
                            "id": "it-ok",
                            "type": "login",
                            "title": "TooLongLink",
                            "vault_id": "vf-ok",
                            "totp_entry_id": "l" * ln,
                        }
                    ],
                    "include_totp": False,
                },
                "invalid_totp_entry_id",
            ),
            (
                {
                    "vaults": [{"id": "vf-ok", "name": "Ok"}],
                    "items": [],
                    "totp_entries": [
                        {
                            "id": "t" * ln,
                            "issuer": "Ex",
                            "account": "u",
                            "secret": "JBSWY3DPEHPK3PXP",
                            "otp_type": "totp",
                            "algorithm": "SHA1",
                            "digits": 6,
                            "period": 30,
                        }
                    ],
                    "include_totp": True,
                },
                "invalid_entry_id",
            ),
        ]
        for payload, exp_code in bad_cases:
            bk = _wrap_test_unified_backup(payload)
            for dry_run in (True, False):
                r = client.post(
                    "/api/v1/vault/backup/import",
                    headers=hdr2,
                    json={"backup": bk, "passphrase": "BackupPassword!1", "dry_run": dry_run},
                )
                assert r.status_code == 422, (ln, exp_code, dry_run, r.text)
                assert r.json()["detail"][0]["code"] == exp_code
    assert sf.read_bytes() == before_sf and tf.read_bytes() == before_tf


def test_codex_r7_3_bitwarden_reject_linked_fields_before_dedup(tmp_path, monkeypatch):
    """R7 #3 P2: reject Bitwarden type-3 linked fields and non-null linkedId before dedup."""
    _c, _vc, client, sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    two_linked = json.dumps(
        {
            "items": [
                {
                    "type": 1,
                    "name": "SameLogin",
                    "login": {"username": "u", "password": "secret-password-value"},
                    "fields": [{"type": 3, "name": "alias", "value": None, "linkedId": 100}],
                },
                {
                    "type": 1,
                    "name": "SameLogin",
                    "login": {"username": "u", "password": "secret-password-value"},
                    "fields": [{"type": 3, "name": "alias", "value": None, "linkedId": 101}],
                },
            ]
        }
    )
    before_sf = sf.read_bytes()
    pv = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "bitwarden_json", "text": two_linked, "dry_run": True},
    )
    assert pv.status_code == 200
    body = pv.json()
    assert body["to_import"] == 0 and body["skipped_duplicates"] == 0
    assert {e["row_index"]: e["code"] for e in body["errors"]} == {
        1: "unsupported_linked_field",
        2: "unsupported_linked_field",
    }
    assert "secret-password-value" not in pv.text
    cm = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "bitwarden_json",
            "text": two_linked,
            "dry_run": False,
            "preview_token": body["preview_token"],
        },
    )
    assert cm.status_code == 422 and sf.read_bytes() == before_sf

    # Missing linkedId on type 3, non-null linkedId on type 0/None, and mixed batch skip_invalid.
    mixed = json.dumps(
        {
            "items": [
                {
                    "type": 1,
                    "name": "Type3NoLinkedId",
                    "login": {"username": "u", "password": "p"},
                    "fields": [{"type": 3, "name": "alias", "value": None}],
                },
                {
                    "type": 1,
                    "name": "Type0WithLinkedId",
                    "login": {"username": "u", "password": "p"},
                    "fields": [{"type": 0, "name": "alias", "value": "v", "linkedId": 100}],
                },
                {
                    "type": 1,
                    "name": "NullTypeWithLinkedId",
                    "login": {"username": "u", "password": "p"},
                    "fields": [{"name": "alias", "value": "v", "linkedId": 101}],
                },
                {
                    "type": 1,
                    "name": "ValidLogin",
                    "login": {"username": "u", "password": "p"},
                    "fields": [{"type": 0, "name": "ok", "value": "v", "linkedId": None}],
                },
            ]
        }
    )
    pv_m = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={"format": "bitwarden_json", "text": mixed, "dry_run": True, "skip_invalid": True},
    )
    assert pv_m.status_code == 200
    assert pv_m.json()["to_import"] == 1
    assert {e["row_index"]: e["code"] for e in pv_m.json()["errors"]} == {
        1: "unsupported_linked_field",
        2: "unsupported_linked_field",
        3: "unsupported_linked_field",
    }
    cm_m = client.post(
        "/api/v1/vault/import",
        headers=hdr,
        json={
            "format": "bitwarden_json",
            "text": mixed,
            "dry_run": False,
            "skip_invalid": True,
            "preview_token": pv_m.json()["preview_token"],
        },
    )
    assert cm_m.status_code == 200 and cm_m.json()["imported"] == 1

    client.post("/api/v1/vault/lock", headers=hdr)
    tok2 = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}
    items = client.get("/api/v1/vault/items", headers=hdr2).json()["items"]
    assert [i["title"] for i in items] == ["ValidLogin"]
    det = client.get(f"/api/v1/vault/items/{items[0]['id']}", headers=hdr2).json()
    assert det["custom_fields"] == [{"name": "ok", "value": "v", "concealed": False}]


def test_codex_r7_4_env_single_pass_eol_and_raw_row_budget(tmp_path, monkeypatch):
    """R7 #4 P2: single-pass EOL scan on 4k LF comment lines and 5,000 raw row cap for LF/CR/CRLF."""
    import time

    from src.services.vault.importers import parse_env_text

    comment = "# " + ("c" * 994)
    lf_1k = (comment + "\n") * 1_000 + "FINAL=ok\n"
    lf_heavy = (comment + "\n") * 4_000 + "FINAL=ok\n"
    t_1k = time.perf_counter()
    items_1k, errs_1k, _ = parse_env_text(lf_1k)
    ms_1k = (time.perf_counter() - t_1k) * 1000
    t0 = time.perf_counter()
    items, errs, _ = parse_env_text(lf_heavy)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert not errs_1k and items_1k[0]["credentials"][0]["value"] == "ok"
    assert not errs and items[0]["credentials"][0]["value"] == "ok"
    assert elapsed_ms < 250.0 and (ms_1k <= 0 or elapsed_ms / ms_1k < 8.0), (
        f"non-linear LF comment scan: 1k={ms_1k:.1f}ms 4k={elapsed_ms:.1f}ms"
    )

    _c, _vc, client, _sf, _tf = _make_env(tmp_path, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    for name, sep in (("LF", "\n"), ("CR", "\r"), ("CRLF", "\r\n")):
        too_many = (f"# c{sep}" * 5_000) + f"K=1{sep}"
        r_over = client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={"format": "env", "text": too_many, "dry_run": True},
        )
        assert r_over.status_code == 422, (name, r_over.status_code, r_over.text)
        assert r_over.json()["detail"][0]["code"] == "import_row_limit_exceeded"

        exact_ok = (f"# c{sep}" * 4_999) + f"K=1{sep}"
        r_ok = client.post(
            "/api/v1/vault/import",
            headers=hdr,
            json={"format": "env", "text": exact_ok, "dry_run": True},
        )
        assert r_ok.status_code == 200 and r_ok.json()["to_import"] == 1, (name, r_ok.text)


def test_codex_r8_2_legacy_totp_import_remaps_unsupported_ids(tmp_path, monkeypatch):
    """R8 #2 P2: legacy 2FA backup import remaps unsupported IDs on unpaired and paired stores."""
    import time

    from src.services.totp.vault import TotpEntry, TotpVaultService
    from src.services.vault.crypto import is_valid_route_segment_id

    # Seed standalone legacy export containing a 65-char ID, a 64-char ID, and a slash ID.
    def _make_legacy_backup(dir_name: str, entries: list[tuple[str, str, str]]) -> dict:
        src_dir = tmp_path / dir_name
        src_dir.mkdir()
        src_path = src_dir / "totp_vault.json"
        svc = TotpVaultService(file_path=str(src_path), auto_load=False)
        now = time.time()
        svc._entries = {
            eid: TotpEntry(
                id=eid,
                issuer=issuer,
                account=acct,
                secret="JBSWY3DPEHPK3PXP",
                otp_type="totp",
                algorithm="SHA1",
                digits=6,
                period=30,
                created_at=now,
                updated_at=now,
            )
            for eid, issuer, acct in entries
        }
        svc._encrypted = False
        svc._locked = False
        svc._master_key = None
        svc._save_locked()
        svc.set_master_password(MASTER_PW)
        return svc.export_encrypted_backup("LegacyBackup!1")

    id65 = "a" * 65
    id64 = "b" * 64
    id_slash = "old/link"
    bk_65 = _make_legacy_backup("src65", [(id65, "Issuer65", "u65")])
    bk_mixed = _make_legacy_backup(
        "src_mixed",
        [
            (id64, "Issuer64", "u64"),
            (id65, "Issuer65m", "u65m"),
            (id_slash, "IssuerSlash", "uslash"),
        ],
    )

    # 1) Unpaired legacy import -> setup -> link login -> unified export -> restore on clean pair.
    _c1, _vc1, client1, _sf1, _tf1 = _make_env(tmp_path / "unpaired", monkeypatch)
    r_imp = client1.post(
        "/api/v1/totp/backup/import",
        json={"backup": bk_65, "passphrase": "LegacyBackup!1"},
    )
    assert r_imp.status_code == 200 and r_imp.json() == {"imported": 1, "skipped": 0, "total": 1}
    tok1 = client1.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr1 = {"X-Vault-Session": tok1}
    t_entries = client1.get("/api/v1/totp/entries", headers=hdr1).json()["entries"]
    assert len(t_entries) == 1
    tid1 = t_entries[0]["id"]
    assert is_valid_route_segment_id(tid1), f"unsupported legacy ID persisted after import: {tid1}"

    r_login = client1.post(
        "/api/v1/vault/items",
        headers=hdr1,
        json={"type": "login", "title": "Linked65", "totp_entry_id": tid1},
    )
    assert r_login.status_code == 201, r_login.text
    r_exp = client1.post(
        "/api/v1/vault/backup/export", headers=hdr1, json={"passphrase": "UnifiedBackup!1"}
    )
    assert r_exp.status_code == 200, r_exp.text

    _c_clean, _vc_clean, client_clean, _sf_c, _tf_c = _make_env(tmp_path / "clean", monkeypatch)
    tok_c = client_clean.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_c = {"X-Vault-Session": tok_c}
    pv_c = client_clean.post(
        "/api/v1/vault/backup/import",
        headers=hdr_c,
        json={"backup": r_exp.json()["backup"], "passphrase": "UnifiedBackup!1", "dry_run": True},
    )
    assert pv_c.status_code == 200, pv_c.text
    cm_c = client_clean.post(
        "/api/v1/vault/backup/import",
        headers=hdr_c,
        json={
            "backup": r_exp.json()["backup"],
            "passphrase": "UnifiedBackup!1",
            "dry_run": False,
            "preview_token": pv_c.json()["preview_token"],
        },
    )
    assert cm_c.status_code == 200 and cm_c.json()["items_imported"] == 1

    # 2) Already-paired mixed batch REST import keeps valid 64-char ID and remaps 65/slash IDs.
    _c2, _vc2, client2, _sf2, _tf2 = _make_env(tmp_path / "paired_mix", monkeypatch)
    tok2 = client2.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr2 = {"X-Vault-Session": tok2}
    r_mix = client2.post(
        "/api/v1/totp/backup/import",
        headers=hdr2,
        json={"backup": bk_mixed, "passphrase": "LegacyBackup!1"},
    )
    assert r_mix.status_code == 200 and r_mix.json() == {"imported": 3, "skipped": 0, "total": 3}
    by_issuer = {
        e["issuer"]: e["id"]
        for e in client2.get("/api/v1/totp/entries", headers=hdr2).json()["entries"]
    }
    assert by_issuer["Issuer64"] == id64
    assert by_issuer["Issuer65m"] != id65 and is_valid_route_segment_id(by_issuer["Issuer65m"])
    assert by_issuer["IssuerSlash"] != id_slash and is_valid_route_segment_id(
        by_issuer["IssuerSlash"]
    )
    r_exp2 = client2.post(
        "/api/v1/vault/backup/export", headers=hdr2, json={"passphrase": "UnifiedBackup!1"}
    )
    assert r_exp2.status_code == 200
    assert (
        client_clean.post(
            "/api/v1/vault/backup/import",
            headers=hdr_c,
            json={
                "backup": r_exp2.json()["backup"],
                "passphrase": "UnifiedBackup!1",
                "dry_run": True,
            },
        ).status_code
        == 200
    )

    # 3) Direct TotpVaultService.import_encrypted_backup also preserves 64 and remaps 65/slash.
    direct_dir = tmp_path / "direct_totp"
    direct_dir.mkdir()
    direct_svc = TotpVaultService(file_path=str(direct_dir / "totp_vault.json"))
    direct_res = direct_svc.import_encrypted_backup(bk_mixed, "LegacyBackup!1")
    assert direct_res == {"imported": 3, "skipped": 0, "total": 3}
    direct_by_issuer = {e.issuer: e.id for e in direct_svc._entries.values()}
    assert direct_by_issuer["Issuer64"] == id64
    assert is_valid_route_segment_id(direct_by_issuer["Issuer65m"])
    assert is_valid_route_segment_id(direct_by_issuer["IssuerSlash"])


def test_codex_r8_1_export_preflight_and_non_destructive_repair(tmp_path, monkeypatch):
    """R8 #1 P1: export fails 409 before repair and succeeds cleanly after PATCH or /repair-ids."""
    import base64
    import time

    from src.services.vault.crypto import (
        SECRETS_VAULT_AAD,
        TOTP_VAULT_AAD,
        decrypt_blob,
        derive_key,
        encrypt_blob,
        is_valid_route_segment_id,
    )

    def _rewrite_encrypted(path, aad, mutator):
        env = json.loads(path.read_text("utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(decrypt_blob(env["nonce"], env["ciphertext"], key, aad).decode("utf-8"))
        mutator(pt)
        env["nonce"], env["ciphertext"] = encrypt_blob(json.dumps(pt).encode("utf-8"), key, aad)
        if "item_count" in env:
            env["item_count"] = len(pt["items"])
        if "vault_count" in env:
            env["vault_count"] = len(pt["vaults"])
        if "entry_count" in env:
            env["entry_count"] = len(pt["entries"])
        path.write_text(json.dumps(env), encoding="utf-8")

    # Scenario A: pre-fix login with bad/link -> export 409 for both include_totp modes -> PATCH clear -> restore on clean pair.
    c, _vc, client, sf, tf = _make_env(tmp_path / "scen_a", monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}
    note = client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={"type": "note", "title": "SafeNote", "content": "keep-me"},
    )
    assert note.status_code == 201
    note_id = note.json()["id"]

    now = time.time()

    def _inject_bad_link(pt):
        vid = pt["vaults"][0]["id"]
        pt["items"].append(
            {
                "id": "legacy-link-item",
                "type": "login",
                "title": "LegacyLogin",
                "vault_id": vid,
                "username": "u",
                "password": "pw",
                "totp_entry_id": "bad/link",
                "created_at": now,
                "updated_at": now,
            }
        )

    _rewrite_encrypted(sf, SECRETS_VAULT_AAD, _inject_bad_link)
    client.post("/api/v1/vault/lock", headers=hdr)
    tok_a = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_a = {"X-Vault-Session": tok_a}
    assert client.get(f"/api/v1/vault/items/{note_id}", headers=hdr_a).status_code == 200
    assert client.get("/api/v1/vault/items/legacy-link-item", headers=hdr_a).status_code == 200

    events: list[int] = []
    cb = lambda: events.append(1)  # noqa: E731
    c.event_bus.subscribe(cb)
    before_sf, before_tf = sf.read_bytes(), tf.read_bytes()
    try:
        for inc in (True, False):
            r_exp = client.post(
                "/api/v1/vault/backup/export",
                headers=hdr_a,
                json={"passphrase": "UnifiedBackup!1", "include_totp": inc},
            )
            assert r_exp.status_code == 409, (inc, r_exp.text)
            assert r_exp.json()["detail"] == "totp_link_requires_repair"
            assert r_exp.headers.get("X-Vault-Reason") == "totp_link_requires_repair"
    finally:
        c.event_bus.unsubscribe(cb)
    assert events == [] and sf.read_bytes() == before_sf and tf.read_bytes() == before_tf

    # Repair via PATCH clearing invalid link -> both exports succeed and restore on clean pair.
    assert (
        client.patch(
            "/api/v1/vault/items/legacy-link-item", headers=hdr_a, json={"totp_entry_id": None}
        ).status_code
        == 200
    )
    _cc, _vcc, client_clean, _sfc, _tfc = _make_env(tmp_path / "clean_a", monkeypatch)
    tok_c = client_clean.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_c = {"X-Vault-Session": tok_c}
    for inc in (True, False):
        r_ok = client.post(
            "/api/v1/vault/backup/export",
            headers=hdr_a,
            json={"passphrase": "UnifiedBackup!1", "include_totp": inc},
        )
        assert r_ok.status_code == 200, (inc, r_ok.text)
        pv = client_clean.post(
            "/api/v1/vault/backup/import",
            headers=hdr_c,
            json={
                "backup": r_ok.json()["backup"],
                "passphrase": "UnifiedBackup!1",
                "dry_run": True,
            },
        )
        assert pv.status_code == 200 and pv.json()["items_to_import"] == 2, pv.text

    # Scenario B: bad vault.id + bad item.id + bad linked 65-char totp_entry.id -> /repair-ids preserves link & data!
    _cb, _vcb, client_b, sf_b, tf_b = _make_env(tmp_path / "scen_b", monkeypatch)
    tok_b = client_b.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_b = {"X-Vault-Session": tok_b}
    id65 = "z" * 65

    def _inject_totp65(pt):
        pt["entries"].append(
            {
                "id": id65,
                "issuer": "LinkedCo",
                "account": "alice",
                "secret": "JBSWY3DPEHPK3PXP",
                "otp_type": "totp",
                "algorithm": "SHA1",
                "digits": 6,
                "period": 30,
                "counter": 0,
                "group": "",
                "profile_name": None,
                "notes": "",
                "favorite": False,
                "created_at": now,
                "updated_at": now,
            }
        )

    def _inject_bad_secrets(pt):
        pt["vaults"].append(
            {"id": "bad/folder", "name": "LegacyFolder", "icon": "shield", "created_at": now}
        )
        pt["items"].append(
            {
                "id": "bad/item",
                "type": "login",
                "title": "LinkedLegacy",
                "vault_id": "bad/folder",
                "username": "alice",
                "password": "secret",
                "totp_entry_id": id65,
                "created_at": now,
                "updated_at": now,
            }
        )

    _rewrite_encrypted(tf_b, TOTP_VAULT_AAD, _inject_totp65)
    _rewrite_encrypted(sf_b, SECRETS_VAULT_AAD, _inject_bad_secrets)
    client_b.post("/api/v1/vault/lock", headers=hdr_b)
    tok_b = client_b.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_b = {"X-Vault-Session": tok_b}

    assert (
        client_b.post(
            "/api/v1/vault/backup/export",
            headers=hdr_b,
            json={"passphrase": "UnifiedBackup!1", "include_totp": True},
        ).status_code
        == 409
    )
    rep = client_b.post("/api/v1/vault/repair-ids", headers=hdr_b)
    assert rep.status_code == 200, rep.text
    assert rep.json() == {
        "repaired_vaults": 1,
        "recovered_folders": 0,
        "repaired_items": 1,
        "repaired_parent_refs": 1,
        "repaired_totp_entries": 1,
        "relinked_items": 1,
        "cleared_invalid_links": 0,
        "cleared_dangling_links": 0,
        "wrote_disk": True,
    }
    # Second call is a strict no-write no-op.
    sf_after, tf_after = sf_b.read_bytes(), tf_b.read_bytes()
    rep2 = client_b.post("/api/v1/vault/repair-ids", headers=hdr_b)
    assert rep2.status_code == 200 and rep2.json()["wrote_disk"] is False
    assert sf_b.read_bytes() == sf_after and tf_b.read_bytes() == tf_after

    # Repaired export restores cleanly onto clean pair with intact link!
    r_exp_b = client_b.post(
        "/api/v1/vault/backup/export",
        headers=hdr_b,
        json={"passphrase": "UnifiedBackup!1", "include_totp": True},
    )
    assert r_exp_b.status_code == 200, r_exp_b.text
    pv_b = client_clean.post(
        "/api/v1/vault/backup/import",
        headers=hdr_c,
        json={"backup": r_exp_b.json()["backup"], "passphrase": "UnifiedBackup!1", "dry_run": True},
    )
    assert pv_b.status_code == 200 and pv_b.json()["items_to_import"] == 1
    cm_b = client_clean.post(
        "/api/v1/vault/backup/import",
        headers=hdr_c,
        json={
            "backup": r_exp_b.json()["backup"],
            "passphrase": "UnifiedBackup!1",
            "dry_run": False,
            "preview_token": pv_b.json()["preview_token"],
        },
    )
    assert cm_b.status_code == 200 and cm_b.json()["items_imported"] == 1
    items_c = client_clean.get("/api/v1/vault/items", headers=hdr_c).json()["items"]
    linked_meta = next(i for i in items_c if i["title"] == "LinkedLegacy")
    det_c = client_clean.get(f"/api/v1/vault/items/{linked_meta['id']}", headers=hdr_c).json()
    assert is_valid_route_segment_id(det_c["id"])
    assert is_valid_route_segment_id(det_c["vault_id"])
    assert is_valid_route_segment_id(det_c["totp_entry_id"])
    assert det_c["linked_totp"] is not None and det_c["linked_totp"]["issuer"] == "LinkedCo"


def test_codex_r8_3_restore_rejects_local_invalid_destination_ids(tmp_path, monkeypatch):
    """R8 #3 P2: valid backup restore fails closed (409) when matching local 2FA or folder ID is invalid."""
    import base64
    import time

    from src.services.vault.crypto import (
        SECRETS_VAULT_AAD,
        TOTP_VAULT_AAD,
        decrypt_blob,
        derive_key,
        encrypt_blob,
        is_valid_route_segment_id,
    )

    def _rewrite_encrypted(path, aad, mutator):
        env = json.loads(path.read_text("utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(decrypt_blob(env["nonce"], env["ciphertext"], key, aad).decode("utf-8"))
        mutator(pt)
        env["nonce"], env["ciphertext"] = encrypt_blob(json.dumps(pt).encode("utf-8"), key, aad)
        if "item_count" in env:
            env["item_count"] = len(pt["items"])
        if "vault_count" in env:
            env["vault_count"] = len(pt["vaults"])
        if "entry_count" in env:
            env["entry_count"] = len(pt["entries"])
        path.write_text(json.dumps(env), encoding="utf-8")

    now = time.time()
    id65 = "x" * 65

    # Case 1: persisted invalid local 2FA entry matched by exact signature on valid backup restore.
    c, vc, client, sf, tf = _make_env(tmp_path / "dest_totp", monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    def _seed_local_totp65(pt):
        pt["entries"].append(
            {
                "id": id65,
                "issuer": "MatchCo",
                "account": "bob",
                "secret": "JBSWY3DPEHPK3PXP",
                "otp_type": "totp",
                "algorithm": "SHA1",
                "digits": 6,
                "period": 30,
                "counter": 0,
                "group": "",
                "profile_name": None,
                "notes": "",
                "favorite": False,
                "created_at": now,
                "updated_at": now,
            }
        )

    _rewrite_encrypted(tf, TOTP_VAULT_AAD, _seed_local_totp65)
    client.post("/api/v1/vault/lock", headers=hdr)
    tok = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr = {"X-Vault-Session": tok}

    valid_bk = _wrap_test_unified_backup(
        {
            "vaults": [{"id": "good-f", "name": "Work"}],
            "items": [
                {
                    "id": "good-i",
                    "type": "login",
                    "title": "GoodLogin",
                    "vault_id": "good-f",
                    "totp_entry_id": "good",
                }
            ],
            "totp_entries": [
                {
                    "id": "good",
                    "issuer": "MatchCo",
                    "account": "bob",
                    "secret": "JBSWY3DPEHPK3PXP",
                    "otp_type": "totp",
                    "algorithm": "SHA1",
                    "digits": 6,
                    "period": 30,
                    "counter": 0,
                    "group": "",
                    "profile_name": None,
                    "notes": "",
                    "favorite": False,
                    "created_at": now,
                    "updated_at": now,
                }
            ],
            "include_totp": True,
        }
    )

    from src.services.vault.crypto import sha256_bytes

    bk_bytes = json.dumps(valid_bk, sort_keys=True, separators=(",", ":")).encode("utf-8")
    with vc.paired_gate():
        valid_tok = vc._compute_preview_token_locked(
            sha256_bytes(bk_bytes), {"conflict_policy": "reject"}
        )

    events: list[int] = []
    cb = lambda: events.append(1)  # noqa: E731
    c.event_bus.subscribe(cb)
    before_sf, before_tf = sf.read_bytes(), tf.read_bytes()
    try:
        for dry_run in (True, False):
            req_body = {"backup": valid_bk, "passphrase": "BackupPassword!1", "dry_run": dry_run}
            if not dry_run:
                req_body["preview_token"] = valid_tok
            r = client.post("/api/v1/vault/backup/import", headers=hdr, json=req_body)
            assert r.status_code == 409, (dry_run, r.text)
            assert r.json()["detail"] == "local_id_requires_repair"
    finally:
        c.event_bus.unsubscribe(cb)
    assert events == [] and sf.read_bytes() == before_sf and tf.read_bytes() == before_tf
    assert client.get("/api/v1/vault/items", headers=hdr).json()["items"] == []

    # After /repair-ids, the exact same valid backup previews, commits, and re-exports cleanly.
    assert client.post("/api/v1/vault/repair-ids", headers=hdr).json()["repaired_totp_entries"] == 1
    pv = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": valid_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert pv.status_code == 200 and pv.json()["items_to_import"] == 1
    cm = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": valid_bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pv.json()["preview_token"],
        },
    )
    assert cm.status_code == 200 and cm.json()["items_imported"] == 1
    det = client.get("/api/v1/vault/items/good-i", headers=hdr).json()
    assert is_valid_route_segment_id(det["totp_entry_id"])
    assert det["totp_entry_id"] != id65

    # Case 2: persisted local folder with 65-char ID matched by name ("Personal") fails closed.
    _c2, _vc2, client2, sf2, tf2 = _make_env(tmp_path / "dest_folder", monkeypatch)
    tok2 = client2.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr2 = {"X-Vault-Session": tok2}

    def _seed_local_folder65(pt):
        pt["vaults"].append(
            {"id": "f" * 65, "name": "Personal", "icon": "shield", "created_at": now}
        )

    _rewrite_encrypted(sf2, SECRETS_VAULT_AAD, _seed_local_folder65)
    client2.post("/api/v1/vault/lock", headers=hdr2)
    tok2 = client2.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr2 = {"X-Vault-Session": tok2}
    bk_personal = _wrap_test_unified_backup(
        {
            "vaults": [{"id": "src-p", "name": "Personal"}],
            "items": [
                {
                    "id": "src-i",
                    "type": "note",
                    "title": "N",
                    "vault_id": "src-p",
                    "content": "hello",
                }
            ],
            "include_totp": False,
        }
    )
    bf_sf2, bf_tf2 = sf2.read_bytes(), tf2.read_bytes()
    r_f = client2.post(
        "/api/v1/vault/backup/import",
        headers=hdr2,
        json={"backup": bk_personal, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert r_f.status_code == 409 and r_f.json()["detail"] == "local_id_requires_repair"
    assert sf2.read_bytes() == bf_sf2 and tf2.read_bytes() == bf_tf2


def test_codex_r9_1_totp_delete_unlinks_and_blocks_stale_reattachment(tmp_path, monkeypatch):
    """R9 #1 P1: linked 2FA delete unlinks atomically and both importers reserve referenced IDs."""
    import base64
    import shutil
    import time

    from src.services.vault.crypto import (
        SECRETS_VAULT_AAD,
        decrypt_blob,
        derive_key,
        encrypt_blob,
        sha256_bytes,
    )

    def _rewrite_encrypted(path, aad, mutator):
        env = json.loads(path.read_text("utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(decrypt_blob(env["nonce"], env["ciphertext"], key, aad).decode("utf-8"))
        mutator(pt)
        env["nonce"], env["ciphertext"] = encrypt_blob(json.dumps(pt).encode("utf-8"), key, aad)
        if "item_count" in env:
            env["item_count"] = len(pt["items"])
        if "vault_count" in env:
            env["vault_count"] = len(pt["vaults"])
        if "entry_count" in env:
            env["entry_count"] = len(pt["entries"])
        path.write_text(json.dumps(env), encoding="utf-8")

    # 1) Ordinary API flow: create OldService 2FA -> export both backups -> edit to CurrentService
    #    -> link CurrentService login -> delete 2FA -> verify unlink -> restore old legacy & unified.
    base_dir = tmp_path / "ordinary"
    c, _vc, client, sf, tf = _make_env(base_dir, monkeypatch)
    tok = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    old_sec = "JBSWY3DPEHPK3PXP"
    cur_sec = "KRSXG5CTMVRXEZLU"
    r_te = client.post(
        "/api/v1/totp/entries",
        headers=hdr,
        json={"issuer": "OldService", "account": "old@example.test", "secret": old_sec},
    )
    assert r_te.status_code == 201, r_te.text
    tid_old = r_te.json()["id"]

    # Also add an unlinked 2FA entry to verify deleting it leaves Secrets bytes untouched.
    r_unlinked = client.post(
        "/api/v1/totp/entries",
        headers=hdr,
        json={"issuer": "Standalone", "account": "solo@example.test", "secret": "MFRGGZDFMZTWQ2LK"},
    )
    assert r_unlinked.status_code == 201
    unlinked_id = r_unlinked.json()["id"]

    old_legacy_bk = client.post(
        "/api/v1/totp/backup/export", headers=hdr, json={"passphrase": "LegacyBackup!1"}
    ).json()["backup"]
    old_unified_bk = client.post(
        "/api/v1/vault/backup/export",
        headers=hdr,
        json={"passphrase": "UnifiedBackup!1", "include_totp": True},
    ).json()["backup"]

    # Edit OldService -> CurrentService and link a new CurrentService login.
    assert (
        client.patch(
            f"/api/v1/totp/entries/{tid_old}",
            headers=hdr,
            json={"issuer": "CurrentService", "account": "cur@example.test", "secret": cur_sec},
        ).status_code
        == 200
    )
    r_cur = client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={
            "type": "login",
            "title": "CurrentService Login",
            "username": "cur@example.test",
            "password": "CurrentPassword!1",
            "totp_entry_id": tid_old,
        },
    )
    assert r_cur.status_code == 201
    cur_login_id = r_cur.json()["id"]

    # Deleting an unlinked paired 2FA entry leaves Secrets bytes untouched.
    sf_before_unlinked = sf.read_bytes()
    assert client.delete(f"/api/v1/totp/entries/{unlinked_id}", headers=hdr).status_code == 200
    assert sf.read_bytes() == sf_before_unlinked

    # Deleting the linked 2FA entry atomically unlinks CurrentService login.
    assert client.delete(f"/api/v1/totp/entries/{tid_old}", headers=hdr).status_code == 200
    client.post("/api/v1/vault/lock", headers=hdr)
    tok = client.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr = {"X-Vault-Session": tok}
    cur_det = client.get(f"/api/v1/vault/items/{cur_login_id}", headers=hdr).json()
    assert cur_det["totp_entry_id"] is None and cur_det.get("linked_totp") is None

    # Self-restore after deletion: 0 imports, 1 skipped, 0 unresolved links, wrote_disk=False.
    after_del_bk = client.post(
        "/api/v1/vault/backup/export",
        headers=hdr,
        json={"passphrase": "UnifiedBackup!1", "include_totp": True},
    ).json()["backup"]
    pv_self = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": after_del_bk, "passphrase": "UnifiedBackup!1", "dry_run": True},
    )
    assert pv_self.status_code == 200, pv_self.text
    assert pv_self.json()["items_to_import"] == 0
    assert pv_self.json()["items_skipped"] == 1
    assert pv_self.json()["unresolved_totp_links"] == []
    cm_self = client.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": after_del_bk,
            "passphrase": "UnifiedBackup!1",
            "dry_run": False,
            "preview_token": pv_self.json()["preview_token"],
        },
    )
    assert cm_self.status_code == 200 and cm_self.json()["wrote_disk"] is False
    assert len(client.get("/api/v1/vault/items", headers=hdr).json()["items"]) == 1

    # Restore old legacy backup onto a copy -> CurrentService NEVER shows OldService.
    leg_copy = tmp_path / "ord_legacy_copy"
    shutil.copytree(base_dir, leg_copy)
    _cl, _vcl, cli_leg, _sfl, _tfl = _make_env(leg_copy, monkeypatch)
    tok_l = cli_leg.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_l = {"X-Vault-Session": tok_l}
    r_leg = cli_leg.post(
        "/api/v1/totp/backup/import",
        headers=hdr_l,
        json={"backup": old_legacy_bk, "passphrase": "LegacyBackup!1"},
    )
    assert r_leg.status_code == 200 and r_leg.json()["imported"] >= 1
    cli_leg.post("/api/v1/vault/lock", headers=hdr_l)
    tok_l = cli_leg.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_l = {"X-Vault-Session": tok_l}
    cur_leg = cli_leg.get(f"/api/v1/vault/items/{cur_login_id}", headers=hdr_l).json()
    assert cur_leg.get("linked_totp") is None and cur_leg["totp_entry_id"] is None
    assert any(
        e["issuer"] == "OldService"
        for e in cli_leg.get("/api/v1/totp/entries", headers=hdr_l).json()["entries"]
    )

    # Restore old unified backup onto another copy -> CurrentService NEVER shows OldService.
    uni_copy = tmp_path / "ord_unified_copy"
    shutil.copytree(base_dir, uni_copy)
    _cu, _vcu, cli_uni, _sfu, _tfu = _make_env(uni_copy, monkeypatch)
    tok_u = cli_uni.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_u = {"X-Vault-Session": tok_u}
    pv_u = cli_uni.post(
        "/api/v1/vault/backup/import",
        headers=hdr_u,
        json={"backup": old_unified_bk, "passphrase": "UnifiedBackup!1", "dry_run": True},
    )
    assert pv_u.status_code == 200
    cm_u = cli_uni.post(
        "/api/v1/vault/backup/import",
        headers=hdr_u,
        json={
            "backup": old_unified_bk,
            "passphrase": "UnifiedBackup!1",
            "dry_run": False,
            "preview_token": pv_u.json()["preview_token"],
        },
    )
    assert cm_u.status_code == 200
    cli_uni.post("/api/v1/vault/lock", headers=hdr_u)
    tok_u = cli_uni.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_u = {"X-Vault-Session": tok_u}
    cur_uni = cli_uni.get(f"/api/v1/vault/items/{cur_login_id}", headers=hdr_u).json()
    assert cur_uni.get("linked_totp") is None and cur_uni["totp_entry_id"] is None

    # 2) Paired delete with X-Totp-Session ONLY while Secrets is locked MUST fail closed (423).
    d_only = tmp_path / "totp_only_del"
    _cd, _vcd, cli_d, sf_d, tf_d = _make_env(d_only, monkeypatch)
    tok_dv = cli_d.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_dv = {"X-Vault-Session": tok_dv}
    te_d = cli_d.post(
        "/api/v1/totp/entries",
        headers=hdr_dv,
        json={"issuer": "GuardSvc", "account": "g@example.test", "secret": old_sec},
    ).json()["id"]
    cli_d.post(
        "/api/v1/vault/items",
        headers=hdr_dv,
        json={"type": "login", "title": "GuardLogin", "totp_entry_id": te_d},
    )
    cli_d.post("/api/v1/vault/lock", headers=hdr_dv)
    tok_dt = cli_d.post("/api/v1/totp/unlock", json={"password": MASTER_PW}).json()[
        "totp_session_token"
    ]
    sf_d_before, tf_d_before = sf_d.read_bytes(), tf_d.read_bytes()
    r_block = cli_d.delete(f"/api/v1/totp/entries/{te_d}", headers={"X-Totp-Session": tok_dt})
    assert r_block.status_code == 423 and r_block.json()["detail"] == "vault_locked"
    assert sf_d.read_bytes() == sf_d_before and tf_d.read_bytes() == tf_d_before

    # 3) Pre-fix already-dangling store: reserve dangling ID in both importers, avoid self-restore
    #    duplication, keep repair closed while partner unavailable, and clear dangling on repair.
    dang_dir = tmp_path / "dangling"
    _cg, _vcg, cli_g, sf_g, tf_g = _make_env(dang_dir, monkeypatch)
    tok_g = cli_g.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_g = {"X-Vault-Session": tok_g}
    te_g = cli_g.post(
        "/api/v1/totp/entries",
        headers=hdr_g,
        json={"issuer": "OldService", "account": "old@example.test", "secret": old_sec},
    ).json()["id"]
    old_leg_g = cli_g.post(
        "/api/v1/totp/backup/export", headers=hdr_g, json={"passphrase": "LegacyBackup!1"}
    ).json()["backup"]
    cli_g.post(
        "/api/v1/vault/items",
        headers=hdr_g,
        json={
            "type": "login",
            "title": "OldService Login",
            "username": "old@example.test",
            "password": "OldPassword!1",
            "totp_entry_id": te_g,
        },
    )
    old_uni_g = cli_g.post(
        "/api/v1/vault/backup/export",
        headers=hdr_g,
        json={"passphrase": "UnifiedBackup!1", "include_totp": True},
    ).json()["backup"]
    # Simulate pre-fix state: delete 2FA entry, then inject dangling totp_entry_id=te_g on CurrentService.
    assert cli_g.delete(f"/api/v1/totp/entries/{te_g}", headers=hdr_g).status_code == 200
    now = time.time()

    def _inject_dangling(pt):
        vid = pt["vaults"][0]["id"]
        pt["items"] = [
            {
                "id": "cur-dangling",
                "type": "login",
                "title": "CurrentService",
                "vault_id": vid,
                "username": "cur@example.test",
                "password": "CurrentPassword!1",
                "totp_entry_id": te_g,
                "created_at": now,
                "updated_at": now,
            }
        ]

    _rewrite_encrypted(sf_g, SECRETS_VAULT_AAD, _inject_dangling)
    cli_g.post("/api/v1/vault/lock", headers=hdr_g)
    tok_g = cli_g.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr_g = {"X-Vault-Session": tok_g}

    # 3a) Legacy backup import MUST NOT reuse te_g.
    d_leg = tmp_path / "dangling_leg"
    shutil.copytree(dang_dir, d_leg)
    _c3a, _vc3a, cli_3a, _sf3a, _tf3a = _make_env(d_leg, monkeypatch)
    tok_3a = cli_3a.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_3a = {"X-Vault-Session": tok_3a}
    r_3a = cli_3a.post(
        "/api/v1/totp/backup/import",
        headers=hdr_3a,
        json={"backup": old_leg_g, "passphrase": "LegacyBackup!1"},
    )
    assert r_3a.status_code == 200 and r_3a.json()["imported"] == 1
    cli_3a.post("/api/v1/vault/lock", headers=hdr_3a)
    tok_3a = cli_3a.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_3a = {"X-Vault-Session": tok_3a}
    det_3a = cli_3a.get("/api/v1/vault/items/cur-dangling", headers=hdr_3a).json()
    assert det_3a["linked_totp"] is None and det_3a["totp_entry_id"] == te_g
    t_3a = cli_3a.get("/api/v1/totp/entries", headers=hdr_3a).json()["entries"]
    assert len(t_3a) == 1 and t_3a[0]["id"] != te_g

    # 3b) Unified backup import MUST NOT reuse te_g; OldService login links to the fresh ID.
    d_uni = tmp_path / "dangling_uni"
    shutil.copytree(dang_dir, d_uni)
    _c3b, _vc3b, cli_3b, _sf3b, _tf3b = _make_env(d_uni, monkeypatch)
    tok_3b = cli_3b.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_3b = {"X-Vault-Session": tok_3b}
    pv_3b = cli_3b.post(
        "/api/v1/vault/backup/import",
        headers=hdr_3b,
        json={"backup": old_uni_g, "passphrase": "UnifiedBackup!1", "dry_run": True},
    )
    assert pv_3b.status_code == 200
    cm_3b = cli_3b.post(
        "/api/v1/vault/backup/import",
        headers=hdr_3b,
        json={
            "backup": old_uni_g,
            "passphrase": "UnifiedBackup!1",
            "dry_run": False,
            "preview_token": pv_3b.json()["preview_token"],
        },
    )
    assert cm_3b.status_code == 200
    det_3b = cli_3b.get("/api/v1/vault/items/cur-dangling", headers=hdr_3b).json()
    assert det_3b["linked_totp"] is None and det_3b["totp_entry_id"] == te_g
    items_3b = cli_3b.get("/api/v1/vault/items", headers=hdr_3b).json()["items"]
    old_meta = next(i for i in items_3b if i["title"] == "OldService Login")
    old_det = cli_3b.get(f"/api/v1/vault/items/{old_meta['id']}", headers=hdr_3b).json()
    assert old_det["totp_entry_id"] is not None and old_det["totp_entry_id"] != te_g
    assert old_det["linked_totp"] is not None and old_det["linked_totp"]["issuer"] == "OldService"

    # 3c) Self-restore of dangling pair does NOT duplicate login (1 -> 1).
    dang_self_bk = cli_g.post(
        "/api/v1/vault/backup/export",
        headers=hdr_g,
        json={"passphrase": "UnifiedBackup!1", "include_totp": True},
    ).json()["backup"]
    pv_ds = cli_g.post(
        "/api/v1/vault/backup/import",
        headers=hdr_g,
        json={"backup": dang_self_bk, "passphrase": "UnifiedBackup!1", "dry_run": True},
    )
    assert pv_ds.status_code == 200
    assert pv_ds.json()["items_to_import"] == 0 and pv_ds.json()["items_skipped"] == 1
    cm_ds = cli_g.post(
        "/api/v1/vault/backup/import",
        headers=hdr_g,
        json={
            "backup": dang_self_bk,
            "passphrase": "UnifiedBackup!1",
            "dry_run": False,
            "preview_token": pv_ds.json()["preview_token"],
        },
    )
    assert cm_ds.status_code == 200 and cm_ds.json()["wrote_disk"] is False
    assert len(cli_g.get("/api/v1/vault/items", headers=hdr_g).json()["items"]) == 1

    # 3d) /repair-ids fails closed while 2FA partner is missing, then clears dangling link once unlocked.
    d_miss = tmp_path / "dangling_miss"
    shutil.copytree(dang_dir, d_miss)
    (d_miss / "totp_vault.json").unlink()
    _c3d, _vc3d, cli_3d, sf_3d, _tf3d = _make_env(d_miss, monkeypatch)
    tok_3d = cli_3d.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_3d = {"X-Vault-Session": tok_3d}
    sf_3d_before = sf_3d.read_bytes()
    r_miss = cli_3d.post("/api/v1/vault/repair-ids", headers=hdr_3d)
    assert r_miss.status_code == 409 and r_miss.json()["detail"] == "totp_missing"
    assert sf_3d.read_bytes() == sf_3d_before

    # When both stores unlocked, /repair-ids clears the dangling link and second call is a no-op.
    r_rep = cli_g.post("/api/v1/vault/repair-ids", headers=hdr_g)
    assert r_rep.status_code == 200, r_rep.text
    assert r_rep.json()["cleared_dangling_links"] == 1 and r_rep.json()["wrote_disk"] is True
    sf_g_after, tf_g_after = sf_g.read_bytes(), tf_g.read_bytes()
    r_rep2 = cli_g.post("/api/v1/vault/repair-ids", headers=hdr_g)
    assert r_rep2.status_code == 200 and r_rep2.json()["wrote_disk"] is False
    assert sf_g.read_bytes() == sf_g_after and tf_g.read_bytes() == tf_g_after
    assert (
        cli_g.get("/api/v1/vault/items/cur-dangling", headers=hdr_g).json()["totp_entry_id"] is None
    )
    assert sha256_bytes(sf_g_after) is not None

    # 4) Two-store linked deletion recovers atomically across all 4 commit_tx_targets fault points.
    for point in ("after_stage", "after_journal", "after_rename_1", "after_rename_2"):
        f_dir = tmp_path / f"del_fault_{point}"
        _cf, vc_f, cli_f, _sf_f, _tf_f = _make_env(f_dir, monkeypatch)
        tok_f = cli_f.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
            "session_token"
        ]
        hdr_f = {"X-Vault-Session": tok_f}
        te_f = cli_f.post(
            "/api/v1/totp/entries",
            headers=hdr_f,
            json={"issuer": "FaultSvc", "account": "f@example.test", "secret": old_sec},
        ).json()["id"]
        ln_f = cli_f.post(
            "/api/v1/vault/items",
            headers=hdr_f,
            json={"type": "login", "title": "FaultLogin", "totp_entry_id": te_f},
        ).json()["id"]

        def _boom(p, _target=point):
            if p == _target:
                raise RuntimeError(f"injected:{p}")

        vc_f._fault_hook = _boom
        r_err = cli_f.delete(f"/api/v1/totp/entries/{te_f}", headers=hdr_f)
        assert r_err.status_code == 500
        vc_f._fault_hook = None

        # Fresh Container replays journal (or sees pre-journal state).
        _cf2, _vc_f2, cli_f2, _sf_f2, _tf_f2 = _make_env(f_dir, monkeypatch)
        tok_f2 = cli_f2.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
            "session_token"
        ]
        hdr_f2 = {"X-Vault-Session": tok_f2}
        det_f = cli_f2.get(f"/api/v1/vault/items/{ln_f}", headers=hdr_f2).json()
        entries_f = cli_f2.get("/api/v1/totp/entries", headers=hdr_f2).json()["entries"]
        if point == "after_stage":
            # Pre-journal crash: both old entry and link remain intact.
            assert det_f["totp_entry_id"] == te_f and len(entries_f) == 1
        else:
            # Post-journal crash: replay completes delete + unlink atomically.
            assert det_f["totp_entry_id"] is None and entries_f == []


def test_codex_r9_2_repair_preserves_missing_parents_in_recovery_folders(tmp_path, monkeypatch):
    """R9 #2 P2: repair creates deterministic recovery folders per missing parent instead of guessing."""
    import base64
    import time

    from src.services.vault.crypto import (
        SECRETS_VAULT_AAD,
        decrypt_blob,
        derive_key,
        encrypt_blob,
        sha256_bytes,
    )

    def _rewrite_secrets(path, mutator):
        env = json.loads(path.read_text("utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(
            decrypt_blob(env["nonce"], env["ciphertext"], key, SECRETS_VAULT_AAD).decode("utf-8")
        )
        mutator(pt)
        env["nonce"], env["ciphertext"] = encrypt_blob(
            json.dumps(pt).encode("utf-8"), key, SECRETS_VAULT_AAD
        )
        env["item_count"] = len(pt["items"])
        env["vault_count"] = len(pt["vaults"])
        path.write_text(json.dumps(env), encoding="utf-8")

    now = time.time()
    expected_tag = sha256_bytes(b"missing")[:6]
    rec_names: list[str] = []

    for label, order in (("wh", ("Work", "Home")), ("hw", ("Home", "Work"))):
        _c, _vc, cli, sf, _tf = _make_env(tmp_path / label, monkeypatch)
        tok = cli.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
            "session_token"
        ]
        hdr = {"X-Vault-Session": tok}

        def _seed(pt, _order=order):
            pt["vaults"] = [
                {"id": f"v-{i}", "name": name, "icon": "shield", "created_at": now}
                for i, name in enumerate(_order)
            ]
            pt["items"] = [
                {
                    "id": "orphan-1",
                    "type": "note",
                    "title": "OrphanNote",
                    "vault_id": "missing",
                    "content": "keep-me",
                    "created_at": now,
                    "updated_at": now,
                }
            ]

        _rewrite_secrets(sf, _seed)
        cli.post("/api/v1/vault/lock", headers=hdr)
        tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
        hdr = {"X-Vault-Session": tok}

        rep = cli.post("/api/v1/vault/repair-ids", headers=hdr)
        assert rep.status_code == 200, rep.text
        assert rep.json() == {
            "repaired_vaults": 0,
            "recovered_folders": 1,
            "repaired_items": 0,
            "repaired_parent_refs": 1,
            "repaired_totp_entries": 0,
            "relinked_items": 0,
            "cleared_invalid_links": 0,
            "cleared_dangling_links": 0,
            "wrote_disk": True,
        }
        rep2 = cli.post("/api/v1/vault/repair-ids", headers=hdr)
        assert rep2.status_code == 200 and rep2.json()["wrote_disk"] is False

        cli.post("/api/v1/vault/lock", headers=hdr)
        tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
        hdr = {"X-Vault-Session": tok}
        vaults = {
            v["id"]: v["name"]
            for v in cli.get("/api/v1/vault/vaults", headers=hdr).json()["vaults"]
        }
        det = cli.get("/api/v1/vault/items/orphan-1", headers=hdr).json()
        parent_name = vaults[det["vault_id"]]
        assert parent_name not in ("Work", "Home")
        assert parent_name == f"Recovered ({expected_tag})"
        rec_names.append(parent_name)

    assert rec_names[0] == rec_names[1]

    # Two identical notes under distinct missing parents stay separate & survive clean restore.
    _cs, _vcs, cli_s, sf_s, _tf_s = _make_env(tmp_path / "split_parents", monkeypatch)
    tok_s = cli_s.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_s = {"X-Vault-Session": tok_s}

    def _seed_split(pt):
        pt["vaults"] = [
            {"id": "v-work", "name": "Work", "icon": "shield", "created_at": now},
            {"id": "v-home", "name": "Home", "icon": "shield", "created_at": now},
        ]
        pt["items"] = [
            {
                "id": "n-a1",
                "type": "note",
                "title": "SameNote",
                "vault_id": "missing-a",
                "content": "identical",
                "created_at": now,
                "updated_at": now,
            },
            {
                "id": "n-a2",
                "type": "note",
                "title": "SecondInA",
                "vault_id": "missing-a",
                "content": "group-a",
                "created_at": now,
                "updated_at": now,
            },
            {
                "id": "n-b1",
                "type": "note",
                "title": "SameNote",
                "vault_id": "missing-b",
                "content": "identical",
                "created_at": now,
                "updated_at": now,
            },
        ]

    _rewrite_secrets(sf_s, _seed_split)
    cli_s.post("/api/v1/vault/lock", headers=hdr_s)
    tok_s = cli_s.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr_s = {"X-Vault-Session": tok_s}

    rep_s = cli_s.post("/api/v1/vault/repair-ids", headers=hdr_s)
    assert rep_s.status_code == 200
    assert rep_s.json()["recovered_folders"] == 2
    assert rep_s.json()["repaired_parent_refs"] == 3
    assert rep_s.json()["wrote_disk"] is True

    bk = cli_s.post(
        "/api/v1/vault/backup/export", headers=hdr_s, json={"passphrase": "UnifiedBackup!1"}
    ).json()["backup"]
    _cc, _vcc, cli_c, _sfc, _tfc = _make_env(tmp_path / "clean_restore", monkeypatch)
    tok_c = cli_c.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_c = {"X-Vault-Session": tok_c}
    pv = cli_c.post(
        "/api/v1/vault/backup/import",
        headers=hdr_c,
        json={"backup": bk, "passphrase": "UnifiedBackup!1", "dry_run": True},
    )
    assert pv.status_code == 200
    assert pv.json()["items_to_import"] == 3 and pv.json()["items_skipped"] == 0
    cm = cli_c.post(
        "/api/v1/vault/backup/import",
        headers=hdr_c,
        json={
            "backup": bk,
            "passphrase": "UnifiedBackup!1",
            "dry_run": False,
            "preview_token": pv.json()["preview_token"],
        },
    )
    assert cm.status_code == 200 and cm.json()["items_imported"] == 3
    det_a1 = cli_c.get("/api/v1/vault/items/n-a1", headers=hdr_c).json()
    det_a2 = cli_c.get("/api/v1/vault/items/n-a2", headers=hdr_c).json()
    det_b1 = cli_c.get("/api/v1/vault/items/n-b1", headers=hdr_c).json()
    assert det_a1["vault_id"] == det_a2["vault_id"]
    assert det_a1["vault_id"] != det_b1["vault_id"]


def test_codex_r9_3_restore_rejects_unreadable_active_match(tmp_path, monkeypatch):
    """R9 #3 P2: restore rejects 409 when all matching active items have unreadable IDs."""
    import base64
    import time

    from src.services.vault.crypto import (
        SECRETS_VAULT_AAD,
        decrypt_blob,
        derive_key,
        encrypt_blob,
        sha256_bytes,
    )

    def _rewrite_secrets(path, mutator):
        env = json.loads(path.read_text("utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(
            decrypt_blob(env["nonce"], env["ciphertext"], key, SECRETS_VAULT_AAD).decode("utf-8")
        )
        mutator(pt)
        env["nonce"], env["ciphertext"] = encrypt_blob(
            json.dumps(pt).encode("utf-8"), key, SECRETS_VAULT_AAD
        )
        env["item_count"] = len(pt["items"])
        env["vault_count"] = len(pt["vaults"])
        path.write_text(json.dumps(env), encoding="utf-8")

    now = time.time()
    c, vc, cli, sf, tf = _make_env(tmp_path / "only_bad", monkeypatch)
    tok = cli.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr = {"X-Vault-Session": tok}

    def _seed_bad(pt):
        vid = pt["vaults"][0]["id"]
        pt["items"] = [
            {
                "id": "bad/item",
                "type": "login",
                "title": "SharedLogin",
                "vault_id": vid,
                "username": "u",
                "password": "pw",
                "created_at": now,
                "updated_at": now,
            }
        ]

    _rewrite_secrets(sf, _seed_bad)
    cli.post("/api/v1/vault/lock", headers=hdr)
    tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr = {"X-Vault-Session": tok}

    good_bk = _wrap_test_unified_backup(
        {
            "vaults": [{"id": "src-p", "name": "Personal"}],
            "items": [
                {
                    "id": "good",
                    "type": "login",
                    "title": "SharedLogin",
                    "vault_id": "src-p",
                    "username": "u",
                    "password": "pw",
                }
            ],
            "include_totp": False,
        }
    )
    bk_bytes = json.dumps(good_bk, sort_keys=True, separators=(",", ":")).encode("utf-8")
    with vc.paired_gate():
        valid_tok = vc._compute_preview_token_locked(
            sha256_bytes(bk_bytes), {"conflict_policy": "reject"}
        )

    events: list[int] = []
    cb = lambda: events.append(1)  # noqa: E731
    c.event_bus.subscribe(cb)
    sf_before, tf_before = sf.read_bytes(), tf.read_bytes()
    try:
        for dry_run in (True, False):
            body = {"backup": good_bk, "passphrase": "BackupPassword!1", "dry_run": dry_run}
            if not dry_run:
                body["preview_token"] = valid_tok
            r = cli.post("/api/v1/vault/backup/import", headers=hdr, json=body)
            assert r.status_code == 409, (dry_run, r.text)
            assert r.json()["detail"] == "local_id_requires_repair"
    finally:
        c.event_bus.unsubscribe(cb)
    assert events == [] and sf.read_bytes() == sf_before and tf.read_bytes() == tf_before

    # After repair, record is readable and repeat restore skips cleanly.
    assert cli.post("/api/v1/vault/repair-ids", headers=hdr).json()["repaired_items"] == 1
    items = cli.get("/api/v1/vault/items", headers=hdr).json()["items"]
    assert (
        len(items) == 1
        and cli.get(f"/api/v1/vault/items/{items[0]['id']}", headers=hdr).status_code == 200
    )
    pv_after = cli.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={"backup": good_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert pv_after.status_code == 200
    assert pv_after.json()["items_to_import"] == 0 and pv_after.json()["items_skipped"] == 1
    cm_after = cli.post(
        "/api/v1/vault/backup/import",
        headers=hdr,
        json={
            "backup": good_bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pv_after.json()["preview_token"],
        },
    )
    assert cm_after.status_code == 200 and cm_after.json()["wrote_disk"] is False

    # If a valid-ID active match exists alongside the invalid-ID one, restore skips cleanly.
    _c2, _vc2, cli2, sf2, _tf2 = _make_env(tmp_path / "mixed_match", monkeypatch)
    tok2 = cli2.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr2 = {"X-Vault-Session": tok2}

    def _seed_mixed(pt):
        vid = pt["vaults"][0]["id"]
        pt["items"] = [
            {
                "id": "bad/item",
                "type": "login",
                "title": "SharedLogin",
                "vault_id": vid,
                "username": "u",
                "password": "pw",
                "created_at": now,
                "updated_at": now,
            },
            {
                "id": "valid-item",
                "type": "login",
                "title": "SharedLogin",
                "vault_id": vid,
                "username": "u",
                "password": "pw",
                "created_at": now,
                "updated_at": now,
            },
        ]

    _rewrite_secrets(sf2, _seed_mixed)
    cli2.post("/api/v1/vault/lock", headers=hdr2)
    tok2 = cli2.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}
    pv2 = cli2.post(
        "/api/v1/vault/backup/import",
        headers=hdr2,
        json={"backup": good_bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert pv2.status_code == 200
    assert pv2.json()["items_to_import"] == 0 and pv2.json()["items_skipped"] == 1
    cm2 = cli2.post(
        "/api/v1/vault/backup/import",
        headers=hdr2,
        json={
            "backup": good_bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pv2.json()["preview_token"],
        },
    )
    assert cm2.status_code == 200 and cm2.json()["wrote_disk"] is False


def test_codex_r9_4_writers_reject_incompatible_folders_and_allow_move_out(tmp_path, monkeypatch):
    """R9 #4 P2: create, PATCH, move and bulk import reject incompatible target folders."""
    import base64
    import time

    from src.services.vault.crypto import (
        SECRETS_VAULT_AAD,
        decrypt_blob,
        derive_key,
        encrypt_blob,
        sha256_bytes,
    )

    def _rewrite_secrets(path, mutator):
        env = json.loads(path.read_text("utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(
            decrypt_blob(env["nonce"], env["ciphertext"], key, SECRETS_VAULT_AAD).decode("utf-8")
        )
        mutator(pt)
        env["nonce"], env["ciphertext"] = encrypt_blob(
            json.dumps(pt).encode("utf-8"), key, SECRETS_VAULT_AAD
        )
        env["item_count"] = len(pt["items"])
        env["vault_count"] = len(pt["vaults"])
        path.write_text(json.dumps(env), encoding="utf-8")

    now = time.time()
    f65 = "f" * 65

    # Fixture 1: 65-char first folder blocks default create and default .env preview/commit pre-dedup.
    c1, vc1, cli1, sf1, _tf1 = _make_env(tmp_path / "f65_first", monkeypatch)
    tok1 = cli1.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr1 = {"X-Vault-Session": tok1}

    def _seed_f65(pt):
        pt["vaults"] = [
            {"id": f65, "name": "BadFirst65", "icon": "shield", "created_at": now},
            {"id": "good-f", "name": "GoodFolder", "icon": "shield", "created_at": now},
        ]
        pt["items"] = [
            {
                "id": "inside-f65",
                "type": "api_key",
                "title": "Imported .env",
                "vault_id": f65,
                "environment": "dev",
                "provider": "",
                "credentials": [{"label": "K", "env_var": "K", "value": "1", "concealed": True}],
                "created_at": now,
                "updated_at": now,
            }
        ]

    _rewrite_secrets(sf1, _seed_f65)
    cli1.post("/api/v1/vault/lock", headers=hdr1)
    tok1 = cli1.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr1 = {"X-Vault-Session": tok1}

    env_text = "K=1\n"
    env_opts = {
        "fmt": "env",
        "vault_id": None,
        "title": "Imported .env",
        "environment": "dev",
        "provider": "",
        "skip_invalid": False,
    }
    with vc1.paired_gate():
        env_tok = vc1._compute_preview_token_locked(
            sha256_bytes(env_text.encode("utf-8")), env_opts
        )

    events1: list[int] = []
    cb1 = lambda: events1.append(1)  # noqa: E731
    c1.event_bus.subscribe(cb1)
    sf1_before = sf1.read_bytes()
    try:
        r_cr = cli1.post(
            "/api/v1/vault/items", headers=hdr1, json={"type": "note", "title": "DefaultBad"}
        )
        assert r_cr.status_code == 409 and r_cr.json()["detail"] == "local_id_requires_repair"
        r_pv = cli1.post(
            "/api/v1/vault/import",
            headers=hdr1,
            json={"format": "env", "text": env_text, "dry_run": True},
        )
        assert r_pv.status_code == 409 and r_pv.json()["detail"] == "local_id_requires_repair"
        r_cm = cli1.post(
            "/api/v1/vault/import",
            headers=hdr1,
            json={"format": "env", "text": env_text, "dry_run": False, "preview_token": env_tok},
        )
        assert r_cm.status_code == 409 and r_cm.json()["detail"] == "local_id_requires_repair"
    finally:
        c1.event_bus.unsubscribe(cb1)
    assert events1 == [] and sf1.read_bytes() == sf1_before

    # Moving OUT of f65 to good-f succeeds and survives reopen.
    r_mv = cli1.patch("/api/v1/vault/items/inside-f65", headers=hdr1, json={"vault_id": "good-f"})
    assert r_mv.status_code == 200 and r_mv.json()["vault_id"] == "good-f"

    # Fixture 2: explicit slash folder rejected in create, PATCH, .env preview/commit, and delete-move.
    c2, vc2, cli2, sf2, _tf2 = _make_env(tmp_path / "slash_folder", monkeypatch)
    tok2 = cli2.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr2 = {"X-Vault-Session": tok2}

    def _seed_slash(pt):
        pt["vaults"] = [
            {"id": "good-f", "name": "GoodFolder", "icon": "shield", "created_at": now},
            {"id": "old/folder", "name": "LegacySlash", "icon": "shield", "created_at": now},
        ]
        pt["items"] = [
            {
                "id": "in-good",
                "type": "note",
                "title": "GoodNote",
                "vault_id": "good-f",
                "content": "ok",
                "created_at": now,
                "updated_at": now,
            },
            {
                "id": "in-slash",
                "type": "note",
                "title": "SlashNote",
                "vault_id": "old/folder",
                "content": "legacy",
                "created_at": now,
                "updated_at": now,
            },
        ]

    _rewrite_secrets(sf2, _seed_slash)
    cli2.post("/api/v1/vault/lock", headers=hdr2)
    tok2 = cli2.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}

    # Direct service-level checks for explicit slash ID (FastAPI routes accept <=64 chars).
    with vc2.paired_gate():
        try:
            vc2.secrets_vault.create_item_locked(
                {"type": "note", "title": "Bad", "vault_id": "old/folder"}
            )
            raise AssertionError("expected VaultConflictError")
        except Exception as exc:
            assert getattr(exc, "code", None) == "local_id_requires_repair"
        try:
            vc2.secrets_vault.update_item_locked("in-good", {"vault_id": "old/folder"})
            raise AssertionError("expected VaultConflictError")
        except Exception as exc:
            assert getattr(exc, "code", None) == "local_id_requires_repair"
        try:
            vc2.secrets_vault.delete_vault_locked("good-f", move_to_vault_id="old/folder")
            raise AssertionError("expected VaultConflictError")
        except Exception as exc:
            assert getattr(exc, "code", None) == "local_id_requires_repair"

    events2: list[int] = []
    cb2 = lambda: events2.append(1)  # noqa: E731
    c2.event_bus.subscribe(cb2)
    sf2_before = sf2.read_bytes()
    try:
        assert (
            cli2.post(
                "/api/v1/vault/items",
                headers=hdr2,
                json={"type": "note", "title": "Bad", "vault_id": "old/folder"},
            ).status_code
            == 409
        )
        assert (
            cli2.patch(
                "/api/v1/vault/items/in-good", headers=hdr2, json={"vault_id": "old/folder"}
            ).status_code
            == 409
        )
        assert (
            cli2.post(
                "/api/v1/vault/import",
                headers=hdr2,
                json={"format": "env", "vault_id": "old/folder", "text": "X=1\n", "dry_run": True},
            ).status_code
            == 409
        )
    finally:
        c2.event_bus.unsubscribe(cb2)
    assert events2 == [] and sf2.read_bytes() == sf2_before

    # Moving OUT of old/folder to good-f works and survives reopen!
    r_out = cli2.patch("/api/v1/vault/items/in-slash", headers=hdr2, json={"vault_id": "good-f"})
    assert r_out.status_code == 200 and r_out.json()["vault_id"] == "good-f"
    cli2.post("/api/v1/vault/lock", headers=hdr2)
    tok2 = cli2.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}
    assert cli2.get("/api/v1/vault/items/in-slash", headers=hdr2).json()["vault_id"] == "good-f"


def test_codex_r10_1_direct_service_paired_delete_and_import(tmp_path, monkeypatch):
    """R10 #1 P1: direct Flet/service delete_entry & import_encrypted_backup enforce paired rules."""
    import base64
    import shutil
    import threading
    import time

    from src.services.totp.vault import TotpVaultService, VaultLockedError
    from src.services.vault.crypto import (
        SECRETS_VAULT_AAD,
        decrypt_blob,
        derive_key,
        encrypt_blob,
    )

    def _rewrite_secrets(path, mutator):
        env = json.loads(path.read_text("utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(
            decrypt_blob(env["nonce"], env["ciphertext"], key, SECRETS_VAULT_AAD).decode("utf-8")
        )
        mutator(pt)
        env["nonce"], env["ciphertext"] = encrypt_blob(
            json.dumps(pt).encode("utf-8"), key, SECRETS_VAULT_AAD
        )
        env["item_count"] = len(pt["items"])
        env["vault_count"] = len(pt["vaults"])
        path.write_text(json.dumps(env), encoding="utf-8")

    old_sec = "JBSWY3DPEHPK3PXP"
    cur_sec = "KRSXG5CTMVRXEZLU"

    # 1) Both stores unlocked: direct tv.delete_entry unlinks atomically & direct import reserves IDs.
    d1 = tmp_path / "direct_unlocked"
    _c1, vc1, cli1, sf1, tf1 = _make_env(d1, monkeypatch)
    tv1 = vc1.totp_vault
    tok1 = cli1.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr1 = {"X-Vault-Session": tok1}
    te_old = tv1.add_entry(secret=old_sec, issuer="OldService", account="old@example.test")
    tid_old = te_old.id
    te_solo = tv1.add_entry(secret="MFRGGZDFMZTWQ2LK", issuer="Solo", account="s@example.test")
    old_bk = tv1.export_encrypted_backup("LegacyBk!1")
    tv1.update_entry(tid_old, secret=cur_sec, issuer="CurrentService", account="cur@example.test")
    cur_id = cli1.post(
        "/api/v1/vault/items",
        headers=hdr1,
        json={
            "type": "login",
            "title": "CurrentService",
            "username": "cur@example.test",
            "password": "pw",
            "totp_entry_id": tid_old,
        },
    ).json()["id"]

    # Unlinked direct delete leaves Secrets untouched.
    sf1_before_solo = sf1.read_bytes()
    assert tv1.delete_entry(te_solo.id) is True
    assert sf1.read_bytes() == sf1_before_solo

    # Linked direct delete unlinks atomically.
    assert tv1.delete_entry(tid_old) is True
    vc1.lock_all()
    tok1 = cli1.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr1 = {"X-Vault-Session": tok1}
    det1 = cli1.get(f"/api/v1/vault/items/{cur_id}", headers=hdr1).json()
    assert det1["totp_entry_id"] is None and det1.get("linked_totp") is None

    # Direct import of old backup never reattaches to CurrentService.
    imp1 = tv1.import_encrypted_backup(old_bk, "LegacyBk!1")
    assert imp1["imported"] == 2
    vc1.lock_all()
    tok1 = cli1.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr1 = {"X-Vault-Session": tok1}
    det1b = cli1.get(f"/api/v1/vault/items/{cur_id}", headers=hdr1).json()
    assert det1b["totp_entry_id"] is None and det1b.get("linked_totp") is None

    # 2) Pre-fix dangling store: test both unlocked direct import AND lock -> 2FA-only unlock.
    d2 = tmp_path / "direct_dangling"
    _c2, vc2, cli2, sf2, tf2 = _make_env(d2, monkeypatch)
    tv2 = vc2.totp_vault
    cli2.post("/api/v1/vault/setup", json={"master_password": MASTER_PW})
    te2 = tv2.add_entry(secret=old_sec, issuer="OldService", account="old@example.test")
    te2_solo = tv2.add_entry(secret="MFRGGZDFMZTWQ2LK", issuer="Unref", account="u@example.test")
    bk2 = tv2.export_encrypted_backup("LegacyBk!1")
    assert tv2.delete_entry(te2.id) is True
    assert tv2.delete_entry(te2_solo.id) is True
    now = time.time()

    def _inject_dangling(pt):
        vid = pt["vaults"][0]["id"]
        pt["items"] = [
            {
                "id": "cur-dang",
                "type": "login",
                "title": "CurrentService",
                "vault_id": vid,
                "username": "cur@example.test",
                "password": "pw",
                "totp_entry_id": te2.id,
                "created_at": now,
                "updated_at": now,
            }
        ]

    _rewrite_secrets(sf2, _inject_dangling)

    # 2a) Both unlocked: reserves dangling te2.id, preserves unreferenced te2_solo.id.
    d2_un = tmp_path / "direct_dangling_unlocked"
    shutil.copytree(d2, d2_un)
    _c2a, vc2a, cli2a, _sf2a, _tf2a = _make_env(d2_un, monkeypatch)
    tok2a = cli2a.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2a = {"X-Vault-Session": tok2a}
    assert vc2a.totp_vault.import_encrypted_backup(bk2, "LegacyBk!1")["imported"] == 2
    by_iss_a = {e.issuer: e.id for e in vc2a.totp_vault._entries.values()}
    assert by_iss_a["OldService"] != te2.id
    assert by_iss_a["Unref"] == te2_solo.id
    det2a = cli2a.get("/api/v1/vault/items/cur-dang", headers=hdr2a).json()
    assert det2a["linked_totp"] is None and det2a["totp_entry_id"] == te2.id

    # 2b) Lock -> direct 2FA-only unlock: delete fails closed (vault_locked) & import mints fresh IDs.
    d2_to = tmp_path / "direct_totp_only"
    shutil.copytree(d2, d2_to)
    _c2b, vc2b, cli2b, sf2b, tf2b = _make_env(d2_to, monkeypatch)
    tv2b = vc2b.totp_vault
    tv2b.unlock(MASTER_PW)
    assert vc2b.secrets_vault._locked is True
    # Import mints fresh IDs since Secrets is unreadable.
    assert tv2b.import_encrypted_backup(bk2, "LegacyBk!1")["imported"] == 2
    by_iss_b = {e.issuer: e.id for e in tv2b._entries.values()}
    assert by_iss_b["OldService"] != te2.id
    assert by_iss_b["Unref"] != te2_solo.id
    # Direct delete fails closed with zero writes to either file.
    sf2b_before, tf2b_before = sf2b.read_bytes(), tf2b.read_bytes()
    with pytest.raises(VaultLockedError):
        tv2b.delete_entry(by_iss_b["OldService"])
    assert sf2b.read_bytes() == sf2b_before and tf2b.read_bytes() == tf2b_before
    # After full unlock, CurrentService stays unattached.
    tok2b = cli2b.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2b = {"X-Vault-Session": tok2b}
    det2b = cli2b.get("/api/v1/vault/items/cur-dang", headers=hdr2b).json()
    assert det2b["linked_totp"] is None and det2b["totp_entry_id"] == te2.id

    # 3) 4 concurrent direct tv.delete_entry calls on a linked entry -> exactly 1 True, 0 link left.
    d3 = tmp_path / "direct_concurrent"
    _c3, vc3, cli3, _sf3, _tf3 = _make_env(d3, monkeypatch)
    tok3 = cli3.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr3 = {"X-Vault-Session": tok3}
    te3 = vc3.totp_vault.add_entry(secret=old_sec, issuer="RaceSvc", account="r@example.test")
    ln3 = cli3.post(
        "/api/v1/vault/items",
        headers=hdr3,
        json={"type": "login", "title": "RaceLogin", "totp_entry_id": te3.id},
    ).json()["id"]
    results: list[bool] = []
    barrier = threading.Barrier(4)

    def _run_del():
        barrier.wait()
        results.append(vc3.totp_vault.delete_entry(te3.id))

    threads = [threading.Thread(target=_run_del) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(results) == [False, False, False, True]
    assert cli3.get(f"/api/v1/vault/items/{ln3}", headers=hdr3).json()["totp_entry_id"] is None

    # 4) Bare uncoordinated TotpVaultService with paired sibling artifacts refuses delete & remaps import.
    d4 = tmp_path / "bare_paired"
    shutil.copytree(d2, d4)
    bare_tv = TotpVaultService(file_path=str(d4 / "totp_vault.json"))
    bare_tv.unlock(MASTER_PW)
    assert bare_tv.import_encrypted_backup(bk2, "LegacyBk!1")["imported"] == 2
    bare_by_iss = {e.issuer: e.id for e in bare_tv._entries.values()}
    assert bare_by_iss["OldService"] != te2.id
    with pytest.raises(VaultLockedError):
        bare_tv.delete_entry(bare_by_iss["OldService"])


def test_codex_r10_2_legacy_backup_preserves_distinct_counters_and_notes(tmp_path, monkeypatch):
    """R10 #2 P1: legacy 2FA backup restore uses pre-import snapshot so distinct HOTP rows survive."""
    from src.services.totp.vault import TotpVaultService

    secret_b32 = "JBSWY3DPEHPK3PXP"

    for order_name, rows in (
        (
            "asc_2_9",
            [
                (2, "Ops", "primary"),
                (9, "Backup", "secondary"),
            ],
        ),
        (
            "desc_9_2",
            [
                (9, "Backup", "secondary"),
                (2, "Ops", "primary"),
            ],
        ),
    ):
        src_dir = tmp_path / f"src_{order_name}"
        src_dir.mkdir()
        src_tv = TotpVaultService(file_path=str(src_dir / "totp_vault.json"))
        for counter, grp, note in rows:
            src_tv.add_entry(
                secret=secret_b32,
                issuer="SharedHOTP",
                account="alice@example.test",
                otp_type="hotp",
                counter=counter,
                group=grp,
                notes=note,
            )
        bk = src_tv.export_encrypted_backup("HotpBackup!1")

        # Direct restore into blank destination.
        dst_dir = tmp_path / f"dst_direct_{order_name}"
        dst_dir.mkdir()
        dst_tv = TotpVaultService(file_path=str(dst_dir / "totp_vault.json"))
        r1 = dst_tv.import_encrypted_backup(bk, "HotpBackup!1")
        assert r1 == {"imported": 2, "skipped": 0, "total": 2}, (order_name, r1)

        # Reopen and assert BOTH distinct records survived intact.
        reopened = TotpVaultService(file_path=str(dst_dir / "totp_vault.json"))
        got = {(e.counter, e.group, e.notes) for e in reopened._entries.values()}
        assert got == {(2, "Ops", "primary"), (9, "Backup", "secondary")}, (order_name, got)

        # Idempotent retry produces 0 imports, 2 skipped, zero disk write.
        tf_path = dst_dir / "totp_vault.json"
        before_bytes = tf_path.read_bytes()
        r2 = reopened.import_encrypted_backup(bk, "HotpBackup!1")
        assert r2 == {"imported": 0, "skipped": 2, "total": 2}
        assert tf_path.read_bytes() == before_bytes

        # Progress local counter (2 -> 5); re-importing old backup does NOT roll it back.
        entry_2 = next(e for e in reopened._entries.values() if e.counter == 2)
        for _ in range(3):
            reopened.increment_hotp(entry_2.id)
        r3 = reopened.import_encrypted_backup(bk, "HotpBackup!1")
        assert r3 == {"imported": 0, "skipped": 2, "total": 2}
        got_after = {(e.counter, e.group, e.notes) for e in reopened._entries.values()}
        assert got_after == {(5, "Ops", "primary"), (9, "Backup", "secondary")}

        # REST restore onto a blank paired store also keeps both rows.
        _c, _vc, cli, _sf, _tf = _make_env(tmp_path / f"dst_rest_{order_name}", monkeypatch)
        tok = cli.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
            "session_token"
        ]
        hdr = {"X-Vault-Session": tok}
        rr = cli.post(
            "/api/v1/totp/backup/import",
            headers=hdr,
            json={"backup": bk, "passphrase": "HotpBackup!1"},
        )
        assert rr.status_code == 200 and rr.json() == {"imported": 2, "skipped": 0, "total": 2}
        entries = cli.get("/api/v1/totp/entries", headers=hdr).json()["entries"]
        assert {(e["counter"], e["group"], e["notes"]) for e in entries} == {
            (2, "Ops", "primary"),
            (9, "Backup", "secondary"),
        }


def test_codex_r10_3_restore_never_captures_local_orphan_notes(tmp_path, monkeypatch):
    """R10 #3 P2: unified restore reserves missing local parent IDs so orphans are never captured."""
    import base64
    import shutil
    import time

    from src.services.vault.crypto import (
        SECRETS_VAULT_AAD,
        decrypt_blob,
        derive_key,
        encrypt_blob,
        sha256_bytes,
    )

    def _rewrite_secrets(path, mutator):
        env = json.loads(path.read_text("utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(
            decrypt_blob(env["nonce"], env["ciphertext"], key, SECRETS_VAULT_AAD).decode("utf-8")
        )
        mutator(pt)
        env["nonce"], env["ciphertext"] = encrypt_blob(
            json.dumps(pt).encode("utf-8"), key, SECRETS_VAULT_AAD
        )
        env["item_count"] = len(pt["items"])
        env["vault_count"] = len(pt["vaults"])
        path.write_text(json.dumps(env), encoding="utf-8")

    now = time.time()
    bk = _wrap_test_unified_backup(
        {
            "vaults": [{"id": "inc-f", "name": "Incoming"}],
            "items": [
                {
                    "id": "src-same",
                    "type": "note",
                    "title": "Same",
                    "vault_id": "inc-f",
                    "content": "shared",
                }
            ],
            "include_totp": False,
        }
    )

    # Seed base orphan store: NO folder "inc-f", two local notes pointing to "inc-f".
    seed_dir = tmp_path / "seed_orphan"
    _cs, _vcs, cli_s, sf_s, _tf_s = _make_env(seed_dir, monkeypatch)
    tok_s = cli_s.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr_s = {"X-Vault-Session": tok_s}

    def _seed_orphans(pt):
        pt["vaults"] = [{"id": "v-work", "name": "Work", "icon": "shield", "created_at": now}]
        pt["items"] = [
            {
                "id": "loc-same",
                "type": "note",
                "title": "Same",
                "vault_id": "inc-f",
                "content": "shared",
                "created_at": now,
                "updated_at": now,
            },
            {
                "id": "loc-only",
                "type": "note",
                "title": "Local only",
                "vault_id": "inc-f",
                "content": "only-local",
                "created_at": now,
                "updated_at": now,
            },
        ]

    _rewrite_secrets(sf_s, _seed_orphans)
    cli_s.post("/api/v1/vault/lock", headers=hdr_s)
    expected_rec = f"Recovered ({sha256_bytes(b'inc-f')[:6]})"

    # Order A: Restore FIRST -> Repair SECOND.
    dir_a = tmp_path / "order_a"
    shutil.copytree(seed_dir, dir_a)
    _ca, _vca, cli_a, _sfa, _tfa = _make_env(dir_a, monkeypatch)
    tok_a = cli_a.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr_a = {"X-Vault-Session": tok_a}
    pv_a = cli_a.post(
        "/api/v1/vault/backup/import",
        headers=hdr_a,
        json={"backup": bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert pv_a.status_code == 200
    assert pv_a.json()["items_to_import"] == 1 and pv_a.json()["items_skipped"] == 0
    cm_a = cli_a.post(
        "/api/v1/vault/backup/import",
        headers=hdr_a,
        json={
            "backup": bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pv_a.json()["preview_token"],
        },
    )
    assert cm_a.status_code == 200 and cm_a.json()["items_imported"] == 1
    assert cli_a.get("/api/v1/vault/items/loc-only", headers=hdr_a).json()["vault_id"] == "inc-f"
    assert cli_a.get("/api/v1/vault/items/loc-same", headers=hdr_a).json()["vault_id"] == "inc-f"
    assert cli_a.get("/api/v1/vault/items/src-same", headers=hdr_a).json()["vault_id"] != "inc-f"
    rep_a = cli_a.post("/api/v1/vault/repair-ids", headers=hdr_a).json()
    assert rep_a["recovered_folders"] == 1 and rep_a["repaired_parent_refs"] == 2
    cli_a.post("/api/v1/vault/lock", headers=hdr_a)
    tok_a = cli_a.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr_a = {"X-Vault-Session": tok_a}
    vmap_a = {
        v["id"]: v["name"]
        for v in cli_a.get("/api/v1/vault/vaults", headers=hdr_a).json()["vaults"]
    }
    membership_a = {
        it["id"]: vmap_a[it["vault_id"]]
        for it in cli_a.get("/api/v1/vault/items", headers=hdr_a).json()["items"]
    }
    assert membership_a == {
        "loc-same": expected_rec,
        "loc-only": expected_rec,
        "src-same": "Incoming",
    }

    # Order B: Repair FIRST -> Restore SECOND -> identical membership.
    dir_b = tmp_path / "order_b"
    shutil.copytree(seed_dir, dir_b)
    _cb, _vcb, cli_b, _sfb, _tfb = _make_env(dir_b, monkeypatch)
    tok_b = cli_b.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr_b = {"X-Vault-Session": tok_b}
    rep_b = cli_b.post("/api/v1/vault/repair-ids", headers=hdr_b).json()
    assert rep_b["recovered_folders"] == 1 and rep_b["repaired_parent_refs"] == 2
    pv_b = cli_b.post(
        "/api/v1/vault/backup/import",
        headers=hdr_b,
        json={"backup": bk, "passphrase": "BackupPassword!1", "dry_run": True},
    )
    assert pv_b.status_code == 200
    assert pv_b.json()["items_to_import"] == 1 and pv_b.json()["items_skipped"] == 0
    cm_b = cli_b.post(
        "/api/v1/vault/backup/import",
        headers=hdr_b,
        json={
            "backup": bk,
            "passphrase": "BackupPassword!1",
            "dry_run": False,
            "preview_token": pv_b.json()["preview_token"],
        },
    )
    assert cm_b.status_code == 200 and cm_b.json()["items_imported"] == 1
    cli_b.post("/api/v1/vault/lock", headers=hdr_b)
    tok_b = cli_b.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr_b = {"X-Vault-Session": tok_b}
    vmap_b = {
        v["id"]: v["name"]
        for v in cli_b.get("/api/v1/vault/vaults", headers=hdr_b).json()["vaults"]
    }
    membership_b = {
        it["id"]: vmap_b[it["vault_id"]]
        for it in cli_b.get("/api/v1/vault/items", headers=hdr_b).json()["items"]
    }
    assert membership_b == membership_a


def test_codex_r10_4_bulk_and_legacy_imports_reject_unreadable_only_matches(tmp_path, monkeypatch):
    """R10 #4 P2: bulk .env, legacy 2FA backup, and text imports fail closed on unreadable-only matches."""
    import base64
    import time

    from src.services.totp.vault import TotpVaultService
    from src.services.vault.crypto import (
        SECRETS_VAULT_AAD,
        TOTP_VAULT_AAD,
        VaultConflictError,
        decrypt_blob,
        derive_key,
        encrypt_blob,
        sha256_bytes,
    )

    def _rewrite_encrypted(path, aad, mutator):
        env = json.loads(path.read_text("utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(decrypt_blob(env["nonce"], env["ciphertext"], key, aad).decode("utf-8"))
        mutator(pt)
        env["nonce"], env["ciphertext"] = encrypt_blob(json.dumps(pt).encode("utf-8"), key, aad)
        if "item_count" in env:
            env["item_count"] = len(pt["items"])
        if "vault_count" in env:
            env["vault_count"] = len(pt["vaults"])
        if "entry_count" in env:
            env["entry_count"] = len(pt["entries"])
        path.write_text(json.dumps(env), encoding="utf-8")

    now = time.time()

    # 1) Bulk .env import against unreadable-only match "bad/item".
    c1, vc1, cli1, sf1, _tf1 = _make_env(tmp_path / "env_bad", monkeypatch)
    tok1 = cli1.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr1 = {"X-Vault-Session": tok1}

    def _seed_bad_env(pt):
        vid = pt["vaults"][0]["id"]
        pt["items"] = [
            {
                "id": "bad/item",
                "type": "api_key",
                "title": "Imported .env",
                "vault_id": vid,
                "environment": "dev",
                "provider": "",
                "credentials": [{"label": "K", "env_var": "K", "value": "1", "concealed": True}],
                "created_at": now,
                "updated_at": now,
            }
        ]

    _rewrite_encrypted(sf1, SECRETS_VAULT_AAD, _seed_bad_env)
    cli1.post("/api/v1/vault/lock", headers=hdr1)
    tok1 = cli1.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr1 = {"X-Vault-Session": tok1}

    env_text = "K=1\n"
    env_opts = {
        "fmt": "env",
        "vault_id": None,
        "title": "Imported .env",
        "environment": "dev",
        "provider": "",
        "skip_invalid": False,
    }
    with vc1.paired_gate():
        env_tok = vc1._compute_preview_token_locked(
            sha256_bytes(env_text.encode("utf-8")), env_opts
        )

    ev1: list[int] = []
    cb1 = lambda: ev1.append(1)  # noqa: E731
    c1.event_bus.subscribe(cb1)
    sf1_before = sf1.read_bytes()
    try:
        for dry_run in (True, False):
            body = {"format": "env", "text": env_text, "dry_run": dry_run}
            if not dry_run:
                body["preview_token"] = env_tok
            r = cli1.post("/api/v1/vault/import", headers=hdr1, json=body)
            assert r.status_code == 409 and r.json()["detail"] == "local_id_requires_repair"
    finally:
        c1.event_bus.unsubscribe(cb1)
    assert ev1 == [] and sf1.read_bytes() == sf1_before

    # Repair -> retry skips cleanly.
    assert cli1.post("/api/v1/vault/repair-ids", headers=hdr1).json()["repaired_items"] == 1
    pv_ok = cli1.post(
        "/api/v1/vault/import",
        headers=hdr1,
        json={"format": "env", "text": env_text, "dry_run": True},
    )
    assert pv_ok.status_code == 200 and pv_ok.json()["skipped_duplicates"] == 1

    # Mixed valid + invalid active match skips cleanly without conflict.
    _c1m, _vc1m, cli1m, sf1m, _tf1m = _make_env(tmp_path / "env_mixed", monkeypatch)
    tok1m = cli1m.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr1m = {"X-Vault-Session": tok1m}

    def _seed_mixed_env(pt):
        vid = pt["vaults"][0]["id"]
        pt["items"] = [
            {
                "id": "bad/item",
                "type": "api_key",
                "title": "Imported .env",
                "vault_id": vid,
                "environment": "dev",
                "provider": "",
                "credentials": [{"label": "K", "env_var": "K", "value": "1", "concealed": True}],
                "created_at": now,
                "updated_at": now,
            },
            {
                "id": "valid-item",
                "type": "api_key",
                "title": "Imported .env",
                "vault_id": vid,
                "environment": "dev",
                "provider": "",
                "credentials": [{"label": "K", "env_var": "K", "value": "1", "concealed": True}],
                "created_at": now,
                "updated_at": now,
            },
        ]

    _rewrite_encrypted(sf1m, SECRETS_VAULT_AAD, _seed_mixed_env)
    cli1m.post("/api/v1/vault/lock", headers=hdr1m)
    tok1m = cli1m.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr1m = {"X-Vault-Session": tok1m}
    pv_mix = cli1m.post(
        "/api/v1/vault/import",
        headers=hdr1m,
        json={"format": "env", "text": env_text, "dry_run": True},
    )
    assert pv_mix.status_code == 200 and pv_mix.json()["skipped_duplicates"] == 1

    # 2) Legacy 2FA backup import & import_text against unreadable-only match "bad/id".
    src_dir = tmp_path / "src_totp_bk"
    src_dir.mkdir()
    src_tv = TotpVaultService(file_path=str(src_dir / "totp_vault.json"))
    src_tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="DupSvc", account="alice@example.test")
    src_tv.add_entry(secret="KRSXG5CTMVRXEZLU", issuer="NewSvc", account="bob@example.test")
    bk_totp = src_tv.export_encrypted_backup("LegacyBk!1")

    c2, vc2, cli2, _sf2, tf2 = _make_env(tmp_path / "totp_bad", monkeypatch)
    tok2 = cli2.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr2 = {"X-Vault-Session": tok2}

    def _seed_bad_totp(pt):
        pt["entries"] = [
            {
                "id": "bad/id",
                "issuer": "DupSvc",
                "account": "alice@example.test",
                "secret": "JBSWY3DPEHPK3PXP",
                "otp_type": "totp",
                "algorithm": "SHA1",
                "digits": 6,
                "period": 30,
                "counter": 0,
                "group": "",
                "profile_name": None,
                "notes": "",
                "favorite": False,
                "created_at": now,
                "updated_at": now,
            }
        ]

    _rewrite_encrypted(tf2, TOTP_VAULT_AAD, _seed_bad_totp)
    cli2.post("/api/v1/vault/lock", headers=hdr2)
    tok2 = cli2.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2 = {"X-Vault-Session": tok2}

    ev2: list[int] = []
    cb2 = lambda: ev2.append(1)  # noqa: E731
    c2.event_bus.subscribe(cb2)
    tf2_before = tf2.read_bytes()
    try:
        r_bk = cli2.post(
            "/api/v1/totp/backup/import",
            headers=hdr2,
            json={"backup": bk_totp, "passphrase": "LegacyBk!1"},
        )
        assert r_bk.status_code == 409 and r_bk.json()["detail"] == "local_id_requires_repair"
        with pytest.raises(VaultConflictError) as ei:
            vc2.totp_vault.import_encrypted_backup(bk_totp, "LegacyBk!1")
        assert ei.value.code == "local_id_requires_repair"
        r_txt = cli2.post(
            "/api/v1/totp/import",
            headers=hdr2,
            json={
                "text": "otpauth://totp/DupSvc:alice@example.test?secret=JBSWY3DPEHPK3PXP&issuer=DupSvc"
            },
        )
        assert r_txt.status_code == 409 and r_txt.json()["detail"] == "local_id_requires_repair"
    finally:
        c2.event_bus.unsubscribe(cb2)
    assert ev2 == [] and tf2.read_bytes() == tf2_before

    # Repair -> retry succeeds (DupSvc skipped, NewSvc imported).
    assert cli2.post("/api/v1/vault/repair-ids", headers=hdr2).json()["repaired_totp_entries"] == 1
    r_bk_ok = cli2.post(
        "/api/v1/totp/backup/import",
        headers=hdr2,
        json={"backup": bk_totp, "passphrase": "LegacyBk!1"},
    )
    assert r_bk_ok.status_code == 200 and r_bk_ok.json() == {
        "imported": 1,
        "skipped": 1,
        "total": 2,
    }

    # Mixed valid + invalid 2FA match skips cleanly.
    _c2m, _vc2m, cli2m, _sf2m, tf2m = _make_env(tmp_path / "totp_mixed", monkeypatch)
    tok2m = cli2m.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdr2m = {"X-Vault-Session": tok2m}

    def _seed_mixed_totp(pt):
        pt["entries"] = [
            {
                "id": "bad/id",
                "issuer": "DupSvc",
                "account": "alice@example.test",
                "secret": "JBSWY3DPEHPK3PXP",
                "otp_type": "totp",
                "algorithm": "SHA1",
                "digits": 6,
                "period": 30,
                "counter": 0,
                "group": "",
                "profile_name": None,
                "notes": "",
                "favorite": False,
                "created_at": now,
                "updated_at": now,
            },
            {
                "id": "valid-id",
                "issuer": "DupSvc",
                "account": "alice@example.test",
                "secret": "JBSWY3DPEHPK3PXP",
                "otp_type": "totp",
                "algorithm": "SHA1",
                "digits": 6,
                "period": 30,
                "counter": 0,
                "group": "",
                "profile_name": None,
                "notes": "",
                "favorite": False,
                "created_at": now,
                "updated_at": now,
            },
        ]

    _rewrite_encrypted(tf2m, TOTP_VAULT_AAD, _seed_mixed_totp)
    cli2m.post("/api/v1/vault/lock", headers=hdr2m)
    tok2m = cli2m.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr2m = {"X-Vault-Session": tok2m}
    r_mix = cli2m.post(
        "/api/v1/totp/backup/import",
        headers=hdr2m,
        json={"backup": bk_totp, "passphrase": "LegacyBk!1"},
    )
    assert r_mix.status_code == 200 and r_mix.json() == {"imported": 1, "skipped": 1, "total": 3}
    r_txt_mix = cli2m.post(
        "/api/v1/totp/import",
        headers=hdr2m,
        json={
            "text": "otpauth://totp/DupSvc:alice@example.test?secret=JBSWY3DPEHPK3PXP&issuer=DupSvc"
        },
    )
    assert r_txt_mix.status_code == 200 and r_txt_mix.json()["skipped"] == 1


def test_codex_r11_1_legacy_partial_restore_remapped_ids_and_readability(tmp_path, monkeypatch):
    """R11 #1 P1: partial legacy restore recovers missing distinct sibling, preserves counter, and checks readability on the actual match."""
    import base64
    import time

    from src.services.totp.vault import TotpVaultService
    from src.services.vault.crypto import (
        TOTP_VAULT_AAD,
        VaultConflictError,
        decrypt_blob,
        derive_key,
        encrypt_blob,
        sha256_bytes,
    )

    secret_b32 = "JBSWY3DPEHPK3PXP"

    def _rewrite_totp(path, mutator):
        env = json.loads(path.read_text("utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(
            decrypt_blob(env["nonce"], env["ciphertext"], key, TOTP_VAULT_AAD).decode("utf-8")
        )
        mutator(pt)
        env["nonce"], env["ciphertext"] = encrypt_blob(
            json.dumps(pt).encode("utf-8"), key, TOTP_VAULT_AAD
        )
        if "entry_count" in env:
            env["entry_count"] = len(pt["entries"])
        path.write_text(json.dumps(env), encoding="utf-8")

    for order_name, rows in (
        ("asc_2_9", [(2, "Ops", "primary"), (9, "Backup", "secondary")]),
        ("desc_9_2", [(9, "Backup", "secondary"), (2, "Ops", "primary")]),
    ):
        src_dir = tmp_path / f"r11_src_{order_name}"
        src_dir.mkdir()
        src_tv = TotpVaultService(file_path=str(src_dir / "totp_vault.json"))
        for counter, grp, note in rows:
            src_tv.add_entry(
                secret=secret_b32,
                issuer="SharedHOTP",
                account="alice@example.test",
                otp_type="hotp",
                counter=counter,
                group=grp,
                notes=note,
            )
        bk = src_tv.export_encrypted_backup("HotpBackup!1")

        # Direct: full restore -> delete row 2 -> retry restores row 2; reverse -> restores row 9.
        dst_dir = tmp_path / f"r11_direct_{order_name}"
        dst_dir.mkdir()
        tf = dst_dir / "totp_vault.json"
        dst_tv = TotpVaultService(file_path=str(tf))
        assert dst_tv.import_encrypted_backup(bk, "HotpBackup!1") == {
            "imported": 2,
            "skipped": 0,
            "total": 2,
        }
        for del_counter in (2, 9):
            target = next(e for e in dst_tv._entries.values() if e.counter == del_counter)
            assert dst_tv.delete_entry(target.id) is True
            r_retry = dst_tv.import_encrypted_backup(bk, "HotpBackup!1")
            assert r_retry == {"imported": 1, "skipped": 1, "total": 2}, (
                order_name,
                del_counter,
                r_retry,
            )
            reopened = TotpVaultService(file_path=str(tf))
            assert {(e.counter, e.group, e.notes) for e in reopened._entries.values()} == {
                (2, "Ops", "primary"),
                (9, "Backup", "secondary"),
            }
            dst_tv = reopened

        # Progress 2 -> 5, delete 9, retry -> 5 preserved (no rollback) and 9 restored; next retry writes 0 bytes.
        e2 = next(e for e in dst_tv._entries.values() if e.counter == 2)
        for _ in range(3):
            dst_tv.increment_hotp(e2.id)
        e9 = next(e for e in dst_tv._entries.values() if e.counter == 9)
        assert dst_tv.delete_entry(e9.id) is True
        r_prog = dst_tv.import_encrypted_backup(bk, "HotpBackup!1")
        assert r_prog == {"imported": 1, "skipped": 1, "total": 2}, (order_name, r_prog)
        assert {(e.counter, e.group, e.notes) for e in dst_tv._entries.values()} == {
            (5, "Ops", "primary"),
            (9, "Backup", "secondary"),
        }
        before_bytes = tf.read_bytes()
        assert dst_tv.import_encrypted_backup(bk, "HotpBackup!1") == {
            "imported": 0,
            "skipped": 2,
            "total": 2,
        }
        assert tf.read_bytes() == before_bytes

        # REST partial restore in both sibling deletion orders.
        _c, _vc, cli, _sf, rtf = _make_env(tmp_path / f"r11_rest_{order_name}", monkeypatch)
        tok = cli.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
            "session_token"
        ]
        hdr = {"X-Vault-Session": tok}
        assert cli.post(
            "/api/v1/totp/backup/import",
            headers=hdr,
            json={"backup": bk, "passphrase": "HotpBackup!1"},
        ).json() == {"imported": 2, "skipped": 0, "total": 2}
        for del_counter in (2, 9):
            entries = cli.get("/api/v1/totp/entries", headers=hdr).json()["entries"]
            victim = next(e for e in entries if e["counter"] == del_counter)
            assert (
                cli.delete(f"/api/v1/totp/entries/{victim['id']}", headers=hdr).status_code == 200
            )
            r_part = cli.post(
                "/api/v1/totp/backup/import",
                headers=hdr,
                json={"backup": bk, "passphrase": "HotpBackup!1"},
            )
            assert r_part.status_code == 200 and r_part.json() == {
                "imported": 1,
                "skipped": 1,
                "total": 2,
            }, (order_name, del_counter, r_part.json())
            after = cli.get("/api/v1/totp/entries", headers=hdr).json()["entries"]
            assert {(e["counter"], e["group"], e["notes"]) for e in after} == {
                (2, "Ops", "primary"),
                (9, "Backup", "secondary"),
            }
            assert rtf.exists()

    # Remapped IDs (preserve_incoming_ids=False via 2FA-only unlock): retry writes 0 bytes; deleting one restores only that row.
    src_rem = tmp_path / "r11_rem_src"
    src_rem.mkdir()
    src_tv = TotpVaultService(file_path=str(src_rem / "totp_vault.json"))
    orig_2 = src_tv.add_entry(
        secret=secret_b32,
        issuer="SharedHOTP",
        account="alice@example.test",
        otp_type="hotp",
        counter=2,
        group="Ops",
        notes="primary",
    )
    orig_9 = src_tv.add_entry(
        secret=secret_b32,
        issuer="SharedHOTP",
        account="alice@example.test",
        otp_type="hotp",
        counter=9,
        group="Backup",
        notes="secondary",
    )
    bk_rem = src_tv.export_encrypted_backup("HotpBackup!1")

    cr, _vcr, clir, _sfr, tfr = _make_env(tmp_path / "r11_rem_dst", monkeypatch)
    tokr = clir.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    clir.post("/api/v1/vault/lock", headers={"X-Vault-Session": tokr})
    # 2FA-only unlock forces preserve_incoming_ids=False.
    cr.totp_vault.unlock(MASTER_PW)
    assert cr.totp_vault.import_encrypted_backup(bk_rem, "HotpBackup!1") == {
        "imported": 2,
        "skipped": 0,
        "total": 2,
    }
    rem_ids = set(cr.totp_vault._entries.keys())
    assert orig_2.id not in rem_ids and orig_9.id not in rem_ids
    rem_before = tfr.read_bytes()
    assert cr.totp_vault.import_encrypted_backup(bk_rem, "HotpBackup!1") == {
        "imported": 0,
        "skipped": 2,
        "total": 2,
    }
    assert tfr.read_bytes() == rem_before
    # Full unlock, delete one remapped row, retry restores ONLY that missing row.
    cr.vault_coordinator.unlock(MASTER_PW)
    victim_rem = next(e for e in cr.totp_vault._entries.values() if e.counter == 2)
    assert cr.totp_vault.delete_entry(victim_rem.id) is True
    assert cr.totp_vault.import_encrypted_backup(bk_rem, "HotpBackup!1") == {
        "imported": 1,
        "skipped": 1,
        "total": 2,
    }
    assert {(e.counter, e.group, e.notes) for e in cr.totp_vault._entries.values()} == {
        (2, "Ops", "primary"),
        (9, "Backup", "secondary"),
    }

    # Mixed readability Case A: row 2 at unreadable "bad/id", different sibling row 9 at valid "good-9".
    # Must fail closed with 409 local_id_requires_repair, zero disk writes, zero audit events.
    ca, _vca, clia, sfa, tfa = _make_env(tmp_path / "r11_mix_a", monkeypatch)
    toka = clia.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdra = {"X-Vault-Session": toka}
    now = time.time()

    def _seed_case_a(pt):
        pt["entries"] = [
            {
                "id": "bad/id",
                "issuer": "SharedHOTP",
                "account": "alice@example.test",
                "secret": secret_b32,
                "otp_type": "hotp",
                "algorithm": "SHA1",
                "digits": 6,
                "period": 30,
                "counter": 2,
                "group": "Ops",
                "profile_name": None,
                "notes": "primary",
                "favorite": False,
                "created_at": now,
                "updated_at": now,
            },
            {
                "id": "good-9",
                "issuer": "SharedHOTP",
                "account": "alice@example.test",
                "secret": secret_b32,
                "otp_type": "hotp",
                "algorithm": "SHA1",
                "digits": 6,
                "period": 30,
                "counter": 9,
                "group": "Backup",
                "profile_name": None,
                "notes": "secondary",
                "favorite": False,
                "created_at": now,
                "updated_at": now,
            },
        ]

    _rewrite_totp(tfa, _seed_case_a)
    clia.post("/api/v1/vault/lock", headers=hdra)
    toka = clia.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdra = {"X-Vault-Session": toka}
    tfa_sha = sha256_bytes(tfa.read_bytes())
    sfa_sha = sha256_bytes(sfa.read_bytes())
    ev_a: list[int] = []
    cb_a = lambda: ev_a.append(1)  # noqa: E731
    ca.event_bus.subscribe(cb_a)
    try:
        r_bad = clia.post(
            "/api/v1/totp/backup/import",
            headers=hdra,
            json={"backup": bk_rem, "passphrase": "HotpBackup!1"},
        )
        assert r_bad.status_code == 409 and r_bad.json()["detail"] == "local_id_requires_repair"
        assert sha256_bytes(tfa.read_bytes()) == tfa_sha
        assert sha256_bytes(sfa.read_bytes()) == sfa_sha
        with pytest.raises(VaultConflictError) as exc_info:
            ca.totp_vault.import_encrypted_backup(bk_rem, "HotpBackup!1")
        assert exc_info.value.code == "local_id_requires_repair"
    finally:
        ca.event_bus.unsubscribe(cb_a)
    assert ev_a == []

    # Repair -> retry succeeds cleanly.
    r_rep = clia.post("/api/v1/vault/repair-ids", headers=hdra)
    assert r_rep.status_code == 200
    r_ok = clia.post(
        "/api/v1/totp/backup/import",
        headers=hdra,
        json={"backup": bk_rem, "passphrase": "HotpBackup!1"},
    )
    assert r_ok.status_code == 200 and r_ok.json() == {"imported": 0, "skipped": 2, "total": 2}

    # Mixed readability Case B: exact same row 2 exists at BOTH "bad/id" and "good-2" -> skips cleanly (200).
    cb, _vcb, clib, _sfb, tfb = _make_env(tmp_path / "r11_mix_b", monkeypatch)
    tokb = clib.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdrb = {"X-Vault-Session": tokb}

    def _seed_case_b(pt):
        base = {
            "issuer": "SharedHOTP",
            "account": "alice@example.test",
            "secret": secret_b32,
            "otp_type": "hotp",
            "algorithm": "SHA1",
            "digits": 6,
            "period": 30,
            "counter": 2,
            "group": "Ops",
            "profile_name": None,
            "notes": "primary",
            "favorite": False,
            "created_at": now,
            "updated_at": now,
        }
        pt["entries"] = [{**base, "id": "bad/id"}, {**base, "id": "good-2"}]

    _rewrite_totp(tfb, _seed_case_b)
    clib.post("/api/v1/vault/lock", headers=hdrb)
    tokb = clib.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdrb = {"X-Vault-Session": tokb}
    r_mix = clib.post(
        "/api/v1/totp/backup/import",
        headers=hdrb,
        json={"backup": bk_rem, "passphrase": "HotpBackup!1"},
    )
    assert r_mix.status_code == 200 and r_mix.json() == {"imported": 1, "skipped": 1, "total": 3}


def test_codex_r12_2_remapped_hotp_progress_and_ambiguity(tmp_path, monkeypatch):
    """R12 #2 P2: remapped HOTP retry matches unambiguous progressed local counter without stale duplication, and fails closed on ambiguity."""
    import base64
    import time

    from src.services.totp.vault import TotpVaultService
    from src.services.vault.crypto import (
        TOTP_VAULT_AAD,
        VaultConflictError,
        decrypt_blob,
        derive_key,
        encrypt_blob,
        sha256_bytes,
    )

    secret_b32 = "JBSWY3DPEHPK3PXP"

    def _rewrite_totp(path, mutator):
        env = json.loads(path.read_text("utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(
            decrypt_blob(env["nonce"], env["ciphertext"], key, TOTP_VAULT_AAD).decode("utf-8")
        )
        mutator(pt)
        env["nonce"], env["ciphertext"] = encrypt_blob(
            json.dumps(pt).encode("utf-8"), key, TOTP_VAULT_AAD
        )
        if "entry_count" in env:
            env["entry_count"] = len(pt["entries"])
        path.write_text(json.dumps(env), encoding="utf-8")

    # Subcase A: Both source orders & both callers (direct + REST)
    for order_name, rows in (
        ("asc_2_9", [(2, "Ops", "primary"), (9, "Backup", "secondary")]),
        ("desc_9_2", [(9, "Backup", "secondary"), (2, "Ops", "primary")]),
    ):
        src_dir = tmp_path / f"r12_src_{order_name}"
        src_dir.mkdir()
        src_tv = TotpVaultService(file_path=str(src_dir / "totp_vault.json"))
        orig_ids = []
        for counter, grp, note in rows:
            orig_ids.append(
                src_tv.add_entry(
                    secret=secret_b32,
                    issuer="SharedHOTP",
                    account="alice@example.test",
                    otp_type="hotp",
                    counter=counter,
                    group=grp,
                    notes=note,
                ).id
            )
        bk = src_tv.export_encrypted_backup("HotpBackup!1")

        for caller in ("direct", "rest"):
            c, _vc, cli, _sf, tf = _make_env(tmp_path / f"r12_{order_name}_{caller}", monkeypatch)
            tok = cli.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
                "session_token"
            ]
            # Lock & 2FA-only unlock to force ID remapping.
            cli.post("/api/v1/vault/lock", headers={"X-Vault-Session": tok})
            c.totp_vault.unlock(MASTER_PW)
            assert c.totp_vault.import_encrypted_backup(bk, "HotpBackup!1") == {
                "imported": 2,
                "skipped": 0,
                "total": 2,
            }
            assert not (set(orig_ids) & set(c.totp_vault._entries.keys()))
            # Full unlock, advance Ops 2 -> 5, delete Backup 9, reopen (lock/unlock).
            c.vault_coordinator.unlock(MASTER_PW)
            tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                "session_token"
            ]
            hdr = {"X-Vault-Session": tok}
            ops = next(e for e in c.totp_vault._entries.values() if e.group == "Ops")
            for _ in range(3):
                c.totp_vault.increment_hotp(ops.id)
            bkp = next(e for e in c.totp_vault._entries.values() if e.group == "Backup")
            assert c.totp_vault.delete_entry(bkp.id) is True
            cli.post("/api/v1/vault/lock", headers=hdr)
            tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                "session_token"
            ]
            hdr = {"X-Vault-Session": tok}

            if caller == "direct":
                r1 = c.totp_vault.import_encrypted_backup(bk, "HotpBackup!1")
            else:
                res1 = cli.post(
                    "/api/v1/totp/backup/import",
                    headers=hdr,
                    json={"backup": bk, "passphrase": "HotpBackup!1"},
                )
                assert res1.status_code == 200
                r1 = res1.json()
            assert r1 == {"imported": 1, "skipped": 1, "total": 2}, (order_name, caller, r1)
            got = {(e.counter, e.group, e.notes) for e in c.totp_vault._entries.values()}
            assert got == {(5, "Ops", "primary"), (9, "Backup", "secondary")}, (
                order_name,
                caller,
                got,
            )
            # Re-retry writes zero bytes.
            before_bytes = tf.read_bytes()
            if caller == "direct":
                r2 = c.totp_vault.import_encrypted_backup(bk, "HotpBackup!1")
            else:
                res2 = cli.post(
                    "/api/v1/totp/backup/import",
                    headers=hdr,
                    json={"backup": bk, "passphrase": "HotpBackup!1"},
                )
                assert res2.status_code == 200
                r2 = res2.json()
            assert r2 == {"imported": 0, "skipped": 2, "total": 2}
            assert tf.read_bytes() == before_bytes

    # Subcase B: One-row remapped backup retry (2 -> 5) skips cleanly with zero writes.
    s1_dir = tmp_path / "r12_one_src"
    s1_dir.mkdir()
    s1_tv = TotpVaultService(file_path=str(s1_dir / "totp_vault.json"))
    s1_tv.add_entry(
        secret=secret_b32,
        issuer="SingleHOTP",
        account="bob@example.test",
        otp_type="hotp",
        counter=2,
    )
    bk_one = s1_tv.export_encrypted_backup("HotpBackup!1")
    c1, _vc1, cli1, _sf1, tf1 = _make_env(tmp_path / "r12_one_dst", monkeypatch)
    tok1 = cli1.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    cli1.post("/api/v1/vault/lock", headers={"X-Vault-Session": tok1})
    c1.totp_vault.unlock(MASTER_PW)
    assert c1.totp_vault.import_encrypted_backup(bk_one, "HotpBackup!1")["imported"] == 1
    c1.vault_coordinator.unlock(MASTER_PW)
    tok1 = cli1.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdr1 = {"X-Vault-Session": tok1}
    one_id = next(iter(c1.totp_vault._entries.keys()))
    for _ in range(3):
        c1.totp_vault.increment_hotp(one_id)
    b1 = tf1.read_bytes()
    assert c1.totp_vault.import_encrypted_backup(bk_one, "HotpBackup!1") == {
        "imported": 0,
        "skipped": 1,
        "total": 1,
    }
    r1_rest = cli1.post(
        "/api/v1/totp/backup/import",
        headers=hdr1,
        json={"backup": bk_one, "passphrase": "HotpBackup!1"},
    )
    assert r1_rest.status_code == 200 and r1_rest.json() == {
        "imported": 0,
        "skipped": 1,
        "total": 1,
    }
    assert tf1.read_bytes() == b1

    # Subcase C: Counter-only siblings (identical metadata, differing ONLY in counter 2 vs 9).
    sc_dir = tmp_path / "r12_sib_src"
    sc_dir.mkdir()
    sc_tv = TotpVaultService(file_path=str(sc_dir / "totp_vault.json"))
    for ctr in (2, 9):
        sc_tv.add_entry(
            secret=secret_b32,
            issuer="SameMeta",
            account="sib@example.test",
            otp_type="hotp",
            counter=ctr,
        )
    bk_sib = sc_tv.export_encrypted_backup("HotpBackup!1")
    cc, _vcc, clic, _sfc, tfc = _make_env(tmp_path / "r12_sib_dst", monkeypatch)
    tokc = clic.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    clic.post("/api/v1/vault/lock", headers={"X-Vault-Session": tokc})
    cc.totp_vault.unlock(MASTER_PW)
    assert cc.totp_vault.import_encrypted_backup(bk_sib, "HotpBackup!1")["imported"] == 2
    cc.vault_coordinator.unlock(MASTER_PW)
    # Delete 2 (leaving only remapped 9): indistinguishable from 2 progressed to 9 -> fail closed 409.
    e2_sib = next(e for e in cc.totp_vault._entries.values() if e.counter == 2)
    assert cc.totp_vault.delete_entry(e2_sib.id) is True
    tfc_before = tfc.read_bytes()
    with pytest.raises(VaultConflictError) as ei_sib:
        cc.totp_vault.import_encrypted_backup(bk_sib, "HotpBackup!1")
    assert ei_sib.value.code == "totp_hotp_match_ambiguous"
    assert tfc.read_bytes() == tfc_before
    assert [e.counter for e in cc.totp_vault._entries.values()] == [9]

    # Unambiguous opposite-deletion control: remapped [2, 9], delete 9 -> retry restores 9 ({2, 9}).
    cc2, _vcc2, clic2, _sfc2, _tfc2 = _make_env(tmp_path / "r12_sib_ctrl", monkeypatch)
    tokc2 = clic2.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    clic2.post("/api/v1/vault/lock", headers={"X-Vault-Session": tokc2})
    cc2.totp_vault.unlock(MASTER_PW)
    assert cc2.totp_vault.import_encrypted_backup(bk_sib, "HotpBackup!1")["imported"] == 2
    cc2.vault_coordinator.unlock(MASTER_PW)
    e9_sib = next(e for e in cc2.totp_vault._entries.values() if e.counter == 9)
    assert cc2.totp_vault.delete_entry(e9_sib.id) is True
    assert cc2.totp_vault.import_encrypted_backup(bk_sib, "HotpBackup!1") == {
        "imported": 1,
        "skipped": 1,
        "total": 2,
    }
    assert {e.counter for e in cc2.totp_vault._entries.values()} == {2, 9}
    # Delete 9 again, advance 2 -> 5 -> retry matches 2->5 (5 > 2, 5 < 9) and restores 9.
    e9_sib = next(e for e in cc2.totp_vault._entries.values() if e.counter == 9)
    e2_sib = next(e for e in cc2.totp_vault._entries.values() if e.counter == 2)
    assert cc2.totp_vault.delete_entry(e9_sib.id) is True
    for _ in range(3):
        cc2.totp_vault.increment_hotp(e2_sib.id)
    assert cc2.totp_vault.import_encrypted_backup(bk_sib, "HotpBackup!1") == {
        "imported": 1,
        "skipped": 1,
        "total": 2,
    }
    assert {e.counter for e in cc2.totp_vault._entries.values()} == {5, 9}

    # Subcase D: Ambiguous pairing fails closed with 409 totp_hotp_match_ambiguous, zero writes/events.
    cd, _vcd, clid, sfd, tfd = _make_env(tmp_path / "r12_amb_1", monkeypatch)
    tokd = clid.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    clid.post("/api/v1/vault/lock", headers={"X-Vault-Session": tokd})
    cd.totp_vault.unlock(MASTER_PW)
    assert cd.totp_vault.import_encrypted_backup(bk_sib, "HotpBackup!1")["imported"] == 2
    cd.vault_coordinator.unlock(MASTER_PW)
    tokd = clid.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdrd = {"X-Vault-Session": tokd}
    e2_d = next(e for e in cd.totp_vault._entries.values() if e.counter == 2)
    e9_d = next(e for e in cd.totp_vault._entries.values() if e.counter == 9)
    assert cd.totp_vault.delete_entry(e2_d.id) is True
    # Advance 9 -> 11 so single unclaimed local 11 is > 2 AND > 9!
    for _ in range(2):
        cd.totp_vault.increment_hotp(e9_d.id)
    tfd_sha = sha256_bytes(tfd.read_bytes())
    sfd_sha = sha256_bytes(sfd.read_bytes())
    ev_d: list[int] = []
    cb_d = lambda: ev_d.append(1)  # noqa: E731
    cd.event_bus.subscribe(cb_d)
    try:
        r_amb = clid.post(
            "/api/v1/totp/backup/import",
            headers=hdrd,
            json={"backup": bk_sib, "passphrase": "HotpBackup!1"},
        )
        assert r_amb.status_code == 409 and r_amb.json()["detail"] == "totp_hotp_match_ambiguous"
        with pytest.raises(VaultConflictError) as ei:
            cd.totp_vault.import_encrypted_backup(bk_sib, "HotpBackup!1")
        assert ei.value.code == "totp_hotp_match_ambiguous"
    finally:
        cd.event_bus.unsubscribe(cb_d)
    assert ev_d == [] and sha256_bytes(tfd.read_bytes()) == tfd_sha
    assert sha256_bytes(sfd.read_bytes()) == sfd_sha

    # 1-row backup [2] vs two unclaimed local higher-counter rows [5, 8].
    cd2, _vcd2, clid2, _sfd2, tfd2 = _make_env(tmp_path / "r12_amb_2", monkeypatch)
    tokd2 = clid2.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdrd2 = {"X-Vault-Session": tokd2}
    now = time.time()
    _rewrite_totp(
        tfd2,
        lambda pt: pt.__setitem__(
            "entries",
            [
                {
                    "id": "loc-5",
                    "issuer": "SingleHOTP",
                    "account": "bob@example.test",
                    "secret": secret_b32,
                    "otp_type": "hotp",
                    "algorithm": "SHA1",
                    "digits": 6,
                    "period": 30,
                    "counter": 5,
                    "group": "",
                    "profile_name": None,
                    "notes": "",
                    "favorite": False,
                    "created_at": now,
                    "updated_at": now,
                },
                {
                    "id": "loc-8",
                    "issuer": "SingleHOTP",
                    "account": "bob@example.test",
                    "secret": secret_b32,
                    "otp_type": "hotp",
                    "algorithm": "SHA1",
                    "digits": 6,
                    "period": 30,
                    "counter": 8,
                    "group": "",
                    "profile_name": None,
                    "notes": "",
                    "favorite": False,
                    "created_at": now,
                    "updated_at": now,
                },
            ],
        ),
    )
    clid2.post("/api/v1/vault/lock", headers=hdrd2)
    tokd2 = clid2.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdrd2 = {"X-Vault-Session": tokd2}
    tfd2_sha = sha256_bytes(tfd2.read_bytes())
    r_amb2 = clid2.post(
        "/api/v1/totp/backup/import",
        headers=hdrd2,
        json={"backup": bk_one, "passphrase": "HotpBackup!1"},
    )
    assert r_amb2.status_code == 409 and r_amb2.json()["detail"] == "totp_hotp_match_ambiguous"
    assert sha256_bytes(tfd2.read_bytes()) == tfd2_sha

    # Subcase E: Unreadable bad/id at progressed counter 5 (remapped) fails closed 409 local_id_requires_repair.
    ce, _vce, clie, _sfe, tfe = _make_env(tmp_path / "r12_bad_prog", monkeypatch)
    toke = clie.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdre = {"X-Vault-Session": toke}
    _rewrite_totp(
        tfe,
        lambda pt: pt.__setitem__(
            "entries",
            [
                {
                    "id": "bad/id",
                    "issuer": "SingleHOTP",
                    "account": "bob@example.test",
                    "secret": secret_b32,
                    "otp_type": "hotp",
                    "algorithm": "SHA1",
                    "digits": 6,
                    "period": 30,
                    "counter": 5,
                    "group": "",
                    "profile_name": None,
                    "notes": "",
                    "favorite": False,
                    "created_at": now,
                    "updated_at": now,
                }
            ],
        ),
    )
    clie.post("/api/v1/vault/lock", headers=hdre)
    toke = clie.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdre = {"X-Vault-Session": toke}
    tfe_sha = sha256_bytes(tfe.read_bytes())
    r_bad = clie.post(
        "/api/v1/totp/backup/import",
        headers=hdre,
        json={"backup": bk_one, "passphrase": "HotpBackup!1"},
    )
    assert r_bad.status_code == 409 and r_bad.json()["detail"] == "local_id_requires_repair"
    assert sha256_bytes(tfe.read_bytes()) == tfe_sha
    assert clie.post("/api/v1/vault/repair-ids", headers=hdre).status_code == 200
    r_ok = clie.post(
        "/api/v1/totp/backup/import",
        headers=hdre,
        json={"backup": bk_one, "passphrase": "HotpBackup!1"},
    )
    assert r_ok.status_code == 200 and r_ok.json() == {"imported": 0, "skipped": 1, "total": 1}


def test_codex_r13_2_and_p3_4_hotp_equal_convergence_and_bounded_ambiguity(tmp_path, monkeypatch):
    """R13 #2 P2 & #4 P3: equal counter convergence [2,3]->[3,3] never re-imports 2; dense ambiguity stays O(N) memory."""
    import base64
    import time
    import tracemalloc

    from src.services.totp.vault import TotpEntry, TotpVaultService
    from src.services.vault.crypto import (
        TOTP_VAULT_AAD,
        VaultConflictError,
        decrypt_blob,
        derive_key,
        encrypt_blob,
        sha256_bytes,
    )

    secret_b32 = "JBSWY3DPEHPK3PXP"

    def _rewrite_totp(path, mutator):
        env = json.loads(path.read_text("utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(
            decrypt_blob(env["nonce"], env["ciphertext"], key, TOTP_VAULT_AAD).decode("utf-8")
        )
        mutator(pt)
        env["nonce"], env["ciphertext"] = encrypt_blob(
            json.dumps(pt).encode("utf-8"), key, TOTP_VAULT_AAD
        )
        if "entry_count" in env:
            env["entry_count"] = len(pt["entries"])
        path.write_text(json.dumps(env), encoding="utf-8")

    # Part A: [2,3] -> [3,3] convergence across both orders, both callers, remapped & stable-ID controls.
    for order_name, counters in (("asc_2_3", (2, 3)), ("desc_3_2", (3, 2))):
        src_dir = tmp_path / f"r13_src_{order_name}"
        src_dir.mkdir()
        src_tv = TotpVaultService(file_path=str(src_dir / "totp_vault.json"))
        for ctr in counters:
            src_tv.add_entry(
                secret=secret_b32,
                issuer="ConvHOTP",
                account="alice@example.test",
                otp_type="hotp",
                counter=ctr,
            )
        bk = src_tv.export_encrypted_backup("ConvBk!1")

        for mode in ("remapped", "stable"):
            for caller in ("direct", "rest"):
                c, _vc, cli, _sf, tf = _make_env(
                    tmp_path / f"r13_{order_name}_{mode}_{caller}", monkeypatch
                )
                tok = cli.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
                    "session_token"
                ]
                hdr = {"X-Vault-Session": tok}
                if mode == "remapped":
                    cli.post("/api/v1/vault/lock", headers=hdr)
                    c.totp_vault.unlock(MASTER_PW)
                    assert c.totp_vault.import_encrypted_backup(bk, "ConvBk!1") == {
                        "imported": 2,
                        "skipped": 0,
                        "total": 2,
                    }
                    c.vault_coordinator.unlock(MASTER_PW)
                    tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                        "session_token"
                    ]
                    hdr = {"X-Vault-Session": tok}
                else:
                    assert c.totp_vault.import_encrypted_backup(bk, "ConvBk!1") == {
                        "imported": 2,
                        "skipped": 0,
                        "total": 2,
                    }
                # Advance 2 -> 3 so destination holds [3, 3].
                row_2 = next(e for e in c.totp_vault._entries.values() if e.counter == 2)
                c.totp_vault.increment_hotp(row_2.id)
                assert sorted(e.counter for e in c.totp_vault._entries.values()) == [3, 3]
                # Reopen (lock + unlock).
                cli.post("/api/v1/vault/lock", headers=hdr)
                tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                    "session_token"
                ]
                hdr = {"X-Vault-Session": tok}
                tf_before = tf.read_bytes()
                ev: list[int] = []
                cb = lambda _ev=ev: _ev.append(1)  # noqa: E731
                c.event_bus.subscribe(cb)
                try:
                    for _ in range(2):
                        if caller == "direct":
                            res = c.totp_vault.import_encrypted_backup(bk, "ConvBk!1")
                        else:
                            resp = cli.post(
                                "/api/v1/totp/backup/import",
                                headers=hdr,
                                json={"backup": bk, "passphrase": "ConvBk!1"},
                            )
                            assert resp.status_code == 200
                            res = resp.json()
                        assert res == {"imported": 0, "skipped": 2, "total": 2}, (
                            order_name,
                            mode,
                            caller,
                            res,
                        )
                finally:
                    c.event_bus.unsubscribe(cb)
                assert ev == []
                assert tf.read_bytes() == tf_before
                assert sorted(e.counter for e in c.totp_vault._entries.values()) == [3, 3]

    # Mixed readability control: good-3 (3) + bad/id (3) with incoming [2, 3] must fail closed 409.
    cm, _vcm, clim, _sfm, tfm = _make_env(tmp_path / "r13_mix_33", monkeypatch)
    tokm = clim.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdrm = {"X-Vault-Session": tokm}
    now = time.time()
    src_m = TotpVaultService(file_path=str(tmp_path / "r13_mix_src.json"))
    for ctr in (2, 3):
        src_m.add_entry(
            secret=secret_b32,
            issuer="ConvHOTP",
            account="alice@example.test",
            otp_type="hotp",
            counter=ctr,
        )
    bk_m = src_m.export_encrypted_backup("ConvBk!1")
    _rewrite_totp(
        tfm,
        lambda pt: pt.__setitem__(
            "entries",
            [
                {
                    "id": "good-3",
                    "issuer": "ConvHOTP",
                    "account": "alice@example.test",
                    "secret": secret_b32,
                    "otp_type": "hotp",
                    "algorithm": "SHA1",
                    "digits": 6,
                    "period": 30,
                    "counter": 3,
                    "group": "",
                    "profile_name": None,
                    "notes": "",
                    "favorite": False,
                    "created_at": now,
                    "updated_at": now,
                },
                {
                    "id": "bad/id",
                    "issuer": "ConvHOTP",
                    "account": "alice@example.test",
                    "secret": secret_b32,
                    "otp_type": "hotp",
                    "algorithm": "SHA1",
                    "digits": 6,
                    "period": 30,
                    "counter": 3,
                    "group": "",
                    "profile_name": None,
                    "notes": "",
                    "favorite": False,
                    "created_at": now,
                    "updated_at": now,
                },
            ],
        ),
    )
    clim.post("/api/v1/vault/lock", headers=hdrm)
    tokm = clim.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()["session_token"]
    hdrm = {"X-Vault-Session": tokm}
    tfm_sha = sha256_bytes(tfm.read_bytes())
    r_bad = clim.post(
        "/api/v1/totp/backup/import",
        headers=hdrm,
        json={"backup": bk_m, "passphrase": "ConvBk!1"},
    )
    assert r_bad.status_code == 409 and r_bad.json()["detail"] == "local_id_requires_repair"
    assert sha256_bytes(tfm.read_bytes()) == tfm_sha
    assert clim.post("/api/v1/vault/repair-ids", headers=hdrm).status_code == 200
    r_ok = clim.post(
        "/api/v1/totp/backup/import",
        headers=hdrm,
        json={"backup": bk_m, "passphrase": "ConvBk!1"},
    )
    assert r_ok.status_code == 200 and r_ok.json() == {"imported": 0, "skipped": 2, "total": 2}
    assert cm.totp_vault.status()["entry_count"] == 2

    # Part B (R13 #4 P3): 1,000 x 1,000 dense ambiguous batch stays well below 4 MiB traced memory.
    mem_tv = TotpVaultService(file_path=str(tmp_path / "r13_mem.json"))
    with mem_tv._lock:
        for i in range(1000):
            mem_tv._entries[f"loc_{i:04d}"] = TotpEntry(
                id=f"loc_{i:04d}",
                issuer="Dense",
                account="d@example.test",
                secret=secret_b32,
                otp_type="hotp",
                counter=1000 + i,
                created_at=now,
                updated_at=now,
            )
    incoming_dense = {
        f"inc_{i:04d}": TotpEntry(
            id=f"inc_{i:04d}",
            issuer="Dense",
            account="d@example.test",
            secret=secret_b32,
            otp_type="hotp",
            counter=i,
            created_at=now,
            updated_at=now,
        )
        for i in range(1000)
    }
    tracemalloc.start()
    try:
        with pytest.raises(VaultConflictError) as ei:
            mem_tv._merge_imported_entries_locked(incoming_dense)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert ei.value.code == "totp_hotp_match_ambiguous"
    assert peak_bytes < 4 * 1024 * 1024, f"peak_bytes={peak_bytes}"


def test_codex_r14_1_stable_id_partial_restore_after_sibling_advance(tmp_path, monkeypatch):
    """R14 #1 P2: Pass 1b never double-counts a Pass 1a-claimed local ID when restoring a deleted sibling."""
    from src.services.totp.vault import TotpVaultService

    secret_b32 = "JBSWY3DPEHPK3PXP"

    for order_name, counters in (("asc_2_3", (2, 3)), ("desc_3_2", (3, 2))):
        src_dir = tmp_path / f"r14_src_{order_name}"
        src_dir.mkdir()
        src_tv = TotpVaultService(file_path=str(src_dir / "totp_vault.json"))
        id_by_ctr: dict[int, str] = {}
        for ctr in counters:
            e = src_tv.add_entry(
                secret=secret_b32,
                issuer="SiblingHOTP",
                account="alice@example.test",
                otp_type="hotp",
                counter=ctr,
            )
            id_by_ctr[ctr] = e.id
        id_a, id_b = id_by_ctr[2], id_by_ctr[3]
        bk = src_tv.export_encrypted_backup("SiblingBk!1")

        for caller in ("direct", "rest"):
            c, _vc, cli, _sf, tf = _make_env(tmp_path / f"r14_{order_name}_{caller}", monkeypatch)
            tok = cli.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
                "session_token"
            ]
            hdr = {"X-Vault-Session": tok}
            assert c.totp_vault.import_encrypted_backup(bk, "SiblingBk!1") == {
                "imported": 2,
                "skipped": 0,
                "total": 2,
            }
            assert set(c.totp_vault._entries.keys()) == {id_a, id_b}

            # Delete B (3), advance A (2 -> 3), reopen.
            assert c.totp_vault.delete_entry(id_b) is True
            c.totp_vault.increment_hotp(id_a)
            assert {eid: e.counter for eid, e in c.totp_vault._entries.items()} == {id_a: 3}
            cli.post("/api/v1/vault/lock", headers=hdr)
            tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                "session_token"
            ]
            hdr = {"X-Vault-Session": tok}

            if caller == "direct":
                res = c.totp_vault.import_encrypted_backup(bk, "SiblingBk!1")
            else:
                resp = cli.post(
                    "/api/v1/totp/backup/import",
                    headers=hdr,
                    json={"backup": bk, "passphrase": "SiblingBk!1"},
                )
                assert resp.status_code == 200
                res = resp.json()
            assert res == {"imported": 1, "skipped": 1, "total": 2}, (order_name, caller, res)

            # Reopen: both original IDs present, A stayed at 3 (no rollback), B restored at 3.
            cli.post("/api/v1/vault/lock", headers=hdr)
            tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                "session_token"
            ]
            hdr = {"X-Vault-Session": tok}
            assert {eid: e.counter for eid, e in c.totp_vault._entries.items()} == {
                id_a: 3,
                id_b: 3,
            }

            # Second retry writes 0 bytes and emits 0 events.
            tf_before = tf.read_bytes()
            ev: list[int] = []
            cb = lambda _ev=ev: _ev.append(1)  # noqa: E731
            c.event_bus.subscribe(cb)
            try:
                if caller == "direct":
                    res2 = c.totp_vault.import_encrypted_backup(bk, "SiblingBk!1")
                else:
                    resp2 = cli.post(
                        "/api/v1/totp/backup/import",
                        headers=hdr,
                        json={"backup": bk, "passphrase": "SiblingBk!1"},
                    )
                    assert resp2.status_code == 200
                    res2 = resp2.json()
                assert res2 == {"imported": 0, "skipped": 2, "total": 2}
                assert tf.read_bytes() == tf_before
                assert ev == []
            finally:
                c.event_bus.unsubscribe(cb)

    # Stable-ID opposite-deletion control: delete A (2), leave B (3) -> restores A (2) with distinct IDs/timestamps.
    src_ctrl = tmp_path / "r14_ctrl_src"
    src_ctrl.mkdir()
    src_ctv = TotpVaultService(file_path=str(src_ctrl / "totp_vault.json"))
    ea = src_ctv.add_entry(
        secret=secret_b32,
        issuer="SiblingHOTP",
        account="alice@example.test",
        otp_type="hotp",
        counter=2,
    )
    eb = src_ctv.add_entry(
        secret=secret_b32,
        issuer="SiblingHOTP",
        account="alice@example.test",
        otp_type="hotp",
        counter=3,
    )
    with src_ctv._write_transaction():
        src_ctv._entries[ea.id].created_at = 1700000001.0
        src_ctv._entries[eb.id].created_at = 1700000011.0
        src_ctv._save_locked()
    bk_ctrl = src_ctv.export_encrypted_backup("SiblingBk!1")

    cs, _vcs, clis, _sfs, _tfs = _make_env(tmp_path / "r14_stable_opp", monkeypatch)
    toks = clis.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
        "session_token"
    ]
    hdrs = {"X-Vault-Session": toks}
    assert cs.totp_vault.import_encrypted_backup(bk_ctrl, "SiblingBk!1") == {
        "imported": 2,
        "skipped": 0,
        "total": 2,
    }
    assert cs.totp_vault.delete_entry(ea.id) is True
    assert cs.totp_vault.import_encrypted_backup(bk_ctrl, "SiblingBk!1") == {
        "imported": 1,
        "skipped": 1,
        "total": 2,
    }
    clis.post("/api/v1/vault/lock", headers=hdrs)
    clis.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
    assert {eid: (e.counter, e.created_at) for eid, e in cs.totp_vault._entries.items()} == {
        ea.id: (2, 1700000001.0),
        eb.id: (3, 1700000011.0),
    }


def test_codex_r15_1_and_2_remapped_hotp_ambiguity_controls_and_linear_pass1b(
    tmp_path, monkeypatch
):
    """R15 #1 P2: remapped [3] vs [2,3] fails closed 409 without stale A(2); #2 P3: O(N) Pass 1b pools."""
    import time

    from src.services.totp.vault import TotpEntry, TotpVaultService
    from src.services.vault.crypto import VaultConflictError, sha256_bytes

    secret_b32 = "JBSWY3DPEHPK3PXP"
    t_a, t_b = 1700000100.0, 1700000200.0

    for order_name, spec in (
        ("asc_2_3", ((2, t_a), (3, t_b))),
        ("desc_3_2", ((3, t_b), (2, t_a))),
    ):
        src_dir = tmp_path / f"r15_src_{order_name}"
        src_dir.mkdir()
        src_tv = TotpVaultService(file_path=str(src_dir / "totp_vault.json"))
        id_by_ctr: dict[int, str] = {}
        ts_by_id: dict[str, float] = {}
        for ctr, ts in spec:
            e = src_tv.add_entry(
                secret=secret_b32,
                issuer="SiblingHOTP",
                account="alice@example.test",
                otp_type="hotp",
                counter=ctr,
            )
            ts_by_id[e.id] = ts
            id_by_ctr[ctr] = e.id
        with src_tv._write_transaction():
            for eid, ts in ts_by_id.items():
                src_tv._entries[eid].created_at = ts
            src_tv._save_locked()
        id_a, id_b = id_by_ctr[2], id_by_ctr[3]
        bk = src_tv.export_encrypted_backup("SiblingBk!1")

        for caller in ("direct", "rest"):
            # History 1 (delete B, advance A 2->3) and History 2 (delete A, leave B@3) are isomorphic after remap.
            for history in ("del_b_adv_a", "del_a_keep_b"):
                c, _vc, cli, sf, tf = _make_env(
                    tmp_path / f"r15_{order_name}_{caller}_{history}", monkeypatch
                )
                tok = cli.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
                    "session_token"
                ]
                cli.post("/api/v1/vault/lock", headers={"X-Vault-Session": tok})
                c.totp_vault.unlock(MASTER_PW)
                assert c.totp_vault.import_encrypted_backup(bk, "SiblingBk!1") == {
                    "imported": 2,
                    "skipped": 0,
                    "total": 2,
                }
                assert set(c.totp_vault._entries.keys()).isdisjoint({id_a, id_b})
                c.vault_coordinator.unlock(MASTER_PW)
                tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                    "session_token"
                ]
                hdr = {"X-Vault-Session": tok}
                rem_a = next(e for e in c.totp_vault._entries.values() if e.created_at == t_a)
                rem_b = next(e for e in c.totp_vault._entries.values() if e.created_at == t_b)
                if history == "del_b_adv_a":
                    assert c.totp_vault.delete_entry(rem_b.id) is True
                    c.totp_vault.increment_hotp(rem_a.id)
                    expected_survivor = {rem_a.id: (3, t_a)}
                else:
                    assert c.totp_vault.delete_entry(rem_a.id) is True
                    expected_survivor = {rem_b.id: (3, t_b)}
                cli.post("/api/v1/vault/lock", headers=hdr)
                tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                    "session_token"
                ]
                hdr = {"X-Vault-Session": tok}
                tf_sha = sha256_bytes(tf.read_bytes())
                sf_sha = sha256_bytes(sf.read_bytes())
                ev: list[int] = []
                cb = lambda _ev=ev: _ev.append(1)  # noqa: E731
                c.event_bus.subscribe(cb)
                try:
                    if caller == "direct":
                        with pytest.raises(VaultConflictError) as ei:
                            c.totp_vault.import_encrypted_backup(bk, "SiblingBk!1")
                        assert ei.value.code == "totp_hotp_match_ambiguous"
                    else:
                        resp = cli.post(
                            "/api/v1/totp/backup/import",
                            headers=hdr,
                            json={"backup": bk, "passphrase": "SiblingBk!1"},
                        )
                        assert (
                            resp.status_code == 409
                            and resp.json()["detail"] == "totp_hotp_match_ambiguous"
                        )
                finally:
                    c.event_bus.unsubscribe(cb)
                assert ev == []
                assert sha256_bytes(tf.read_bytes()) == tf_sha
                assert sha256_bytes(sf.read_bytes()) == sf_sha
                cli.post("/api/v1/vault/lock", headers=hdr)
                cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
                assert {
                    eid: (e.counter, e.created_at) for eid, e in c.totp_vault._entries.items()
                } == expected_survivor

            # Opposite-deletion unambiguous control: remapped, delete B(3), leave A(2) -> restores B(3) with distinct created_at.
            co, _vco, clio, _sfo, tfo = _make_env(
                tmp_path / f"r15_ctrl_{order_name}_{caller}", monkeypatch
            )
            toko = clio.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
                "session_token"
            ]
            clio.post("/api/v1/vault/lock", headers={"X-Vault-Session": toko})
            co.totp_vault.unlock(MASTER_PW)
            assert co.totp_vault.import_encrypted_backup(bk, "SiblingBk!1") == {
                "imported": 2,
                "skipped": 0,
                "total": 2,
            }
            co.vault_coordinator.unlock(MASTER_PW)
            toko = clio.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                "session_token"
            ]
            hdro = {"X-Vault-Session": toko}
            rem_a = next(e for e in co.totp_vault._entries.values() if e.created_at == t_a)
            rem_b = next(e for e in co.totp_vault._entries.values() if e.created_at == t_b)
            assert co.totp_vault.delete_entry(rem_b.id) is True
            clio.post("/api/v1/vault/lock", headers=hdro)
            toko = clio.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                "session_token"
            ]
            hdro = {"X-Vault-Session": toko}
            if caller == "direct":
                res = co.totp_vault.import_encrypted_backup(bk, "SiblingBk!1")
            else:
                r = clio.post(
                    "/api/v1/totp/backup/import",
                    headers=hdro,
                    json={"backup": bk, "passphrase": "SiblingBk!1"},
                )
                assert r.status_code == 200
                res = r.json()
            assert res == {"imported": 1, "skipped": 1, "total": 2}
            clio.post("/api/v1/vault/lock", headers=hdro)
            toko = clio.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                "session_token"
            ]
            hdro = {"X-Vault-Session": toko}
            assert {
                eid: (e.counter, e.created_at) for eid, e in co.totp_vault._entries.items()
            } == {rem_a.id: (2, t_a), id_b: (3, t_b)}
            tfo_before = tfo.read_bytes()
            ev2: list[int] = []
            cb2 = lambda _ev=ev2: _ev.append(1)  # noqa: E731
            co.event_bus.subscribe(cb2)
            try:
                if caller == "direct":
                    res2 = co.totp_vault.import_encrypted_backup(bk, "SiblingBk!1")
                else:
                    r2 = clio.post(
                        "/api/v1/totp/backup/import",
                        headers=hdro,
                        json={"backup": bk, "passphrase": "SiblingBk!1"},
                    )
                    assert r2.status_code == 200
                    res2 = r2.json()
                assert res2 == {"imported": 0, "skipped": 2, "total": 2}
                assert tfo.read_bytes() == tfo_before
                assert ev2 == []
            finally:
                co.event_bus.unsubscribe(cb2)

    # #2 (P3): Linear O(N) Pass 1b on 2,000 identical-signature remapped rows + exhausted vs unreadable leftover.
    mem_tv = TotpVaultService(file_path=str(tmp_path / "r15_perf.json"))
    now = time.time()
    with mem_tv._write_transaction():
        for i in range(2000):
            mem_tv._entries[f"loc_{i:04d}"] = TotpEntry(
                id=f"loc_{i:04d}",
                issuer="Dup",
                account="d@example.test",
                secret=secret_b32,
                otp_type="totp",
                created_at=now,
                updated_at=now,
            )
    inc_dup = {
        f"inc_{i:04d}": TotpEntry(
            id=f"inc_{i:04d}",
            issuer="Dup",
            account="d@example.test",
            secret=secret_b32,
            otp_type="totp",
            created_at=now,
            updated_at=now,
        )
        for i in range(2000)
    }
    t0 = time.perf_counter()
    res_perf = mem_tv._merge_imported_entries_locked(inc_dup)
    elapsed = time.perf_counter() - t0
    assert res_perf == {"imported": 0, "skipped": 2000, "total": 2000}
    assert elapsed < 0.5, f"2000 identical-signature merge took {elapsed:.3f}s"

    # Exhausted usable pool vs unreadable leftover distinction.
    mix_tv = TotpVaultService(file_path=str(tmp_path / "r15_mix.json"))
    base_kw = dict(issuer="Dup", account="d@example.test", secret=secret_b32, otp_type="totp")
    with mix_tv._write_transaction():
        mix_tv._entries["good-1"] = TotpEntry(
            id="good-1", created_at=now, updated_at=now, **base_kw
        )
        mix_tv._entries["bad/id"] = TotpEntry(
            id="bad/id", created_at=now, updated_at=now, **base_kw
        )
        # 1 incoming matches good-1 cleanly.
        assert mix_tv._merge_imported_entries_locked(
            {"x1": TotpEntry(id="x1", created_at=now, updated_at=now, **base_kw)}
        ) == {"imported": 0, "skipped": 1, "total": 2}
        # 2 incoming exhaust good-1 and hit bad/id -> fail closed.
        with pytest.raises(VaultConflictError) as ei_mix:
            mix_tv._merge_imported_entries_locked(
                {
                    "x1": TotpEntry(id="x1", created_at=now, updated_at=now, **base_kw),
                    "x2": TotpEntry(id="x2", created_at=now, updated_at=now, **base_kw),
                }
            )
        assert ei_mix.value.code == "local_id_requires_repair"
        # Clean vault with 1 valid local + 2 incoming imports the 2nd cleanly.
        del mix_tv._entries["bad/id"]
        assert mix_tv._merge_imported_entries_locked(
            {
                "x1": TotpEntry(id="x1", created_at=now, updated_at=now, **base_kw),
                "x2": TotpEntry(id="x2", created_at=now, updated_at=now, **base_kw),
            }
        ) == {"imported": 1, "skipped": 1, "total": 2}


def test_codex_r16_1_and_2_unusable_same_id_pool_and_linear_id_checks(tmp_path, monkeypatch):
    """R16 #1 P2: unusable same-ID fallback shares usable pool once; #2 P3: O(N) ID checks."""
    import base64
    import time

    from src.services.totp import vault as totp_vault_mod
    from src.services.totp.vault import TotpEntry, TotpVaultService
    from src.services.vault.crypto import (
        TOTP_VAULT_AAD,
        VaultConflictError,
        decrypt_blob,
        derive_key,
        encrypt_blob,
        sha256_bytes,
    )

    secret_b32 = "JBSWY3DPEHPK3PXP"
    base_kw = dict(issuer="Dup", account="d@example.test", secret=secret_b32, otp_type="totp")
    t1, t2, t3 = 1700001000.0, 1700002000.0, 1700003000.0

    def _rewrite_totp(path, mutator):
        env = json.loads(path.read_text(encoding="utf-8"))
        kdf = env["kdf"]
        key = derive_key(
            MASTER_PW, base64.b64decode(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"]
        )
        pt = json.loads(decrypt_blob(env["nonce"], env["ciphertext"], key, TOTP_VAULT_AAD))
        mutator(pt)
        n_b64, c_b64 = encrypt_blob(
            json.dumps(pt, separators=(",", ":")).encode("utf-8"), key, TOTP_VAULT_AAD
        )
        env["nonce"], env["ciphertext"] = n_b64, c_b64
        env["entry_count"] = len(pt["entries"])
        path.write_text(json.dumps(env), encoding="utf-8")

    def _make_backup(tag: str, entries: list[dict[str, object]]) -> dict[str, object]:
        bdir = tmp_path / f"r16_bk_{tag}"
        bdir.mkdir()
        tv = TotpVaultService(file_path=str(bdir / "totp_vault.json"))
        with tv._write_transaction():
            for row in entries:
                tv._entries[str(row["id"])] = TotpEntry(**row)  # type: ignore[arg-type]
            tv._save_locked()
        return tv.export_encrypted_backup("R16Bk!123")

    def _row(
        eid: str,
        ts: float,
        *,
        issuer: str = "Dup",
        otp_type: str = "totp",
        counter: int = 0,
        notes: str = "",
    ) -> dict[str, object]:
        return {
            "id": eid,
            "issuer": issuer,
            "account": "d@example.test",
            "secret": secret_b32,
            "otp_type": otp_type,
            "algorithm": "SHA1",
            "digits": 6,
            "period": 30,
            "counter": counter,
            "group": "",
            "profile_name": None,
            "notes": notes,
            "favorite": False,
            "created_at": ts,
            "updated_at": ts,
        }

    # #1 (P2): Full R16 matrix on local [bad/id, good-1] across both orders and both callers.
    matrix_cases = (
        ("ctrl_x1_x2", [_row("x1", t1), _row("x2", t2)]),
        ("bad_and_x2", [_row("bad/id", t1), _row("x2", t2)]),
        ("bad_and_good1", [_row("bad/id", t1), _row("good-1", t2)]),
        (
            "added_bad_x2",
            [_row("added", t3, issuer="AddedIssuer"), _row("bad/id", t1), _row("x2", t2)],
        ),
    )
    local_pair = [_row("bad/id", t1), _row("good-1", t2)]

    for case_name, base_rows in matrix_cases:
        for order_name, rows in (("fwd", base_rows), ("rev", list(reversed(base_rows)))):
            bk = _make_backup(f"{case_name}_{order_name}", rows)
            for caller in ("direct", "rest"):
                c, _vc, cli, sf, tf = _make_env(
                    tmp_path / f"r16_{case_name}_{order_name}_{caller}", monkeypatch
                )
                tok = cli.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
                    "session_token"
                ]
                hdr = {"X-Vault-Session": tok}
                _rewrite_totp(tf, lambda pt: pt.__setitem__("entries", local_pair))
                cli.post("/api/v1/vault/lock", headers=hdr)
                tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                    "session_token"
                ]
                hdr = {"X-Vault-Session": tok}
                tf_sha = sha256_bytes(tf.read_bytes())
                sf_sha = sha256_bytes(sf.read_bytes())
                ev: list[int] = []
                cb = lambda _ev=ev: _ev.append(1)  # noqa: E731
                c.event_bus.subscribe(cb)
                try:
                    if caller == "direct":
                        with pytest.raises(VaultConflictError) as ei:
                            c.totp_vault.import_encrypted_backup(bk, "R16Bk!123")
                        assert ei.value.code == "local_id_requires_repair"
                    else:
                        r = cli.post(
                            "/api/v1/totp/backup/import",
                            headers=hdr,
                            json={"backup": bk, "passphrase": "R16Bk!123"},
                        )
                        assert (
                            r.status_code == 409
                            and r.json()["detail"] == "local_id_requires_repair"
                        )
                finally:
                    c.event_bus.unsubscribe(cb)
                assert ev == []
                assert sha256_bytes(tf.read_bytes()) == tf_sha
                assert sha256_bytes(sf.read_bytes()) == sf_sha
                cli.post("/api/v1/vault/lock", headers=hdr)
                tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                    "session_token"
                ]
                hdr = {"X-Vault-Session": tok}
                assert set(c.totp_vault._entries.keys()) == {"bad/id", "good-1"}

                # Positive control after repair-ids for bad_and_good1 and added_bad_x2.
                if case_name in ("bad_and_good1", "added_bad_x2"):
                    r_rep = cli.post("/api/v1/vault/repair-ids", headers=hdr)
                    assert r_rep.status_code == 200
                    repaired_ids = set(c.totp_vault._entries.keys())
                    assert (
                        "bad/id" not in repaired_ids
                        and "good-1" in repaired_ids
                        and len(repaired_ids) == 2
                    )
                    if caller == "direct":
                        res_ok = c.totp_vault.import_encrypted_backup(bk, "R16Bk!123")
                    else:
                        r_ok = cli.post(
                            "/api/v1/totp/backup/import",
                            headers=hdr,
                            json={"backup": bk, "passphrase": "R16Bk!123"},
                        )
                        assert r_ok.status_code == 200
                        res_ok = r_ok.json()
                    expected = (
                        {"imported": 0, "skipped": 2, "total": 2}
                        if case_name == "bad_and_good1"
                        else {"imported": 1, "skipped": 2, "total": 3}
                    )
                    assert res_ok == expected
                    cli.post("/api/v1/vault/lock", headers=hdr)
                    tok = cli.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
                        "session_token"
                    ]
                    hdr = {"X-Vault-Session": tok}
                    after_ids = set(c.totp_vault._entries.keys())
                    if case_name == "bad_and_good1":
                        assert after_ids == repaired_ids
                    else:
                        assert after_ids == (repaired_ids | {"added"})
                    tf_after = tf.read_bytes()
                    ev2: list[int] = []
                    cb2 = lambda _ev=ev2: _ev.append(1)  # noqa: E731
                    c.event_bus.subscribe(cb2)
                    try:
                        if caller == "direct":
                            res_retry = c.totp_vault.import_encrypted_backup(bk, "R16Bk!123")
                        else:
                            r_retry = cli.post(
                                "/api/v1/totp/backup/import",
                                headers=hdr,
                                json={"backup": bk, "passphrase": "R16Bk!123"},
                            )
                            assert r_retry.status_code == 200
                            res_retry = r_retry.json()
                        assert res_retry == {
                            "imported": 0,
                            "skipped": expected["total"],
                            "total": expected["total"],
                        }
                        assert tf.read_bytes() == tf_after
                        assert ev2 == []
                    finally:
                        c.event_bus.unsubscribe(cb2)

    # Single-copy mixed-ID success control ([bad/id] and [x1]) skips cleanly without write/event.
    for single_id in ("bad/id", "x1"):
        bk_s = _make_backup(f"single_{single_id.replace('/', '_')}", [_row(single_id, t1)])
        cs, _vcs, clis, sfs, tfs = _make_env(
            tmp_path / f"r16_single_{single_id.replace('/', '_')}", monkeypatch
        )
        toks = clis.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
            "session_token"
        ]
        hdrs = {"X-Vault-Session": toks}
        _rewrite_totp(tfs, lambda pt: pt.__setitem__("entries", local_pair))
        clis.post("/api/v1/vault/lock", headers=hdrs)
        toks = clis.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
            "session_token"
        ]
        hdrs = {"X-Vault-Session": toks}
        tfs_sha = sha256_bytes(tfs.read_bytes())
        sfs_sha = sha256_bytes(sfs.read_bytes())
        ev_s: list[int] = []
        cb_s = lambda _ev=ev_s: _ev.append(1)  # noqa: E731
        cs.event_bus.subscribe(cb_s)
        try:
            rs = clis.post(
                "/api/v1/totp/backup/import",
                headers=hdrs,
                json={"backup": bk_s, "passphrase": "R16Bk!123"},
            )
            assert rs.status_code == 200 and rs.json() == {"imported": 0, "skipped": 1, "total": 2}
        finally:
            cs.event_bus.unsubscribe(cb_s)
        assert (
            ev_s == []
            and sha256_bytes(tfs.read_bytes()) == tfs_sha
            and sha256_bytes(sfs.read_bytes()) == sfs_sha
        )

    # Progressed unreadable same-ID HOTP row never falls through to insertion.
    bk_hotp = _make_backup("hotp_bad_same", [_row("bad/id", t1, otp_type="hotp", counter=2)])
    for caller in ("direct", "rest"):
        ch, _vch, clih, sfh, tfh = _make_env(tmp_path / f"r16_hotp_prog_{caller}", monkeypatch)
        tokh = clih.post("/api/v1/vault/setup", json={"master_password": MASTER_PW}).json()[
            "session_token"
        ]
        hdrh = {"X-Vault-Session": tokh}
        _rewrite_totp(
            tfh,
            lambda pt: pt.__setitem__("entries", [_row("bad/id", t1, otp_type="hotp", counter=5)]),
        )
        clih.post("/api/v1/vault/lock", headers=hdrh)
        tokh = clih.post("/api/v1/vault/unlock", json={"password": MASTER_PW}).json()[
            "session_token"
        ]
        hdrh = {"X-Vault-Session": tokh}
        tfh_sha, sfh_sha = sha256_bytes(tfh.read_bytes()), sha256_bytes(sfh.read_bytes())
        ev_h: list[int] = []
        cb_h = lambda _ev=ev_h: _ev.append(1)  # noqa: E731
        ch.event_bus.subscribe(cb_h)
        try:
            if caller == "direct":
                with pytest.raises(VaultConflictError) as eih:
                    ch.totp_vault.import_encrypted_backup(bk_hotp, "R16Bk!123")
                assert eih.value.code == "local_id_requires_repair"
            else:
                rh = clih.post(
                    "/api/v1/totp/backup/import",
                    headers=hdrh,
                    json={"backup": bk_hotp, "passphrase": "R16Bk!123"},
                )
                assert rh.status_code == 409 and rh.json()["detail"] == "local_id_requires_repair"
        finally:
            ch.event_bus.unsubscribe(cb_h)
        assert (
            ev_h == []
            and sha256_bytes(tfh.read_bytes()) == tfh_sha
            and sha256_bytes(sfh.read_bytes()) == sfh_sha
        )
        clih.post("/api/v1/vault/lock", headers=hdrh)
        clih.post("/api/v1/vault/unlock", json={"password": MASTER_PW})
        assert {eid: e.counter for eid, e in ch.totp_vault._entries.items()} == {"bad/id": 5}

    # Metadata-edited unreadable same-ID row does not steal good-1 and insert x2.
    now = time.time()
    meta_tv = TotpVaultService(file_path=str(tmp_path / "r16_meta.json"))
    with meta_tv._write_transaction():
        meta_tv._entries["bad/id"] = TotpEntry(
            id="bad/id", notes="edited", created_at=now, updated_at=now, **base_kw
        )
        meta_tv._entries["good-1"] = TotpEntry(
            id="good-1", notes="", created_at=now, updated_at=now, **base_kw
        )
        with pytest.raises(VaultConflictError) as ei_meta:
            meta_tv._merge_imported_entries_locked(
                {
                    "bad/id": TotpEntry(
                        id="bad/id", notes="", created_at=now, updated_at=now, **base_kw
                    ),
                    "x2": TotpEntry(id="x2", notes="", created_at=now, updated_at=now, **base_kw),
                }
            )
        assert ei_meta.value.code == "local_id_requires_repair"
        assert set(meta_tv._entries.keys()) == {"bad/id", "good-1"}

    # #2 (P3): Deterministic O(N) is_valid_route_segment_id call counts (not 1,000,000).
    orig_check = totp_vault_mod.is_valid_route_segment_id
    calls = 0

    def _counting_check(val: str) -> bool:
        nonlocal calls
        calls += 1
        return orig_check(val)

    monkeypatch.setattr(totp_vault_mod, "is_valid_route_segment_id", _counting_check)

    # Codex fixture: 999 unusable + 1 usable, incoming same 1,000 IDs -> fails closed with <= 1,000 checks.
    p3_tv = TotpVaultService(file_path=str(tmp_path / "r16_p3_fail.json"))
    inc_p3: dict[str, TotpEntry] = {}
    with p3_tv._write_transaction():
        for i in range(999):
            eid = f"bad/{i:04d}"
            p3_tv._entries[eid] = TotpEntry(id=eid, created_at=now, updated_at=now, **base_kw)
            inc_p3[eid] = TotpEntry(id=eid, created_at=now, updated_at=now, **base_kw)
        p3_tv._entries["good-0"] = TotpEntry(id="good-0", created_at=now, updated_at=now, **base_kw)
        inc_p3["good-0"] = TotpEntry(id="good-0", created_at=now, updated_at=now, **base_kw)
        calls = 0
        with pytest.raises(VaultConflictError) as ei_p3:
            p3_tv._merge_imported_entries_locked(inc_p3)
        assert ei_p3.value.code == "local_id_requires_repair"
        assert calls <= 1000, f"expected <= 1000 ID checks, got {calls}"

    # Non-failing worst case: 1,000 unusable + 1,000 usable, incoming the 1,000 unusable -> <= 2,000 checks.
    p3_ok_tv = TotpVaultService(file_path=str(tmp_path / "r16_p3_ok.json"))
    inc_p3_ok: dict[str, TotpEntry] = {}
    with p3_ok_tv._write_transaction():
        for i in range(1000):
            bad_id = f"bad/{i:04d}"
            good_id = f"good-{i:04d}"
            p3_ok_tv._entries[bad_id] = TotpEntry(
                id=bad_id, created_at=now, updated_at=now, **base_kw
            )
            p3_ok_tv._entries[good_id] = TotpEntry(
                id=good_id, created_at=now, updated_at=now, **base_kw
            )
            inc_p3_ok[bad_id] = TotpEntry(id=bad_id, created_at=now, updated_at=now, **base_kw)
        calls = 0
        res_p3_ok = p3_ok_tv._merge_imported_entries_locked(inc_p3_ok)
        assert res_p3_ok == {"imported": 0, "skipped": 1000, "total": 2000}
        assert calls <= 2000, f"expected <= 2000 ID checks, got {calls}"


def test_standalone_totp_password_save_and_remove_blocked_by_concurrent_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 4 R6 §10 #1: Lock must fence in-flight standalone Save/Remove and reject locked writes."""
    _c, vc, client, _sf, _tf = _make_env(tmp_path / "pw_fence", monkeypatch)
    orig_pw = "LegacyPw!1"
    new_pw = "RotatedPw!2"
    vc.totp_vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="FenceDemo", account="a@example.com")
    vc.totp_vault.set_master_password(orig_pw)
    assert vc.totp_vault.status()["locked"] is False

    orig_update = vc.update_totp_password_authorized

    def _run_paused_update(payload: dict) -> tuple[int, int]:
        entered = threading.Event()
        release = threading.Event()
        out: list[int] = []

        def _wrapped(*args, **kwargs):
            entered.set()
            assert release.wait(timeout=5.0)
            return orig_update(*args, **kwargs)

        monkeypatch.setattr(vc, "update_totp_password_authorized", _wrapped)
        t = threading.Thread(
            target=lambda: out.append(
                client.post("/api/v1/totp/password", json=payload).status_code
            )
        )
        t.start()
        assert entered.wait(timeout=5.0)
        lock_res = client.post("/api/v1/totp/lock")
        release.set()
        t.join(timeout=5.0)
        assert not t.is_alive()
        monkeypatch.setattr(vc, "update_totp_password_authorized", orig_update)
        return lock_res.status_code, out[0]

    # 1. Save paused before coordinator method -> Lock 200 wins -> Save returns 423, old password stays valid.
    lock_code, save_code = _run_paused_update({"current_password": orig_pw, "new_password": new_pw})
    assert lock_code == 200
    assert save_code == 423
    st = vc.totp_vault.status()
    assert st["encrypted"] is True and st["locked"] is True
    assert client.post("/api/v1/totp/unlock", json={"password": new_pw}).status_code == 403
    assert client.post("/api/v1/totp/unlock", json={"password": orig_pw}).status_code == 200

    # 2. Remove paused before coordinator method -> Lock 200 wins -> Remove returns 423, store stays encrypted & locked.
    lock_code, rm_code = _run_paused_update({"current_password": orig_pw, "remove": True})
    assert lock_code == 200
    assert rm_code == 423
    st = vc.totp_vault.status()
    assert st["encrypted"] is True and st["locked"] is True

    # 3. Browser-delayed requests arriving while already locked return 423 without mutating store.
    assert (
        client.post(
            "/api/v1/totp/password", json={"current_password": orig_pw, "new_password": new_pw}
        ).status_code
        == 423
    )
    assert (
        client.post(
            "/api/v1/totp/password", json={"current_password": orig_pw, "remove": True}
        ).status_code
        == 423
    )
    st = vc.totp_vault.status()
    assert st["encrypted"] is True and st["locked"] is True

    # 4. Remove completes first (store becomes plaintext) -> subsequent Lock returns 400 (not acknowledged).
    assert client.post("/api/v1/totp/unlock", json={"password": orig_pw}).status_code == 200
    assert (
        client.post(
            "/api/v1/totp/password", json={"current_password": orig_pw, "remove": True}
        ).status_code
        == 200
    )
    assert vc.totp_vault.status()["encrypted"] is False
    assert client.post("/api/v1/totp/lock").status_code == 400


def test_standalone_totp_admitted_unlock_invalidated_by_lock_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 4 R6 §10 #2: Reload + Retry Lock must invalidate an earlier admitted Unlock."""
    _c, vc, client, _sf, _tf = _make_env(tmp_path / "unlock_fence", monkeypatch)
    pw = "LegacyPw!1"
    vc.totp_vault.add_entry(
        secret="JBSWY3DPEHPK3PXP", issuer="UnlockFence", account="u@example.com"
    )
    vc.totp_vault.set_master_password(pw)
    assert client.post("/api/v1/totp/lock").status_code == 200

    orig_unlock = vc.unlock_totp_api
    entered = threading.Event()
    release = threading.Event()
    out: list[int] = []

    def _wrapped_unlock(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5.0)
        return orig_unlock(*args, **kwargs)

    monkeypatch.setattr(vc, "unlock_totp_api", _wrapped_unlock)
    t = threading.Thread(
        target=lambda: out.append(
            client.post("/api/v1/totp/unlock", json={"password": pw}).status_code
        )
    )
    t.start()
    assert entered.wait(timeout=5.0)
    # Initial Lock + Reload Retry Lock both return 200 and bump standalone lock epoch.
    assert client.post("/api/v1/totp/lock").status_code == 200
    assert client.post("/api/v1/totp/lock").status_code == 200
    release.set()
    t.join(timeout=5.0)
    assert not t.is_alive()
    monkeypatch.setattr(vc, "unlock_totp_api", orig_unlock)

    assert out == [423]
    assert vc.totp_vault.status()["locked"] is True

    # Fresh Unlock after Retry succeeds cleanly.
    assert client.post("/api/v1/totp/unlock", json={"password": pw}).status_code == 200
    assert vc.totp_vault.status()["locked"] is False

    # Control: intentional emergency /totp/lock after pairing still revokes paired sessions.
    setup = client.post(
        "/api/v1/vault/setup", json={"master_password": MASTER_PW, "current_totp_password": pw}
    )
    assert setup.status_code == 200
    hdr = {"X-Vault-Session": setup.json()["session_token"]}
    assert client.get("/api/v1/vault/items", headers=hdr).status_code == 200
    assert client.post("/api/v1/totp/lock").status_code == 200
    assert client.get("/api/v1/vault/items", headers=hdr).status_code == 423


def test_standalone_only_lock_does_not_revoke_paired_session_while_emergency_lock_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 4 R7 §12 #2: stale standalone_only=true lock must never revoke a newly paired session."""
    pw = "LegacyPw!1"
    item_payload = {
        "type": "login",
        "title": "First Save",
        "username": "u@example.com",
        "password": "SyntheticOnly!9",
    }

    # 1. Sequential: standalone_only=true after pairing preserves session (first save 201);
    #    unqualified emergency /totp/lock still revokes (next save 423).
    _c1, vc1, client1, _sf1, _tf1 = _make_env(tmp_path / "seq", monkeypatch)
    vc1.totp_vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="SeqDemo", account="a@example.com")
    vc1.totp_vault.set_master_password(pw)
    setup1 = client1.post(
        "/api/v1/vault/setup", json={"master_password": MASTER_PW, "current_totp_password": pw}
    )
    assert setup1.status_code == 200
    hdr1 = {"X-Vault-Session": setup1.json()["session_token"]}
    assert client1.post("/api/v1/totp/lock?standalone_only=true").status_code == 200
    assert client1.post("/api/v1/vault/items", headers=hdr1, json=item_payload).status_code == 201
    assert client1.post("/api/v1/totp/lock").status_code == 200
    assert client1.post("/api/v1/vault/items", headers=hdr1, json=item_payload).status_code == 423

    # 2. Concurrent barrier: standalone_only=true paused at entry to tv.lock -> pair -> release -> save 201.
    _c2, vc2, client2, _sf2, _tf2 = _make_env(tmp_path / "conc", monkeypatch)
    vc2.totp_vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="ConcDemo", account="b@example.com")
    vc2.totp_vault.set_master_password(pw)
    orig_lock = vc2.totp_vault.lock
    entered = threading.Event()
    release = threading.Event()
    out: list[int] = []

    def _paused_lock(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5.0)
        return orig_lock(*args, **kwargs)

    monkeypatch.setattr(vc2.totp_vault, "lock", _paused_lock)
    t = threading.Thread(
        target=lambda: out.append(
            client2.post("/api/v1/totp/lock?standalone_only=true").status_code
        )
    )
    t.start()
    assert entered.wait(timeout=5.0)
    setup2 = client2.post(
        "/api/v1/vault/setup", json={"master_password": MASTER_PW, "current_totp_password": pw}
    )
    assert setup2.status_code == 200
    hdr2 = {"X-Vault-Session": setup2.json()["session_token"]}
    release.set()
    t.join(timeout=5.0)
    assert not t.is_alive()
    monkeypatch.setattr(vc2.totp_vault, "lock", orig_lock)
    assert out == [200]
    assert client2.post("/api/v1/vault/items", headers=hdr2, json=item_payload).status_code == 201

    # 3. Standalone encrypted store: standalone_only=true still locks and fences earlier admitted Unlock.
    _c3, vc3, client3, _sf3, _tf3 = _make_env(tmp_path / "solo_fence", monkeypatch)
    vc3.totp_vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="SoloDemo", account="c@example.com")
    vc3.totp_vault.set_master_password(pw)
    assert client3.post("/api/v1/totp/lock?standalone_only=true").status_code == 200
    assert vc3.totp_vault.status()["locked"] is True

    orig_unlock = vc3.unlock_totp_api
    u_entered = threading.Event()
    u_release = threading.Event()
    u_out: list[int] = []

    def _paused_unlock(*args, **kwargs):
        u_entered.set()
        assert u_release.wait(timeout=5.0)
        return orig_unlock(*args, **kwargs)

    monkeypatch.setattr(vc3, "unlock_totp_api", _paused_unlock)
    tu = threading.Thread(
        target=lambda: u_out.append(
            client3.post("/api/v1/totp/unlock", json={"password": pw}).status_code
        )
    )
    tu.start()
    assert u_entered.wait(timeout=5.0)
    assert client3.post("/api/v1/totp/lock?standalone_only=true").status_code == 200
    u_release.set()
    tu.join(timeout=5.0)
    assert not tu.is_alive()
    monkeypatch.setattr(vc3, "unlock_totp_api", orig_unlock)
    assert u_out == [423]
    assert vc3.totp_vault.status()["locked"] is True

    # 4. Plaintext standalone store returns 400; corrupt standalone store still returns error / corrupted.
    _c4, vc4, client4, _sf4, tf4 = _make_env(tmp_path / "plain_corrupt", monkeypatch)
    vc4.totp_vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="PlainDemo", account="d@example.com")
    assert client4.post("/api/v1/totp/lock?standalone_only=true").status_code == 400
    tf4.write_bytes(b"{broken-json")
    r_corrupt = client4.post("/api/v1/totp/lock?standalone_only=true")
    assert r_corrupt.status_code in (200, 400)
    assert client4.get("/api/v1/totp/status").json()["corrupted"] is True


def test_standalone_totp_password_op_settlement_tracking(tmp_path: Path, monkeypatch):
    """Non-secret standalone password-op tracking survives held pre-write reads and disappears once paired."""
    import src.services.profile.manager as pm_mod

    def _forbid_pm(*_args, **_kwargs):
        raise AssertionError("Disk-backed ProfileManager must not be constructed in Vault API test")

    monkeypatch.setattr(pm_mod, "ProfileManager", _forbid_pm)
    _c, vc, client, _sf, _tf = _make_env(tmp_path / "op_track", monkeypatch)
    vc.totp_vault.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="TrackDemo", account="t@example.com")
    pw = "orig123"
    vc.totp_vault.set_master_password(pw)

    # Idle status exposes pending=False and omits op_state when header is absent/malformed.
    st_idle = client.get("/api/v1/totp/status").json()
    assert st_idle["totp_password_op_pending"] is False
    assert "totp_password_op_state" not in st_idle
    assert (
        "totp_password_op_state"
        not in client.get("/api/v1/totp/status", headers={"X-Totp-Password-Op": "bad id!"}).json()
    )
    assert (
        client.get("/api/v1/totp/status", headers={"X-Totp-Password-Op": "op_unknown"}).json()[
            "totp_password_op_state"
        ]
        == "not_seen"
    )
    assert client.get("/api/v1/vault/status").json()["totp_password_op_pending"] is False

    # 1. Pause inside remove_master_password -> pending=True & op_state='pending' on both status endpoints.
    orig_rm = vc.totp_vault.remove_master_password
    entered = threading.Event()
    release = threading.Event()
    out: list[int] = []

    def _paused_rm(cur_pw: str) -> None:
        entered.set()
        assert release.wait(timeout=5.0)
        orig_rm(cur_pw)

    monkeypatch.setattr(vc.totp_vault, "remove_master_password", _paused_rm)
    t_rm = threading.Thread(
        target=lambda: out.append(
            client.post(
                "/api/v1/totp/password",
                headers={"X-Totp-Password-Op": "op_rm_1"},
                json={"current_password": pw, "remove": True},
            ).status_code
        )
    )
    t_rm.start()
    assert entered.wait(timeout=5.0)
    try:
        # Check directly via coordinator helper while lock is held (avoids blocking on paired_gate).
        assert vc._standalone_pw_op_fields("op_rm_1") == {
            "totp_password_op_pending": True,
            "totp_password_op_state": "pending",
        }
        assert vc._standalone_pw_op_fields() == {"totp_password_op_pending": True}
    finally:
        release.set()
        t_rm.join(timeout=5.0)
    monkeypatch.setattr(vc.totp_vault, "remove_master_password", orig_rm)
    assert out == [200]
    st_after = client.get("/api/v1/totp/status", headers={"X-Totp-Password-Op": "op_rm_1"}).json()
    assert st_after["totp_password_op_pending"] is False
    assert st_after["totp_password_op_state"] == "committed"
    assert st_after["encrypted"] is False
    assert client.get("/api/v1/vault/status").json()["totp_password_op_pending"] is False

    # 1b. Cancel tombstone: invalid/missing -> 400; unseen op -> 'cancelled' + fences late POST with 409.
    assert client.post("/api/v1/totp/password/cancel").status_code == 400
    assert (
        client.post(
            "/api/v1/totp/password/cancel", headers={"X-Totp-Password-Op": "bad id!"}
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/totp/password/cancel", headers={"X-Totp-Password-Op": "op\nnl"}
        ).status_code
        == 400
    )
    assert coord_mod._PASSWORD_OP_ID_RE.match("op_nl\n") is None
    r_cancel = client.post(
        "/api/v1/totp/password/cancel", headers={"X-Totp-Password-Op": "op_cancel_late"}
    )
    assert r_cancel.status_code == 200
    _assert_no_store(r_cancel)
    assert r_cancel.json()["totp_password_op_state"] == "cancelled"
    assert r_cancel.json()["encrypted"] is False
    r_late = client.post(
        "/api/v1/totp/password",
        headers={"X-Totp-Password-Op": "op_cancel_late"},
        json={"new_password": pw},
    )
    assert r_late.status_code == 409
    assert r_late.headers.get("x-vault-reason") == "password_op_cancelled"
    assert vc.totp_vault.status()["encrypted"] is False

    # Active 'pending' op cannot be overwritten by cancel.
    with vc.track_standalone_password_op("op_active_pending"):
        r_cancel_active = client.post(
            "/api/v1/totp/password/cancel", headers={"X-Totp-Password-Op": "op_active_pending"}
        )
        assert r_cancel_active.status_code == 200
        assert r_cancel_active.json()["totp_password_op_state"] == "pending"

    # 1c. Strict 64-entry history bound both while open and at rest (reverse exit order).
    vc._standalone_pw_ops.clear()
    ctxs = [vc.track_standalone_password_op(f"op_cap_{i}") for i in range(65)]
    for ctx in ctxs:
        ctx.__enter__()
    assert len(vc._standalone_pw_ops) == 64
    for ctx in reversed(ctxs):
        ctx.__exit__(None, None, None)
    assert vc._standalone_pw_in_flight == 0
    assert len(vc._standalone_pw_ops) == 64

    # 1d. Cancel tombstones are isolated from settled op history (survive 70 sequential ops)
    # and strictly bounded to _MAX_CANCELLED_PASSWORD_OPS (64).
    vc._standalone_pw_cancelled.clear()
    r_survive = client.post(
        "/api/v1/totp/password/cancel",
        headers={"X-Totp-Password-Op": "op_cancel_survives_70_ops"},
    )
    assert r_survive.status_code == 200
    assert r_survive.json()["totp_password_op_state"] == "cancelled"
    for i in range(70):
        with vc.track_standalone_password_op(f"op_seq_{i}"):
            pass
    assert (
        vc._standalone_pw_op_fields("op_cancel_survives_70_ops")["totp_password_op_state"]
        == "cancelled"
    )
    r_late_70 = client.post(
        "/api/v1/totp/password",
        headers={"X-Totp-Password-Op": "op_cancel_survives_70_ops"},
        json={"new_password": pw},
    )
    assert r_late_70.status_code == 409
    assert r_late_70.headers.get("x-vault-reason") == "password_op_cancelled"

    # Active 'pending' op is preserved when 70 sequential settled ops rotate history.
    vc._standalone_pw_ops.clear()
    with vc.track_standalone_password_op("op_pending_survives_70"):
        for i in range(70):
            with vc.track_standalone_password_op(f"op_rot_{i}"):
                pass
        assert len(vc._standalone_pw_ops) == 64
        assert (
            vc._standalone_pw_op_fields("op_pending_survives_70")["totp_password_op_state"]
            == "pending"
        )
        r_cancel_still_pending = client.post(
            "/api/v1/totp/password/cancel",
            headers={"X-Totp-Password-Op": "op_pending_survives_70"},
        )
        assert r_cancel_still_pending.status_code == 200
        assert r_cancel_still_pending.json()["totp_password_op_state"] == "pending"

    # Cancelled tombstone LRU boundary: 64 retained, 65th evicts oldest ('op_cb_0').
    vc._standalone_pw_cancelled.clear()
    for i in range(64):
        assert (
            client.post(
                "/api/v1/totp/password/cancel", headers={"X-Totp-Password-Op": f"op_cb_{i}"}
            ).status_code
            == 200
        )
    assert len(vc._standalone_pw_cancelled) == 64
    assert vc._standalone_pw_op_fields("op_cb_0")["totp_password_op_state"] == "cancelled"
    assert (
        client.post(
            "/api/v1/totp/password/cancel", headers={"X-Totp-Password-Op": "op_cb_64"}
        ).status_code
        == 200
    )
    assert len(vc._standalone_pw_cancelled) == 64
    assert vc._standalone_pw_op_fields("op_cb_0")["totp_password_op_state"] == "not_seen"
    assert vc._standalone_pw_op_fields("op_cb_1")["totp_password_op_state"] == "cancelled"
    assert vc._standalone_pw_op_fields("op_cb_64")["totp_password_op_state"] == "cancelled"

    # 2. Rejected write (pre-write 500 and 403) settles as 'rejected'.
    r_set = client.post(
        "/api/v1/totp/password",
        headers={"X-Totp-Password-Op": "op_set_1"},
        json={"new_password": pw},
    )
    assert r_set.status_code == 200
    assert r_set.json()["totp_password_op_state"] == "committed"

    r_403 = client.post(
        "/api/v1/totp/password",
        headers={"X-Totp-Password-Op": "op_bad_403"},
        json={"current_password": "wrong", "remove": True},
    )
    assert r_403.status_code == 403
    st_403 = client.get("/api/v1/totp/status", headers={"X-Totp-Password-Op": "op_bad_403"}).json()
    assert st_403["totp_password_op_pending"] is False
    assert st_403["totp_password_op_state"] == "rejected"

    def _boom_rm(_cur_pw: str) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(vc.totp_vault, "remove_master_password", _boom_rm)
    r_500 = client.post(
        "/api/v1/totp/password",
        headers={"X-Totp-Password-Op": "op_boom_500"},
        json={"current_password": pw, "remove": True},
    )
    monkeypatch.setattr(vc.totp_vault, "remove_master_password", orig_rm)
    assert r_500.status_code == 500
    st_500 = client.get("/api/v1/totp/status", headers={"X-Totp-Password-Op": "op_boom_500"}).json()
    assert st_500["totp_password_op_pending"] is False
    assert st_500["totp_password_op_state"] == "rejected"

    # 3. Once paired, standalone op fields are NOT exposed on /totp/status, /vault/status, or /password/cancel.
    r_setup = client.post(
        "/api/v1/vault/setup",
        json={"master_password": "MasterPassword!B", "current_totp_password": pw},
    )
    assert r_setup.status_code == 200
    tok = r_setup.json()["session_token"]
    vs_paired = client.get("/api/v1/vault/status", headers={"X-Vault-Session": tok}).json()
    ts_paired = client.get(
        "/api/v1/totp/status",
        headers={"X-Vault-Session": tok, "X-Totp-Password-Op": "op_set_1"},
    ).json()
    cs_paired = client.post(
        "/api/v1/totp/password/cancel",
        headers={"X-Vault-Session": tok, "X-Totp-Password-Op": "op_paired_cancel"},
    ).json()
    assert "totp_password_op_pending" not in vs_paired
    assert "totp_password_op_pending" not in ts_paired
    assert "totp_password_op_state" not in ts_paired
    assert "totp_password_op_pending" not in cs_paired
    assert "totp_password_op_state" not in cs_paired


def test_r18_settings_save_seq_monotonic_ordering_and_validation(tmp_path: Path, monkeypatch):
    """Per-session X-Vault-Save-Seq rejects stale/duplicate writes without touching disk."""
    import src.services.profile.manager as pm_mod

    def _forbid_pm(*_args, **_kwargs):
        raise AssertionError("Disk-backed ProfileManager must not be constructed in Vault API test")

    monkeypatch.setattr(pm_mod, "ProfileManager", _forbid_pm)
    _c, vc, client, _sf, _tf = _make_env(tmp_path / "settings_seq", monkeypatch)
    r_setup = client.post("/api/v1/vault/setup", json={"master_password": "MasterPassword!S1"})
    assert r_setup.status_code == 200
    tok = r_setup.json()["session_token"]
    hdrs = {"X-Vault-Session": tok}

    completed_writes: list[int] = []
    orig_persist = vc.secrets_vault.set_auto_lock_minutes_locked

    def _record_persist(minutes: int) -> int:
        val = orig_persist(minutes)
        completed_writes.append(val)
        return val

    monkeypatch.setattr(vc.secrets_vault, "set_auto_lock_minutes_locked", _record_persist)

    # Seq 2 (5m) commits, then stale seq 1 (0) and duplicate seq 2 (0) are ignored without disk writes
    assert "settings_version" not in client.get("/api/v1/vault/status").json()
    st_auth = client.get("/api/v1/vault/status", headers=hdrs).json()
    assert st_auth["settings_version"] == 0

    r2 = client.patch(
        "/api/v1/vault/settings",
        headers={**hdrs, "X-Vault-Save-Seq": "2"},
        json={"auto_lock_minutes": 5},
    )
    assert r2.status_code == 200 and r2.json() == {"auto_lock_minutes": 5, "settings_version": 1}
    r1_stale = client.patch(
        "/api/v1/vault/settings",
        headers={**hdrs, "X-Vault-Save-Seq": "1"},
        json={"auto_lock_minutes": 0},
    )
    assert r1_stale.status_code == 200 and r1_stale.json() == {
        "auto_lock_minutes": 5,
        "settings_version": 1,
    }
    r2_dup = client.patch(
        "/api/v1/vault/settings",
        headers={**hdrs, "X-Vault-Save-Seq": "2"},
        json={"auto_lock_minutes": 0},
    )
    assert r2_dup.status_code == 200 and r2_dup.json() == {
        "auto_lock_minutes": 5,
        "settings_version": 1,
    }
    assert completed_writes == [5]

    # Higher seq 3 (30m) persists
    r3 = client.patch(
        "/api/v1/vault/settings",
        headers={**hdrs, "X-Vault-Save-Seq": "3"},
        json={"auto_lock_minutes": 30},
    )
    assert r3.status_code == 200 and r3.json() == {"auto_lock_minutes": 30, "settings_version": 2}
    assert completed_writes == [5, 30]

    expected_ver = 2
    for seq, minutes in ((10**18 - 1, 5), (10**18, 60)):
        expected_ver += 1
        response = client.patch(
            "/api/v1/vault/settings",
            headers={**hdrs, "X-Vault-Save-Seq": str(seq)},
            json={"auto_lock_minutes": minutes},
        )
        assert response.status_code == 200 and response.json() == {
            "auto_lock_minutes": minutes,
            "settings_version": expected_ver,
        }
        assert "no-store" in response.headers["cache-control"]

    # Invalid header values fail 422 with Cache-Control: no-store
    for bad in ("0", "-1", "abc", str(10**18 + 1), "9" * 20, ""):
        rb = client.patch(
            "/api/v1/vault/settings",
            headers={**hdrs, "X-Vault-Save-Seq": bad},
            json={"auto_lock_minutes": 15},
        )
        assert rb.status_code == 422, f"Expected 422 for {bad!r}, got {rb.status_code}"
        assert "no-store" in rb.headers.get("cache-control", "").lower()

    for bad_ver in ("-1", "abc", str(10**18 + 1), "9" * 20, ""):
        rbv = client.patch(
            "/api/v1/vault/settings",
            headers={**hdrs, "X-Vault-Settings-Version": bad_ver},
            json={"auto_lock_minutes": 15},
        )
        assert rbv.status_code == 422, (
            f"Expected 422 for version {bad_ver!r}, got {rbv.status_code}"
        )
        assert "no-store" in rbv.headers.get("cache-control", "").lower()

    # Omitted header remains backward-compatible
    r_omitted = client.patch(
        "/api/v1/vault/settings",
        headers=hdrs,
        json={"auto_lock_minutes": 15},
    )
    assert r_omitted.status_code == 200 and r_omitted.json() == {
        "auto_lock_minutes": 15,
        "settings_version": 5,
    }

    # Boundary versions (0 and 10**18) are accepted as valid integers (stale no-op -> 200)
    for boundary_ver in ("0", str(10**18)):
        r_bv = client.patch(
            "/api/v1/vault/settings",
            headers={**hdrs, "X-Vault-Settings-Version": boundary_ver},
            json={"auto_lock_minutes": 0},
        )
        assert r_bv.status_code == 200 and r_bv.json() == {
            "auto_lock_minutes": 15,
            "settings_version": 5,
        }
        assert "no-store" in r_bv.headers["cache-control"]

    # Failed persist must NOT bump settings_version (use a fresh unlocked session so seq is not stale)
    r_err_unlock = client.post("/api/v1/vault/unlock", json={"password": "MasterPassword!S1"})
    assert r_err_unlock.status_code == 200
    err_hdrs = {"X-Vault-Session": r_err_unlock.json()["session_token"]}

    def _fail_persist(_minutes: int) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(vc.secrets_vault, "set_auto_lock_minutes_locked", _fail_persist)
    r_err = client.patch(
        "/api/v1/vault/settings",
        headers={**err_hdrs, "X-Vault-Save-Seq": "1", "X-Vault-Settings-Version": "5"},
        json={"auto_lock_minutes": 0},
    )
    assert r_err.status_code == 500
    assert client.get("/api/v1/vault/status", headers=err_hdrs).json()["settings_version"] == 5
    monkeypatch.setattr(vc.secrets_vault, "set_auto_lock_minutes_locked", _record_persist)

    # New session after Lock -> Unlock resets last_settings_seq to 0 so seq 1 succeeds
    assert client.post("/api/v1/vault/lock", headers=hdrs).status_code == 200
    assert "settings_version" not in client.get("/api/v1/vault/status").json()
    r_unlock = client.post("/api/v1/vault/unlock", json={"password": "MasterPassword!S1"})
    assert r_unlock.status_code == 200
    tok2 = r_unlock.json()["session_token"]
    r_new_1 = client.patch(
        "/api/v1/vault/settings",
        headers={"X-Vault-Session": tok2, "X-Vault-Save-Seq": "1"},
        json={"auto_lock_minutes": 60},
    )
    assert r_new_1.status_code == 200 and r_new_1.json() == {
        "auto_lock_minutes": 60,
        "settings_version": 6,
    }
    assert completed_writes == [5, 30, 5, 60, 15, 60]

    # Cross-session CAS (Probe D / multi-tab): stale X-Vault-Settings-Version loses even with newer order
    r_tok3 = client.post("/api/v1/vault/unlock", json={"password": "MasterPassword!S1"})
    assert r_tok3.status_code == 200
    tok3 = r_tok3.json()["session_token"]
    assert (
        client.get("/api/v1/vault/status", headers={"X-Vault-Session": tok3}).json()[
            "settings_version"
        ]
        == 6
    )
    # tok2 commits 5m (v=6 -> 7)
    r_t2_win = client.patch(
        "/api/v1/vault/settings",
        headers={"X-Vault-Session": tok2, "X-Vault-Save-Seq": "2", "X-Vault-Settings-Version": "6"},
        json={"auto_lock_minutes": 5},
    )
    assert r_t2_win.status_code == 200 and r_t2_win.json() == {
        "auto_lock_minutes": 5,
        "settings_version": 7,
    }
    # tok3 sends Off (0) with stale version 6 -> ignored (0 disk writes!)
    r_t3_stale = client.patch(
        "/api/v1/vault/settings",
        headers={"X-Vault-Session": tok3, "X-Vault-Save-Seq": "1", "X-Vault-Settings-Version": "6"},
        json={"auto_lock_minutes": 0},
    )
    assert r_t3_stale.status_code == 200 and r_t3_stale.json() == {
        "auto_lock_minutes": 5,
        "settings_version": 7,
    }
    # tok3 retries with current version 7 -> persists (v=7 -> 8)
    r_t3_ok = client.patch(
        "/api/v1/vault/settings",
        headers={"X-Vault-Session": tok3, "X-Vault-Save-Seq": "2", "X-Vault-Settings-Version": "7"},
        json={"auto_lock_minutes": 30},
    )
    assert r_t3_ok.status_code == 200 and r_t3_ok.json() == {
        "auto_lock_minutes": 30,
        "settings_version": 8,
    }
    # Same-session continuation after dropped reply: seq 3 still carrying v=7 succeeds when no other writer intervened
    r_t3_cont = client.patch(
        "/api/v1/vault/settings",
        headers={"X-Vault-Session": tok3, "X-Vault-Save-Seq": "3", "X-Vault-Settings-Version": "7"},
        json={"auto_lock_minutes": 15},
    )
    assert r_t3_cont.status_code == 200 and r_t3_cont.json() == {
        "auto_lock_minutes": 15,
        "settings_version": 9,
    }
    assert completed_writes[-3:] == [5, 30, 15]

    # Higher client sequence wins even if dispatched first and executed last.
    earlier = vc.reserve_settings_order()
    assert vc.set_auto_lock_minutes(tok2, 30, save_seq=3) == 30
    assert vc.set_auto_lock_minutes(tok2, 5, save_seq=4, order=earlier) == 5
    # Unnumbered legacy writes also participate in shared ordering.
    delayed = vc.reserve_settings_order()
    assert vc.set_auto_lock_minutes(tok2, 15) == 15
    assert vc.set_auto_lock_minutes(tok2, 0, save_seq=5, order=delayed) == 15
    # Retrying the superseded sequence must not turn a no-op into a write.
    assert vc.set_auto_lock_minutes(tok2, 0, save_seq=5) == 15
    assert vc.set_auto_lock_minutes(tok2, 0, order=delayed) == 15
    assert completed_writes[-3:] == [30, 5, 15]


@pytest.mark.parametrize("versions", [(False, False), (False, True), (True, True)])
def test_r21_settings_order_precedes_sync_dependencies(tmp_path, monkeypatch, versions):
    from src.api.dependencies import _container

    _, vc, client, _, _ = _make_env(tmp_path, monkeypatch)
    root = "/api/v1/vault"
    a = client.post(root + "/setup", json={"master_password": MASTER_PW}).json()
    b = client.post(root + "/unlock", json={"password": MASTER_PW}).json()
    entered, release = threading.Event(), threading.Event()
    writes = []
    persist = vc.secrets_vault.set_auto_lock_minutes_locked

    def record(minutes):
        result = persist(minutes)
        writes.append(result)
        return result

    def slow_first(request: Request):
        if request.method == "PATCH" and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return _container(request)

    def save(session, minutes, versioned):
        headers = {"X-Vault-Session": session["session_token"], "X-Vault-Save-Seq": "1"}
        if versioned:
            headers["X-Vault-Settings-Version"] = "0"
        return client.patch(
            root + "/settings", headers=headers, json={"auto_lock_minutes": minutes}
        )

    client.app.dependency_overrides[_container] = slow_first
    monkeypatch.setattr(vc.secrets_vault, "set_auto_lock_minutes_locked", record)
    with ThreadPoolExecutor(1) as pool:
        delayed = pool.submit(save, a, 0, versions[0])
        try:
            assert entered.wait(5)
            latest = save(b, 5, versions[1])
        finally:
            release.set()
        for response in (latest, delayed.result()):
            _assert_no_store(response)
            assert response.status_code == 200
            assert response.json() == {"auto_lock_minutes": 5, "settings_version": 1}
    assert writes == [5]
    assert client.post(root + "/lock", headers={"X-Vault-Session": b["session_token"]}).is_success
    unlocked = client.post(root + "/unlock", json={"password": MASTER_PW}).json()
    status = client.get(root + "/status", headers={"X-Vault-Session": unlocked["session_token"]})
    assert status.json()["auto_lock_minutes"] == 5


def test_vault_recovery_key_and_reset_api(tmp_path, monkeypatch):
    _container, _vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    setup_resp = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW})
    assert setup_resp.status_code == 200
    _assert_no_store(setup_resp)
    sdata = setup_resp.json()
    tok = sdata["session_token"]
    rk = sdata["recovery_key"]
    assert sdata["has_recovery_key"] is True
    hdr = {"X-Vault-Session": tok}

    # Unauthenticated /vault/recovery-key fails 423 session_required
    r_unauth = client.post("/api/v1/vault/recovery-key", json={"current_password": MASTER_PW})
    assert r_unauth.status_code == 423
    _assert_no_store(r_unauth)

    # Wrong password returns 403
    r_bad_pw = client.post(
        "/api/v1/vault/recovery-key", headers=hdr, json={"current_password": "wrong"}
    )
    assert r_bad_pw.status_code == 403
    _assert_no_store(r_bad_pw)

    # Create item then lock
    created = client.post(
        "/api/v1/vault/items",
        headers=hdr,
        json={"type": "note", "title": "SecretNote", "content": "keep-me"},
    )
    assert created.status_code == 201
    item_id = created.json()["id"]
    assert client.post("/api/v1/vault/lock").status_code == 200

    # Unauthenticated locked status MUST remain exact 5-key dict (no has_recovery_key leak)
    locked_status = client.get("/api/v1/vault/status")
    _assert_no_store(locked_status)
    assert locked_status.json() == {
        "encrypted": True,
        "paired": True,
        "locked": True,
        "unlocked_for_client": False,
        "corrupted": False,
    }

    # Malformed recovery key returns redacted 422 with zero echo of input
    bad_rk = "RONC-AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-GGGG-HHHH"
    r_422 = client.post(
        "/api/v1/vault/recover",
        json={"recovery_key": bad_rk, "new_password": "NewRecovered!1"},
    )
    assert r_422.status_code == 422
    _assert_no_store(r_422)
    assert bad_rk not in r_422.text
    assert r_422.json()["detail"] == [{"code": "invalid_recovery_key", "field": "recovery_key"}]

    # Valid recovery key resets password and keeps item intact
    r_rec = client.post(
        "/api/v1/vault/recover",
        json={"recovery_key": rk, "new_password": "NewRecovered!1"},
    )
    assert r_rec.status_code == 200
    _assert_no_store(r_rec)
    assert r_rec.json()["recovered"] is True and r_rec.json()["totp_recovered"] is True
    assert r_rec.json()["locked"] is True

    # Old session rejected; new password unlocks and sees SecretNote
    assert client.get(f"/api/v1/vault/items/{item_id}", headers=hdr).status_code == 423
    u2 = client.post("/api/v1/vault/unlock", json={"password": "NewRecovered!1"})
    assert u2.status_code == 200
    tok2 = u2.json()["session_token"]
    got = client.get(f"/api/v1/vault/items/{item_id}", headers={"X-Vault-Session": tok2})
    assert got.status_code == 200 and got.json()["content"] == "keep-me"

    # Rotate recovery key keeps caller session alive and invalidates previous key
    r_rot = client.post(
        "/api/v1/vault/recovery-key",
        headers={"X-Vault-Session": tok2},
        json={"current_password": "NewRecovered!1"},
    )
    assert r_rot.status_code == 200
    _assert_no_store(r_rot)
    assert r_rot.json()["recovery_key"] != rk
    assert (
        client.get("/api/v1/vault/status", headers={"X-Vault-Session": tok2}).json()["locked"]
        is False
    )

    # Reset rejects wrong confirm text without echoing input
    r_rst_bad = client.post("/api/v1/vault/reset", json={"confirm_text": "SECRET_TYPO"})
    assert r_rst_bad.status_code == 422
    assert "SECRET_TYPO" not in r_rst_bad.text
    assert r_rst_bad.json()["detail"] == [{"code": "invalid_confirmation", "field": "confirm_text"}]

    # Safe Archive Reset archives old files and returns to needs_setup
    r_rst = client.post("/api/v1/vault/reset", json={"confirm_text": "RESET"})
    assert r_rst.status_code == 200
    _assert_no_store(r_rst)
    body = r_rst.json()
    assert body["reset"] is True and body["needs_setup"] is True
    assert not sf.exists() and not tf.exists()
    arch = tmp_path / body["archive_name"]
    assert arch.is_dir() and (arch / sf.name).is_file() and (arch / tf.name).is_file()


def test_vault_reset_api_symlink_journal_archived_without_read(tmp_path, monkeypatch):
    import builtins
    import io
    import os

    _container, vc, client, sf, _tf = _make_env(tmp_path, monkeypatch)
    r_setup = client.post("/api/v1/vault/setup", json={"master_password": MASTER_PW})
    assert r_setup.status_code == 200
    target = tmp_path / "external_canary.json"
    target.write_text('{"canary":"never-read"}', encoding="utf-8")
    jpath = Path(vc.journal_path)
    os.symlink(target, jpath)

    reads = {"n": 0}
    real_open = os.open
    real_builtin_open = builtins.open
    real_io_open = io.open

    def _is_watched(path) -> bool:
        try:
            return Path(path) in (jpath, target)
        except TypeError:
            return False

    def _spy_os_open(path, flags, *args, **kwargs):
        if _is_watched(path):
            reads["n"] += 1
        return real_open(path, flags, *args, **kwargs)

    def _spy_py_open(path, *args, **kwargs):
        if _is_watched(path):
            reads["n"] += 1
        return real_builtin_open(path, *args, **kwargs)

    def _spy_io_open(path, *args, **kwargs):
        if _is_watched(path):
            reads["n"] += 1
        return real_io_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", _spy_os_open)
    monkeypatch.setattr(builtins, "open", _spy_py_open)
    monkeypatch.setattr(io, "open", _spy_io_open)
    r_rst = client.post("/api/v1/vault/reset", json={"confirm_text": "RESET"})
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(builtins, "open", real_builtin_open)
    monkeypatch.setattr(io, "open", real_io_open)
    assert r_rst.status_code == 200
    _assert_no_store(r_rst)
    body = r_rst.json()
    assert body["reset"] is True and body["needs_setup"] is True
    assert reads["n"] == 0
    assert not sf.exists()
    arch = tmp_path / body["archive_name"]
    assert os.path.islink(arch / jpath.name)
    assert target.is_file()


def test_reset_retry_requires_verified_archive_and_fresh_disk(tmp_path, monkeypatch):
    _, vc, client, s, t = _make_env(tmp_path, monkeypatch)
    vc.setup("TestMaster!92")
    old_s, old_t = s.read_bytes(), t.read_bytes()
    rename = os.rename
    pending = tmp_path / coord_mod.RESET_PENDING_NAME

    def interrupt(path, *args, **kwargs):
        if Path(path) == t and not s.exists():
            raise OSError("interrupted reset")
        rename(path, *args, **kwargs)

    def reset(status):
        resp = client.post("/api/v1/vault/reset", json={"confirm_text": "RESET"})
        _assert_no_store(resp)
        assert resp.status_code == status
        if status != 200:
            assert not resp.json().get("reset")
            assert pending.is_file() and t.read_bytes() == old_t and Path(vc.marker_path).exists()
            assert len(list(tmp_path.glob("vault-archived-*"))) == (
                0 if (tmp_path / "offline").exists() else 1
            )
        return resp.json()

    with monkeypatch.context() as mp:
        mp.setattr(os, "rename", interrupt)
        reset(503)
    assert not s.exists()
    archive = next(tmp_path.glob("vault-archived-*"))
    copy = archive / s.name
    _, vc, client, _, _ = _make_env(tmp_path, monkeypatch)
    read = coord_mod._read_regular_nofollow
    for failed_path, which in [(pending, 1), (copy, 1), (t, 2)]:
        hits = 0

        def fail_read(path, failed_path=failed_path, which=which):
            nonlocal hits
            if path == failed_path:
                hits += 1
                if hits == which:
                    raise OSError("temporary read error")
            return read(path)

        with monkeypatch.context() as mp:
            mp.setattr(coord_mod, "_read_regular_nofollow", fail_read)
            reset(503)
        assert hits == which
    if os.name != "nt":
        archive.chmod(0o755)
        reset(409)
        archive.chmod(0o700)
    moved = archive.with_name("offline")
    archive.rename(moved)
    reset(409)
    moved.rename(archive)
    copy.unlink()
    reset(409)
    copy.write_bytes(b"damaged")
    reset(409)
    copy.write_bytes(old_s)
    result = reset(200)
    assert result["reset"] and result["setup_state"] == "fresh"
    assert result["archive_name"] == archive.name and not pending.exists()
    assert not t.exists() and (archive / t.name).read_bytes() == old_t


def test_vps_middleware_blocks_remote_totp_during_incomplete_markerless_reset(
    tmp_path, monkeypatch
):
    from src.api import app as app_mod

    monkeypatch.setattr(app_mod, "API_TOKEN", API_TOKEN)
    _container, vc, local_client, sf, tf = _make_env(tmp_path, monkeypatch, token=API_TOKEN)
    vc.setup("InitialPass!42")
    sf.write_bytes(b"{")
    Path(vc.marker_path).unlink()
    claim = coord_mod._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after moving secrets")

    with monkeypatch.context() as mp:
        mp.setattr(coord_mod, "_rename_claim_file", interrupt)
        with pytest.raises(OSError, match="stop after moving secrets"):
            vc.reset_archive("RESET")

    assert tf.exists() and (tmp_path / coord_mod.RESET_PENDING_NAME).exists()
    assert vc.is_paired_on_disk() is True

    remote_client = TestClient(
        local_client.app,
        client=("192.0.2.10", 50000),
        base_url="http://vps.example.test",
        raise_server_exceptions=False,
        headers={"Authorization": f"Bearer {API_TOKEN}"},
    )
    for method, path, payload in (
        ("GET", "/api/v1/vault/status", None),
        ("GET", "/api/v1/totp/status", None),
        ("POST", "/api/v1/totp/decode-qr", {"image_base64": "AAAA"}),
        ("POST", "/api/v1/totp/unlock", {"password": "InitialPass!42"}),
    ):
        resp = remote_client.request(method, path, json=payload)
        _assert_no_store(resp)
        assert resp.status_code == 403, (method, path, resp.status_code, resp.text)
        assert resp.json()["detail"] == "Vault access is restricted to loopback clients"

    st_resp = local_client.get("/api/v1/totp/status")
    _assert_no_store(st_resp)
    st = st_resp.json()
    assert st_resp.status_code == 200
    assert st["paired"] is True and st["locked"] is True and st["corrupted"] is True
    assert "error" not in st

    qr_resp = local_client.post("/api/v1/totp/decode-qr", json={"image_base64": "AAAA"})
    _assert_no_store(qr_resp)
    assert qr_resp.status_code == 423 and qr_resp.json()["detail"] == "session_required"

    unlock_resp = local_client.post("/api/v1/totp/unlock", json={"password": "InitialPass!42"})
    _assert_no_store(unlock_resp)
    assert unlock_resp.status_code == 409 and unlock_resp.json()["detail"] == "vault_corrupted"


def test_api_last_claim_standalone_totp_write_and_op_tracking(tmp_path, monkeypatch):
    _container, vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    vc.setup("InitialPass!42")
    saved_s = sf.read_bytes()
    tf.unlink()
    Path(vc.marker_path).unlink()
    claim = coord_mod._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after last claim")

    with monkeypatch.context() as mp:
        mp.setattr(coord_mod, "_rename_claim_file", interrupt)
        with pytest.raises(OSError, match="stop after last claim"):
            vc.reset_archive("RESET")

    (archive,) = tmp_path.glob("vault-archived-*")
    pending = tmp_path / coord_mod.RESET_PENDING_NAME
    (archive / sf.name).write_bytes(b"damaged")
    r_bad = client.post(
        "/api/v1/totp/entries",
        json={"issuer": "Acme", "account": "u@example.com", "secret": "JBSWY3DPEHPK3PXP"},
    )
    _assert_no_store(r_bad)
    assert r_bad.status_code == 409 and r_bad.json()["detail"] == "reset_unverified"
    assert not tf.exists() and pending.exists()

    (archive / sf.name).write_bytes(saved_s)
    r_add = client.post(
        "/api/v1/totp/entries",
        json={"issuer": "Acme", "account": "u@example.com", "secret": "JBSWY3DPEHPK3PXP"},
    )
    _assert_no_store(r_add)
    assert r_add.status_code == 201 and not pending.exists() and tf.exists()

    r_list = client.get("/api/v1/totp/entries")
    _assert_no_store(r_list)
    assert r_list.status_code == 200 and r_list.json()["total"] == 1

    # Re-stage a fresh last-claim crash (no public totp) to verify X-Totp-Password-Op tracking
    # both rejects cleanly on damaged archive and commits once repaired.
    vc.setup("SecondPass!42")
    saved_s2 = sf.read_bytes()
    tf.unlink()
    Path(vc.marker_path).unlink()
    with monkeypatch.context() as mp:
        mp.setattr(coord_mod, "_rename_claim_file", interrupt)
        with pytest.raises(OSError, match="stop after last claim"):
            vc.reset_archive("RESET")
    (archive2,) = (p for p in tmp_path.glob("vault-archived-*") if p != archive)
    (archive2 / sf.name).write_bytes(b"damaged")
    bad_op_id = "op-last-claim-bad1"
    r_pw_bad = client.post(
        "/api/v1/totp/password",
        headers={"X-Totp-Password-Op": bad_op_id},
        json={"new_password": "StandalonePw!99"},
    )
    _assert_no_store(r_pw_bad)
    assert r_pw_bad.status_code == 409 and r_pw_bad.json()["detail"] == "reset_unverified"
    r_bad_st = client.get("/api/v1/totp/status", headers={"X-Totp-Password-Op": bad_op_id})
    _assert_no_store(r_bad_st)
    assert r_bad_st.json()["totp_password_op_state"] == "rejected"
    assert not tf.exists()

    (archive2 / sf.name).write_bytes(saved_s2)
    op_id = "op-last-claim-0001"
    r_pw = client.post(
        "/api/v1/totp/password",
        headers={"X-Totp-Password-Op": op_id},
        json={"new_password": "StandalonePw!99"},
    )
    _assert_no_store(r_pw)
    assert r_pw.status_code == 200 and r_pw.json()["totp_password_op_state"] == "committed"
    assert (archive2 / sf.name).read_bytes() == saved_s2

    r_setup = client.post(
        "/api/v1/vault/setup",
        json={"master_password": "ThirdPass!42", "current_totp_password": "StandalonePw!99"},
    )
    _assert_no_store(r_setup)
    assert r_setup.status_code == 200
    assert "reset_pending" not in r_setup.json()
    r_reset = client.post("/api/v1/vault/reset", json={"confirm_text": "RESET"})
    _assert_no_store(r_reset)
    assert r_reset.status_code == 200 and r_reset.json()["setup_state"] == "fresh"
    assert r_reset.json()["reset_pending"] is False


@pytest.mark.parametrize("fixture_kind", ["corrupt_secrets", "invalid_marker"])
def test_api_warm_empty_2fa_after_corrupt_last_claim_and_503_reset_header(
    tmp_path, monkeypatch, fixture_kind
):
    _container, vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    target = sf if fixture_kind == "corrupt_secrets" else Path(vc.marker_path)
    target.write_bytes(b"{" if fixture_kind == "corrupt_secrets" else b"{}")
    v_init = client.get("/api/v1/vault/status")
    t_init = client.get("/api/v1/totp/status")
    _assert_no_store(v_init)
    _assert_no_store(t_init)
    assert v_init.json()["corrupted"] is True and t_init.json()["corrupted"] is True

    claim = coord_mod._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after last claim")

    with monkeypatch.context() as mp:
        mp.setattr(coord_mod, "_rename_claim_file", interrupt)
        r_rst = client.post("/api/v1/vault/reset", json={"confirm_text": "RESET"})
    _assert_no_store(r_rst)
    assert r_rst.status_code == 503
    assert r_rst.json()["detail"] == "reset_unverified"
    assert r_rst.headers.get("X-Vault-Reason") == "reset_unverified"

    v_after = client.get("/api/v1/vault/status")
    _assert_no_store(v_after)
    assert v_after.json()["setup_state"] == "fresh"
    assert v_after.json()["reset_pending"] is True
    for _ in range(2):
        t_after = client.get("/api/v1/totp/status")
        _assert_no_store(t_after)
        tj = t_after.json()
        assert tj["paired"] is False and tj["encrypted"] is False and tj["locked"] is False
    r_list = client.get("/api/v1/totp/entries")
    _assert_no_store(r_list)
    assert r_list.status_code == 200 and r_list.json()["total"] == 0

    (archive,) = tmp_path.glob("vault-archived-*")
    saved_bytes = (archive / target.name).read_bytes()
    (archive / target.name).write_bytes(b"damaged")
    r_add_bad = client.post(
        "/api/v1/totp/entries",
        json={"issuer": "Acme", "account": "u@example.com", "secret": "JBSWY3DPEHPK3PXP"},
    )
    _assert_no_store(r_add_bad)
    assert r_add_bad.status_code == 409
    assert r_add_bad.json()["detail"] == "reset_unverified"
    assert r_add_bad.headers.get("X-Vault-Reason") == "reset_unverified"
    bad_op = "op-warm-503-bad"
    r_pw_bad = client.post(
        "/api/v1/totp/password",
        headers={"X-Totp-Password-Op": bad_op},
        json={"new_password": "StandalonePw!99"},
    )
    _assert_no_store(r_pw_bad)
    assert r_pw_bad.status_code == 409 and r_pw_bad.json()["detail"] == "reset_unverified"
    r_bad_st = client.get("/api/v1/totp/status", headers={"X-Totp-Password-Op": bad_op})
    _assert_no_store(r_bad_st)
    assert r_bad_st.json()["totp_password_op_state"] == "rejected"
    assert not tf.exists()

    (archive / target.name).write_bytes(saved_bytes)
    r_add = client.post(
        "/api/v1/totp/entries",
        json={"issuer": "Acme", "account": "u@example.com", "secret": "JBSWY3DPEHPK3PXP"},
    )
    _assert_no_store(r_add)
    assert r_add.status_code == 201
    assert client.get("/api/v1/vault/status").json()["reset_pending"] is False
    good_op = "op-warm-503-good"
    r_pw = client.post(
        "/api/v1/totp/password",
        headers={"X-Totp-Password-Op": good_op},
        json={"new_password": "StandalonePw!99"},
    )
    _assert_no_store(r_pw)
    assert r_pw.status_code == 200 and r_pw.json()["totp_password_op_state"] == "committed"
    r_lock = client.post("/api/v1/totp/lock")
    _assert_no_store(r_lock)
    assert r_lock.status_code == 200
    t_locked = client.get("/api/v1/totp/status")
    _assert_no_store(t_locked)
    assert t_locked.json()["encrypted"] is True and t_locked.json()["locked"] is True


def test_api_status_reset_pending_clears_on_empty_sync_and_omitted_when_paired(
    tmp_path, monkeypatch
):
    _container, vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    sf.write_bytes(b"{")
    claim = coord_mod._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after last claim")

    with monkeypatch.context() as mp:
        mp.setattr(coord_mod, "_rename_claim_file", interrupt)
        r_rst = client.post("/api/v1/vault/reset", json={"confirm_text": "RESET"})
    _assert_no_store(r_rst)
    assert r_rst.status_code == 503
    v_pending = client.get("/api/v1/vault/status")
    _assert_no_store(v_pending)
    assert v_pending.json()["setup_state"] == "fresh"
    assert v_pending.json()["reset_pending"] is True

    r_sync = client.post("/api/v1/totp/import-profiles")
    _assert_no_store(r_sync)
    assert r_sync.status_code == 200 and r_sync.json()["imported"] == 0
    v_cleared = client.get("/api/v1/vault/status")
    _assert_no_store(v_cleared)
    assert v_cleared.json()["setup_state"] == "fresh"
    assert v_cleared.json()["reset_pending"] is False

    r_setup = client.post("/api/v1/vault/setup", json={"master_password": "StrongPass!123"})
    _assert_no_store(r_setup)
    assert r_setup.status_code == 200
    assert "reset_pending" not in r_setup.json()
    client.post("/api/v1/vault/lock")
    v_locked = client.get("/api/v1/vault/status")
    _assert_no_store(v_locked)
    assert v_locked.json()["locked"] is True and "reset_pending" not in v_locked.json()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink regression")
@pytest.mark.parametrize("role", ["secrets", "totp", "marker"])
def test_api_rejects_dangling_vault_and_sole_totp_links(tmp_path, monkeypatch, role):
    missing = tmp_path / "missing-api-target"
    _container, vc, client, sf, tf = _make_env(tmp_path, monkeypatch)
    # Remove any default fixture files so each role starts in an otherwise empty store.
    sf.unlink(missing_ok=True)
    tf.unlink(missing_ok=True)
    Path(vc.marker_path).unlink(missing_ok=True)
    target = sf if role == "secrets" else (tf if role == "totp" else Path(vc.marker_path))
    os.symlink(missing, target)

    v_st = client.get("/api/v1/vault/status")
    _assert_no_store(v_st)
    assert v_st.status_code == 200 and v_st.json()["corrupted"] is True
    r_setup = client.post("/api/v1/vault/setup", json={"master_password": "StrongPass!123"})
    _assert_no_store(r_setup)
    assert r_setup.status_code == 409
    assert target.is_symlink() and os.readlink(target) == str(missing)
    for other in (sf, tf, Path(vc.marker_path)):
        if other != target:
            assert not os.path.lexists(other)

    # Sole dangling totp link also blocks standalone POST /api/v1/totp/entries.
    if role == "totp":
        t_st = client.get("/api/v1/totp/status")
        _assert_no_store(t_st)
        assert t_st.json()["corrupted"] is True
        r_add = client.post(
            "/api/v1/totp/entries",
            json={"issuer": "Acme", "account": "u@example.com", "secret": "JBSWY3DPEHPK3PXP"},
        )
        _assert_no_store(r_add)
        assert r_add.status_code == 400
        assert "Unreadable 2FA vault entry" in r_add.json()["detail"]
        assert target.is_symlink() and os.readlink(target) == str(missing)

    # Unlink -> setup succeeds cleanly.
    target.unlink()
    r_ok = client.post("/api/v1/vault/setup", json={"master_password": "StrongPass!123"})
    _assert_no_store(r_ok)
    assert r_ok.status_code == 200

    # Valid encrypted pair + dangling marker link: GET /vault/status never replaces marker.
    if role == "marker":
        mpath = Path(vc.marker_path)
        mpath.unlink()
        os.symlink(missing, mpath)
        v_bad = client.get("/api/v1/vault/status")
        _assert_no_store(v_bad)
        assert v_bad.status_code == 200 and v_bad.json()["corrupted"] is True
        assert mpath.is_symlink() and os.readlink(mpath) == str(missing)
        mpath.unlink()
        v_good = client.get("/api/v1/vault/status")
        _assert_no_store(v_good)
        assert v_good.status_code == 200 and v_good.json()["corrupted"] is False
        assert mpath.is_file() and not mpath.is_symlink()
