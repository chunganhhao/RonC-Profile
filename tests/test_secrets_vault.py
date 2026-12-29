"""Comprehensive Phase 1 test suite for Unified Secrets Vault V1 (§9–§23)."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.core.container import Container
from src.services.browser.lease import (
    StoreLeaseTimeout,
    assert_distinct_physical_files,
    multi_store_lease,
    store_lease,
)
from src.services.totp.vault import (
    TotpVaultService,
    VaultCorruptionError,
    VaultLockedError,
    VaultPairingError,
    VaultPassphraseError,
)
from src.services.vault.coordinator import (
    MAX_SESSION_TTL_SECONDS,
    PAIRED_MARKER_NAME,
    TX_JOURNAL_NAME,
    VaultCoordinator,
    _UnlockThrottle,
    commit_tx_targets,
    recover_pending_tx_on_disk,
)
from src.services.vault.crypto import (
    TOTP_BACKUP_MAX_DECODED_BYTES,
    TOTP_BACKUP_MAX_ENTRIES,
    TOTP_BACKUP_MAX_WIRE_BYTES,
    UNIFIED_BACKUP_AAD,
    VaultConflictError,
    VaultExportLimitError,
    VaultThrottleError,
    VaultValidationError,
    _win_tick_to_seconds,
    check_backup_export_limits,
    derive_key,
    encrypt_blob,
    sha256_file,
)
from src.services.vault.importers import (
    MAX_IMPORT_ROWS,
    parse_import_source,
)
from src.services.vault.secrets_vault import (
    TRASH_RETENTION_SECONDS,
    SecretsVaultService,
    generate_password,
    lookup_change_password_url,
    score_password,
    validate_deleted_at,
)


def _make_pair(tmp_path: Path, *, clock=None, throttle=None):
    sv = SecretsVaultService(str(tmp_path / "secrets_vault.json"))
    tv = TotpVaultService(str(tmp_path / "totp_vault.json"))
    kwargs = {}
    if clock is not None:
        kwargs["clock"] = clock
    if throttle is not None:
        kwargs["throttle"] = throttle
    coord = VaultCoordinator(sv, tv, **kwargs)
    return coord, sv, tv


# ---------------------------------------------------------------------------
# 1. multi_store_lease & Physical Alias Guard (§10.3.1, §12.3.1)
# ---------------------------------------------------------------------------


def test_multi_store_lease_reentrancy_and_orders(tmp_path: Path):
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    # A -> B -> A re-entrancy must succeed cleanly without StoreLeaseTimeout.
    with store_lease(a, timeout=0.1), store_lease(b, timeout=0.1), store_lease(a, timeout=0.05):
        pass
    # Both path orderings succeed.
    with multi_store_lease([a, b], timeout=0.1), multi_store_lease([b, a], timeout=0.1):
        pass


def test_physical_alias_guard_catches_symlinks_hardlinks_and_case(tmp_path: Path):
    a = tmp_path / "secrets_vault.json"
    a.write_text("x", encoding="utf-8")
    # Same path
    with pytest.raises(ValueError, match="distinct physical files"):
        assert_distinct_physical_files([a, a])
    # Symlink alias
    sym = tmp_path / "sym.json"
    sym.symlink_to(a)
    with pytest.raises(ValueError, match="distinct physical files"):
        assert_distinct_physical_files([a, sym])
    # Hard link alias
    hl = tmp_path / "hard.json"
    os.link(a, hl)
    with pytest.raises(ValueError, match="distinct physical files"):
        assert_distinct_physical_files([a, hl])
    # Uncreated case-only leaf alias
    u1 = tmp_path / "fresh_pair.json"
    u2 = tmp_path / "FRESH_PAIR.JSON"
    with pytest.raises(ValueError, match="distinct physical files"):
        assert_distinct_physical_files([u1, u2])


def test_multi_store_lease_contends_with_subprocess(tmp_path: Path):
    a = tmp_path / "secrets_vault.json"
    b = tmp_path / "totp_vault.json"
    code = (
        "import sys, time\n"
        "from src.services.browser.lease import store_lease\n"
        "with store_lease(sys.argv[1], timeout=1.0):\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(0.5)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(b)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "LOCKED"
        with pytest.raises(StoreLeaseTimeout), multi_store_lease([a, b], timeout=0.05):
            pass
    finally:
        proc.wait(timeout=5)
    # After subprocess releases, acquiring both succeeds.
    with multi_store_lease([a, b], timeout=0.5):
        pass


def test_store_lease_unrelated_paths_do_not_block_each_other(tmp_path: Path):
    import threading

    from src.services.browser import lease

    a = tmp_path / "profiles.json"
    b = tmp_path / "totp_vault.json"
    locked = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def hold_a() -> None:
        try:
            with store_lease(a, timeout=1.0):
                locked.set()
                assert release.wait(timeout=5.0)
        except BaseException as exc:  # pragma: no cover - surfaced by assert below
            errors.append(exc)

    thread_a = threading.Thread(target=hold_a, daemon=True)
    thread_a.start()
    try:
        assert locked.wait(timeout=5.0)
        with store_lease(b, timeout=0.5):
            pass
    finally:
        release.set()
        thread_a.join(timeout=5.0)

    assert not thread_a.is_alive()
    assert not errors
    assert lease._lease_key(a) not in lease._STORE_MUTEXES
    assert lease._lease_key(b) not in lease._STORE_MUTEXES


def test_multi_store_lease_opposite_order_concurrent_no_deadlock(tmp_path: Path):
    import threading

    from src.services.browser import lease

    a = tmp_path / "secrets_vault.json"
    b = tmp_path / "totp_vault.json"
    errors: list[BaseException] = []

    def worker(paths: list[Path]) -> None:
        try:
            for _ in range(40):
                with multi_store_lease(paths, timeout=2.0):
                    pass
        except BaseException as exc:  # pragma: no cover - surfaced by assert below
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=([a, b],), daemon=True)
    t2 = threading.Thread(target=worker, args=([b, a],), daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert not t1.is_alive() and not t2.is_alive()
    assert not errors
    assert lease._lease_key(a) not in lease._STORE_MUTEXES
    assert lease._lease_key(b) not in lease._STORE_MUTEXES


def test_get_totp_status_and_profile_mutation_concurrent_no_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import threading

    import src.core.config as app_config
    import src.services.profile.manager as pm_mod

    profiles_file = tmp_path / "profiles.json"
    data_dir = tmp_path / "data"
    totp_file = tmp_path / "totp_vault.json"
    secrets_file = tmp_path / "secrets_vault.json"
    monkeypatch.setattr(app_config, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(app_config, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(app_config, "TOTP_VAULT_FILE", str(totp_file))
    monkeypatch.setattr(app_config, "SECRETS_VAULT_FILE", str(secrets_file))
    monkeypatch.setattr(pm_mod, "PROFILES_FILE", str(profiles_file))
    monkeypatch.setattr(pm_mod, "DATA_DIR", str(data_dir))

    container = Container()
    pm = container.profile_manager
    vc = container.vault_coordinator
    assert pm.add_profile("P1", "", "macos", engine="chrome")

    def run_pair(session_token: str | None) -> None:
        errors: list[BaseException] = []
        counts = [0, 0]
        barrier = threading.Barrier(2)

        def reader() -> None:
            try:
                barrier.wait(timeout=5.0)
                for _ in range(40):
                    st = vc.get_totp_status(session_token, pm=pm)
                    assert "unsynced_profiles" in st
                    counts[0] += 1
            except BaseException as exc:  # pragma: no cover - surfaced by assert below
                errors.append(exc)

        def writer() -> None:
            try:
                barrier.wait(timeout=5.0)
                for i in range(40):
                    assert pm.patch_profile("P1", notes=f"n{i}")
                    counts[1] += 1
            except BaseException as exc:  # pragma: no cover - surfaced by assert below
                errors.append(exc)

        t1 = threading.Thread(target=reader, daemon=True)
        t2 = threading.Thread(target=writer, daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)
        assert not t1.is_alive() and not t2.is_alive()
        assert not errors
        assert counts == [40, 40]

    # Mode 1: Unpaired fresh install (same state as Web E2E fixture server).
    run_pair(None)
    # Mode 2: Paired unlocked vault.
    setup = vc.setup("StrongPassphrase!123")
    run_pair(setup["session_token"])


# ---------------------------------------------------------------------------
# 2. 3-Target VaultTxJournal Crash Recovery (§14.1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kill_point",
    ["after_stage", "after_journal", "after_rename_1", "after_rename_2", "after_rename_3"],
)
@pytest.mark.parametrize("restarter", ["coordinator", "totp"])
def test_journal_3_target_subprocess_crash_recovery(
    tmp_path: Path, kill_point: str, restarter: str
):
    secrets_p = tmp_path / "secrets_vault.json"
    totp_p = tmp_path / "totp_vault.json"
    marker_p = tmp_path / PAIRED_MARKER_NAME
    journal_p = tmp_path / TX_JOURNAL_NAME

    script = """
import os, sys
from pathlib import Path
from src.services.totp.vault import TotpVaultService
from src.services.vault.secrets_vault import SecretsVaultService
from src.services.vault.coordinator import VaultCoordinator

root = Path(sys.argv[1])
kp = sys.argv[2]
sv = SecretsVaultService(str(root / "secrets_vault.json"))
tv = TotpVaultService(str(root / "totp_vault.json"))
coord = VaultCoordinator(sv, tv)
tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="GitHub", account="me@example.com")
def hook(point):
    if point == kp:
        os._exit(99)
coord._fault_hook = hook
coord.setup("CorrectHorse123!")
"""
    proc = subprocess.run([sys.executable, "-c", script, str(tmp_path), kill_point])
    assert proc.returncode == 99

    if restarter == "coordinator":
        coord, sv, tv = _make_pair(tmp_path)
        st = coord.get_vault_status()
        if kill_point == "after_stage":
            # K1: no journal published -> OLD state (plaintext totp, no secrets/marker)
            assert st["needs_setup"] is True
            assert not secrets_p.exists()
            assert not marker_p.exists()
            assert not json.loads(totp_p.read_text("utf-8"))["encrypted"]
        else:
            # K2, K3a, K3b, K4: rolled forward to complete NEW paired generation!
            assert st["paired"] is True and st["corrupted"] is False
            assert secrets_p.exists() and marker_p.exists()
            assert json.loads(totp_p.read_text("utf-8"))["encrypted"] is True
            assert not journal_p.exists()
            res = coord.unlock("CorrectHorse123!")
            assert res["totp_password_mismatch"] is False
            assert len(tv.list_entries()) == 1
    else:
        tv = TotpVaultService(str(totp_p))
        tv.reload()
        if kill_point == "after_stage":
            assert not secrets_p.exists()
            assert not json.loads(totp_p.read_text("utf-8"))["encrypted"]
        else:
            assert secrets_p.exists() and marker_p.exists()
            assert json.loads(totp_p.read_text("utf-8"))["encrypted"] is True
            assert not journal_p.exists()
            assert tv.unlock("CorrectHorse123!") == 1

    # After journal publish (K2–K4), zero leftover staging files; at after_stage (K1, no journal),
    # unowned .tx-*.tmp files are intentionally NOT blindly swept (#2).
    if kill_point != "after_stage":
        assert not [p for p in tmp_path.iterdir() if p.name.startswith(".tx-")]


def test_journal_k5a_k5b_and_conflict(tmp_path: Path):
    s = tmp_path / "secrets_vault.json"
    t = tmp_path / "totp_vault.json"
    m = tmp_path / PAIRED_MARKER_NAME
    j = tmp_path / TX_JOURNAL_NAME
    s.write_bytes(b"old-s")
    t.write_bytes(b"old-t")
    m.write_bytes(b'{"format":"ronc-vault-paired","version":1,"paired":true}')
    inv_sha = sha256_file(m)

    # K5a: all live targets OLD + missing stage -> safe abort to OLD
    with contextlib.suppress(RuntimeError):
        commit_tx_targets(
            op="k5a",
            journal_path=j,
            marker_path=m,
            targets=[("secrets", s, b"new-s"), ("totp", t, b"new-t")],
            invariant_marker_sha256=inv_sha,
            fault_hook=lambda p: (
                (_ for _ in ()).throw(RuntimeError("boom")) if p == "after_journal" else None
            ),
        )
    for tmp in tmp_path.glob(".tx-*-totp.tmp"):
        tmp.unlink()
    assert (
        recover_pending_tx_on_disk(journal_path=j, secrets_path=s, totp_path=t, marker_path=m)
        == "aborted"
    )
    assert s.read_bytes() == b"old-s" and t.read_bytes() == b"old-t" and not j.exists()

    # K5b: target 1 NEW + target 2 OLD + missing stage 2 -> fail closed & preserve forensic files!
    with contextlib.suppress(RuntimeError):
        commit_tx_targets(
            op="k5b",
            journal_path=j,
            marker_path=m,
            targets=[("secrets", s, b"new-s2"), ("totp", t, b"new-t2")],
            invariant_marker_sha256=inv_sha,
            fault_hook=lambda p: (
                (_ for _ in ()).throw(RuntimeError("boom")) if p == "after_rename_1" else None
            ),
        )
    for tmp in tmp_path.glob(".tx-*-totp.tmp"):
        tmp.unlink()
    with pytest.raises(VaultCorruptionError):
        recover_pending_tx_on_disk(journal_path=j, secrets_path=s, totp_path=t, marker_path=m)
    assert j.exists() and s.read_bytes() == b"new-s2" and t.read_bytes() == b"old-t"
    j.unlink()

    # CONFLICT: external edit on target -> fail closed without overwriting
    s.write_bytes(b"old-s")
    t.write_bytes(b"old-t")
    with contextlib.suppress(RuntimeError):
        commit_tx_targets(
            op="conflict",
            journal_path=j,
            marker_path=m,
            targets=[("secrets", s, b"new-s3"), ("totp", t, b"new-t3")],
            invariant_marker_sha256=inv_sha,
            fault_hook=lambda p: (
                (_ for _ in ()).throw(RuntimeError("boom")) if p == "after_journal" else None
            ),
        )
    t.write_bytes(b"EXTERNAL-EDIT")
    with pytest.raises(VaultCorruptionError, match="external modification"):
        recover_pending_tx_on_disk(journal_path=j, secrets_path=s, totp_path=t, marker_path=m)
    assert t.read_bytes() == b"EXTERNAL-EDIT" and j.exists()


# ---------------------------------------------------------------------------
# 3. 7-State Classifier, Legacy 6-char State B, State D, State F, §20.1 / §22.1
# ---------------------------------------------------------------------------


def test_legacy_state_b_6char_password_upgrade(tmp_path: Path):
    coord, sv, tv = _make_pair(tmp_path)
    tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="AWS", account="root")
    tv.set_master_password("abc123")  # Legacy 6-char password!
    st = coord.get_vault_status()
    assert st["needs_setup"] is True and st["setup_state"] == "state_b"
    # Setup requires >=8-char new master password while verifying 6-char legacy totp password
    with pytest.raises(VaultValidationError) as ei:
        coord.setup("short", current_totp_password="abc123")
    assert ei.value.code == "password_too_short"
    res = coord.setup("NewStrongPass123!", current_totp_password="abc123")
    assert res["paired"] is True and res["totp_entry_count"] == 1
    assert Path(coord.marker_path).exists()


def test_session_precedence_matrix_all_4_degraded_causes(tmp_path: Path):
    # Case 1: missing_secrets_partner (marker + totp present, secrets missing)
    d1 = tmp_path / "c1"
    d1.mkdir()
    c1, sv1, tv1 = _make_pair(d1)
    c1.setup("StrongPass123!")
    Path(c1.secrets_path).unlink()
    c1_restart, sv1r, tv1r = _make_pair(d1)
    vs_a, vs_b = c1_restart.get_vault_status(None), c1_restart.get_vault_status(None)
    ts_a, ts_b = c1_restart.get_totp_status(None), c1_restart.get_totp_status(None)
    assert (
        vs_a
        == vs_b
        == {
            "encrypted": True,
            "paired": True,
            "locked": True,
            "unlocked_for_client": False,
            "corrupted": False,
        }
    )
    assert "secrets_missing" not in vs_a and "secrets_missing" not in ts_a
    assert ts_a == ts_b and ts_a["groups"] == [] and ts_a["corrupted"] is False
    with pytest.raises(VaultLockedError, match="session_required"):
        c1_restart.resync_totp(None, "StrongPass123!", "StrongPass123!")
    with pytest.raises(VaultConflictError) as ei:
        c1_restart.setup("AnotherPass123!", current_totp_password="StrongPass123!")
    assert ei.value.code == "secrets_missing"
    with pytest.raises(VaultConflictError) as ei:
        c1_restart.unlock("StrongPass123!")
    assert ei.value.code == "secrets_missing"
    with pytest.raises(VaultConflictError) as ei:
        c1_restart.unlock_totp("StrongPass123!")
    assert ei.value.code == "secrets_missing"
    # Direct Flet remove_master_password raises VaultPairingError
    with pytest.raises(VaultPairingError):
        tv1r.remove_master_password("StrongPass123!")
    assert not Path(c1_restart.secrets_path).exists()

    # Case 2: corrupted_or_unreadable (revoked A and fresh B)
    d2 = tmp_path / "c2"
    d2.mkdir()
    c2, _sv2, _tv2 = _make_pair(d2)
    tok_a = c2.setup("StrongPass123!")["session_token"]
    Path(c2.secrets_path).write_text("{CORRUPT-JSON", encoding="utf-8")
    vs_a, vs_b = c2.get_vault_status(tok_a), c2.get_vault_status(None)
    ts_a, ts_b = c2.get_totp_status(tok_a), c2.get_totp_status(None)
    assert (
        vs_a
        == vs_b
        == {
            "encrypted": True,
            "paired": True,
            "locked": True,
            "unlocked_for_client": False,
            "corrupted": True,
        }
    )
    assert ts_a == ts_b and ts_a["corrupted"] is True and ts_a["groups"] == []
    with pytest.raises(VaultLockedError, match="session_required"):
        c2.resync_totp(tok_a, "StrongPass123!", "StrongPass123!")
    with pytest.raises(VaultConflictError) as ei:
        c2.unlock("StrongPass123!")
    assert ei.value.code == "vault_corrupted"

    # Case 3: missing_totp_partner (authenticated A vs unauthenticated B)
    d3 = tmp_path / "c3"
    d3.mkdir()
    c3, _sv3, tv3 = _make_pair(d3)
    tok_old = c3.setup("StrongPass123!")["session_token"]
    Path(c3.totp_path).unlink()
    # External removal revokes pre-existing session (§20.1, R2 #3).
    assert c3.get_vault_status(tok_old)["unlocked_for_client"] is False
    tok_a = c3.unlock("StrongPass123!")["session_token"]
    vs_a, vs_b = c3.get_vault_status(tok_a), c3.get_vault_status(None)
    ts_a, ts_b = c3.get_totp_status(tok_a), c3.get_totp_status(None)
    assert vs_a["unlocked_for_client"] is True and vs_a["totp_missing"] is True
    assert vs_a["totp_password_mismatch"] is False
    assert ts_a["locked"] is True and ts_a["totp_missing"] is True
    assert "totp_missing" not in vs_b and "totp_missing" not in ts_b
    with pytest.raises(VaultConflictError) as ei:
        c3.resync_totp(tok_a, "StrongPass123!", "StrongPass123!")
    assert ei.value.code == "totp_missing"
    with pytest.raises(VaultLockedError, match="session_required"):
        c3.resync_totp(None, "StrongPass123!", "StrongPass123!")
    # 2FA writes blocked & never recreate missing totp_vault.json
    with pytest.raises(VaultPairingError):
        tv3.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="X", account="y")
    assert not Path(c3.totp_path).exists()

    # Case 4: verified State F (external re-key of totp_vault.json)
    d4 = tmp_path / "c4"
    d4.mkdir()
    c4, _sv4, tv4 = _make_pair(d4)
    c4.setup("MasterPass123!")
    # Simulate external totp_vault.json encrypted with different password
    ext_dir = tmp_path / "ext_totp"
    ext_dir.mkdir()
    ext_tv = TotpVaultService(str(ext_dir / "totp_vault.json"))
    ext_tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Stripe", account="ops")
    ext_tv.set_master_password("OldTotpPass99!")
    Path(c4.totp_path).write_bytes(Path(ext_tv.file_path).read_bytes())

    tok_a = c4.unlock("MasterPass123!")["session_token"]
    tok_totp = c4.unlock_totp("OldTotpPass99!")["totp_session_token"]
    # X-Totp-Session alone NEVER grants Vault status or resync!
    assert c4.get_vault_status(tok_totp)["unlocked_for_client"] is False
    assert "totp_password_mismatch" not in c4.get_vault_status(tok_totp)
    with pytest.raises(VaultLockedError, match="session_required"):
        c4.resync_totp(tok_totp, "MasterPass123!", "OldTotpPass99!")
    assert c4.get_vault_status(tok_a)["totp_password_mismatch"] is True
    assert c4.get_totp_status(tok_a)["totp_password_mismatch"] is True
    assert c4.get_totp_status(tok_a)["locked"] is True
    assert c4.resync_totp(tok_a, "MasterPass123!", "OldTotpPass99!") == {
        "resynced": True,
        "entry_count": 1,
    }
    assert c4.get_totp_status(tok_a)["locked"] is False
    assert c4.get_totp_status(None)["locked"] is True
    with pytest.raises(VaultConflictError) as ei:
        c4.resync_totp(tok_a, "MasterPass123!", "OldTotpPass99!")
    assert ei.value.code == "totp_already_synced"

    # State D rotation revokes ALL sessions
    c4.rotate_master_password(tok_a, "MasterPass123!", "RotatedPass456!")
    assert c4.get_vault_status(tok_a)["unlocked_for_client"] is False
    assert c4.get_totp_status(tok_totp)["unlocked_for_client"] is False
    assert c4.unlock("RotatedPass456!")["totp_password_mismatch"] is False


def test_shared_unlock_throttle_non_sleeping(tmp_path: Path):
    now = [100.0]
    throttle = _UnlockThrottle()
    coord, _sv, _tv = _make_pair(tmp_path, clock=lambda: now[0], throttle=throttle)
    coord.setup("RealPass123!")
    coord.lock_all()
    for _ in range(5):
        with pytest.raises(VaultPassphraseError):
            coord.unlock("WrongPass!!")
    t0 = time.monotonic()
    with pytest.raises(VaultThrottleError) as ei:
        coord.unlock_totp("WrongPass!!")
    assert ei.value.retry_after >= 1
    assert (time.monotonic() - t0) < 0.2  # Never sleeps!
    now[0] += 5.0
    assert coord.unlock("RealPass123!")["session_token"]


# ---------------------------------------------------------------------------
# 4. Sleep-Inclusive Clock, Polling Safety, 12h Cap & Windows 64-bit Ticks
# ---------------------------------------------------------------------------


def test_sleep_inclusive_clock_polling_and_12h_cap(tmp_path: Path, monkeypatch):
    fake_now = [1000.0]
    coord, _sv, _tv = _make_pair(tmp_path, clock=lambda: fake_now[0])
    tok = coord.setup("SleepPass123!")["session_token"]
    # Polling must NOT extend idle deadline
    fake_now[0] += 10 * 60
    assert coord.get_vault_status(tok)["unlocked_for_client"] is True
    assert coord.list_items(tok, poll=True) == []
    # Advance past 15-min idle timeout (simulating system sleep)
    fake_now[0] += 6 * 60
    assert coord.get_vault_status(tok)["unlocked_for_client"] is False

    # Re-unlock with auto_lock_minutes=0: 12h absolute cap STILL revokes!
    tok2 = coord.unlock("SleepPass123!")["session_token"]
    coord.set_auto_lock_minutes(tok2, 0)
    fake_now[0] += MAX_SESSION_TTL_SECONDS - 10
    assert coord.get_vault_status(tok2)["unlocked_for_client"] is True
    fake_now[0] += 15
    assert coord.get_vault_status(tok2)["unlocked_for_client"] is False

    # Windows GetTickCount64 unsigned 64-bit math across 2**31 and 2**32 ms
    assert _win_tick_to_seconds(2**31) == pytest.approx(2147483.648)
    assert _win_tick_to_seconds(2**32) == pytest.approx(4294967.296)
    assert _win_tick_to_seconds(2**32) > _win_tick_to_seconds(2**31)


def test_outer_header_auto_lock_tampering_ignored(tmp_path: Path):
    coord, sv, _tv = _make_pair(tmp_path)
    tok = coord.setup("TamperPass123!")["session_token"]
    coord.set_auto_lock_minutes(tok, 5)
    coord.lock_all()
    p = Path(coord.secrets_path)
    env = json.loads(p.read_text("utf-8"))
    env["auto_lock_minutes"] = 0  # Attacker edits unauthenticated outer header hint
    p.write_text(json.dumps(env), encoding="utf-8")
    res = coord.unlock("TamperPass123!")
    assert res["auto_lock_minutes"] == 5  # Authoritative encrypted setting wins!


# ---------------------------------------------------------------------------
# 5. Secrets CRUD, Trash Integrity, zxcvbn 72/73, Cache, Watchtower, Apple PMR
# ---------------------------------------------------------------------------


def test_secrets_crud_trash_parent_zxcvbn_and_cache(tmp_path: Path):
    coord, sv, _tv = _make_pair(tmp_path)
    tok = coord.setup("CrudPass123!")["session_token"]
    with coord.paired_gate():
        work = sv.create_vault_locked("Work")
        login = sv.create_item_locked(
            {
                "type": "login",
                "title": "GitHub",
                "vault_id": work["id"],
                "username": "me@example.com",
                "password": "password",
                "urls": ["https://github.com/login"],
                "tags": ["dev"],
            }
        )
        # Summary list MUST NOT leak plaintext password
        summaries = sv.list_items_locked()
        assert "password" not in summaries[0]
        # Score cache: unchanged poll performs ZERO rescores
        evals_before = sv._score_eval_count
        sv.list_items_locked()
        assert sv._score_eval_count == evals_before
        # Tag-only edit MUST invalidate cache and rescore
        sv.update_item_locked(login["id"], {"tags": ["dev", "github"]})
        assert sv._score_eval_count == evals_before + 1
        # Trash parent integrity (§10.5.1): cannot delete vault with trashed item
        t0 = 1_700_000_000.0
        sv.delete_item_locked(login["id"], now=t0)
        with pytest.raises(VaultConflictError) as ei:
            sv.delete_vault_locked(work["id"], now=t0 + 60)
        assert ei.value.code == "vault_not_empty"
        # Restore 1s before 30-day purge boundary succeeds; at 30d fails
        sv.restore_item_locked(login["id"], now=t0 + TRASH_RETENTION_SECONDS - 1)
        # Move & delete vault succeeds
        personal_id = next(v["id"] for v in sv.list_vaults_locked() if v["name"] == "Personal")
        sv.delete_vault_locked(work["id"], move_to_vault_id=personal_id)

        # 72-char scored vs 73-char not_scored preserved intact (§10.5.2)
        s72, sc72 = score_password("a" * 72)
        s73, sc73 = score_password("a" * 73)
        assert s72 == "scored" and sc72 is not None
        assert s73 == "not_scored" and sc73 is None
        long_item = sv.create_item_locked({"type": "login", "title": "Long", "password": "A" * 90})
        assert len(sv.get_item_locked(long_item["id"])["password"]) == 90

        # Watchtower flags weak + reused + expiring API key
        sv.create_item_locked({"type": "login", "title": "Dup1", "password": "password"})
        sv.create_item_locked(
            {
                "type": "api_key",
                "title": "OpenAI",
                "provider": "openai",
                "credentials": [{"label": "key", "env_var": "OPENAI_API_KEY", "value": "sk-123"}],
                "expires_at": time.time() + 3600,
            }
        )
        wt = sv.watchtower_summary_locked()
        assert wt["total_flagged"] >= 3
        assert len(wt["reused_passwords"]) >= 2
        assert len(wt["expiring_api_keys"]) == 1

    # Apple PMR exact-host + HTTPS-only + no embedded creds
    assert lookup_change_password_url("https://www.23andme.com/login").startswith("https://")
    assert lookup_change_password_url("https://evil.23andme.com.example.org/") is None
    gen = generate_password(mode="random", length=24)
    assert len(gen["password"]) == 24 and gen["strength_score"] is not None
    # Zero-plaintext invariant on secrets_vault.json
    Path(coord.secrets_path).write_text(
        json.dumps({"format": "ronc-secrets-vault", "version": 1, "encrypted": False}),
        encoding="utf-8",
    )
    assert coord.get_vault_status(tok)["corrupted"] is True


# ---------------------------------------------------------------------------
# 6. Unified Backup, §18.2 Overflow-Safe deleted_at, Pure max(), ID Remap, HOTP
# ---------------------------------------------------------------------------


def test_deleted_at_overflow_safe_validation():
    now = 1_700_000_000.0
    pos_huge = json.loads("1" + "0" * 309)
    neg_huge = json.loads("-" + "1" + "0" * 309)
    with pytest.raises(VaultValidationError) as ei:
        validate_deleted_at(pos_huge, now)
    assert ei.value.code == "invalid_future_deleted_at"
    with pytest.raises(VaultValidationError) as ei:
        validate_deleted_at(neg_huge, now)
    assert ei.value.code == "invalid_deleted_at"
    for bad in (True, False, float("nan"), float("inf"), float("-inf"), -1.5, "123"):
        with pytest.raises(VaultValidationError) as ei:
            validate_deleted_at(bad, now)
        assert ei.value.code == "invalid_deleted_at"
    with pytest.raises(VaultValidationError) as ei:
        validate_deleted_at(int(now) + 86400, now)
    assert ei.value.code == "invalid_future_deleted_at"
    assert validate_deleted_at(int(now) - 10, now) == float(int(now) - 10)
    assert validate_deleted_at(None, now) is None


def _wrap_backup(payload: dict, passphrase: str) -> bytes:
    pt = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    salt = os.urandom(16)
    key = derive_key(passphrase, salt)
    nonce, ct = encrypt_blob(pt, key, UNIFIED_BACKUP_AAD)
    env = {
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
    return json.dumps(env).encode("utf-8")


def test_unified_backup_preview_remap_trash_merge_and_hotp_conflict(tmp_path: Path):
    coord, sv, tv = _make_pair(tmp_path)
    tok = coord.setup("BackupPass123!")["session_token"]
    day71 = 1_700_000_000.0
    day100 = day71 + 29 * 86400
    day110 = day71 + 39 * 86400

    # Local HOTP entry counter=2 and trashed login at day71
    hotp_local = tv.add_entry(
        secret="JBSWY3DPEHPK3PXP", issuer="Corp", account="ops", otp_type="hotp", counter=2
    )
    login_local = coord.create_item(
        tok,
        {"type": "login", "title": "Mail", "username": "a@b.c", "password": "StrongPassword!9"},
    )
    with coord.paired_gate():
        sv.delete_item_locked(login_local["id"], now=day71)

    # 1. Duplicate source IDs rejected
    dup_bk = _wrap_backup(
        {
            "vaults": [{"id": "v1", "name": "Personal"}, {"id": "v1", "name": "Other"}],
            "items": [],
            "include_totp": False,
        },
        "ExportPass123!",
    )
    with pytest.raises(VaultValidationError) as ei:
        coord.import_unified_backup(tok, dup_bk, "ExportPass123!", now=day100)
    assert ei.value.code == "duplicate_source_id"

    # 2. Future deleted_at rejected (day110 on day100)
    fut_bk = _wrap_backup(
        {
            "vaults": [{"id": "v1", "name": "Personal"}],
            "items": [
                {
                    **login_local,
                    "deleted_at": day110,
                }
            ],
            "include_totp": False,
        },
        "ExportPass123!",
    )
    with pytest.raises(VaultValidationError) as ei:
        coord.import_unified_backup(tok, fut_bk, "ExportPass123!", now=day100)
    assert ei.value.code == "invalid_future_deleted_at"

    # 3. 29-day merge (day71 -> day100) + zero-write second restore + stale preview 409
    merge_bk = _wrap_backup(
        {
            "vaults": [{"id": "v1", "name": "Personal"}],
            "items": [{**login_local, "id": "inc-id", "vault_id": "v1", "deleted_at": day100}],
            "include_totp": False,
        },
        "ExportPass123!",
    )
    before_sha = sha256_file(coord.secrets_path)
    preview = coord.import_unified_backup(tok, merge_bk, "ExportPass123!", dry_run=True, now=day100)
    assert sha256_file(coord.secrets_path) == before_sha  # Dry-run writes zero bytes!
    assert len(preview["trash_deadline_updated"]) == 1
    committed = coord.import_unified_backup(
        tok,
        merge_bk,
        "ExportPass123!",
        dry_run=False,
        preview_token=preview["preview_token"],
        now=day100,
    )
    assert committed["wrote_disk"] is True
    after_sha = sha256_file(coord.secrets_path)
    # Second identical restore writes zero bytes!
    p2 = coord.import_unified_backup(
        tok, merge_bk, "ExportPass123!", dry_run=True, now=day100 + 86400
    )
    c2 = coord.import_unified_backup(
        tok,
        merge_bk,
        "ExportPass123!",
        dry_run=False,
        preview_token=p2["preview_token"],
        now=day100 + 86400,
    )
    assert c2["wrote_disk"] is False and sha256_file(coord.secrets_path) == after_sha

    # 4. Omitted TOTP never links to local ID; reports unresolved_totp_links
    omitted_bk = _wrap_backup(
        {
            "vaults": [{"id": "v1", "name": "Personal"}],
            "items": [
                {
                    "id": "ln2",
                    "type": "login",
                    "title": "Linked",
                    "vault_id": "v1",
                    "totp_entry_id": hotp_local.id,
                }
            ],
            "include_totp": False,
        },
        "ExportPass123!",
    )
    op = coord.import_unified_backup(tok, omitted_bk, "ExportPass123!", dry_run=True, now=day100)
    assert op["unresolved_totp_links"] == [{"item_title": "Linked", "reason": "totp_omitted"}]

    # 5. HOTP counter 2 vs 7 conflict policy (reject vs keep_both)
    hotp_bk = _wrap_backup(
        {
            "vaults": [],
            "items": [],
            "include_totp": True,
            "totp_entries": [{**hotp_local.to_dict(), "counter": 7}],
        },
        "ExportPass123!",
    )
    hp = coord.import_unified_backup(
        tok, hotp_bk, "ExportPass123!", dry_run=True, conflict_policy="reject", now=day100
    )
    assert len(hp["totp_conflicts"]) == 1
    with pytest.raises(VaultConflictError) as ei:
        coord.import_unified_backup(
            tok,
            hotp_bk,
            "ExportPass123!",
            dry_run=False,
            conflict_policy="reject",
            preview_token=hp["preview_token"],
            now=day100,
        )
    assert ei.value.code == "totp_metadata_conflict"
    hp2 = coord.import_unified_backup(
        tok, hotp_bk, "ExportPass123!", dry_run=True, conflict_policy="keep_both", now=day100
    )
    res_kb = coord.import_unified_backup(
        tok,
        hotp_bk,
        "ExportPass123!",
        dry_run=False,
        conflict_policy="keep_both",
        preview_token=hp2["preview_token"],
        now=day100,
    )
    assert res_kb["totp_imported"] == 1
    counters = sorted(e.counter for e in tv._entries.values())
    assert counters == [2, 7]

    # Pre-export 3-check limit gate (§14.5)
    with pytest.raises(VaultExportLimitError):
        check_backup_export_limits(
            b"x" * (TOTP_BACKUP_MAX_DECODED_BYTES + 1),
            1,
            {"k": "v"},
            max_decoded=TOTP_BACKUP_MAX_DECODED_BYTES,
            max_count=TOTP_BACKUP_MAX_ENTRIES,
            max_wire=TOTP_BACKUP_MAX_WIRE_BYTES,
        )


def test_importers_and_bounds():
    # 1Password CSV
    items, errs, _ = parse_import_source(
        "1password_csv",
        "title,username,password,url,notes\nGitHub,me,pw123,https://github.com,hi\n",
    )
    assert len(items) == 1 and not errs and items[0]["title"] == "GitHub"

    # Chrome CSV
    items, errs, _ = parse_import_source(
        "chrome_csv",
        "name,url,username,password,note\nSite,https://example.com,u,p,n\n",
    )
    assert len(items) == 1 and not errs and items[0]["username"] == "u"

    # Bitwarden JSON
    bw = json.dumps(
        {
            "items": [
                {"type": 1, "name": "BW Login", "login": {"username": "u", "password": "p"}},
                {"type": 2, "name": "BW Note", "notes": "secret note"},
            ]
        }
    )
    items, errs, _ = parse_import_source("bitwarden_json", bw)
    assert len(items) == 2 and not errs and {i["type"] for i in items} == {"login", "note"}

    # Literal .env parser: quotes, embedded newline, no $VAR expansion, duplicate key warning
    env_text = "# comment\nexport API_KEY='lit$HOME'\nCERT=\"line1\\nline2\"\nAPI_KEY=dup2\n"
    items, errs, warns = parse_import_source("env", env_text, title="Prod .env")
    assert not errs and len(items) == 1
    creds = items[0]["credentials"]
    assert creds[0]["value"] == "lit$HOME"
    assert creds[1]["value"] == "line1\nline2"
    assert len(creds) == 3 and any("duplicate_env_key" in w for w in warns)

    # Row cap check
    too_many = "name,url,username,password\n" + ("a,https://x,u,p\n" * (MAX_IMPORT_ROWS + 1))
    with pytest.raises(VaultValidationError) as ei:
        parse_import_source("chrome_csv", too_many)
    assert ei.value.code == "import_row_limit_exceeded"


def test_container_wires_shared_vault_pair():
    c = Container()
    assert c.vault_coordinator.totp_vault is c.totp_vault
    assert c.vault_coordinator.secrets_vault is c.secrets_vault
    assert c.totp_vault._coordinator is c.vault_coordinator


def test_gatekeeper_regression_fixes(tmp_path: Path):
    # P1-1: attached coordinator lock() is deadlock-free in both standalone & paired modes
    d1 = tmp_path / "p1_1"
    d1.mkdir()
    c1, _sv1, tv1 = _make_pair(d1)
    tv1.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Demo", account="u")
    tv1.set_master_password("Standalone1!")
    tv1.lock()  # standalone with attached coordinator
    assert tv1.status()["locked"] is True
    c1.setup("UnifiedPass1!", current_totp_password="Standalone1!")
    tv1.lock()  # paired with attached coordinator -> locks both
    assert c1.get_vault_status()["locked"] is True

    # P1-2: legacy writer cannot clobber a pending K2 journal (recovers cleanly instead)
    d2 = tmp_path / "p1_2"
    d2.mkdir()
    s2 = d2 / "secrets_vault.json"
    t2 = d2 / "totp_vault.json"
    m2 = d2 / PAIRED_MARKER_NAME
    j2 = d2 / TX_JOURNAL_NAME
    tv2 = TotpVaultService(str(t2))
    tv2.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Legacy", account="a")
    old_t_bytes = t2.read_bytes()
    with pytest.raises(RuntimeError):
        commit_tx_targets(
            op="k2_race",
            journal_path=j2,
            marker_path=m2,
            targets=[
                ("secrets", s2, b'{"format":"ronc-secrets-vault","version":1,"encrypted":true}'),
                ("totp", t2, old_t_bytes),
                ("paired_marker", m2, b'{"format":"ronc-vault-paired","version":1,"paired":true}'),
            ],
            fault_hook=lambda p: (
                (_ for _ in ()).throw(RuntimeError("stop")) if p == "after_journal" else None
            ),
        )
    assert j2.exists() and not s2.exists() and not m2.exists()
    # Legacy writer enters multi_store_lease, recovers K2 journal first, then sees paired state
    with pytest.raises(VaultPairingError):
        tv2.remove_master_password("anything")
    assert s2.exists() and m2.exists() and not j2.exists()

    # P1-3: import_items(skip_invalid=False) fails closed with valid preview_token
    d3 = tmp_path / "p1_3"
    d3.mkdir()
    c3, sv3, _tv3 = _make_pair(d3)
    tok3 = c3.setup("ImportPass1!")["session_token"]
    bad_csv = "name,url,username,password\nGood,https://a.test,u,p\n,,u2,p2\n"
    prev = c3.import_items(tok3, "chrome_csv", bad_csv, dry_run=True, skip_invalid=False)
    assert len(prev["errors"]) == 1
    with pytest.raises(VaultValidationError) as ei:
        c3.import_items(
            tok3,
            "chrome_csv",
            bad_csv,
            dry_run=False,
            skip_invalid=False,
            preview_token=prev["preview_token"],
        )
    assert ei.value.code == "import_has_invalid_rows"
    assert c3.list_items(tok3) == []

    # P2-1: keep_both second identical restore is idempotent (wrote_disk=False, zero conflicts)
    d4 = tmp_path / "p2_1"
    d4.mkdir()
    c4, _sv4, tv4 = _make_pair(d4)
    tok4 = c4.setup("KeepBothPass1!")["session_token"]
    base_entry = tv4.add_entry(
        secret="JBSWY3DPEHPK3PXP", issuer="Corp", account="ops", otp_type="hotp", counter=2
    )
    hotp_bk = _wrap_backup(
        {
            "vaults": [],
            "items": [],
            "include_totp": True,
            "totp_entries": [{**base_entry.to_dict(), "counter": 7}],
        },
        "ExportPass123!",
    )
    p1 = c4.import_unified_backup(
        tok4, hotp_bk, "ExportPass123!", dry_run=True, conflict_policy="keep_both"
    )
    r1 = c4.import_unified_backup(
        tok4,
        hotp_bk,
        "ExportPass123!",
        dry_run=False,
        conflict_policy="keep_both",
        preview_token=p1["preview_token"],
    )
    assert r1["totp_imported"] == 1
    # Re-importing the counter=7 backup must now match cleanly and skip!
    p2 = c4.import_unified_backup(
        tok4, hotp_bk, "ExportPass123!", dry_run=True, conflict_policy="reject"
    )
    assert p2["totp_conflicts"] == [] and p2["totp_to_import"] == 0 and p2["totp_skipped"] == 1
    r2 = c4.import_unified_backup(
        tok4,
        hotp_bk,
        "ExportPass123!",
        dry_run=False,
        conflict_policy="reject",
        preview_token=p2["preview_token"],
    )
    assert r2["wrote_disk"] is False

    # P2-3: set_auto_lock_minutes() lowers deadline for ALL active sessions, not only caller
    fake_now = [5000.0]
    d5 = tmp_path / "p2_3"
    d5.mkdir()
    c5, _sv5, _tv5 = _make_pair(d5, clock=lambda: fake_now[0])
    tok_a = c5.setup("TimerPass123!")["session_token"]
    tok_b = c5.unlock("TimerPass123!")["session_token"]
    c5.set_auto_lock_minutes(tok_a, 60)
    c5.set_auto_lock_minutes(tok_a, 5)
    fake_now[0] += 6 * 60
    assert c5.get_vault_status(tok_a)["unlocked_for_client"] is False
    assert c5.get_vault_status(tok_b)["unlocked_for_client"] is False

    # P3 quick fixes: unlock_totp rejects unpaired state; importers handle non-list fields/uris
    d6 = tmp_path / "p3"
    d6.mkdir()
    c6, _sv6, _tv6 = _make_pair(d6)
    with pytest.raises(VaultConflictError) as ei:
        c6.unlock_totp("anything")
    assert ei.value.code == "needs_setup"
    items, errs, _ = parse_import_source(
        "bitwarden_json",
        json.dumps({"items": [{"type": 1, "name": "Bad", "fields": "oops", "login": {}}]}),
    )
    assert not items and errs == [{"row_index": 1, "code": "invalid_fields"}]


# ---------------------------------------------------------------------------
# Codex Implementation Review R1 Regression Tests (#1, #2, #4, #5, #7–#9, #13–#15)
# ---------------------------------------------------------------------------


def test_codex_r1_1_plaintext_partner_write_rejected_before_load(tmp_path: Path):
    """#1 P0: replacing paired 2FA with plaintext rejects add_entry/import_text without writes."""
    coord, _sv, tv = _make_pair(tmp_path)
    coord.setup("MasterPass123!")
    tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="PairedSvc", account="u")

    # Replace encrypted totp_vault.json with a valid 1-row plaintext legacy file
    legacy_dir = tmp_path / "legacy_src"
    legacy_dir.mkdir()
    ltv = TotpVaultService(str(legacy_dir / "totp_vault.json"))
    ltv.add_entry(secret="MFRGGZDFMZTWQ2LK", issuer="PlainSvc", account="p")
    plain_bytes = (legacy_dir / "totp_vault.json").read_bytes()
    Path(tv.file_path).write_bytes(plain_bytes)

    assert coord.get_vault_status()["corrupted"] is True
    with pytest.raises(VaultCorruptionError):
        tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Blocked")
    with pytest.raises(VaultCorruptionError):
        tv.import_text("otpauth://totp/Blocked:a?secret=JBSWY3DPEHPK3PXP")
    assert Path(tv.file_path).read_bytes() == plain_bytes

    # Detached service pointing at the same paired directory also rejects plaintext write
    detached = TotpVaultService(str(tv.file_path))
    with pytest.raises(VaultCorruptionError):
        detached.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="DetachedBlocked")
    assert Path(tv.file_path).read_bytes() == plain_bytes

    # Standalone plaintext control still succeeds
    solo = TotpVaultService(str(tmp_path / "solo" / "totp_vault.json"))
    solo.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="SoloOK")
    assert len(solo.list_entries()) == 1


@pytest.mark.parametrize("kill_point", ["after_journal", "after_rename_1", "after_rename_2"])
def test_codex_r1_2_split_parent_restart_preserves_stage_and_unowned_tmp(
    tmp_path: Path, kill_point: str
):
    """#2 P0: split-parent K2/K3a/K3b recovers cleanly via Container & never sweeps unowned .tmp."""
    import src.core.config as cfg
    from src.core.container import Container

    sec_dir = tmp_path / "sec_dir"
    totp_dir = tmp_path / "totp_dir"
    sec_dir.mkdir()
    totp_dir.mkdir()
    unowned = totp_dir / ".tx-aaaaaaaaaaaaaaaa-other.tmp"
    unowned.write_bytes(b"KEEP-ME")

    script = """
import os, sys
from src.services.totp.vault import TotpVaultService
from src.services.vault.secrets_vault import SecretsVaultService
from src.services.vault.coordinator import VaultCoordinator

sv = SecretsVaultService(sys.argv[1])
tv = TotpVaultService(sys.argv[2], secrets_path=sys.argv[1])
coord = VaultCoordinator(sv, tv)
tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="SplitSvc", account="a")
kp = sys.argv[3]
def hook(p):
    if p == kp:
        os._exit(77)
coord._fault_hook = hook
coord.setup("SplitPass123!")
"""
    sec_p = sec_dir / "secrets_vault.json"
    totp_p = totp_dir / "totp_vault.json"
    proc = subprocess.run([sys.executable, "-c", script, str(sec_p), str(totp_p), kill_point])
    assert proc.returncode == 77

    # Restart via Container (wires TotpVaultService(auto_load=False) before load)
    orig_s, orig_t = cfg.SECRETS_VAULT_FILE, cfg.TOTP_VAULT_FILE
    cfg.SECRETS_VAULT_FILE, cfg.TOTP_VAULT_FILE = str(sec_p), str(totp_p)
    try:
        c = Container()
        st = c.vault_coordinator.get_vault_status()
        assert st["paired"] is True and st["corrupted"] is False
        assert c.vault_coordinator.unlock("SplitPass123!")["totp_password_mismatch"] is False
        assert len(c.totp_vault.list_entries()) == 1
        assert unowned.read_bytes() == b"KEEP-ME"
    finally:
        cfg.SECRETS_VAULT_FILE, cfg.TOTP_VAULT_FILE = orig_s, orig_t


def test_codex_r1_4_failed_second_lease_cleans_up_first_key(tmp_path: Path):
    """#4 P1: failed 2nd lease in multi_store_lease discards 1st key on same thread."""
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    holder_script = """
import sys, time
from src.services.browser.lease import store_lease
with store_lease(sys.argv[1]):
    print("LOCKED", flush=True)
    time.sleep(float(sys.argv[2]))
"""
    # Subprocess holds b -> our thread acquires a then fails on b
    p_b = subprocess.Popen(
        [sys.executable, "-c", holder_script, str(b), "2.0"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert p_b.stdout is not None and p_b.stdout.readline().strip() == "LOCKED"
        with pytest.raises(StoreLeaseTimeout), multi_store_lease([a, b], timeout=0.15):
            pass
    finally:
        p_b.terminate()
        p_b.wait(timeout=5)

    # Now subprocess holds a -> same thread MUST fail (must NOT think it still holds a!)
    p_a = subprocess.Popen(
        [sys.executable, "-c", holder_script, str(a), "2.0"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert p_a.stdout is not None and p_a.stdout.readline().strip() == "LOCKED"
        with pytest.raises(StoreLeaseTimeout), multi_store_lease([a, b], timeout=0.15):
            pass
    finally:
        p_a.terminate()
        p_a.wait(timeout=5)


def test_codex_r1_5_copied_journal_cannot_touch_original_store(tmp_path: Path):
    """#5 P1: opening a copied K3a directory refuses mismatch without changing either dir."""
    orig = tmp_path / "orig"
    copy = tmp_path / "copy"
    orig.mkdir()
    script = """
import os, sys
from pathlib import Path
from src.services.totp.vault import TotpVaultService
from src.services.vault.secrets_vault import SecretsVaultService
from src.services.vault.coordinator import VaultCoordinator
root = Path(sys.argv[1])
coord = VaultCoordinator(SecretsVaultService(str(root / "secrets_vault.json")), TotpVaultService(str(root / "totp_vault.json")))
coord._fault_hook = lambda p: os._exit(66) if p == "after_rename_1" else None
coord.setup("CopyPass123!")
"""
    proc = subprocess.run([sys.executable, "-c", script, str(orig)])
    assert proc.returncode == 66
    import shutil

    shutil.copytree(orig, copy)
    orig_snapshot = {p.name: p.read_bytes() for p in orig.iterdir()}
    copy_snapshot = {p.name: p.read_bytes() for p in copy.iterdir()}

    c_copy, _sv, _tv = _make_pair(copy)
    st = c_copy.get_vault_status()
    assert st["corrupted"] is True
    assert {p.name: p.read_bytes() for p in orig.iterdir()} == orig_snapshot
    assert {p.name: p.read_bytes() for p in copy.iterdir()} == copy_snapshot


def test_codex_r1_7_direct_flet_unlock_shares_throttle_and_ttl(tmp_path: Path):
    """#7 P1: direct totp_vault.unlock() enforces shared throttle, int return, and TTL."""
    now = [1000.0]
    throttle = _UnlockThrottle()
    coord, _sv, tv = _make_pair(tmp_path, clock=lambda: now[0], throttle=throttle)
    coord.setup("FletPass123!")
    tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="FletSvc")
    coord.lock_all()

    for _ in range(5):
        with pytest.raises(VaultPassphraseError):
            tv.unlock("wrong")
    with pytest.raises(VaultThrottleError):
        tv.unlock("wrong")

    now[0] += 60.0
    assert tv.unlock("FletPass123!") == 1
    assert tv.status()["locked"] is False
    # 12h + 1s expires direct Flet session too (both coordinator and direct service locked!)
    now[0] += 43_201.0
    assert coord.get_totp_status()["locked"] is True
    assert tv.status()["locked"] is True
    assert tv._master_key is None
    assert tv._entries == {}
    with pytest.raises(VaultLockedError):
        tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="AfterExpiry")


def test_codex_r1_8_removed_totp_session_does_not_revive_after_restore(tmp_path: Path):
    """#8 P1: old X-Totp-Session stays revoked after totp_vault.json is removed and restored."""
    coord, _sv, tv = _make_pair(tmp_path)
    coord.setup("RevivePass123!")
    tv_bytes = Path(tv.file_path).read_bytes()
    coord.unlock("RevivePass123!")
    tok_t = coord.unlock_totp("RevivePass123!")["totp_session_token"]

    Path(tv.file_path).unlink()
    # External removal revokes all pre-existing sessions (§20.1, R2 #3); fresh unlock recovers.
    assert coord.get_totp_status(None, totp_session_token=tok_t)["unlocked_for_client"] is False
    tok_v_fresh = coord.unlock("RevivePass123!")["session_token"]
    assert coord.get_vault_status(tok_v_fresh)["totp_missing"] is True
    Path(tv.file_path).write_bytes(tv_bytes)
    coord.unlock("RevivePass123!")
    assert coord.get_totp_status(None, totp_session_token=tok_t)["unlocked_for_client"] is False


def test_codex_r1_9_cold_2fa_unlock_uses_conservative_5m_idle(tmp_path: Path):
    """#9 P1: cold restart + 2FA-only unlock locks at +301s instead of assuming 15m."""
    now = [2000.0]
    coord, _sv, _tv = _make_pair(tmp_path, clock=lambda: now[0])
    tok = coord.setup("ColdPass123!")["session_token"]
    coord.set_auto_lock_minutes(tok, 5)
    coord.lock_all()

    coord2, _sv2, _tv2 = _make_pair(tmp_path, clock=lambda: now[0])
    tok_t = coord2.unlock_totp("ColdPass123!")["totp_session_token"]
    assert coord2.get_totp_status(None, totp_session_token=tok_t)["unlocked_for_client"] is True
    now[0] += 301.0
    assert coord2.get_totp_status(None, totp_session_token=tok_t)["unlocked_for_client"] is False


def test_codex_r1_13_totp_capacity_enforced_and_oversized_readable(tmp_path: Path):
    """#13 P1: paired add enforces 5,000-entry cap; existing oversized store stays readable/deletable."""
    from src.services.totp.vault import TotpEntry

    coord, _sv, tv = _make_pair(tmp_path)
    coord.setup("CapPass123!")
    now = time.time()
    with coord.paired_gate():
        tv._entries = {
            f"e{i}": TotpEntry(
                id=f"e{i}",
                issuer=f"I{i}",
                account=f"u{i}",
                secret="JBSWY3DPEHPK3PXP",
                created_at=now,
                updated_at=now,
            )
            for i in range(5000)
        }
        tv._save_locked(enforce_capacity=True)
    with pytest.raises(VaultValidationError) as ei:
        tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Over5001")
    assert ei.value.code == "totp_limit_exceeded"
    assert len(tv.list_entries()) == 5000
    assert tv.delete_entry("e0") is True
    assert len(tv.list_entries()) == 4999


def test_codex_r1_14_and_15_omitted_totp_idempotency_and_order_independent_trash(tmp_path: Path):
    """#14 P1 & #15 P1: include_totp=false restore is idempotent; trash max() is order-independent."""
    d14 = tmp_path / "r14"
    d14.mkdir()
    c14, sv14, tv14 = _make_pair(d14)
    tok = c14.setup("LinkPass123!")["session_token"]
    te = tv14.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="GitHub", account="a")
    it = c14.create_item(
        tok,
        {
            "type": "login",
            "title": "GH",
            "username": "a",
            "password": "StrongPassword!99",
            "totp_entry_id": te.id,
        },
    )
    bk_no_totp = c14.export_unified_backup(tok, "BkPass1234!", include_totp=False)
    c14.delete_item(tok, it["id"], permanent=True)

    p1 = c14.import_unified_backup(tok, bk_no_totp, "BkPass1234!", dry_run=True)
    r1 = c14.import_unified_backup(
        tok, bk_no_totp, "BkPass1234!", dry_run=False, preview_token=p1["preview_token"]
    )
    assert r1["items_imported"] == 1
    p2 = c14.import_unified_backup(tok, bk_no_totp, "BkPass1234!", dry_run=True)
    assert p2["items_to_import"] == 0 and p2["items_skipped"] == 1
    r2 = c14.import_unified_backup(
        tok, bk_no_totp, "BkPass1234!", dry_run=False, preview_token=p2["preview_token"]
    )
    assert r2["wrote_disk"] is False and len(c14.list_items(tok)) == 1

    # #15: [20d, 1d, 15d] trash merge converges to 1d on first restore
    from src.services.vault.crypto import UNIFIED_BACKUP_AAD, derive_key, encrypt_blob

    now = 100 * 86400.0
    vid = next(iter(sv14._vaults))
    payload = {
        "vaults": [{"id": vid, "name": "Personal", "icon": "shield", "created_at": now}],
        "items": [
            {
                "id": "t20",
                "type": "note",
                "title": "TrashNote",
                "vault_id": vid,
                "content": "same",
                "deleted_at": now - 20 * 86400,
            },
            {
                "id": "t1",
                "type": "note",
                "title": "TrashNote",
                "vault_id": vid,
                "content": "same",
                "deleted_at": now - 1 * 86400,
            },
            {
                "id": "t15",
                "type": "note",
                "title": "TrashNote",
                "vault_id": vid,
                "content": "same",
                "deleted_at": now - 15 * 86400,
            },
        ],
        "include_totp": False,
        "totp_entries": None,
    }
    salt = os.urandom(16)
    k = derive_key("BkPass1234!", salt)
    nonce, ct = encrypt_blob(json.dumps(payload).encode("utf-8"), k, UNIFIED_BACKUP_AAD)
    env = {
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
    tp1 = c14.import_unified_backup(tok, env, "BkPass1234!", dry_run=True, now=now)
    tr1 = c14.import_unified_backup(
        tok, env, "BkPass1234!", dry_run=False, preview_token=tp1["preview_token"], now=now
    )
    assert tr1["items_imported"] == 1
    with c14.paired_gate():
        stored = [i for i in sv14._items.values() if i.title == "TrashNote"]
        assert len(stored) == 1 and stored[0].deleted_at == now - 1 * 86400
    tp2 = c14.import_unified_backup(tok, env, "BkPass1234!", dry_run=True, now=now)
    tr2 = c14.import_unified_backup(
        tok, env, "BkPass1234!", dry_run=False, preview_token=tp2["preview_token"], now=now
    )
    assert tr2["wrote_disk"] is False


def test_codex_r2_3_expiry_and_external_edits_revoke_whole_pair(tmp_path: Path):
    """R2 #3 P1: first session expiry and external byte changes revoke the entire pair."""
    # Part A: idle expiry revokes both sessions (901s and 661s)
    now = [10_000.0]
    c1, _sv1, tv1 = _make_pair(tmp_path / "idle", clock=lambda: now[0])
    (tmp_path / "idle").mkdir(exist_ok=True)
    # Create pair inside idle subdir cleanly
    c1.setup("PairPass123!")
    t_a = c1.unlock("PairPass123!")["session_token"]
    now[0] += 240.0
    t_b = c1.unlock("PairPass123!")["session_token"]
    now[0] += 661.0  # t_a aged 901s (>15m), t_b aged 661s (<15m)
    with pytest.raises(VaultLockedError):
        c1.list_items(t_a)
    with pytest.raises(VaultLockedError):
        c1.list_items(t_b)
    assert tv1.status()["locked"] is True and tv1._master_key is None

    # Part B: 12h absolute TTL with auto_lock_minutes=0 revokes both sessions
    now2 = [20_000.0]
    d2 = tmp_path / "abs"
    d2.mkdir()
    c2, _sv2, tv2 = _make_pair(d2, clock=lambda: now2[0])
    t0 = c2.setup("PairPass123!")["session_token"]
    c2.set_auto_lock_minutes(t0, 0)
    a1 = c2.unlock("PairPass123!")["session_token"]
    now2[0] += 240.0
    a2 = c2.unlock("PairPass123!")["session_token"]
    now2[0] += 42_961.0  # a1 aged 43,201s, a2 aged 42,961s
    with pytest.raises(VaultLockedError):
        c2.list_items(a1)
    with pytest.raises(VaultLockedError):
        c2.list_items(a2)
    assert tv2.status()["locked"] is True

    # Part C: external note edit from second coordinator revokes both Vault and 2FA sessions
    d3 = tmp_path / "ext"
    d3.mkdir()
    c3a, _sv3a, tv3a = _make_pair(d3)
    tok_v = c3a.setup("PairPass123!")["session_token"]
    tok_t = c3a.unlock_totp("PairPass123!")["totp_session_token"]
    c3b, _sv3b, tv3b = _make_pair(d3)
    tok_b = c3b.unlock("PairPass123!")["session_token"]
    c3b.create_item(tok_b, {"type": "note", "title": "ExtNote", "content": "hi"})
    assert c3a.get_vault_status(tok_v)["unlocked_for_client"] is False
    assert c3a.get_totp_status(None, totp_session_token=tok_t)["unlocked_for_client"] is False
    assert tv3a.status()["locked"] is True

    # Part D: external 2FA edit revokes both Vault & 2FA sessions and locks direct tv
    tok_v2 = c3a.unlock("PairPass123!")["session_token"]
    tok_t2 = c3a.unlock_totp("PairPass123!")["totp_session_token"]
    c3b.unlock("PairPass123!")
    tv3b.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Ext2FA")
    assert c3a.get_vault_status(tok_v2)["unlocked_for_client"] is False
    assert c3a.get_totp_status(None, totp_session_token=tok_t2)["unlocked_for_client"] is False
    assert tv3a.status()["locked"] is True and tv3a._master_key is None


def test_codex_r2_4_warm_process_invalidates_idle_policy_on_lock(tmp_path: Path):
    """R2 #4 P1: warm process discards cached idle policy on lock and uses 5m fallback on 2FA-only unlock."""
    now = [5000.0]
    c_a, _sv_a, tv_a = _make_pair(tmp_path, clock=lambda: now[0])
    tok_a = c_a.setup("WarmPass123!")["session_token"]
    c_a.set_auto_lock_minutes(tok_a, 15)
    c_a.lock_all()

    c_b, _sv_b, _tv_b = _make_pair(tmp_path, clock=lambda: now[0])
    tok_b = c_b.unlock("WarmPass123!")["session_token"]
    c_b.set_auto_lock_minutes(tok_b, 5)
    c_b.lock_all()

    tok_t = c_a.unlock_totp("WarmPass123!")["totp_session_token"]
    assert c_a.get_totp_status(None, totp_session_token=tok_t)["unlocked_for_client"] is True
    now[0] += 301.0
    assert c_a.get_totp_status(None, totp_session_token=tok_t)["unlocked_for_client"] is False
    assert tv_a.status()["locked"] is True and tv_a._master_key is None


def test_codex_r2_5_legacy_one_path_writer_detects_configured_split_pair(
    tmp_path: Path, monkeypatch
):
    """R2 #5 P1: TotpVaultService(cfg.TOTP_VAULT_FILE) honors split configured SECRETS_VAULT_FILE."""
    from src.core import config as cfg

    sec_dir = tmp_path / "sec"
    totp_dir = tmp_path / "totp"
    sec_dir.mkdir()
    totp_dir.mkdir()
    sf = sec_dir / "secrets_vault.json"
    tf = totp_dir / "totp_vault.json"
    monkeypatch.setattr(cfg, "SECRETS_VAULT_FILE", str(sf))
    monkeypatch.setattr(cfg, "TOTP_VAULT_FILE", str(tf))

    sv = SecretsVaultService(str(sf))
    tv = TotpVaultService(str(tf), secrets_path=str(sf))
    coord = VaultCoordinator(sv, tv)
    coord.setup("SplitPass123!")

    # Replace paired 2FA file with valid 1-row plaintext legacy store
    plain_tmp = tmp_path / "plain" / "totp_vault.json"
    plain_tv = TotpVaultService(str(plain_tmp))
    plain_tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Victim")
    plain_bytes = plain_tmp.read_bytes()
    tf.write_bytes(plain_bytes)

    assert coord.get_vault_status()["corrupted"] is True
    legacy = TotpVaultService(str(tf))
    with pytest.raises(VaultCorruptionError):
        legacy.add_entry(secret="NB2HI4DTHIXS6Y3P", issuer="ShouldFail")
    assert tf.read_bytes() == plain_bytes

    # Unrelated standalone store in a different path still works normally
    other = tmp_path / "other.json"
    other_tv = TotpVaultService(str(other))
    assert other_tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Standalone").issuer == "Standalone"


def test_codex_r2_8_unchanged_self_restore_preserves_duplicate_trash_ages(tmp_path: Path):
    """R2 #8 P2: self-restore prefers exact ID / latest deleted_at, never extending [20, 1] -> [1, 1]."""
    now = 200 * 86400.0
    for order in ("old_first", "new_first"):
        d = tmp_path / order
        d.mkdir()
        coord, sv, _tv = _make_pair(d)
        tok = coord.setup("SelfPass123!")["session_token"]
        with coord.paired_gate():
            vid = next(iter(sv._vaults))
            t_old = now - 20 * 86400.0
            t_new = now - 1 * 86400.0
            i1 = sv.create_item_locked(
                {"type": "note", "title": "DupTrash", "vault_id": vid, "content": "same"},
                now=now - 30 * 86400.0,
            )["id"]
            i2 = sv.create_item_locked(
                {"type": "note", "title": "DupTrash", "vault_id": vid, "content": "same"},
                now=now - 30 * 86400.0,
            )["id"]
            if order == "old_first":
                sv.delete_item_locked(i1, now=t_old)
                sv.delete_item_locked(i2, now=t_new)
            else:
                sv.delete_item_locked(i1, now=t_new)
                sv.delete_item_locked(i2, now=t_old)
            before_ages = sorted(
                round((now - it.deleted_at) / 86400.0)
                for it in sv._items.values()
                if it.deleted_at is not None
            )
            assert before_ages == [1, 20]

        bk = coord.export_unified_backup(tok, "BkPass1234!", include_totp=False)
        prev = coord.import_unified_backup(tok, bk, "BkPass1234!", dry_run=True, now=now)
        assert prev["trash_deadline_updated"] == []
        res = coord.import_unified_backup(
            tok, bk, "BkPass1234!", dry_run=False, preview_token=prev["preview_token"], now=now
        )
        assert res["wrote_disk"] is False
        with coord.paired_gate():
            after_ages = sorted(
                round((now - it.deleted_at) / 86400.0)
                for it in sv._items.values()
                if it.deleted_at is not None
            )
            assert after_ages == [1, 20]


def test_codex_r2_9_encrypted_totp_save_serializes_entries_once(tmp_path: Path, monkeypatch):
    """R2 #9 P3: encrypted save with enforce_capacity=True reuses checked bytes (1 entries encode)."""
    import src.services.totp.vault as tv_mod

    tv = TotpVaultService(str(tmp_path / "totp.json"))
    tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Once")
    tv.set_master_password("StrongPass123!")

    real_dumps = tv_mod.json.dumps
    entry_encodes = [0]

    def counting_dumps(obj, *args, **kwargs):
        if isinstance(obj, dict) and list(obj.keys()) == ["entries"]:
            entry_encodes[0] += 1
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(tv_mod.json, "dumps", counting_dumps)
    with tv._lock:
        tv._save_locked(enforce_capacity=True)
    assert entry_encodes[0] == 1

    entry_encodes[0] = 0
    with tv._lock:
        tv._save_locked(enforce_capacity=False)
    assert entry_encodes[0] == 1


# ---------------------------------------------------------------------------
# Codex Implementation Review R3 Regression Tests (#2, #7, #8)
# ---------------------------------------------------------------------------


def test_codex_r3_2_warm_2fa_session_revoked_when_secrets_dir_removed(tmp_path: Path):
    """R3 #2 P1: warm 2FA-only session must be revoked when split Secrets dir + marker vanish."""
    import shutil

    sec_dir = tmp_path / "sec"
    totp_dir = tmp_path / "totp"
    sec_dir.mkdir()
    totp_dir.mkdir()
    sv = SecretsVaultService(str(sec_dir / "secrets_vault.json"))
    tv = TotpVaultService(str(totp_dir / "totp_vault.json"), secrets_path=str(sv.file_path))
    coord = VaultCoordinator(sv, tv)
    coord.setup("SplitWarmPass!1")
    tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="WarmEntry")
    coord.lock_all()

    tok_t = coord.unlock_totp("SplitWarmPass!1")["totp_session_token"]
    assert coord.get_totp_status(None, totp_session_token=tok_t)["unlocked_for_client"] is True

    # Move Secrets dir (including marker) offline
    shutil.move(str(sec_dir), str(tmp_path / "sec_offline"))
    st_t = coord.get_totp_status(None, totp_session_token=tok_t)
    assert st_t["paired"] is False and st_t["locked"] is True
    assert tv.status()["locked"] is True
    assert tv._master_key is None and tv._entries == {}
    assert coord._totp_sessions == {}
    assert coord._vault_sessions == {}


def test_codex_r3_7_and_8_stable_timestamp_width_and_single_commit_encode(
    tmp_path: Path, monkeypatch
):
    """R3 #7 P2 & #8 P3: stable-width batch timestamps prevent drift; commit encodes payload once."""
    import src.services.vault.coordinator as c_mod
    import src.services.vault.secrets_vault as sv_mod

    coord, sv, _tv = _make_pair(tmp_path)
    tok = coord.setup("SizePass123!")["session_token"]

    # Measure exact serialized size at whole-second timestamp for 1 CSV row
    monkeypatch.setattr(c_mod.time, "time", lambda: 1_800_000_000.125)
    csv_text = "name,url,username,password,note\nPad,https://p.test,u,pw,hello\n"
    with coord.paired_gate():
        cand_v, cand_i, _ = sv.prepare_items_batch_locked(
            [
                {
                    "type": "login",
                    "title": "Pad",
                    "urls": ["https://p.test"],
                    "username": "u",
                    "password": "pw",
                    "notes": "hello",
                }
            ],
            default_vault_if_empty=True,
            now=1_800_000_000.125,
            item_ts=float(int(1_800_000_000.125)),
            check_size=False,
        )
        exact_cap = len(sv._serialize_payload_bytes(cand_v, cand_i, sv._auto_lock_minutes))
    monkeypatch.setattr(sv_mod, "MAX_SECRETS_JSON_BYTES", exact_cap)

    pv = coord.import_items(tok, "chrome_csv", csv_text, dry_run=True)
    assert pv["to_import"] == 1

    # Advance to a much longer fractional representation and count payload JSON encodes on commit
    monkeypatch.setattr(c_mod.time, "time", lambda: 1_800_000_000.2484567)
    real_dumps = sv_mod.json.dumps
    payload_encodes = [0]

    def counting_dumps(obj, *args, **kwargs):
        if isinstance(obj, dict) and set(obj.keys()) == {"vaults", "items", "settings"}:
            payload_encodes[0] += 1
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(sv_mod.json, "dumps", counting_dumps)
    res = coord.import_items(
        tok, "chrome_csv", csv_text, dry_run=False, preview_token=pv["preview_token"]
    )
    assert res["imported"] == 1
    assert payload_encodes[0] == 1


# ---------------------------------------------------------------------------
# Gói B: X25519 Recovery Key, Emergency Kit, Safe Archive Reset
# ---------------------------------------------------------------------------


def test_recovery_key_crypto_roundtrip_and_tamper_guards():
    import base64
    import os

    from src.services.vault.crypto import (
        SECRETS_VAULT_AAD,
        VaultCorruptionError,
        VaultPassphraseError,
        VaultValidationError,
        generate_recovery_key,
        normalize_recovery_key,
        seal_vault_key_for_recovery,
        unseal_vault_key_with_recovery,
        validate_recovery_block,
    )

    rk, pub = generate_recovery_key()
    assert rk.startswith("RONC-")
    parts = rk.split("-")
    assert len(parts) == 9 and all(len(p) == 4 for p in parts[1:])

    # Accepts lowercase, spaces, missing RONC prefix
    seed1, priv1, pub1 = normalize_recovery_key(rk)
    seed2, priv2, pub2 = normalize_recovery_key(rk.lower().replace("-", " "))
    seed3, priv3, pub3 = normalize_recovery_key(rk.removeprefix("RONC-"))
    assert seed1 == seed2 == seed3 and priv1 == priv2 == priv3 and pub1 == pub2 == pub3 == pub

    # Single-char typo rejected by 16-bit checksum
    bad_char = "A" if rk[-1] != "A" else "B"
    with pytest.raises(VaultValidationError) as exc_info:
        normalize_recovery_key(rk[:-1] + bad_char)
    assert exc_info.value.code == "invalid_recovery_key"
    assert exc_info.value.field == "recovery_key"

    # Seal & unseal round-trip
    vault_key = os.urandom(32)
    block = seal_vault_key_for_recovery(vault_key, pub, aad=SECRETS_VAULT_AAD)
    assert validate_recovery_block(block) == block
    unsealed_key, unsealed_pub = unseal_vault_key_with_recovery(block, rk, aad=SECRETS_VAULT_AAD)
    assert unsealed_key == vault_key and unsealed_pub == pub

    # Wrong recovery key raises VaultPassphraseError
    other_rk, _other_pub = generate_recovery_key()
    with pytest.raises(VaultPassphraseError):
        unseal_vault_key_with_recovery(block, other_rk, aad=SECRETS_VAULT_AAD)

    # Tampering any field fails closed with VaultCorruptionError
    for field in ("pub", "eph_pub", "nonce", "wrapped_key", "mac"):
        tampered = dict(block)
        raw = bytearray(base64.b64decode(tampered[field]))
        raw[0] ^= 0xFF
        tampered[field] = base64.b64encode(bytes(raw)).decode("ascii")
        with pytest.raises((VaultCorruptionError, VaultPassphraseError)):
            unseal_vault_key_with_recovery(tampered, rk, aad=SECRETS_VAULT_AAD)

    bad_scheme = dict(block, scheme="unknown")
    with pytest.raises(VaultCorruptionError):
        validate_recovery_block(bad_scheme)


def test_recovery_key_lifecycle_legacy_upgrade_and_reset_archive(tmp_path: Path):
    import json

    from src.services.vault.crypto import (
        DEFAULT_SCRYPT_N,
        DEFAULT_SCRYPT_P,
        DEFAULT_SCRYPT_R,
        VaultCorruptionError,
        VaultPassphraseError,
        VaultValidationError,
        derive_key,
        generate_recovery_key,
    )

    coord, sv, tv = _make_pair(tmp_path)
    setup_res = coord.setup("InitPass!123")
    tok = setup_res["session_token"]
    rk = setup_res["recovery_key"]
    assert setup_res["has_recovery_key"] is True
    assert coord.get_vault_status(tok)["has_recovery_key"] is True

    # Add login + 2FA entry and verify normal writes keep recovery header intact
    tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="GitHub", account="dev@example.test")
    entry_id = next(iter(tv._entries))
    item = coord.create_item(
        tok,
        {
            "type": "login",
            "title": "GitHub",
            "username": "dev@example.test",
            "password": "StrongPassword!42",
            "totp_entry_id": entry_id,
        },
    )
    assert "recovery" in json.loads(Path(sv.file_path).read_text("utf-8"))
    assert "recovery" in json.loads(Path(tv.file_path).read_text("utf-8"))

    # Rotate Master Password preserves existing Recovery Key validity
    coord.rotate_master_password(tok, "InitPass!123", "RotatedPass!456")
    assert coord.get_vault_status(tok)["locked"] is True

    # Recover with Recovery Key resets Master Password, preserves 100% items + 2FA
    rec_res = coord.recover_with_recovery_key(rk, "RecoveredPass!789")
    assert rec_res == {"recovered": True, "totp_recovered": True}
    with pytest.raises(VaultPassphraseError):
        coord.unlock("RotatedPass!456")
    tok2 = coord.unlock("RecoveredPass!789")["session_token"]
    detail = coord.get_item(tok2, item["id"])
    assert detail is not None and detail["password"] == "StrongPassword!42"
    assert detail["linked_totp"] is not None and detail["linked_totp_locked"] is False

    # Rotating Recovery Key invalidates old Recovery Key & keeps caller session alive
    tok_other = coord.unlock("RecoveredPass!789")["session_token"]
    rot_rec = coord.generate_recovery_key_for_vault(tok2, "RecoveredPass!789")
    rk2 = rot_rec["recovery_key"]
    assert rk2 != rk
    assert coord.get_vault_status(tok2)["locked"] is False
    assert coord.get_vault_status(tok_other)["locked"] is True
    with pytest.raises(VaultPassphraseError):
        coord.recover_with_recovery_key(rk, "ShouldFail!123")

    # Tampering recovery.pub on disk fails closed when unlocking with Master Password
    sv_doc = json.loads(Path(sv.file_path).read_text("utf-8"))
    _fake_rk, fake_pub = generate_recovery_key()
    import base64

    sv_doc["recovery"]["pub"] = base64.b64encode(fake_pub).decode("ascii")
    Path(sv.file_path).write_text(json.dumps(sv_doc), encoding="utf-8")
    coord.lock_all()
    with pytest.raises(VaultConflictError) as exc_info:
        coord.unlock("RecoveredPass!789")
    assert exc_info.value.code == "vault_corrupted"

    # Safe Archive Reset works even from corrupted_or_unreadable state and preserves files
    with pytest.raises(VaultValidationError):
        coord.reset_archive("NOPE")
    sentinel_profile = tmp_path / "profiles.json"
    sentinel_profile.write_text('{"p1": {}}', encoding="utf-8")
    rst = coord.reset_archive("RESET")
    assert rst["reset"] is True and rst["archive_name"].startswith("vault-archived-")
    archive_dir = tmp_path / rst["archive_name"]
    assert archive_dir.is_dir()
    assert (archive_dir / Path(sv.file_path).name).is_file()
    assert (archive_dir / Path(tv.file_path).name).is_file()
    assert sentinel_profile.read_text("utf-8") == '{"p1": {}}'
    st_after = coord.get_vault_status(None)
    assert st_after["needs_setup"] is True and st_after["corrupted"] is False

    # Legacy v1 vault without `recovery` block still unlocks cleanly and upgrades in place
    coord2, sv2, tv2 = _make_pair(tmp_path / "legacy")
    s_salt = b"S" * 16
    t_salt = b"T" * 16
    s_kdf = (
        base64.b64encode(s_salt).decode("ascii"),
        DEFAULT_SCRYPT_N,
        DEFAULT_SCRYPT_R,
        DEFAULT_SCRYPT_P,
    )
    t_kdf = (
        base64.b64encode(t_salt).decode("ascii"),
        DEFAULT_SCRYPT_N,
        DEFAULT_SCRYPT_R,
        DEFAULT_SCRYPT_P,
    )
    s_bytes = sv2._build_encrypted_bytes(
        {}, {}, derive_key("LegacyPass!1", s_salt), s_kdf, auto_lock_minutes=15
    )
    t_bytes = tv2._build_encrypted_bytes({}, derive_key("LegacyPass!1", t_salt), t_kdf)
    Path(sv2.file_path).parent.mkdir(parents=True, exist_ok=True)
    Path(sv2.file_path).write_bytes(s_bytes)
    Path(tv2.file_path).write_bytes(t_bytes)
    tok_leg = coord2.unlock("LegacyPass!1")["session_token"]
    assert coord2.get_vault_status(tok_leg)["has_recovery_key"] is False
    up = coord2.generate_recovery_key_for_vault(tok_leg, "LegacyPass!1")
    assert coord2.get_vault_status(tok_leg)["has_recovery_key"] is True
    assert coord2.recover_with_recovery_key(up["recovery_key"], "UpgradedPass!9")["recovered"]
    assert not isinstance(up["recovery_key"], VaultCorruptionError)


def test_reset_archive_phase1_failure_preserves_pair_and_phase2_resumes_same_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import errno
    import os

    from src.services.vault import coordinator as coord_mod

    coord, sv, tv = _make_pair(tmp_path / "reset_atomic")
    coord.setup("MasterPass!42")
    s_path = Path(sv.file_path)
    t_path = Path(tv.file_path)
    s_before = s_path.read_bytes()
    t_before = t_path.read_bytes()

    real_copy = coord_mod._copy_file_private_verified
    copy_calls = {"n": 0}

    def _fail_second_copy(src: Path, dst: Path) -> str:
        copy_calls["n"] += 1
        if copy_calls["n"] == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copy(src, dst)

    monkeypatch.setattr(coord_mod, "_copy_file_private_verified", _fail_second_copy)
    with pytest.raises(OSError, match="No space left"):
        coord.reset_archive("RESET")

    # Original pair stays 100% intact and no partial archive dir lingers.
    assert s_path.read_bytes() == s_before
    assert t_path.read_bytes() == t_before
    assert list((tmp_path / "reset_atomic").glob("vault-archived-*")) == []
    assert not ((tmp_path / "reset_atomic") / coord_mod.RESET_PENDING_NAME).exists()

    # Phase 2 failure after unlinking secrets -> restart coordinator -> resume SAME archive.
    monkeypatch.setattr(coord_mod, "_copy_file_private_verified", real_copy)
    real_rename = os.rename

    def _fail_before_totp_claim(path, dst):
        if Path(path) == t_path and not s_path.exists():
            raise OSError(errno.EIO, "Simulated interruption before totp claim")
        real_rename(path, dst)

    monkeypatch.setattr(os, "rename", _fail_before_totp_claim)
    with pytest.raises(OSError, match="Simulated interruption"):
        coord.reset_archive("RESET")
    monkeypatch.setattr(os, "rename", real_rename)

    archives_mid = list((tmp_path / "reset_atomic").glob("vault-archived-*"))
    assert len(archives_mid) == 1
    assert ((tmp_path / "reset_atomic") / coord_mod.RESET_PENDING_NAME).is_file()

    # Brand-new coordinator instance resumes the exact same archive folder.
    coord_restart, sv_r, tv_r = _make_pair(tmp_path / "reset_atomic")
    res = coord_restart.reset_archive("RESET")
    assert res["reset"] is True
    assert res["archive_name"] == archives_mid[0].name
    archives_end = list((tmp_path / "reset_atomic").glob("vault-archived-*"))
    assert len(archives_end) == 1
    assert (archives_end[0] / Path(sv_r.file_path).name).read_bytes() == s_before
    assert (archives_end[0] / Path(tv_r.file_path).name).read_bytes() == t_before
    assert not s_path.exists() and not t_path.exists()
    assert not ((tmp_path / "reset_atomic") / coord_mod.RESET_PENDING_NAME).exists()
    assert coord_restart.get_vault_status(None)["needs_setup"] is True

    # Stale pending manifest next to a newly initialized vault must NOT skip archiving the new vault.
    coord_restart.setup("FreshVault!77")
    new_s_bytes = s_path.read_bytes()
    stale_pending = (tmp_path / "reset_atomic") / coord_mod.RESET_PENDING_NAME
    stale_pending.write_text(
        json.dumps(
            {
                "format": coord_mod.RESET_PENDING_FORMAT,
                "version": coord_mod.FORMAT_VERSION,
                "archive_name": archives_end[0].name,
                "entries": [
                    {
                        "role": "secrets",
                        "src": str(s_path),
                        "dst_name": s_path.name,
                        "is_symlink": False,
                        "sha256": coord_mod.sha256_bytes(s_before),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    rst_fresh = coord_restart.reset_archive("RESET")
    assert rst_fresh["archive_name"] != archives_end[0].name
    assert not stale_pending.exists()
    assert (
        tmp_path / "reset_atomic" / rst_fresh["archive_name"] / s_path.name
    ).read_bytes() == new_s_bytes


@pytest.mark.skipif(__import__("os").name == "nt", reason="POSIX mode bits")
def test_reset_archive_enforces_private_permissions_on_posix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import os
    import stat

    # 1. Under normal 0o022 umask, archive dir is 0700 and archived files are 0600.
    d1 = tmp_path / "posix_ok"
    coord1, sv1, tv1 = _make_pair(d1)
    coord1.setup("MasterPass!42")
    old_umask = os.umask(0o022)
    try:
        res = coord1.reset_archive("RESET")
    finally:
        os.umask(old_umask)
    arch = d1 / res["archive_name"]
    assert stat.S_IMODE(os.lstat(arch).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(arch / Path(sv1.file_path).name).st_mode) == 0o600
    assert stat.S_IMODE(os.lstat(arch / Path(tv1.file_path).name).st_mode) == 0o600

    # 2. Injected chmod failure on archive dir fails closed without removing originals.
    d2 = tmp_path / "posix_fail"
    coord2, sv2, tv2 = _make_pair(d2)
    coord2.setup("MasterPass!42")
    real_chmod = os.chmod

    def _fail_arch_chmod(path, mode, *args, **kwargs):
        if "vault-archived-" in str(path):
            raise PermissionError("chmod denied")
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", _fail_arch_chmod)
    with pytest.raises(PermissionError, match="chmod denied"):
        coord2.reset_archive("RESET")
    monkeypatch.setattr(os, "chmod", real_chmod)
    assert Path(sv2.file_path).is_file() and Path(tv2.file_path).is_file()
    assert list(d2.glob("vault-archived-*")) == []

    # 3. Injected fchmod failure on archive file copy fails closed without removing originals.
    real_fchmod = os.fchmod

    def _fail_fchmod(fd, mode):
        raise PermissionError("fchmod denied")

    monkeypatch.setattr(os, "fchmod", _fail_fchmod)
    with pytest.raises(PermissionError, match="fchmod denied"):
        coord2.reset_archive("RESET")
    monkeypatch.setattr(os, "fchmod", real_fchmod)
    assert Path(sv2.file_path).is_file() and Path(tv2.file_path).is_file()
    assert list(d2.glob("vault-archived-*")) == []


def test_reset_archive_rejects_linked_journal_without_read_and_ignores_unverified_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import builtins
    import io
    import os

    from src.services.vault import coordinator as coord_mod

    # 1. Symlinked journal: never read by paired_gate or reset_archive, yet link is archived.
    d1 = tmp_path / "sym_journal"
    coord1, sv1, tv1 = _make_pair(d1)
    coord1.setup("MasterPass!42")
    target = tmp_path / "outside_target.json"
    target.write_text('{"secret":"do-not-read"}', encoding="utf-8")
    jpath = Path(coord1.journal_path)
    os.symlink(target, jpath)
    expected_link = os.readlink(jpath)

    reads = {"n": 0}
    real_open = os.open
    real_builtin_open = builtins.open
    real_io_open = io.open

    def _is_watched(path) -> bool:
        try:
            return Path(path) in (jpath, target)
        except TypeError:
            return False

    def _count_os_open(path, flags, *args, **kwargs):
        if _is_watched(path):
            reads["n"] += 1
        return real_open(path, flags, *args, **kwargs)

    def _count_py_open(path, *args, **kwargs):
        if _is_watched(path):
            reads["n"] += 1
        return real_builtin_open(path, *args, **kwargs)

    def _count_io_open(path, *args, **kwargs):
        if _is_watched(path):
            reads["n"] += 1
        return real_io_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", _count_os_open)
    monkeypatch.setattr(builtins, "open", _count_py_open)
    monkeypatch.setattr(io, "open", _count_io_open)
    rst1 = coord1.reset_archive("RESET")
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(builtins, "open", real_builtin_open)
    monkeypatch.setattr(io, "open", real_io_open)
    assert reads["n"] == 0
    arch1 = d1 / rst1["archive_name"]
    assert os.path.islink(arch1 / jpath.name)
    archived_link = os.readlink(arch1 / jpath.name)
    assert archived_link == expected_link
    assert Path(archived_link.removeprefix("\\\\?\\")) == target
    assert target.is_file()

    # 2. Malformed journal leaves matching .tx-*.tmp sentinel untouched while archiving journal.
    d2 = tmp_path / "bad_journal"
    coord2, _sv2, _tv2 = _make_pair(d2)
    coord2.setup("MasterPass!42")
    txid = "0123456789abcdef"
    sentinel_stage = d2 / f".tx-{txid}-secrets.tmp"
    sentinel_stage.write_bytes(b"unverified sentinel")
    jpath2 = Path(coord2.journal_path)
    jpath2.write_text(
        json.dumps(
            {
                "txid": txid,
                "targets": [{"role": "secrets", "stage_path": str(sentinel_stage)}],
            }
        ),
        encoding="utf-8",
    )
    rst2 = coord2.reset_archive("RESET")
    arch2 = d2 / rst2["archive_name"]
    assert (arch2 / jpath2.name).is_file()
    assert sentinel_stage.read_bytes() == b"unverified sentinel"
    assert not (arch2 / sentinel_stage.name).exists()

    # 3. Valid journal with digest-matching stage archives it; mismatched stage is left alone.
    d3 = tmp_path / "valid_journal_stage"
    coord3, sv3, tv3 = _make_pair(d3)
    coord3.setup("MasterPass!42")
    s_bytes = Path(sv3.file_path).read_bytes()
    t_bytes = Path(tv3.file_path).read_bytes()
    s_sha = coord_mod.sha256_bytes(s_bytes)
    t_sha = coord_mod.sha256_bytes(t_bytes)
    txid3 = "abcdef0123456789"
    s_stage = d3 / f".tx-{txid3}-secrets.tmp"
    t_stage = d3 / f".tx-{txid3}-totp.tmp"
    s_stage.write_bytes(s_bytes)
    t_stage.write_bytes(b"wrong digest bytes")
    m_sha = coord_mod.sha256_bytes(Path(coord3.marker_path).read_bytes())
    jpath3 = Path(coord3.journal_path)
    jpath3.write_text(
        json.dumps(
            {
                "format": coord_mod.TX_JOURNAL_FORMAT,
                "version": coord_mod.FORMAT_VERSION,
                "txid": txid3,
                "expected_invariant_marker_sha256": m_sha,
                "targets": [
                    {
                        "role": "secrets",
                        "path": str(sv3.file_path),
                        "stage_path": str(s_stage),
                        "old_state": "present",
                        "old_sha256": s_sha,
                        "new_sha256": s_sha,
                    },
                    {
                        "role": "totp",
                        "path": str(tv3.file_path),
                        "stage_path": str(t_stage),
                        "old_state": "present",
                        "old_sha256": t_sha,
                        "new_sha256": coord_mod.sha256_bytes(b"expected other bytes"),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    rst3 = coord3.reset_archive("RESET")
    arch3 = d3 / rst3["archive_name"]
    assert (arch3 / jpath3.name).is_file()
    assert t_stage.read_bytes() == b"wrong digest bytes"
    assert not (arch3 / t_stage.name).exists()


def test_journal_stage_io_error_preserves_transaction(tmp_path, monkeypatch):
    from src.services.vault import coordinator as c

    s, t = tmp_path / "secrets_vault.json", tmp_path / "totp_vault.json"
    j, m = tmp_path / TX_JOURNAL_NAME, tmp_path / PAIRED_MARKER_NAME
    m.write_bytes(b'{"format":"ronc-vault-paired","version":1,"paired":true}')

    def interrupt(point):
        if point == "after_journal":
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        commit_tx_targets(
            op="test",
            journal_path=j,
            marker_path=m,
            targets=[("secrets", s, b"new-s"), ("totp", t, b"new-t")],
            invariant_marker_sha256=sha256_file(m),
            fault_hook=interrupt,
        )
    paths = dict(journal_path=j, secrets_path=s, totp_path=t, marker_path=m)
    stages = list(tmp_path.glob(".tx-*.tmp"))
    assert len(stages) == 2
    before = {path: path.read_bytes() for path in [j, *stages]}
    read = c._read_regular_nofollow

    def fail_stage(path):
        if path in stages:
            raise OSError("temporary read error")
        return read(path)

    with monkeypatch.context() as mp:
        mp.setattr(c, "_read_regular_nofollow", fail_stage)
        with pytest.raises(OSError, match="temporary read"):
            recover_pending_tx_on_disk(**paths)
    assert all(path.read_bytes() == data for path, data in before.items())
    assert recover_pending_tx_on_disk(**paths) == "committed"
    assert (s.read_bytes(), t.read_bytes()) == (b"new-s", b"new-t")


@pytest.mark.parametrize("role", ["secrets", "totp"])
@pytest.mark.parametrize("boundary", ["publish", "rename"])
def test_reset_archive_preserves_replacement(tmp_path, monkeypatch, role, boundary):
    from src.services.vault import coordinator as c

    coord, sv, tv = _make_pair(tmp_path)
    tok = coord.setup("InitialPass!42")["session_token"]
    s, t = Path(sv.file_path), Path(tv.file_path)
    target = s if role == "secrets" else t
    old = target.read_bytes()
    if role == "secrets":
        coord.create_item(tok, {"type": "login", "title": "new login", "password": "example"})
    else:
        tv.add_entry(secret="JBSWY3DPEHPK3PXP", issuer="Test", account="example")
    latest = (s.read_bytes(), t.read_bytes())
    replacement = tmp_path / "restored"
    target.replace(replacement)
    target.write_bytes(old)
    publish = c.atomic_write_bytes

    def replace_on_publish(path, *args, **kwargs):
        publish(path, *args, **kwargs)
        if Path(path).name == c.RESET_PENDING_NAME:
            replacement.replace(target)

    rename = os.rename

    def replace_at_claim(path, dst):
        if path == target:
            replacement.replace(target)
        rename(path, dst)

    if boundary == "publish":
        monkeypatch.setattr(c, "atomic_write_bytes", replace_on_publish)
    else:
        monkeypatch.setattr(os, "rename", replace_at_claim)
    with pytest.raises(VaultConflictError):
        coord.reset_archive("RESET")
    if boundary == "publish":
        assert (s.read_bytes(), t.read_bytes()) == latest
    else:
        (slot,) = tmp_path.glob(f".ronc-vault-archived-*-{role}/original")
        assert slot.read_bytes() == latest[0 if role == "secrets" else 1]
        restarted, _, _ = _make_pair(tmp_path)
        with pytest.raises(VaultConflictError):
            restarted.reset_archive("RESET")
        assert slot.is_file()
    assert (tmp_path / c.RESET_PENDING_NAME).exists()


def test_reset_archive_resume_after_claim(tmp_path, monkeypatch):
    from src.services.vault import coordinator as c

    coord, sv, tv = _make_pair(tmp_path)
    coord.setup("InitialPass!42")
    s, t = Path(sv.file_path), Path(tv.file_path)
    before = s.read_bytes(), t.read_bytes()
    rename = os.rename

    def stop_after_claim(path, dst):
        rename(path, dst)
        if path == s:
            raise OSError("interrupted claim")

    with monkeypatch.context() as mp:
        mp.setattr(os, "rename", stop_after_claim)
        with pytest.raises(OSError, match="interrupted claim"):
            coord.reset_archive("RESET")
    assert not s.exists() and t.exists()
    (archive,) = tmp_path.glob("vault-archived-*")
    restarted, _, _ = _make_pair(tmp_path)
    assert restarted.reset_archive("RESET")["archive_name"] == archive.name
    assert ((archive / s.name).read_bytes(), (archive / t.name).read_bytes()) == before
    assert not list(tmp_path.glob(".ronc-vault-archived-*"))
    assert not (tmp_path / c.RESET_PENDING_NAME).exists()


def test_reset_archive_includes_paired_marker_stage_after_partial_setup(tmp_path):
    coord, sv, tv = _make_pair(tmp_path)
    marker = Path(coord.marker_path)

    def interrupt(point):
        if point == "after_rename_1":
            raise RuntimeError("interrupted setup")

    with pytest.raises(RuntimeError, match="interrupted setup"):
        commit_tx_targets(
            op="setup",
            journal_path=coord.journal_path,
            marker_path=marker,
            targets=[
                ("secrets", Path(sv.file_path), b"s"),
                ("totp", Path(tv.file_path), b"t"),
                ("paired_marker", marker, b"marker"),
            ],
            invariant_marker_sha256=None,
            fault_hook=interrupt,
        )
    (stage,) = tmp_path.glob(".tx-*-paired_marker.tmp")
    (bad,) = tmp_path.glob(".tx-*-totp.tmp")
    bad.write_bytes(b"changed")
    archive = tmp_path / coord.reset_archive("RESET")["archive_name"]
    assert (archive / stage.name).read_bytes() == b"marker"
    assert not stage.exists() and bad.read_bytes() == b"changed"


def test_reset_archive_after_marker_claim_and_new_setup(tmp_path, monkeypatch):
    coord, sv, tv = _make_pair(tmp_path)
    coord.setup("InitialPass!42")
    rename = os.rename

    def stop_after_marker(path, dst):
        rename(path, dst)
        if path == Path(coord.marker_path):
            raise OSError("marker claimed")

    with monkeypatch.context() as mp:
        mp.setattr(os, "rename", stop_after_marker)
        with pytest.raises(OSError, match="marker claimed"):
            coord.reset_archive("RESET")
    (previous,) = tmp_path.glob("vault-archived-*")
    restarted, _, _ = _make_pair(tmp_path)
    assert restarted.get_vault_status(None)["setup_state"] == "fresh"
    restarted.setup("NewMaster!42")
    s, t = Path(sv.file_path), Path(tv.file_path)
    before = s.read_bytes(), t.read_bytes()
    archive = tmp_path / restarted.reset_archive("RESET")["archive_name"]
    assert archive != previous and previous.is_dir()
    assert ((archive / s.name).read_bytes(), (archive / t.name).read_bytes()) == before
    assert not list(tmp_path.glob(".ronc-vault-archived-*"))


def test_reset_archive_stale_pending_works_when_old_archive_removed_and_cleans_failed_phase1(
    tmp_path, monkeypatch
):
    import shutil

    from src.services.vault import coordinator as coord_mod

    def _crash_after_marker(base_dir: Path) -> tuple[VaultCoordinator, Path, Path, Path]:
        coord, sv, tv = _make_pair(base_dir)
        coord.setup("InitialPass!42")
        real_rename = os.rename

        def _stop_after_marker(src, dst):
            real_rename(src, dst)
            if Path(src) == Path(coord.marker_path):
                raise OSError("crash after marker claim")

        with monkeypatch.context() as mp:
            mp.setattr(os, "rename", _stop_after_marker)
            with pytest.raises(OSError, match="crash after marker claim"):
                coord.reset_archive("RESET")
        (old_arch,) = list(base_dir.glob("vault-archived-*"))
        restarted, _, _ = _make_pair(base_dir)
        assert restarted.get_vault_status(None)["setup_state"] == "fresh"
        restarted.setup("NewMaster!42")
        return restarted, old_arch, Path(sv.file_path), Path(tv.file_path)

    # Probe 1a: removing old archive folder after new setup must not block next reset.
    dir_a = tmp_path / "case_a"
    dir_a.mkdir()
    coord_a, old_arch_a, s_a, t_a = _crash_after_marker(dir_a)
    expected_a = (s_a.read_bytes(), t_a.read_bytes())
    shutil.rmtree(old_arch_a)
    res_a = coord_a.reset_archive("RESET")
    new_arch_a = dir_a / res_a["archive_name"]
    assert new_arch_a != old_arch_a and new_arch_a.is_dir()
    assert (
        (new_arch_a / s_a.name).read_bytes(),
        (new_arch_a / t_a.name).read_bytes(),
    ) == expected_a
    assert not (dir_a / coord_mod.RESET_PENDING_NAME).exists()
    assert not list(dir_a.glob(".ronc-vault-archived-*"))

    # Probe 1b: failing Phase 1 after stale pending record must clean partial new archive.
    dir_b = tmp_path / "case_b"
    dir_b.mkdir()
    coord_b, old_arch_b, s_b, t_b = _crash_after_marker(dir_b)
    expected_b = (s_b.read_bytes(), t_b.read_bytes())
    real_copy = coord_mod._copy_file_private_verified
    calls = {"n": 0}

    def _fail_second_copy(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("ENOSPC")
        return real_copy(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(coord_mod, "_copy_file_private_verified", _fail_second_copy)
        with pytest.raises(OSError, match="ENOSPC"):
            coord_b.reset_archive("RESET")
    assert [p.name for p in dir_b.glob("vault-archived-*")] == [old_arch_b.name]
    assert not (dir_b / coord_mod.RESET_PENDING_NAME).exists()
    assert (s_b.read_bytes(), t_b.read_bytes()) == expected_b
    res_b = coord_b.reset_archive("RESET")
    new_arch_b = dir_b / res_b["archive_name"]
    assert new_arch_b != old_arch_b and new_arch_b.is_dir()
    assert (
        (new_arch_b / s_b.name).read_bytes(),
        (new_arch_b / t_b.name).read_bytes(),
    ) == expected_b


def test_reset_archive_windows_rename_retry_and_eopnotsupp_link_fallback(tmp_path, monkeypatch):
    import errno

    from src.services.vault import coordinator as coord_mod

    # Subtest A: Windows transient PermissionError (AV/indexer sharing violation) retries cleanly.
    # Call _rename_claim_file directly under os.name="nt" (patch os.name globally breaks pathlib.Path on POSIX).
    win_dir = tmp_path / "win_retry"
    win_dir.mkdir()
    src_w = win_dir / "secrets_vault.json"
    dst_w = win_dir / "slot_original"
    src_w.write_bytes(b"win-claim-data")
    real_rename = os.rename
    attempts = {"count": 0}

    def _flaky_win_rename(src, dst):
        attempts["count"] += 1
        if attempts["count"] <= 2:
            raise PermissionError(errno.EACCES, "sharing violation")
        return real_rename(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "name", "nt")
        mp.setattr(coord_mod.time, "sleep", lambda _s: None)
        mp.setattr(os, "rename", _flaky_win_rename)
        coord_mod._rename_claim_file(src_w, dst_w)
    assert attempts["count"] == 3
    assert not src_w.exists() and dst_w.read_bytes() == b"win-claim-data"

    # Verify reset_archive routes claim moves through _rename_claim_file.
    coord_w, sv_w, tv_w = _make_pair(win_dir)
    coord_w.setup("InitialPass!42")
    expected_w = (Path(sv_w.file_path).read_bytes(), Path(tv_w.file_path).read_bytes())
    routed_claims: list[Path] = []
    real_claim = coord_mod._rename_claim_file

    def _spy_claim(src, dst, attempts=10):
        routed_claims.append(Path(src))
        return real_claim(src, dst, attempts=attempts)

    with monkeypatch.context() as mp:
        mp.setattr(coord_mod, "_rename_claim_file", _spy_claim)
        res_w = coord_w.reset_archive("RESET")
    assert Path(sv_w.file_path) in routed_claims
    assert Path(tv_w.file_path) in routed_claims
    arch_w = win_dir / res_w["archive_name"]
    assert (arch_w / "secrets_vault.json").read_bytes() == expected_w[0]
    assert (arch_w / "totp_vault.json").read_bytes() == expected_w[1]

    # Subtest B: SMB/CIFS hard-link EOPNOTSUPP during conflict restore preserves slot & pending manifest.
    smb_dir = tmp_path / "smb_eopnotsupp"
    smb_dir.mkdir()
    coord_s, sv_s, tv_s = _make_pair(smb_dir)
    tok = coord_s.setup("InitialPass!42")["session_token"]
    s_path = Path(sv_s.file_path)
    old_bytes = s_path.read_bytes()
    coord_s.create_item(tok, {"type": "login", "title": "newer login", "password": "example"})
    latest_bytes = s_path.read_bytes()
    replacement = smb_dir / "restored"
    s_path.replace(replacement)
    s_path.write_bytes(old_bytes)

    def _replace_at_claim(src, dst):
        if Path(src) == s_path:
            replacement.replace(s_path)
        return real_rename(src, dst)

    def _fail_link(_src, _dst, **_kwargs):
        raise OSError(errno.EOPNOTSUPP, "hard links unsupported")

    with monkeypatch.context() as mp:
        mp.setattr(os, "rename", _replace_at_claim)
        mp.setattr(os, "link", _fail_link)
        with pytest.raises(VaultConflictError):
            coord_s.reset_archive("RESET")
    (slot,) = smb_dir.glob(".ronc-vault-archived-*-secrets/original")
    assert slot.read_bytes() == latest_bytes
    assert (smb_dir / coord_mod.RESET_PENDING_NAME).exists()


@pytest.mark.parametrize("role", ["secrets", "totp"])
@pytest.mark.parametrize("timing", ["retry", "after_move", "after_last_move"])
def test_reset_rechecks_archive_before_disposal(tmp_path, monkeypatch, role, timing):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from src.services.vault import coordinator as c

    vc, sv, tv = _make_pair(tmp_path)
    vc.setup("InitialPass!42")
    target = Path(sv.file_path if role == "secrets" else tv.file_path)
    original = target.read_bytes()
    claim = c._rename_claim_file

    def interrupt(src, dst):
        trigger = Path(vc.marker_path) if timing == "after_last_move" else target
        if src != trigger:
            return claim(src, dst)
        copy = next(tmp_path.glob("vault-archived-*")) / target.name
        if timing == "retry":
            # Simulate one Windows sharing violation without changing pathlib globally.
            move = Mock(side_effect=[PermissionError(), None])

            def retry(a, b):
                move(a, b)
                os.rename(a, b)

            with monkeypatch.context() as mp:
                mp.setattr(c, "os", SimpleNamespace(name="nt", rename=retry))
                mp.setattr(c, "time", SimpleNamespace(sleep=lambda _: copy.write_bytes(b"")))
                claim(src, dst)
            assert move.call_count == 2
        else:
            claim(src, dst)
            copy.write_bytes(b"")

    with monkeypatch.context() as mp:
        mp.setattr(c, "_rename_claim_file", interrupt)
        with pytest.raises(VaultConflictError):
            vc.reset_archive("RESET")
    (archive,) = tmp_path.glob("vault-archived-*")
    (slot,) = tmp_path.glob(f".ronc-vault-archived-*-{role}/original")
    assert slot.read_bytes() == original
    assert (tmp_path / c.RESET_PENDING_NAME).exists()
    (archive / target.name).write_bytes(original)
    restarted, _, _ = _make_pair(tmp_path)
    assert restarted.reset_archive("RESET")["archive_name"] == archive.name
    assert not slot.exists() and not (tmp_path / c.RESET_PENDING_NAME).exists()


@pytest.mark.parametrize("legacy_setup", [False, True])
@pytest.mark.parametrize("corrupt", [False, True])
def test_reset_markerless_last_claim(tmp_path, monkeypatch, legacy_setup, corrupt):
    from src.services.vault import coordinator as c

    vc, sv, tv = _make_pair(tmp_path)
    vc.setup("InitialPass!42")
    s, t = Path(sv.file_path), Path(tv.file_path)
    t.unlink()
    Path(vc.marker_path).unlink()
    if corrupt:
        s.write_bytes(b"{")
    original = s.read_bytes()
    claim = c._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after last claim")

    with monkeypatch.context() as mp:
        mp.setattr(c, "_rename_claim_file", interrupt)
        with pytest.raises(OSError, match="stop after last claim"):
            vc.reset_archive("RESET")
    pending = tmp_path / c.RESET_PENDING_NAME
    (archive,) = tmp_path.glob("vault-archived-*")
    (slot,) = tmp_path.glob(".ronc-vault-archived-*-secrets/original")
    restarted, _, _ = _make_pair(tmp_path)
    assert restarted.get_vault_status(None)["setup_state"] == "fresh"
    if legacy_setup:
        # A previous version already initialized a replacement beside the pending reset.
        other, _, _ = _make_pair(tmp_path / "new")
        other.setup("NewMaster!42")
        for dst in (s, t, Path(vc.marker_path)):
            (tmp_path / "new" / dst.name).replace(dst)
        before = s.read_bytes(), t.read_bytes()
    else:
        assert not s.exists()
    (archive / s.name).write_bytes(b"damaged")
    with pytest.raises(VaultConflictError):
        if legacy_setup:
            restarted.reset_archive("RESET")
        else:
            restarted.setup("NewMaster!42")
    assert slot.read_bytes() == original and pending.exists()
    (archive / s.name).write_bytes(original)
    if not legacy_setup:
        restarted.setup("NewMaster!42")
        assert not pending.exists() and not slot.exists()
        before = s.read_bytes(), t.read_bytes()
    new = tmp_path / restarted.reset_archive("RESET")["archive_name"]
    assert new != archive and (archive / s.name).read_bytes() == original
    assert ((new / s.name).read_bytes(), (new / t.name).read_bytes()) == before
    assert not pending.exists() and not slot.exists()


@pytest.mark.parametrize("markerless", [False, True])
@pytest.mark.parametrize("action", ["add_entry", "set_master_password", "import_backup"])
def test_standalone_totp_write_finishes_or_blocks_pending_reset_after_last_claim(
    tmp_path, monkeypatch, markerless, action
):
    from src.services.vault import coordinator as c

    vc, sv, tv = _make_pair(tmp_path)
    vc.setup("InitialPass!42")
    s, t, m = Path(sv.file_path), Path(tv.file_path), Path(vc.marker_path)
    backup = None
    if action == "import_backup":
        donor_dir = tmp_path / "donor"
        donor_dir.mkdir()
        donor_tv = TotpVaultService(str(donor_dir / "totp_vault.json"))
        donor_tv.add_entry(issuer="BackupCo", account="b@example.com", secret="JBSWY3DPEHPK3PXP")
        backup = donor_tv.export_encrypted_backup("BackupPass!123")
    if markerless:
        t.unlink()
        m.unlink()
        last_src = s
    else:
        last_src = m
    saved_s = s.read_bytes()
    claim = c._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        if src == last_src:
            raise OSError("stop after last claim")

    with monkeypatch.context() as mp:
        mp.setattr(c, "_rename_claim_file", interrupt)
        with pytest.raises(OSError, match="stop after last claim"):
            vc.reset_archive("RESET")

    pending = tmp_path / c.RESET_PENDING_NAME
    (archive,) = tmp_path.glob("vault-archived-*")
    (slot,) = tmp_path.glob(".ronc-vault-archived-*-secrets/original")
    assert pending.exists() and not t.exists() and not s.exists() and not m.exists()

    def _run_action(svc: TotpVaultService) -> None:
        if action == "add_entry":
            svc.add_entry(issuer="Acme", account="u@example.com", secret="JBSWY3DPEHPK3PXP")
        elif action == "set_master_password":
            svc.set_master_password("StandalonePw!99")
        else:
            svc.import_encrypted_backup(backup, "BackupPass!123")

    restarted, _, restarted_tv = _make_pair(tmp_path)
    (archive / s.name).write_bytes(b"damaged")
    with pytest.raises(VaultConflictError) as exc_info:
        _run_action(restarted_tv)
    assert exc_info.value.code == "reset_unverified"
    assert not t.exists() and pending.exists() and slot.read_bytes() == saved_s

    (archive / s.name).write_bytes(saved_s)
    _run_action(restarted_tv)
    assert not pending.exists() and not slot.exists() and t.exists()
    assert restarted.get_vault_status(None)["needs_setup"] is True
    if action == "set_master_password":
        restarted.setup("FinalMaster!42", current_totp_password="StandalonePw!99")
    else:
        assert len(restarted_tv.list_entries()) == 1
        restarted.setup("FinalMaster!42")
    new_arch = tmp_path / restarted.reset_archive("RESET")["archive_name"]
    assert new_arch != archive and (new_arch / s.name).is_file() and (new_arch / t.name).is_file()


def test_coordinatorless_totp_blocks_incomplete_markerless_reset(tmp_path, monkeypatch):
    from src.services.vault import coordinator as c

    vc, sv, tv = _make_pair(tmp_path)
    vc.setup("InitialPass!42")
    Path(sv.file_path).write_bytes(b"{")
    t = Path(tv.file_path)
    orig_t = t.read_bytes()
    Path(vc.marker_path).unlink()
    claim = c._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after moving secrets")

    with monkeypatch.context() as mp:
        mp.setattr(c, "_rename_claim_file", interrupt)
        with pytest.raises(OSError, match="stop after moving secrets"):
            vc.reset_archive("RESET")

    standalone = TotpVaultService(str(t))
    standalone.reload()
    assert standalone.status()["corrupted"] is True
    assert "Vault reset is incomplete" in (standalone.status()["error"] or "")
    with pytest.raises(VaultCorruptionError, match="Vault reset is incomplete"):
        standalone.add_entry(issuer="Acme", account="u@example.com", secret="JBSWY3DPEHPK3PXP")
    assert t.read_bytes() == orig_t
    res = vc.reset_archive("RESET")
    assert res["reset"] is True and not t.exists()
    standalone.reload()
    assert not standalone.status().get("corrupted")


def test_coordinatorless_totp_reload_flags_pending_reset_with_paired_artifacts(tmp_path):
    from src.services.vault import coordinator as c

    vc, sv, tv = _make_pair(tmp_path)
    vc.setup("InitialPass!42")
    pending = tmp_path / c.RESET_PENDING_NAME
    pending.write_text("{}", encoding="utf-8")
    standalone = TotpVaultService(str(tv.file_path))
    standalone.reload()
    st = standalone.status()
    assert st.get("corrupted") is True
    assert "Vault reset is incomplete" in (st.get("error") or "")
    with pytest.raises(VaultCorruptionError, match="Vault reset is incomplete"):
        standalone.add_entry(issuer="Acme", account="u@example.com", secret="JBSWY3DPEHPK3PXP")
    pending.unlink()
    standalone.reload()
    assert not standalone.status().get("corrupted")
    assert Path(sv.file_path).exists()


@pytest.mark.parametrize("fixture_kind", ["corrupt_secrets", "invalid_marker"])
def test_warm_empty_2fa_unlocked_after_corrupt_last_claim(tmp_path, monkeypatch, fixture_kind):
    from src.services.vault import coordinator as c

    d = tmp_path / "main"
    d.mkdir()
    vc, sv, tv = _make_pair(d)
    target = Path(sv.file_path) if fixture_kind == "corrupt_secrets" else Path(vc.marker_path)
    target.write_bytes(b"{" if fixture_kind == "corrupt_secrets" else b"{}")
    assert vc.get_vault_status(None)["corrupted"] is True
    assert vc.get_totp_status(None)["corrupted"] is True

    claim = c._rename_claim_file

    def interrupt(src, dst):
        claim(src, dst)
        raise OSError("stop after last claim")

    with monkeypatch.context() as mp:
        mp.setattr(c, "_rename_claim_file", interrupt)
        with pytest.raises(OSError, match="stop after last claim"):
            vc.reset_archive("RESET")

    pending = d / c.RESET_PENDING_NAME
    (archive,) = d.glob("vault-archived-*")
    assert pending.exists() and not target.exists() and not Path(tv.file_path).exists()

    assert vc.get_vault_status(None)["needs_setup"] is True
    assert vc.get_vault_status(None)["setup_state"] == "fresh"
    for _ in range(2):
        st = vc.get_totp_status(None)
        assert st["paired"] is False and st["encrypted"] is False
        assert st["locked"] is False and not st.get("corrupted")
    with vc.authorized_totp_op(None, None) as paired:
        assert paired is False
        assert tv.list_entries() == []

    cold_vc, _, cold_tv = _make_pair(d)
    cold_st = cold_vc.get_totp_status(None)
    assert cold_st["paired"] is False and cold_st["encrypted"] is False
    assert cold_st["locked"] is False and cold_tv.list_entries() == []

    saved_bytes = (archive / target.name).read_bytes()
    (archive / target.name).write_bytes(b"damaged")
    with pytest.raises(VaultConflictError) as exc_info:
        tv.add_entry(issuer="Acme", account="u@example.com", secret="JBSWY3DPEHPK3PXP")
    assert exc_info.value.code == "reset_unverified"
    assert not Path(tv.file_path).exists() and pending.exists()

    (archive / target.name).write_bytes(saved_bytes)
    tv.add_entry(issuer="Acme", account="u@example.com", secret="JBSWY3DPEHPK3PXP")
    assert not pending.exists() and len(tv.list_entries()) == 1
    assert not list(d.glob(".ronc-vault-archived-*"))

    # Public pending partner control: standalone access must stay locked/corrupted.
    pub = tmp_path / "public_partner"
    pub.mkdir()
    pub_vc, pub_sv, pub_tv = _make_pair(pub)
    pub_tv.add_entry(issuer="Keep", account="k@example.com", secret="JBSWY3DPEHPK3PXP")
    Path(pub_sv.file_path).write_bytes(b"{")
    with monkeypatch.context() as mp:
        mp.setattr(c, "_rename_claim_file", interrupt)
        with pytest.raises(OSError, match="stop after last claim"):
            pub_vc.reset_archive("RESET")
    pub_st = pub_vc.get_totp_status(None)
    assert pub_st["paired"] is True and pub_st["locked"] is True and pub_st["corrupted"] is True
    with pytest.raises(VaultLockedError), pub_vc.authorized_totp_op(None, None):
        pass


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink regression")
@pytest.mark.parametrize("sibling", ["secrets", "marker"])
def test_coordinatorless_totp_blocks_dangling_paired_siblings(tmp_path, sibling):
    missing = tmp_path / "missing-target"

    def _link_name() -> str:
        return "secrets_vault.json" if sibling == "secrets" else PAIRED_MARKER_NAME

    # Case 1: add_entry blocked by dangling sibling, then works & reopens cleanly after removal.
    d_add = tmp_path / "add_dir"
    d_add.mkdir()
    totp_add = d_add / "totp_vault.json"
    link_add = d_add / _link_name()
    os.symlink(missing, link_add)
    svc = TotpVaultService(str(totp_add))
    assert svc._paired_artifacts_exist() is True
    with pytest.raises(VaultPairingError):
        svc.add_entry(issuer="Acme", account="u@example.com", secret="JBSWY3DPEHPK3PXP")
    assert not totp_add.exists()
    with pytest.raises(VaultPairingError):
        svc.set_master_password("StandalonePw!99")
    assert not totp_add.exists()
    link_add.unlink()
    svc.add_entry(issuer="Acme", account="u@example.com", secret="JBSWY3DPEHPK3PXP")
    reopened = TotpVaultService(str(totp_add))
    assert not reopened.status().get("corrupted")
    assert len(reopened.list_entries()) == 1

    # Case 2: set_master_password blocked by dangling sibling, then works & unlocks after removal.
    d_pw = tmp_path / "pw_dir"
    d_pw.mkdir()
    totp_pw = d_pw / "totp_vault.json"
    link_pw = d_pw / _link_name()
    os.symlink(missing, link_pw)
    svc_pw = TotpVaultService(str(totp_pw))
    with pytest.raises(VaultPairingError):
        svc_pw.set_master_password("StandalonePw!99")
    assert not totp_pw.exists()
    link_pw.unlink()
    svc_pw.set_master_password("StandalonePw!99")
    reopened_pw = TotpVaultService(str(totp_pw))
    assert not reopened_pw.status().get("corrupted")
    assert reopened_pw.unlock("StandalonePw!99") == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink regression")
@pytest.mark.parametrize("role", ["secrets", "totp", "marker"])
def test_coordinator_rejects_dangling_vault_links_and_preserves_marker(tmp_path, role):
    missing = tmp_path / "missing-target"

    # Case 1: empty dir + single dangling link blocks status & setup without replacing link.
    d = tmp_path / f"empty_{role}"
    d.mkdir()
    names = {
        "secrets": "secrets_vault.json",
        "totp": "totp_vault.json",
        "marker": PAIRED_MARKER_NAME,
    }
    link = d / names[role]
    os.symlink(missing, link)
    vc = VaultCoordinator(
        SecretsVaultService(str(d / "secrets_vault.json")),
        TotpVaultService(str(d / "totp_vault.json")),
    )
    st = vc.get_vault_status(None)
    assert st["corrupted"] is True and st["locked"] is True
    with pytest.raises(VaultConflictError) as exc:
        vc.setup("StrongPass!123")
    assert exc.value.code == "vault_corrupted"
    assert link.is_symlink() and os.readlink(link) == str(missing)
    for other_name in names.values():
        if other_name != names[role]:
            assert not os.path.lexists(d / other_name)

    # Deliberately removing the dangling link lets setup proceed normally.
    link.unlink()
    res = vc.setup("StrongPass!123")
    assert res["paired"] is True
    assert vc.get_vault_status(res["session_token"])["unlocked_for_client"] is True

    # Case 2 (marker only): valid encrypted pair + dangling marker link preserves link on status read.
    if role == "marker":
        p = tmp_path / "pair_dangling_marker"
        p.mkdir()
        pvc, _psv, _ptv = _make_pair(p)
        pvc.setup("StrongPass!123")
        mpath = Path(pvc.marker_path)
        mpath.unlink()
        os.symlink(missing, mpath)
        cold = VaultCoordinator(
            SecretsVaultService(str(p / "secrets_vault.json")),
            TotpVaultService(str(p / "totp_vault.json")),
        )
        cst = cold.get_vault_status(None)
        assert cst["corrupted"] is True and cst["paired"] is True
        assert mpath.is_symlink() and os.readlink(mpath) == str(missing)
        # Truly absent marker beside valid encrypted pair still auto-creates cleanly.
        mpath.unlink()
        repaired_st = cold.get_vault_status(None)
        assert repaired_st["corrupted"] is False and repaired_st["paired"] is True
        assert mpath.is_file() and not mpath.is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink regression")
def test_coordinatorless_totp_blocks_sole_dangling_totp_link(tmp_path):
    missing = tmp_path / "missing-totp-target"

    # Case 1: add_entry blocked with zero paired siblings (warm after status() too).
    d_add = tmp_path / "solo_add"
    d_add.mkdir()
    tp_add = d_add / "totp_vault.json"
    os.symlink(missing, tp_add)
    svc_add = TotpVaultService(str(tp_add))
    st_add = svc_add.status()
    assert st_add.get("corrupted") is True
    with pytest.raises(VaultCorruptionError):
        svc_add.add_entry(issuer="Acme", account="u@example.com", secret="JBSWY3DPEHPK3PXP")
    assert tp_add.is_symlink() and os.readlink(tp_add) == str(missing)
    tp_add.unlink()
    svc_add.add_entry(issuer="Acme", account="u@example.com", secret="JBSWY3DPEHPK3PXP")
    reopened_add = TotpVaultService(str(tp_add))
    assert not reopened_add.status().get("corrupted")
    assert len(reopened_add.list_entries()) == 1

    # Case 2: set_master_password blocked with zero paired siblings, succeeds after unlink.
    d_pw = tmp_path / "solo_pw"
    d_pw.mkdir()
    tp_pw = d_pw / "totp_vault.json"
    os.symlink(missing, tp_pw)
    svc_pw = TotpVaultService(str(tp_pw))
    with pytest.raises(VaultCorruptionError):
        svc_pw.set_master_password("StandalonePw!99")
    assert tp_pw.is_symlink() and os.readlink(tp_pw) == str(missing)
    tp_pw.unlink()
    svc_pw.set_master_password("StandalonePw!99")
    reopened_pw = TotpVaultService(str(tp_pw))
    assert not reopened_pw.status().get("corrupted")
    assert reopened_pw.unlock("StandalonePw!99") == 0

    # Case 3: encrypted standalone vault replaced by dangling symlink — unlock() fails closed.
    d_enc = tmp_path / "solo_enc_unlock"
    d_enc.mkdir()
    tp_enc = d_enc / "totp_vault.json"
    svc_enc = TotpVaultService(str(tp_enc))
    svc_enc.set_master_password("StandalonePw!99")
    svc_enc.add_entry(issuer="Acme", account="u@example.com", secret="JBSWY3DPEHPK3PXP")
    saved_enc = tp_enc.read_bytes()
    tp_enc.unlink()
    os.symlink(missing, tp_enc)
    with pytest.raises(VaultCorruptionError, match="Unreadable 2FA vault entry"):
        svc_enc.unlock("StandalonePw!99")
    assert tp_enc.is_symlink() and os.readlink(tp_enc) == str(missing)
    assert svc_enc._encrypted is True
    tp_enc.unlink()
    tp_enc.write_bytes(saved_enc)
    assert svc_enc.unlock("StandalonePw!99") == 1

    # Case 4: paired sibling + dangling totp_vault.json raises VaultCorruptionError (matches reload/status).
    d_sib = tmp_path / "paired_dangling_totp"
    d_sib.mkdir()
    tp_sib = d_sib / "totp_vault.json"
    os.symlink(missing, tp_sib)
    os.symlink(tmp_path / "missing-secrets-target", d_sib / "secrets_vault.json")
    svc_sib = TotpVaultService(str(tp_sib))
    with pytest.raises(VaultCorruptionError, match="Unreadable 2FA vault entry"):
        svc_sib.add_entry(issuer="Acme", account="u@example.com", secret="JBSWY3DPEHPK3PXP")
    assert tp_sib.is_symlink() and os.readlink(tp_sib) == str(missing)
