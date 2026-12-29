"""Unified Vault Coordinator: 3-target crash-safe journal, sessions, throttle, backup restore."""

from __future__ import annotations

import base64
import collections
import contextlib
import errno
import hashlib
import hmac
import itertools
import json
import os
import re
import secrets
import shutil
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...core.logging import get_logger
from ..browser.lease import assert_distinct_physical_files, multi_store_lease, replace_file
from ..totp.vault import TotpEntry, TotpVaultService
from .crypto import (
    DEFAULT_SCRYPT_N,
    DEFAULT_SCRYPT_P,
    DEFAULT_SCRYPT_R,
    MAX_SECRETS_ITEMS,
    MIN_BACKUP_PASSPHRASE_LEN,
    MIN_MASTER_PASSWORD_LEN,
    SECRETS_VAULT_AAD,
    TOTP_BACKUP_MAX_ENTRIES,
    TOTP_VAULT_AAD,
    UNIFIED_BACKUP_AAD,
    UNIFIED_BACKUP_MAX_DECODED_BYTES,
    UNIFIED_BACKUP_MAX_WIRE_BYTES,
    VaultConflictError,
    VaultCorruptionError,
    VaultExportLimitError,
    VaultLockedError,
    VaultPairingError,
    VaultPassphraseError,
    VaultThrottleError,
    VaultValidationError,
    atomic_write_bytes,
    check_backup_export_limits,
    decrypt_blob,
    derive_key,
    elapsed_clock,
    encrypt_blob,
    fsync_dir,
    generate_recovery_key,
    normalize_recovery_key,
    parse_kdf_block,
    seal_vault_key_for_recovery,
    sha256_bytes,
    sha256_file,
    validate_recovery_block,
    write_staged_file,
)
from .importers import parse_import_source
from .secrets_vault import (
    ALLOWED_AUTO_LOCK_MINUTES,
    DEFAULT_VAULT_NAME,
    TRASH_RETENTION_SECONDS,
    SecretItem,
    SecretsVaultService,
    VaultFolder,
    is_valid_route_segment_id,
)

logger = get_logger("vault.coordinator")

PAIRED_MARKER_NAME = ".ronc_vault_paired.json"
TX_JOURNAL_NAME = ".ronc_vault_tx.json"
RESET_PENDING_NAME = ".ronc_vault_reset_pending.json"
PAIRED_MARKER_FORMAT = "ronc-vault-paired"
TX_JOURNAL_FORMAT = "ronc-vault-tx"
RESET_PENDING_FORMAT = "ronc-vault-reset-pending"
UNIFIED_BACKUP_FORMAT = "ronc-unified-backup"
FORMAT_VERSION = 1
_ARCHIVE_DIR_RE = re.compile(r"^vault-archived-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$")

MAX_SESSIONS = 16
MAX_SETTINGS_SEQ = 10**18
# Shared by ASGI ingress and direct calls, without constructing a vault on the event loop.
_SETTINGS_ORDERS = itertools.count(1)
MAX_SESSION_TTL_SECONDS = 12 * 3600
_THROTTLE_FREE_ATTEMPTS = 5
_THROTTLE_BACKOFF_SECONDS = (1, 2, 4, 8, 15, 30)

# Process-wide expensive-op concurrency cap (§10.4.3)
_EXPENSIVE_OP_SEM = threading.Semaphore(2)


# ---------------------------------------------------------------------------
# Process-wide non-sleeping unlock throttle (§10.3.2)
# ---------------------------------------------------------------------------


class _UnlockThrottle:
    """Shared per-paired-store failure budget; never sleeps under any lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, tuple[int, float]] = {}

    def check(self, store_key: str, now_mono: float) -> None:
        with self._lock:
            failures, retry_until = self._state.get(store_key, (0, 0.0))
            if failures >= _THROTTLE_FREE_ATTEMPTS and now_mono < retry_until:
                raise VaultThrottleError(max(1, int(retry_until - now_mono + 0.999)))

    def record_failure(self, store_key: str, now_mono: float) -> None:
        with self._lock:
            failures, _ = self._state.get(store_key, (0, 0.0))
            failures += 1
            if failures >= _THROTTLE_FREE_ATTEMPTS:
                idx = min(
                    failures - _THROTTLE_FREE_ATTEMPTS,
                    len(_THROTTLE_BACKOFF_SECONDS) - 1,
                )
                retry_until = now_mono + _THROTTLE_BACKOFF_SECONDS[idx]
            else:
                retry_until = 0.0
            self._state[store_key] = (failures, retry_until)

    def reset(self, store_key: str) -> None:
        with self._lock:
            self._state.pop(store_key, None)


_GLOBAL_THROTTLE = _UnlockThrottle()


# ---------------------------------------------------------------------------
# 3-Target Atomic Transaction Journal & Strict Recovery (§14.1)
# ---------------------------------------------------------------------------


def _build_paired_marker_bytes(created_at: float | None = None) -> bytes:
    payload = {
        "format": PAIRED_MARKER_FORMAT,
        "version": FORMAT_VERSION,
        "paired": True,
        "created_at": time.time() if created_at is None else created_at,
    }
    return json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")


def _is_hex_len(value: Any, length: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) == length
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _paths_match(actual: Path, expected: Path) -> bool:
    a_abs = Path(os.path.abspath(str(actual)))
    e_abs = Path(os.path.abspath(str(expected)))
    return (
        os.path.realpath(a_abs.parent) == os.path.realpath(e_abs.parent)
        and a_abs.name == e_abs.name
    )


def _preview_token_matches(presented: Any, expected: str) -> bool:
    """Safe constant-time UTF-8 comparison avoiding TypeError 500 on non-ASCII tokens (#17)."""
    if not isinstance(presented, str) or not presented:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


def _classify_live_target(
    target_path: Path, old_state: str, old_sha: str | None, new_sha: str
) -> str:
    cur_sha = sha256_file(target_path)
    if cur_sha is not None and cur_sha == new_sha:
        return "NEW"
    if old_state == "absent" and cur_sha is None:
        return "OLD"
    if old_state == "present" and cur_sha is not None and cur_sha == old_sha:
        return "OLD"
    return "OTHER"


def _read_regular_nofollow(path: Path) -> bytes:
    """Read a regular file without following symlinks."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.ELOOP, f"Expected regular file: {path}")
        chunks: list[bytes] = []
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            chunks.append(buf)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _lstat_optional(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _sha256_regular_nofollow(path: Path) -> str | None:
    """A failed read is not evidence of a missing stage."""
    st = _lstat_optional(path)
    if st is None or not stat.S_ISREG(st.st_mode):
        return None
    return sha256_bytes(_read_regular_nofollow(path))


def _ensure_private_archive_dir(archive_dir: Path) -> None:
    """Create archive directory with strict 0700 mode on POSIX; fail closed if not private."""
    os.mkdir(archive_dir, 0o700)
    try:
        if os.name != "nt":
            os.chmod(archive_dir, 0o700)
            st = os.lstat(archive_dir)
            if not stat.S_ISDIR(st.st_mode) or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
                raise PermissionError(f"Archive directory is not private (0700): {archive_dir}")
    except Exception:
        with contextlib.suppress(OSError):
            os.rmdir(archive_dir)
        raise


def _rename_claim_file(src: Path, dst: Path, attempts: int = 10) -> None:
    """Move src into a new private slot without clobbering dst; retry Windows AV locks."""
    tries = attempts if os.name == "nt" else 1
    for i in range(tries):
        try:
            os.rename(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.02 * (i + 1))


def _copy_file_private_verified(src: Path, dst: Path) -> str:
    """Copy a regular file without following symlinks into a new 0600 file and verify SHA-256."""
    rflags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    wflags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    rfd = os.open(str(src), rflags)
    try:
        rst = os.fstat(rfd)
        if not stat.S_ISREG(rst.st_mode):
            raise OSError(errno.ELOOP, f"Expected regular file: {src}")
        wfd = os.open(str(dst), wflags, 0o600)
        try:
            if os.name != "nt":
                os.fchmod(wfd, 0o600)
                wst = os.fstat(wfd)
                if (stat.S_IMODE(wst.st_mode) & 0o077) != 0:
                    raise PermissionError(f"Archive file is not private (0600): {dst}")
            h = hashlib.sha256()
            copied = 0
            while True:
                chunk = os.read(rfd, 65536)
                if not chunk:
                    break
                h.update(chunk)
                view = memoryview(chunk)
                written = 0
                while written < len(view):
                    n = os.write(wfd, view[written:])
                    if n <= 0:
                        raise OSError(errno.EIO, f"Short write while archiving {dst}")
                    written += n
                copied += len(chunk)
            os.fsync(wfd)
            src_digest = h.hexdigest()
        finally:
            os.close(wfd)
    finally:
        os.close(rfd)
    dst_digest = _sha256_regular_nofollow(dst)
    if dst_digest != src_digest or os.lstat(dst).st_size != copied:
        raise OSError(errno.EIO, f"Archive copy verification failed for {dst}")
    return src_digest


def _parse_and_validate_tx_journal(
    *,
    journal_path: str | Path,
    secrets_path: str | Path,
    totp_path: str | Path,
    marker_path: str | Path,
) -> tuple[str, list[dict[str, Any]], str | None] | None:
    """Strictly parse and validate a transaction journal without following symlinks."""
    jpath = Path(journal_path)
    if not os.path.lexists(jpath):
        return None
    if os.path.islink(jpath):
        raise VaultCorruptionError("Vault transaction journal cannot be a symlink")

    try:
        journal = json.loads(_read_regular_nofollow(jpath).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise VaultCorruptionError(f"Unreadable vault transaction journal: {exc}") from exc

    if (
        not isinstance(journal, dict)
        or journal.get("format") != TX_JOURNAL_FORMAT
        or type(journal.get("version")) is not int
        or journal.get("version") != FORMAT_VERSION
    ):
        raise VaultCorruptionError("Invalid vault transaction journal header")

    txid = journal.get("txid")
    if not _is_hex_len(txid, 16):
        raise VaultCorruptionError("Invalid transaction journal txid")

    targets = journal.get("targets")
    if not isinstance(targets, list) or len(targets) not in (2, 3):
        raise VaultCorruptionError("Invalid vault transaction journal targets")

    expected_paths = {
        "secrets": Path(os.path.abspath(str(secrets_path))),
        "totp": Path(os.path.abspath(str(totp_path))),
        "paired_marker": Path(os.path.abspath(str(marker_path))),
    }
    expected_roles = (
        {"secrets", "totp", "paired_marker"} if len(targets) == 3 else {"secrets", "totp"}
    )

    seen_roles: set[str] = set()
    parsed_targets: list[dict[str, Any]] = []
    # Validate ALL roles, configured target paths, and exact stage names BEFORE any read/write/unlink (#5).
    for t in targets:
        if not isinstance(t, dict):
            raise VaultCorruptionError("Malformed target entry in transaction journal")
        role = t.get("role")
        if not isinstance(role, str) or role not in expected_roles or role in seen_roles:
            raise VaultCorruptionError(
                "Transaction journal does not match configured vault targets"
            )
        seen_roles.add(role)
        raw_t = t.get("path")
        raw_s = t.get("stage_path")
        old_state = str(t.get("old_state") or "")
        old_sha = t.get("old_sha256")
        new_sha = str(t.get("new_sha256") or "")
        if (
            not isinstance(raw_t, str)
            or not raw_t
            or not isinstance(raw_s, str)
            or not raw_s
            or old_state not in ("absent", "present")
            or not _is_hex_len(new_sha, 64)
            or (old_state == "present" and not _is_hex_len(old_sha, 64))
            or (old_state == "absent" and old_sha is not None)
        ):
            raise VaultCorruptionError("Incomplete target metadata in transaction journal")
        t_path = Path(raw_t)
        s_path = Path(raw_s)
        exp_t = expected_paths[role]
        if not _paths_match(t_path, exp_t):
            raise VaultCorruptionError(
                "Transaction journal does not match configured vault targets"
            )
        exp_s = exp_t.parent / f".tx-{txid}-{role}.tmp"
        if not _paths_match(s_path, exp_s):
            raise VaultCorruptionError("Transaction journal stage path does not match target")
        parsed_targets.append(
            {
                "role": role,
                "path": exp_t,
                "stage_path": exp_s,
                "old_state": old_state,
                "old_sha256": old_sha,
                "new_sha256": new_sha,
            }
        )
    if seen_roles != expected_roles:
        raise VaultCorruptionError("Transaction journal does not match configured vault targets")

    inv_marker_sha: str | None = None
    if len(targets) == 2:
        inv_marker_sha = journal.get("expected_invariant_marker_sha256")
        if not _is_hex_len(inv_marker_sha, 64):
            raise VaultCorruptionError(
                "Pending 2-target transaction missing valid marker invariant"
            )
    return txid, parsed_targets, inv_marker_sha


def recover_pending_tx_on_disk(
    *,
    journal_path: str | Path,
    secrets_path: str | Path,
    totp_path: str | Path,
    marker_path: str | Path,
) -> str:
    """Recover an interrupted cross-file transaction under held multi_store_lease (§14.1).

    Returns: "none" | "committed" | "aborted". Raises VaultCorruptionError on K5b or CONFLICT.
    """
    jpath = Path(journal_path)
    parent_dirs = {
        Path(os.path.abspath(str(secrets_path))).parent,
        Path(os.path.abspath(str(totp_path))).parent,
        Path(os.path.abspath(str(marker_path))).parent,
        Path(os.path.abspath(str(jpath))).parent,
    }
    parsed = _parse_and_validate_tx_journal(
        journal_path=jpath,
        secrets_path=secrets_path,
        totp_path=totp_path,
        marker_path=marker_path,
    )
    if parsed is None:
        # Never sweep unowned .tx-*.tmp files when journal is absent (#2).
        return "none"
    _txid, parsed_targets, inv_marker_sha = parsed

    if len(parsed_targets) == 2:
        cur_marker_sha = sha256_file(marker_path)
        if cur_marker_sha != inv_marker_sha:
            raise VaultCorruptionError(
                "Pending transaction conflicts with external paired marker modification"
            )

    statuses: list[str] = []
    for pt in parsed_targets:
        st = _classify_live_target(pt["path"], pt["old_state"], pt["old_sha256"], pt["new_sha256"])
        pt["status"] = st
        statuses.append(st)

    # CONFLICT: any live target matches neither OLD nor NEW.
    if any(s == "OTHER" for s in statuses):
        raise VaultCorruptionError("Pending transaction conflicts with external modification")

    all_new = all(s == "NEW" for s in statuses)
    all_old = all(s == "OLD" for s in statuses)

    if all_new:
        # K4: verify parent dirs synced, unlink leftover stages + journal + fsync journal dir.
        for d in parent_dirs:
            if d.is_dir():
                fsync_dir(d)
        for pt in parsed_targets:
            with contextlib.suppress(OSError):
                os.unlink(pt["stage_path"])
        os.unlink(jpath)
        fsync_dir(jpath.parent)
        return "committed"

    # Validate required stages for every target still in OLD without following symlinks.
    stages_valid = True
    for pt in parsed_targets:
        if pt["status"] == "OLD":
            stage_sha = _sha256_regular_nofollow(pt["stage_path"])
            if stage_sha is None or stage_sha != pt["new_sha256"]:
                stages_valid = False
                break

    if not stages_valid:
        if all_old:
            # K5a: safe abort ONLY because ALL N live targets are still OLD.
            for pt in parsed_targets:
                with contextlib.suppress(OSError):
                    os.unlink(pt["stage_path"])
            os.unlink(jpath)
            fsync_dir(jpath.parent)
            return "aborted"
        # K5b: partial publish + unusable remaining stage -> fail closed & preserve forensic files!
        raise VaultCorruptionError(
            "Incomplete vault transaction with missing/corrupt stage; preserving files for recovery"
        )

    # K2 / K3a / K3b: roll forward all OLD targets in order.
    for pt in parsed_targets:
        if pt["status"] == "OLD":
            replace_file(pt["stage_path"], pt["path"])
            tdir = Path(os.path.abspath(str(pt["path"]))).parent
            fsync_dir(tdir)

    # Journal unlink invariant: NEVER unlink until ALL N targets are verified NEW on disk.
    for pt in parsed_targets:
        if sha256_file(pt["path"]) != pt["new_sha256"]:
            raise VaultCorruptionError("Post-recovery target digest verification failed")
    for pt in parsed_targets:
        with contextlib.suppress(OSError):
            os.unlink(pt["stage_path"])
    os.unlink(jpath)
    fsync_dir(jpath.parent)
    return "committed"


def commit_tx_targets(
    *,
    op: str,
    journal_path: str | Path,
    marker_path: str | Path,
    targets: list[tuple[str, str | Path, bytes]],
    invariant_marker_sha256: str | None = None,
    fault_hook: Callable[[str], None] | None = None,
) -> dict[str, str]:
    """Commit 2 or 3 targets atomically with same-dir staging and durable redo journal (§14.1).

    Each item in `targets` is (role, target_path, new_bytes).
    Returns mapping of role -> new_sha256.
    """
    if len(targets) not in (2, 3):
        raise ValueError("Transaction must target 2 or 3 files")
    jpath = Path(journal_path)
    txid = secrets.token_hex(8)
    staged_records: list[dict[str, Any]] = []
    stage_parents: set[Path] = set()
    new_hashes: dict[str, str] = {}

    try:
        # 1. Stage every file in its own target parent directory (0600 + flush + fsync)
        for role, t_path_raw, data in targets:
            t_path = Path(os.path.abspath(str(t_path_raw)))
            t_dir = t_path.parent
            t_dir.mkdir(parents=True, exist_ok=True)
            stage_path = t_dir / f".tx-{txid}-{role}.tmp"
            old_sha = sha256_file(t_path)
            old_state = "present" if old_sha is not None else "absent"
            new_sha = write_staged_file(stage_path, data)
            staged_records.append(
                {
                    "role": role,
                    "path": str(t_path),
                    "stage_path": str(stage_path),
                    "old_state": old_state,
                    "old_sha256": old_sha,
                    "new_sha256": new_sha,
                }
            )
            stage_parents.add(t_dir)
            new_hashes[role] = new_sha

        # 2. fsync all distinct parent dirs BEFORE publishing journal
        for d in stage_parents:
            fsync_dir(d)
        if fault_hook is not None:
            fault_hook("after_stage")

        # 3. Publish durable redo journal
        jpath.parent.mkdir(parents=True, exist_ok=True)
        journal_doc = {
            "format": TX_JOURNAL_FORMAT,
            "version": FORMAT_VERSION,
            "txid": txid,
            "op": op,
            "targets": staged_records,
            "expected_invariant_marker_sha256": invariant_marker_sha256
            if len(targets) == 2
            else None,
            "created_at": time.time(),
        }
        journal_bytes = json.dumps(journal_doc, indent=2, ensure_ascii=False).encode("utf-8")
        j_tmp = jpath.parent / f".tx-{txid}-journal.tmp"
        write_staged_file(j_tmp, journal_bytes)
        replace_file(j_tmp, jpath)
        fsync_dir(jpath.parent)
        if fault_hook is not None:
            fault_hook("after_journal")

        # 4. Commit target renames in order
        for idx, rec in enumerate(staged_records, start=1):
            t_path = Path(rec["path"])
            replace_file(Path(rec["stage_path"]), t_path)
            fsync_dir(t_path.parent)
            if fault_hook is not None:
                fault_hook(f"after_rename_{idx}")

        # 5. Verify all targets NEW before unlinking journal
        for rec in staged_records:
            if sha256_file(rec["path"]) != rec["new_sha256"]:
                raise VaultCorruptionError("Post-commit target digest verification failed")
        os.unlink(jpath)
        fsync_dir(jpath.parent)
        return new_hashes
    except BaseException:
        # Leave journal & stages intact if journal was already published so recovery finishes cleanly.
        if not jpath.exists():
            with contextlib.suppress(OSError):
                os.unlink(jpath.parent / f".tx-{txid}-journal.tmp")
            for rec in staged_records:
                with contextlib.suppress(OSError):
                    os.unlink(rec["stage_path"])
        raise


# ---------------------------------------------------------------------------
# Session record & Coordinator
# ---------------------------------------------------------------------------


@dataclass
class _SessionRecord:
    token_hash: str
    created_at_mono: float
    last_activity_mono: float
    idle_expires_at_mono: float | None
    abs_expires_at_mono: float
    generation: int
    last_settings_seq: int = 0
    settings_barrier: int = 0
    other_writer_version: int = 0


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _inspect_totp_file_kind(path: str) -> tuple[str, int, str | None]:
    """Return ('absent' | 'plain' | 'encrypted' | 'corrupt', entry_count, error)."""
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError as exc:
        if os.path.lexists(path):
            return "corrupt", 0, f"Unreadable 2FA vault entry: {exc}"
        return "absent", 0, None
    except OSError as exc:
        return "corrupt", 0, str(exc)
    try:
        env = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return "corrupt", 0, f"Invalid 2FA vault JSON: {exc}"
    if not isinstance(env, dict) or env.get("format") != "ronc-totp-vault":
        return "corrupt", 0, "Invalid 2FA vault format header"
    ver = env.get("version")
    if type(ver) is not int or ver != FORMAT_VERSION:
        return "corrupt", 0, "Unsupported 2FA vault format version"
    is_enc = env.get("encrypted", False)
    if type(is_enc) is not bool:
        return "corrupt", 0, "Invalid encrypted flag in 2FA vault"
    cnt = env.get("entry_count", 0)
    if type(cnt) is not int or cnt < 0:
        return "corrupt", 0, "Invalid entry_count in 2FA vault"
    if is_enc:
        try:
            validate_recovery_block(env.get("recovery"))
        except VaultCorruptionError as exc:
            return "corrupt", 0, str(exc)
    return ("encrypted" if is_enc else "plain"), cnt, None


def _inspect_secrets_file_kind(path: str) -> tuple[str, int, int, str | None]:
    """Return ('absent' | 'encrypted' | 'corrupt', item_count, vault_count, error)."""
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError as exc:
        if os.path.lexists(path):
            return "corrupt", 0, 0, f"Unreadable secrets vault entry: {exc}"
        return "absent", 0, 0, None
    except OSError as exc:
        return "corrupt", 0, 0, str(exc)
    try:
        env = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return "corrupt", 0, 0, f"Invalid secrets vault JSON: {exc}"
    if not isinstance(env, dict) or env.get("format") != "ronc-secrets-vault":
        return "corrupt", 0, 0, "Invalid secrets vault format header"
    ver = env.get("version")
    if type(ver) is not int or ver != FORMAT_VERSION:
        return "corrupt", 0, 0, "Unsupported secrets vault format version"
    if env.get("encrypted") is not True:
        return "corrupt", 0, 0, "Secrets vault plaintext file is forbidden"
    ic = env.get("item_count", 0)
    vc = env.get("vault_count", 0)
    if type(ic) is not int or ic < 0 or type(vc) is not int or vc < 0:
        return "corrupt", 0, 0, "Invalid item_count/vault_count in secrets vault"
    try:
        validate_recovery_block(env.get("recovery"))
    except VaultCorruptionError as exc:
        return "corrupt", 0, 0, str(exc)
    return "encrypted", ic, vc, None


_PASSWORD_OP_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")
_MAX_TRACKED_PASSWORD_OPS = 64
# shortcut: in-memory 64-tombstone LRU (resets on restart); upgrade to server-issued op epochs if >64 concurrent cancels or multi-client persistence are needed.
_MAX_CANCELLED_PASSWORD_OPS = 64


class VaultCoordinator:
    """Coordinates paired Secrets + 2FA stores under one Master Password and session boundary."""

    def __init__(
        self,
        secrets_vault: SecretsVaultService | None = None,
        totp_vault: TotpVaultService | None = None,
        *,
        clock: Callable[[], float] = elapsed_clock,
        throttle: _UnlockThrottle | None = None,
    ) -> None:
        self.secrets_vault = secrets_vault or SecretsVaultService()
        self.totp_vault = totp_vault or TotpVaultService()
        self.totp_vault.attach_coordinator(self)
        self._clock = clock
        self._throttle = throttle or _GLOBAL_THROTTLE
        self._lock = threading.RLock()
        self._generation = 0
        self._standalone_op_lock = threading.Lock()
        self._standalone_lock_epoch = 0
        self._standalone_pw_in_flight = 0
        self._standalone_pw_ops: collections.OrderedDict[str, str] = collections.OrderedDict()
        self._standalone_pw_cancelled: collections.OrderedDict[str, None] = (
            collections.OrderedDict()
        )
        self._standalone_op_local = threading.local()
        self._vault_sessions: dict[str, _SessionRecord] = {}
        self._last_settings_order = 0
        self._settings_version = 0
        self._settings_result_local = threading.local()
        self._totp_sessions: dict[str, _SessionRecord] = {}
        self._totp_password_mismatch = False
        self._corrupt_error: str | None = None
        self._confirmed_corrupt_files: dict[str, tuple[str, str]] = {}
        self._totp_unexpected_plaintext = False
        self._idle_policy_loaded = False
        self._disk_state = "fresh_install"
        self._preview_hmac_key = secrets.token_bytes(32)
        self._idle_timer: threading.Timer | None = None
        self._fault_hook: Callable[[str], None] | None = None

    @property
    def secrets_path(self) -> str:
        return self.secrets_vault.file_path

    @property
    def totp_path(self) -> str:
        return self.totp_vault.file_path

    @property
    def marker_path(self) -> str:
        return str(Path(os.path.abspath(self.secrets_path)).parent / PAIRED_MARKER_NAME)

    @property
    def journal_path(self) -> str:
        return str(Path(os.path.abspath(self.secrets_path)).parent / TX_JOURNAL_NAME)

    @property
    def reset_pending_path(self) -> str:
        return str(Path(os.path.abspath(self.secrets_path)).parent / RESET_PENDING_NAME)

    def is_paired_on_disk(self) -> bool:
        """True if any paired-vault artifact exists on disk (secrets, marker, journal, or pending reset)."""
        return (
            os.path.lexists(self.secrets_path)
            or os.path.lexists(self.marker_path)
            or os.path.lexists(self.journal_path)
            or os.path.lexists(self.reset_pending_path)
        )

    def _has_paired_or_pending_totp_on_disk(self) -> bool:
        """True when paired artifacts exist, or a pending reset still has a public 2FA file."""
        return (
            os.path.lexists(self.secrets_path)
            or os.path.lexists(self.marker_path)
            or os.path.lexists(self.journal_path)
            or (os.path.lexists(self.reset_pending_path) and os.path.lexists(self.totp_path))
        )

    def _throttle_key(self) -> str:
        paths = sorted([os.path.abspath(self.secrets_path), os.path.abspath(self.totp_path)])
        return "|".join(paths)

    # --- Timer & Revocation helpers ---------------------------------------

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _schedule_idle_timer_locked(self) -> None:
        self._cancel_idle_timer_locked()
        now = self._clock()
        deadlines: list[float] = []
        for rec in (*self._vault_sessions.values(), *self._totp_sessions.values()):
            deadlines.append(rec.abs_expires_at_mono)
            if rec.idle_expires_at_mono is not None:
                deadlines.append(rec.idle_expires_at_mono)
        if not deadlines:
            return
        delay = max(0.01, min(deadlines) - now)
        timer = threading.Timer(delay, self._on_idle_timer)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _on_idle_timer(self) -> None:
        with self._lock, self.secrets_vault._lock, self.totp_vault._lock:
            self._expire_sessions_locked()

    @contextlib.contextmanager
    def standalone_totp_op(self):
        """Capture standalone lock epoch at request admission (re-entrant per thread)."""
        existing = getattr(self._standalone_op_local, "epoch", None)
        if existing is not None:
            yield existing
            return
        with self._standalone_op_lock:
            epoch = self._standalone_lock_epoch
        self._standalone_op_local.epoch = epoch
        try:
            yield epoch
        finally:
            self._standalone_op_local.epoch = None

    @staticmethod
    def _normalize_password_op_id(op_id: str | None) -> str | None:
        if not isinstance(op_id, str):
            return None
        s = op_id.strip()
        return s if _PASSWORD_OP_ID_RE.match(s) else None

    def _set_standalone_pw_op_state_locked(self, norm_id: str, state: str) -> None:
        self._standalone_pw_ops[norm_id] = state
        self._standalone_pw_ops.move_to_end(norm_id)
        while len(self._standalone_pw_ops) > _MAX_TRACKED_PASSWORD_OPS:
            evict_key = next(
                (k for k, v in self._standalone_pw_ops.items() if v != "pending"),
                None,
            )
            if evict_key is None:
                self._standalone_pw_ops.popitem(last=False)
            else:
                del self._standalone_pw_ops[evict_key]

    def _record_cancelled_pw_op_locked(self, norm_id: str) -> None:
        self._standalone_pw_cancelled[norm_id] = None
        self._standalone_pw_cancelled.move_to_end(norm_id)
        while len(self._standalone_pw_cancelled) > _MAX_CANCELLED_PASSWORD_OPS:
            self._standalone_pw_cancelled.popitem(last=False)

    @contextlib.contextmanager
    def track_standalone_password_op(self, op_id: str | None = None):
        """Track non-secret settlement state of standalone password writes across Retry/reload."""
        if self._has_paired_or_pending_totp_on_disk():
            yield
            return
        norm_id = self._normalize_password_op_id(op_id)
        with self._standalone_op_lock:
            if norm_id is not None and norm_id in self._standalone_pw_cancelled:
                raise VaultConflictError("password_op_cancelled", code="password_op_cancelled")
            self._standalone_pw_in_flight += 1
            if norm_id is not None:
                self._set_standalone_pw_op_state_locked(norm_id, "pending")
        settled = "rejected"
        try:
            yield
            settled = "committed"
        finally:
            with self._standalone_op_lock:
                self._standalone_pw_in_flight = max(0, self._standalone_pw_in_flight - 1)
                if norm_id is not None:
                    self._set_standalone_pw_op_state_locked(norm_id, settled)

    def cancel_standalone_password_op(
        self,
        op_id: str | None,
        *,
        session_token: str | None = None,
        pm: Any = None,
        totp_session_token: str | None = None,
    ) -> dict[str, Any]:
        """Fence a never-registered standalone password op with a 'cancelled' tombstone."""
        norm_id = self._normalize_password_op_id(op_id)
        if norm_id is None:
            raise ValueError("Invalid password operation ID")
        with self.paired_gate() as state:
            if state in ("fresh_install", "plaintext_totp_only", "encrypted_totp_only"):
                with self._standalone_op_lock:
                    if norm_id not in self._standalone_pw_ops:
                        self._record_cancelled_pw_op_locked(norm_id)
        return self.get_totp_status(
            session_token,
            pm=pm,
            totp_session_token=totp_session_token,
            password_op_id=norm_id,
        )

    def _standalone_pw_op_fields(self, password_op_id: str | None = None) -> dict[str, Any]:
        norm_id = self._normalize_password_op_id(password_op_id)
        with self._standalone_op_lock:
            out: dict[str, Any] = {"totp_password_op_pending": self._standalone_pw_in_flight > 0}
            if norm_id is not None:
                state = self._standalone_pw_ops.get(norm_id)
                if state is None and norm_id in self._standalone_pw_cancelled:
                    state = "cancelled"
                out["totp_password_op_state"] = state or "not_seen"
            return out

    def _bump_standalone_lock_epoch_locked(self) -> None:
        """Invalidate standalone TOTP ops admitted before this lock (called under paired_gate)."""
        with self._standalone_op_lock:
            self._standalone_lock_epoch += 1

    def _check_standalone_op_epoch_locked(self, op_epoch: int) -> None:
        """Reject standalone TOTP unlock/password ops invalidated by a newer lock."""
        with self._standalone_op_lock:
            current = self._standalone_lock_epoch
        if op_epoch != current:
            raise VaultLockedError("totp_locked")

    def _check_standalone_password_op_locked(self, op_epoch: int) -> None:
        """Guard corruption first (HTTP 400), then epoch fencing and locked state (HTTP 423)."""
        if self.totp_vault._corrupt_error:
            raise VaultCorruptionError(self.totp_vault._corrupt_error)
        self._check_standalone_op_epoch_locked(op_epoch)
        if self.totp_vault._encrypted and self.totp_vault._locked:
            raise VaultLockedError("totp_locked")

    def _revoke_all_locked(self, *, clear_mismatch: bool = True) -> None:
        self._cancel_idle_timer_locked()
        self._generation += 1
        self._vault_sessions.clear()
        self._totp_sessions.clear()
        self._idle_policy_loaded = False
        self.secrets_vault._clear_key_locked()
        # Preserve genuine unpaired plaintext 2FA store on emergency lock (R3 #4).
        if (
            not self._has_paired_or_pending_totp_on_disk()
            and not self.totp_vault._encrypted
            and self.totp_vault._corrupt_error is None
        ):
            self.totp_vault._locked = False
            self.totp_vault._last_store_key = None
        else:
            self.totp_vault._locked = True
            self.totp_vault._clear_key_locked()
        if clear_mismatch:
            self._totp_password_mismatch = False

    def _expire_sessions_locked(self) -> bool:
        """Synchronously check sleep-inclusive idle & 12h absolute TTL; revoke whole pair on first expiry."""
        if not self._vault_sessions and not self._totp_sessions:
            return False
        now = self._clock()
        for table in (self._vault_sessions, self._totp_sessions):
            for rec in table.values():
                if now >= rec.abs_expires_at_mono or (
                    rec.idle_expires_at_mono is not None and now >= rec.idle_expires_at_mono
                ):
                    self._revoke_all_locked()
                    self._bump_standalone_lock_epoch_locked()
                    return True
        return False

    def _effective_idle_minutes_locked(self) -> int:
        # Cold 2FA-only unlock fallback: never assume 15m before Secrets policy is loaded (#9).
        if self._idle_policy_loaded:
            return self.secrets_vault._auto_lock_minutes
        return 5

    def _issue_session_locked(self, table: dict[str, _SessionRecord]) -> str:
        now = self._clock()
        if len(table) >= MAX_SESSIONS:
            oldest_key = min(table, key=lambda k: table[k].created_at_mono)
            table.pop(oldest_key, None)
        token = secrets.token_urlsafe(32)
        h = _hash_token(token)
        idle_mins = self._effective_idle_minutes_locked()
        idle_exp = (now + idle_mins * 60) if idle_mins > 0 else None
        table[h] = _SessionRecord(
            token_hash=h,
            created_at_mono=now,
            last_activity_mono=now,
            idle_expires_at_mono=idle_exp,
            abs_expires_at_mono=now + MAX_SESSION_TTL_SECONDS,
            generation=self._generation,
            other_writer_version=self._settings_version,
        )
        self._schedule_idle_timer_locked()
        return token

    def _lookup_valid_session_locked(
        self, token: str | None, table: dict[str, _SessionRecord]
    ) -> _SessionRecord | None:
        if not isinstance(token, str) or not token:
            return None
        target_hash = _hash_token(token)
        for h, rec in table.items():
            if hmac.compare_digest(h, target_hash):
                now = self._clock()
                if rec.generation != self._generation:
                    return None
                if now >= rec.abs_expires_at_mono:
                    return None
                if rec.idle_expires_at_mono is not None and now >= rec.idle_expires_at_mono:
                    return None
                return rec
        return None

    def _has_vault_session_locked(self, token: str | None) -> bool:
        return self._lookup_valid_session_locked(token, self._vault_sessions) is not None

    def _has_totp_session_locked(self, token: str | None) -> bool:
        return (
            self._lookup_valid_session_locked(token, self._vault_sessions) is not None
            or self._lookup_valid_session_locked(token, self._totp_sessions) is not None
        )

    def _resolve_totp_caller_locked(
        self, vault_session: str | None, totp_session: str | None
    ) -> tuple[str | None, bool]:
        """Single caller selection rule shared by /totp/status and /totp/* auth (#19)."""
        if self._has_vault_session_locked(vault_session):
            return (vault_session, True)
        if self._lookup_valid_session_locked(totp_session, self._totp_sessions) is not None:
            return (totp_session, False)
        return (None, False)

    def _touch_session_locked(self, token: str | None) -> None:
        rec = self._lookup_valid_session_locked(token, self._vault_sessions)
        if rec is None:
            rec = self._lookup_valid_session_locked(token, self._totp_sessions)
        if rec is None:
            return
        now = self._clock()
        rec.last_activity_mono = now
        idle_mins = self._effective_idle_minutes_locked()
        rec.idle_expires_at_mono = (
            min(rec.abs_expires_at_mono, now + idle_mins * 60) if idle_mins > 0 else None
        )
        self._schedule_idle_timer_locked()

    # --- 7-State Disk Classifier & paired_gate (§12.1, §12.3.2, §14.1) ----

    def _classify_disk_locked(self) -> str:
        s_kind, _s_ic, _s_vc, s_err = _inspect_secrets_file_kind(self.secrets_path)
        t_kind, _t_cnt, t_err = _inspect_totp_file_kind(self.totp_path)
        marker_exists = os.path.lexists(self.marker_path)
        marker_valid = False
        marker_err: str | None = None
        if marker_exists:
            try:
                m_doc = json.loads(Path(self.marker_path).read_text(encoding="utf-8"))
                marker_valid = (
                    isinstance(m_doc, dict)
                    and m_doc.get("format") == PAIRED_MARKER_FORMAT
                    and type(m_doc.get("version")) is int
                    and m_doc.get("version") == FORMAT_VERSION
                    and m_doc.get("paired") is True
                )
                if not marker_valid:
                    marker_err = "Invalid paired vault marker file"
            except (OSError, ValueError) as exc:
                marker_err = f"Unreadable paired vault marker: {exc}"

        self._totp_unexpected_plaintext = False
        if s_kind == "corrupt":
            self._corrupt_error = s_err or "Corrupted secrets vault"
            return "corrupted_or_unreadable"
        if t_kind == "corrupt":
            self._corrupt_error = t_err or "Corrupted 2FA vault"
            return "corrupted_or_unreadable"
        if marker_err:
            self._corrupt_error = marker_err
            return "corrupted_or_unreadable"

        # Plaintext replacement of totp_vault while paired/secrets exists is corruption!
        if t_kind == "plain" and (s_kind == "encrypted" or marker_valid):
            self._totp_unexpected_plaintext = True
            self._corrupt_error = "2FA vault unexpectedly replaced with plaintext"
            return "corrupted_or_unreadable"

        # Retain confirmed content-level corruption while exact failing bytes are unchanged (R4 #1, R5 #1).
        for role, (bad_sha, bad_err) in list(self._confirmed_corrupt_files.items()):
            path = self.secrets_path if role == "secrets" else self.totp_path
            cur_sha = sha256_file(path)
            if cur_sha is None:
                # Keep known-bad digest across temporary absence; report missing-partner state while absent.
                continue
            if cur_sha == bad_sha:
                self._corrupt_error = bad_err
                return "corrupted_or_unreadable"
            self._confirmed_corrupt_files.pop(role, None)

        self._corrupt_error = None
        if s_kind == "absent" and not marker_valid:
            if t_kind == "absent":
                return "fresh_install"
            # A partially claimed pair is not a standalone 2FA store. Keep it
            # read-only and offer confirmed Reset, not Setup or standalone edits.
            if _lstat_optional(Path(self.reset_pending_path)) is not None:
                self._corrupt_error = "Vault reset is incomplete"
                return "corrupted_or_unreadable"
            if t_kind == "plain":
                return "plaintext_totp_only"
            if t_kind == "encrypted":
                return "encrypted_totp_only"
        if s_kind == "encrypted" and t_kind == "encrypted":
            if not marker_valid:
                # Auto-create paired marker atomically strictly inside paired_gate (§14.1)
                marker_bytes = _build_paired_marker_bytes()
                atomic_write_bytes(self.marker_path, marker_bytes, prefix=".ronc_paired_")
            return "paired_encrypted"
        if (s_kind == "encrypted" or marker_valid) and t_kind == "absent":
            return "missing_totp_partner"
        if marker_valid and s_kind == "absent" and t_kind == "encrypted":
            return "missing_secrets_partner"
        self._corrupt_error = "Unrecognized paired vault disk state"
        return "corrupted_or_unreadable"

    def _record_confirmed_corruption_locked(self, role: str, raw: bytes, error_msg: str) -> None:
        self._confirmed_corrupt_files[role] = (sha256_bytes(raw), error_msg)
        self._disk_state = "corrupted_or_unreadable"
        self._corrupt_error = error_msg
        self._revoke_all_locked()
        self.secrets_vault._corrupt_error = error_msg
        self.totp_vault._corrupt_error = error_msg

    @contextlib.contextmanager
    def paired_gate(self):
        """Strict lock order: coordinator._lock -> secrets._lock -> totp._lock + multi_store_lease."""
        assert_distinct_physical_files([self.secrets_path, self.totp_path])
        with (
            self._lock,
            self.secrets_vault._lock,
            self.totp_vault._lock,
            multi_store_lease([self.secrets_path, self.totp_path]),
        ):
            # Step 1: expire idle / 12h TTL sessions first
            self._expire_sessions_locked()
            # Step 2: recover pending tx before classifying or reading either file
            try:
                recover_pending_tx_on_disk(
                    journal_path=self.journal_path,
                    secrets_path=self.secrets_path,
                    totp_path=self.totp_path,
                    marker_path=self.marker_path,
                )
            except VaultCorruptionError as exc:
                # Yield corrupted_or_unreadable so HTTP routes follow §20.1 (423 vs 409, #16).
                self._disk_state = "corrupted_or_unreadable"
                self._corrupt_error = str(exc)
                self._revoke_all_locked()
                self.secrets_vault._corrupt_error = str(exc)
                self.totp_vault._corrupt_error = str(exc)
                yield "corrupted_or_unreadable"
                return

            # Step 3: classify disk state & reload live files
            prev_state = self._disk_state
            state = self._classify_disk_locked()
            self._disk_state = state
            was_paired = prev_state in (
                "paired_encrypted",
                "missing_totp_partner",
                "missing_secrets_partner",
            )
            if was_paired and state in (
                "fresh_install",
                "plaintext_totp_only",
                "encrypted_totp_only",
            ):
                # Revoke warm sessions when leaving paired mode (R3 #2).
                self._revoke_all_locked()

            if state in ("corrupted_or_unreadable", "missing_secrets_partner"):
                self._revoke_all_locked()
                if state == "corrupted_or_unreadable":
                    self.secrets_vault._corrupt_error = self._corrupt_error
                    self.totp_vault._corrupt_error = self._corrupt_error
                else:
                    self.secrets_vault._corrupt_error = None
                    self.totp_vault._corrupt_error = None
            else:
                if prev_state == "corrupted_or_unreadable":
                    # Clear cached store errors on recovery even when restored bytes match _last_store_key.
                    self.secrets_vault._corrupt_error = None
                    self.totp_vault._corrupt_error = None
                paired_state = state in ("paired_encrypted", "missing_totp_partner")
                s_raw = self.secrets_vault._read_raw(self.secrets_path)
                prev_s_key = self.secrets_vault._last_store_key
                if (self.secrets_path, s_raw) != prev_s_key:
                    revoked = self.secrets_vault._apply_raw_locked(
                        self.secrets_path, s_raw, strict=False
                    )
                    if paired_state and self.secrets_vault._corrupt_error and s_raw is not None:
                        self._record_confirmed_corruption_locked(
                            "secrets", s_raw, self.secrets_vault._corrupt_error
                        )
                        yield "corrupted_or_unreadable"
                        return
                    if revoked or (paired_state and prev_s_key is not None):
                        self._revoke_all_locked()

                t_raw = self.totp_vault._read_raw(self.totp_path)
                prev_t_key = self.totp_vault._last_store_key
                if (self.totp_path, t_raw) != prev_t_key or (
                    prev_state == "corrupted_or_unreadable"
                    and state in ("fresh_install", "plaintext_totp_only")
                ):
                    prev_t_kdf = self.totp_vault._master_kdf
                    self.totp_vault._apply_raw_locked(self.totp_path, t_raw, strict=False)
                    if paired_state and self.totp_vault._corrupt_error and t_raw is not None:
                        self._record_confirmed_corruption_locked(
                            "totp", t_raw, self.totp_vault._corrupt_error
                        )
                        yield "corrupted_or_unreadable"
                        return
                    if (
                        self.totp_vault._encrypted
                        and prev_t_kdf is not None
                        and self.totp_vault._master_kdf != prev_t_kdf
                    ) or (paired_state and prev_t_key is not None):
                        self._revoke_all_locked()
                if state == "missing_totp_partner":
                    self._totp_password_mismatch = False
                    if self._totp_sessions:
                        self._totp_sessions.clear()
                        if not self._vault_sessions:
                            self._revoke_all_locked()
                        else:
                            self._schedule_idle_timer_locked()
                    self.totp_vault._locked = True
                    self.totp_vault._clear_key_locked()
            yield state

    def _require_vault_session_locked(self, token: str | None) -> None:
        if not self._has_vault_session_locked(token):
            raise VaultLockedError("session_required")

    def _require_totp_session_locked(self, token: str | None) -> None:
        if not self._has_totp_session_locked(token):
            raise VaultLockedError("session_required")

    # --- Status (STRICT §20.1 & §22.1 session-first precedence) -----------

    def get_vault_status(self, session_token: str | None = None) -> dict[str, Any]:
        """Never extends idle deadline (polling-safe). Session-first precedence (§20.1)."""
        try:
            with self.paired_gate() as state:
                corrupted = state == "corrupted_or_unreadable"
                paired = state in (
                    "paired_encrypted",
                    "missing_totp_partner",
                    "missing_secrets_partner",
                )
                if corrupted:
                    return {
                        "encrypted": True,
                        "paired": True,
                        "locked": True,
                        "unlocked_for_client": False,
                        "corrupted": True,
                    }
                if state in ("fresh_install", "plaintext_totp_only", "encrypted_totp_only"):
                    return {
                        "initialized": False,
                        "needs_setup": True,
                        "setup_state": (
                            "state_b"
                            if state == "encrypted_totp_only"
                            else ("state_a" if state == "plaintext_totp_only" else "fresh")
                        ),
                        "encrypted": False,
                        "paired": False,
                        "locked": True,
                        "unlocked_for_client": False,
                        "totp_encrypted": state == "encrypted_totp_only",
                        "corrupted": False,
                        "reset_pending": bool(
                            state == "fresh_install"
                            and _lstat_optional(Path(self.reset_pending_path)) is not None
                        ),
                        **self._standalone_pw_op_fields(),
                    }
                # Session rule FIRST before exposing any paired recovery flags!
                if not self._has_vault_session_locked(session_token):
                    return {
                        "encrypted": True,
                        "paired": paired,
                        "locked": True,
                        "unlocked_for_client": False,
                        "corrupted": False,
                    }
                # Authenticated X-Vault-Session (only possible in paired_encrypted or missing_totp_partner)
                wt_count = 0
                if not self.secrets_vault._locked and self.secrets_vault._master_key is not None:
                    wt_count = self.secrets_vault.watchtower_summary_locked()["total_flagged"]
                has_rec = bool(
                    self.secrets_vault._recovery_block is not None
                    and (
                        state == "missing_totp_partner"
                        or self.totp_vault._recovery_block is not None
                    )
                )
                return {
                    "initialized": True,
                    "needs_setup": False,
                    "encrypted": True,
                    "paired": True,
                    "locked": False,
                    "unlocked_for_client": True,
                    "totp_password_mismatch": bool(
                        state == "paired_encrypted" and self._totp_password_mismatch
                    ),
                    "totp_missing": bool(state == "missing_totp_partner"),
                    "corrupted": False,
                    "has_recovery_key": has_rec,
                    "auto_lock_minutes": self.secrets_vault._auto_lock_minutes,
                    "settings_version": self._settings_version,
                    "item_count": len(self.secrets_vault._items),
                    "vault_count": len(self.secrets_vault._vaults),
                    "watchtower_count": wt_count,
                }
        except VaultCorruptionError:
            return {
                "encrypted": True,
                "paired": True,
                "locked": True,
                "unlocked_for_client": False,
                "corrupted": True,
            }

    def get_totp_status(
        self,
        session_token: str | None = None,
        pm: Any = None,
        *,
        totp_session_token: str | None = None,
        password_op_id: str | None = None,
    ) -> dict[str, Any]:
        """Caller-authorized AND store-unlocked paired /totp/status (§14.2, §16.1, §20.1)."""
        existing_secrets: set[str] | None = None
        result: dict[str, Any]
        try:
            with self.paired_gate() as state:
                paired_on_disk = self.is_paired_on_disk()
                entry_count = self.totp_vault._disk_entry_count
                corrupted = state == "corrupted_or_unreadable"
                if corrupted or state == "missing_secrets_partner":
                    if corrupted and not paired_on_disk:
                        # Standalone unpaired corrupt 2FA vault: preserve legacy status shape.
                        st = self.totp_vault.status()
                        existing_secrets = self.totp_vault.snapshot_existing_secrets()
                        result = {**st, "paired": False, "unsynced_profiles": 0}
                    else:
                        return {
                            "encrypted": True,
                            "paired": True,
                            "locked": True,
                            "unlocked_for_client": False,
                            "entry_count": entry_count,
                            "groups": [],
                            "unsynced_profiles": 0,
                            "corrupted": corrupted,
                        }
                elif state in ("fresh_install", "plaintext_totp_only", "encrypted_totp_only"):
                    # Standalone unpaired behavior preserved verbatim.
                    st = self.totp_vault.status()
                    existing_secrets = self.totp_vault.snapshot_existing_secrets()
                    result = {
                        **st,
                        "paired": False,
                        "unsynced_profiles": 0,
                        **self._standalone_pw_op_fields(password_op_id),
                    }
                else:
                    active_tok, has_vault = self._resolve_totp_caller_locked(
                        session_token, totp_session_token
                    )
                    if active_tok is None:
                        return {
                            "encrypted": True,
                            "paired": True,
                            "locked": True,
                            "unlocked_for_client": False,
                            "entry_count": entry_count,
                            "groups": [],
                            "unsynced_profiles": 0,
                            "corrupted": False,
                        }

                    totp_usable = (
                        state == "paired_encrypted"
                        and not self.totp_vault._locked
                        and not self._totp_password_mismatch
                        and self.totp_vault._corrupt_error is None
                    )
                    if totp_usable:
                        groups = sorted(
                            {e.group for e in self.totp_vault._entries.values() if e.group}
                        )
                        existing_secrets = self.totp_vault.snapshot_existing_secrets()
                        result = {
                            "encrypted": True,
                            "paired": True,
                            "locked": False,
                            "unlocked_for_client": True,
                            "entry_count": len(self.totp_vault._entries),
                            "groups": groups,
                            "unsynced_profiles": 0,
                            "totp_password_mismatch": False,
                            "totp_missing": False,
                            "corrupted": False,
                        }
                    elif has_vault:
                        # Authenticated X-Vault-Session while 2FA store is locked/degraded
                        return {
                            "encrypted": True,
                            "paired": True,
                            "locked": True,
                            "unlocked_for_client": False,
                            "entry_count": entry_count,
                            "groups": [],
                            "unsynced_profiles": 0,
                            "totp_password_mismatch": bool(
                                state == "paired_encrypted" and self._totp_password_mismatch
                            ),
                            "totp_missing": bool(state == "missing_totp_partner"),
                            "corrupted": False,
                        }
                    else:
                        return {
                            "encrypted": True,
                            "paired": True,
                            "locked": True,
                            "unlocked_for_client": False,
                            "entry_count": entry_count,
                            "groups": [],
                            "unsynced_profiles": 0,
                            "corrupted": False,
                        }
        except VaultCorruptionError:
            return {
                "encrypted": True,
                "paired": True,
                "locked": True,
                "unlocked_for_client": False,
                "entry_count": 0,
                "groups": [],
                "unsynced_profiles": 0,
                "corrupted": True,
            }
        # Query ProfileManager only after releasing paired_gate() / store locks to prevent AB-BA deadlocks.
        if pm is not None and existing_secrets is not None:
            result["unsynced_profiles"] = self.totp_vault.count_unsynced_profiles_for_secrets(
                pm, existing_secrets
            )
        return result

    # --- Setup / Unlock / Lock / Rotate / Resync --------------------------

    def setup(
        self,
        master_password: str,
        *,
        current_totp_password: str | None = None,
    ) -> dict[str, Any]:
        """Handle fresh_install, State A (plaintext TOTP), and genuine legacy State B."""
        if not isinstance(master_password, str) or len(master_password) < MIN_MASTER_PASSWORD_LEN:
            raise VaultValidationError("password_too_short", "master_password")

        tkey = self._throttle_key()
        self._throttle.check(tkey, self._clock())
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            with self.paired_gate() as state:
                if state == "corrupted_or_unreadable":
                    raise VaultConflictError(
                        self._corrupt_error or "vault_corrupted", code="vault_corrupted"
                    )
                if state == "missing_secrets_partner":
                    raise VaultConflictError("secrets_missing", code="secrets_missing")
                if state == "missing_totp_partner":
                    raise VaultConflictError("totp_missing", code="totp_missing")
                if state == "paired_encrypted":
                    raise VaultConflictError("Vault is already initialized", code="already_setup")

                # A crash after the final move can look like an unused vault.
                # Setup must never finish a reset by moving a still-public file.
                self._finish_pending_reset_before_fresh_write_locked()

                now = time.time()
                existing_totp_entries: dict[str, TotpEntry] = {}
                if state == "plaintext_totp_only":
                    self.totp_vault._apply_raw_locked(
                        self.totp_path, self.totp_vault._read_raw(self.totp_path), strict=True
                    )
                    existing_totp_entries = dict(self.totp_vault._entries)
                elif state == "encrypted_totp_only":
                    verify_pw = current_totp_password or master_password
                    raw_totp = self.totp_vault._read_raw(self.totp_path)
                    if raw_totp is None:
                        raise VaultConflictError("totp_missing", code="totp_missing")
                    try:
                        existing_totp_entries, _old_k, _old_kdf = (
                            self.totp_vault._decrypt_bytes_with_password(raw_totp, verify_pw)
                        )
                    except VaultPassphraseError:
                        self._throttle.record_failure(tkey, self._clock())
                        raise
                    self._throttle.reset(tkey)

                # Derive independent keys with distinct 16-byte salts for each file.
                s_salt = os.urandom(16)
                s_kdf = (
                    base64.b64encode(s_salt).decode("ascii"),
                    DEFAULT_SCRYPT_N,
                    DEFAULT_SCRYPT_R,
                    DEFAULT_SCRYPT_P,
                )
                s_key = derive_key(
                    master_password,
                    s_salt,
                    n=DEFAULT_SCRYPT_N,
                    r=DEFAULT_SCRYPT_R,
                    p=DEFAULT_SCRYPT_P,
                )

                t_salt = os.urandom(16)
                t_kdf = (
                    base64.b64encode(t_salt).decode("ascii"),
                    DEFAULT_SCRYPT_N,
                    DEFAULT_SCRYPT_R,
                    DEFAULT_SCRYPT_P,
                )
                t_key = derive_key(
                    master_password,
                    t_salt,
                    n=DEFAULT_SCRYPT_N,
                    r=DEFAULT_SCRYPT_R,
                    p=DEFAULT_SCRYPT_P,
                )

                default_vid = secrets.token_hex(6)
                vaults = {
                    default_vid: VaultFolder(
                        id=default_vid, name=DEFAULT_VAULT_NAME, created_at=now
                    )
                }
                items: dict[str, SecretItem] = {}

                recovery_key, rec_pub_bytes = generate_recovery_key()
                s_rec = seal_vault_key_for_recovery(s_key, rec_pub_bytes, aad=SECRETS_VAULT_AAD)
                t_rec = seal_vault_key_for_recovery(t_key, rec_pub_bytes, aad=TOTP_VAULT_AAD)

                s_bytes = self.secrets_vault._build_encrypted_bytes(
                    vaults,
                    items,
                    s_key,
                    s_kdf,
                    auto_lock_minutes=15,
                    now=now,
                    recovery_block=s_rec,
                )
                t_bytes = self.totp_vault._build_encrypted_bytes(
                    existing_totp_entries,
                    t_key,
                    t_kdf,
                    now=now,
                    recovery_block=t_rec,
                )
                m_bytes = _build_paired_marker_bytes(created_at=now)

                # 3-target atomic commit: secrets, totp, paired_marker (§14.1)
                commit_tx_targets(
                    op=f"setup_{state}",
                    journal_path=self.journal_path,
                    marker_path=self.marker_path,
                    targets=[
                        ("secrets", self.secrets_path, s_bytes),
                        ("totp", self.totp_path, t_bytes),
                        ("paired_marker", self.marker_path, m_bytes),
                    ],
                    fault_hook=self._fault_hook,
                )
                self.secrets_vault._apply_committed_encrypted_locked(
                    self.secrets_path,
                    s_bytes,
                    vaults,
                    items,
                    15,
                    s_key,
                    s_kdf,
                    recovery_block=s_rec,
                )
                self.totp_vault._apply_committed_encrypted_locked(
                    self.totp_path,
                    t_bytes,
                    existing_totp_entries,
                    t_key,
                    t_kdf,
                    recovery_block=t_rec,
                )
                self._totp_password_mismatch = False
                self._idle_policy_loaded = True
                self._disk_state = "paired_encrypted"
                self._throttle.reset(tkey)
                token = self._issue_session_locked(self._vault_sessions)
                return {
                    "session_token": token,
                    "paired": True,
                    "totp_entry_count": len(existing_totp_entries),
                    "recovery_key": recovery_key,
                    "has_recovery_key": True,
                }
        finally:
            _EXPENSIVE_OP_SEM.release()

    def unlock(self, master_password: str) -> dict[str, Any]:
        """Unlock paired vault; detects verified State F only after secrets decrypts."""
        tkey = self._throttle_key()
        self._throttle.check(tkey, self._clock())
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            with self.paired_gate() as state:
                if state == "corrupted_or_unreadable":
                    raise VaultConflictError(
                        self._corrupt_error or "vault_corrupted", code="vault_corrupted"
                    )
                if state == "missing_secrets_partner":
                    raise VaultConflictError("secrets_missing", code="secrets_missing")
                if state in ("fresh_install", "plaintext_totp_only", "encrypted_totp_only"):
                    raise VaultConflictError("Vault is not initialized", code="needs_setup")

                raw_s = self.secrets_vault._read_raw(self.secrets_path)
                if raw_s is None:
                    raise VaultConflictError("secrets_missing", code="secrets_missing")
                try:
                    vaults, items, auto_lock, s_key, s_kdf = (
                        self.secrets_vault._decrypt_bytes_with_password(raw_s, master_password)
                    )
                except VaultPassphraseError:
                    self._throttle.record_failure(tkey, self._clock())
                    raise
                except VaultCorruptionError as exc:
                    self._record_confirmed_corruption_locked("secrets", raw_s, str(exc))
                    raise VaultConflictError(str(exc), code="vault_corrupted") from exc

                # Keep decrypted Secrets strictly local until 2FA outcome is known (R3 #1).
                totp_result: tuple[dict[str, Any], bytes, tuple[str, int, int, int]] | None = None
                raw_t: bytes | None = None
                totp_mismatch = False
                totp_missing = state == "missing_totp_partner"
                if state == "paired_encrypted":
                    raw_t = self.totp_vault._read_raw(self.totp_path)
                    if raw_t is None:
                        totp_missing = True
                    else:
                        try:
                            totp_result = self.totp_vault._decrypt_bytes_with_password(
                                raw_t, master_password
                            )
                        except VaultPassphraseError:
                            # Verified State F ONLY!
                            totp_mismatch = True
                        except VaultCorruptionError as exc:
                            self._record_confirmed_corruption_locked("totp", raw_t, str(exc))
                            raise VaultConflictError(str(exc), code="vault_corrupted") from exc

                s_rec = self.secrets_vault._extract_recovery_block_from_raw(raw_s)
                self.secrets_vault._apply_committed_encrypted_locked(
                    self.secrets_path,
                    raw_s,
                    vaults,
                    items,
                    auto_lock,
                    s_key,
                    s_kdf,
                    recovery_block=s_rec,
                )
                self._idle_policy_loaded = True
                self._throttle.reset(tkey)
                if totp_result is not None and raw_t is not None:
                    entries, t_key, t_kdf = totp_result
                    t_rec = self.totp_vault._extract_recovery_block_from_raw(raw_t)
                    self.totp_vault._apply_committed_encrypted_locked(
                        self.totp_path,
                        raw_t,
                        entries,
                        t_key,
                        t_kdf,
                        recovery_block=t_rec,
                    )
                else:
                    if state == "paired_encrypted" and totp_missing:
                        self._disk_state = "missing_totp_partner"
                    self.totp_vault._locked = True
                    self.totp_vault._clear_key_locked()

                self._totp_password_mismatch = totp_mismatch
                token = self._issue_session_locked(self._vault_sessions)
                return {
                    "session_token": token,
                    "totp_password_mismatch": totp_mismatch,
                    "totp_missing": totp_missing,
                    "auto_lock_minutes": auto_lock,
                }
        finally:
            _EXPENSIVE_OP_SEM.release()

    def unlock_totp(self, password: str) -> dict[str, Any]:
        """Paired 2FA-only unlock: mints X-Totp-Session (never accepted on /vault/*)."""
        tkey = self._throttle_key()
        self._throttle.check(tkey, self._clock())
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            with self.paired_gate() as state:
                if state == "corrupted_or_unreadable":
                    raise VaultConflictError(
                        self._corrupt_error or "vault_corrupted", code="vault_corrupted"
                    )
                if state == "missing_secrets_partner":
                    raise VaultConflictError("secrets_missing", code="secrets_missing")
                if state == "missing_totp_partner":
                    raise VaultConflictError("totp_missing", code="totp_missing")
                if state in ("fresh_install", "plaintext_totp_only", "encrypted_totp_only"):
                    raise VaultConflictError("Vault is not initialized", code="needs_setup")
                raw_t = self.totp_vault._read_raw(self.totp_path)
                if raw_t is None:
                    raise VaultConflictError("totp_missing", code="totp_missing")
                try:
                    entries, t_key, t_kdf = self.totp_vault._decrypt_bytes_with_password(
                        raw_t, password
                    )
                except VaultPassphraseError:
                    self._throttle.record_failure(tkey, self._clock())
                    raise
                except VaultCorruptionError as exc:
                    self._record_confirmed_corruption_locked("totp", raw_t, str(exc))
                    raise VaultConflictError(str(exc), code="vault_corrupted") from exc
                t_rec = self.totp_vault._extract_recovery_block_from_raw(raw_t)
                self.totp_vault._apply_committed_encrypted_locked(
                    self.totp_path, raw_t, entries, t_key, t_kdf, recovery_block=t_rec
                )
                self._throttle.reset(tkey)
                token = self._issue_session_locked(self._totp_sessions)
                return {"totp_session_token": token, "unlocked_entries": len(entries)}
        finally:
            _EXPENSIVE_OP_SEM.release()

    def unlock_totp_direct(self, password: str) -> int:
        """Direct local unlock sharing throttle, semaphore, and expiring local session (#7)."""
        _paired, res = self.unlock_totp_api(password)
        return int(res["unlocked_entries"])

    def unlock_totp_api(self, password: str) -> tuple[bool, dict[str, Any]]:
        """Atomically dispatch paired vs standalone /totp/unlock inside paired_gate()."""
        with self.standalone_totp_op() as op_epoch:
            tkey = self._throttle_key()
            self._throttle.check(tkey, self._clock())
            if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
                raise VaultThrottleError(1)
            try:
                with self.paired_gate() as state:
                    paired_on_disk = self.is_paired_on_disk()
                    if state in (
                        "fresh_install",
                        "plaintext_totp_only",
                        "encrypted_totp_only",
                    ) or (state == "corrupted_or_unreadable" and not paired_on_disk):
                        if state == "corrupted_or_unreadable":
                            raise VaultCorruptionError(
                                self.totp_vault._corrupt_error
                                or self._corrupt_error
                                or "Corrupted 2FA vault"
                            )
                        if not self.totp_vault._encrypted:
                            return False, {"unlocked_entries": len(self.totp_vault._entries)}
                        self._check_standalone_op_epoch_locked(op_epoch)
                        try:
                            count = self.totp_vault._verify_and_decrypt_locked(password)
                        except VaultPassphraseError:
                            self._throttle.record_failure(tkey, self._clock())
                            raise
                        self._throttle.reset(tkey)
                        return False, {"unlocked_entries": count}
                    if state == "corrupted_or_unreadable":
                        raise VaultConflictError(
                            self._corrupt_error or "vault_corrupted", code="vault_corrupted"
                        )
                    if state == "missing_secrets_partner":
                        raise VaultConflictError("secrets_missing", code="secrets_missing")
                    if state == "missing_totp_partner":
                        raise VaultConflictError("totp_missing", code="totp_missing")
                    raw_t = self.totp_vault._read_raw(self.totp_path)
                    if raw_t is None:
                        raise VaultConflictError("totp_missing", code="totp_missing")
                    try:
                        entries, t_key, t_kdf = self.totp_vault._decrypt_bytes_with_password(
                            raw_t, password
                        )
                    except VaultPassphraseError:
                        self._throttle.record_failure(tkey, self._clock())
                        raise
                    except VaultCorruptionError as exc:
                        self._record_confirmed_corruption_locked("totp", raw_t, str(exc))
                        raise VaultConflictError(str(exc), code="vault_corrupted") from exc
                    t_rec = self.totp_vault._extract_recovery_block_from_raw(raw_t)
                    self.totp_vault._apply_committed_encrypted_locked(
                        self.totp_path, raw_t, entries, t_key, t_kdf, recovery_block=t_rec
                    )
                    self._throttle.reset(tkey)
                    token = self._issue_session_locked(self._totp_sessions)
                    return True, {"totp_session_token": token, "unlocked_entries": len(entries)}
            finally:
                _EXPENSIVE_OP_SEM.release()

    def lock_all(self) -> None:
        with self._lock, self.secrets_vault._lock, self.totp_vault._lock:
            self._revoke_all_locked()
            self._bump_standalone_lock_epoch_locked()

    @contextlib.contextmanager
    def authorized_totp_op(
        self,
        vault_session: str | None,
        totp_session: str | None,
        *,
        touch: bool = True,
    ):
        """Hold paired_gate() across authorization and the actual TOTP read/write (#6, #19)."""
        with self.paired_gate() as state:
            paired_on_disk = self.is_paired_on_disk()
            if state in (
                "fresh_install",
                "plaintext_totp_only",
                "encrypted_totp_only",
            ) or (state == "corrupted_or_unreadable" and not paired_on_disk):
                yield False
                return
            active, _is_vault = self._resolve_totp_caller_locked(vault_session, totp_session)
            if active is None:
                raise VaultLockedError("session_required")
            if state == "missing_totp_partner":
                raise VaultConflictError("totp_missing", code="totp_missing")
            if state == "paired_encrypted" and (
                self._totp_password_mismatch or self.totp_vault._locked
            ):
                raise VaultLockedError(
                    "totp_password_mismatch" if self._totp_password_mismatch else "totp_locked"
                )
            if touch:
                self._touch_session_locked(active)
            yield True

    def authorize_totp_route(
        self,
        vault_session: str | None,
        totp_session: str | None,
        *,
        touch: bool = True,
    ) -> bool:
        """Gate sensitive /api/v1/totp/* routes when paired; return False when standalone."""
        with self.authorized_totp_op(vault_session, totp_session, touch=touch) as paired:
            return paired

    def update_totp_password_authorized(
        self,
        vault_session: str | None,
        totp_session: str | None,
        current_password: str | None,
        new_password: str | None,
        *,
        remove: bool = False,
    ) -> None:
        """Early session check -> semaphore -> revalidate under paired_gate() (#6)."""
        with self.standalone_totp_op() as op_epoch:
            with self.authorized_totp_op(vault_session, totp_session, touch=False) as paired:
                if not paired:
                    self._check_standalone_password_op_locked(op_epoch)
            if remove:
                with self.authorized_totp_op(vault_session, totp_session, touch=True) as paired:
                    if paired:
                        raise VaultPairingError("Cannot remove master password while paired")
                    self._check_standalone_password_op_locked(op_epoch)
                    self.totp_vault.remove_master_password(current_password or "")
                return
            if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
                raise VaultThrottleError(1)
            try:
                with self.authorized_totp_op(vault_session, totp_session, touch=True) as paired:
                    if paired:
                        self._rotate_locked(
                            current_password or "", new_password or "", state=self._disk_state
                        )
                    else:
                        self._check_standalone_password_op_locked(op_epoch)
                        with self.totp_vault._run_write_tx_locked(disallow_when_paired=True):
                            self.totp_vault._set_standalone_master_password_locked(
                                new_password or "", current_password
                            )
            finally:
                _EXPENSIVE_OP_SEM.release()

    def export_totp_backup_authorized(
        self,
        vault_session: str | None,
        totp_session: str | None,
        passphrase: str,
    ) -> dict[str, Any]:
        """Revalidate session under gate, snapshot entries, then run Scrypt outside lock (#6)."""
        with self.authorized_totp_op(vault_session, totp_session, touch=True):
            if not isinstance(passphrase, str) or len(passphrase) < MIN_BACKUP_PASSPHRASE_LEN:
                raise ValueError(
                    f"Backup passphrase must be at least {MIN_BACKUP_PASSPHRASE_LEN} characters"
                )
            self.totp_vault._require_unlocked_locked()
            entry_dicts = [e.to_dict() for e in self.totp_vault._entries.values()]
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            from ..totp.vault import (
                _BACKUP_AAD,
                _BACKUP_FORMAT,
                _DEFAULT_SCRYPT_N,
                _DEFAULT_SCRYPT_P,
                _DEFAULT_SCRYPT_R,
            )
            from .crypto import (
                TOTP_BACKUP_MAX_DECODED_BYTES,
                TOTP_BACKUP_MAX_WIRE_BYTES,
            )

            salt = os.urandom(16)
            salt_b64 = base64.b64encode(salt).decode("ascii")
            key = derive_key(
                passphrase, salt, n=_DEFAULT_SCRYPT_N, r=_DEFAULT_SCRYPT_R, p=_DEFAULT_SCRYPT_P
            )
            plaintext = json.dumps(
                {"entries": entry_dicts}, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            nonce_b64, ct_b64 = encrypt_blob(plaintext, key, _BACKUP_AAD)
            envelope = {
                "format": _BACKUP_FORMAT,
                "version": FORMAT_VERSION,
                "encrypted": True,
                "kdf": {
                    "name": "scrypt",
                    "n": _DEFAULT_SCRYPT_N,
                    "r": _DEFAULT_SCRYPT_R,
                    "p": _DEFAULT_SCRYPT_P,
                    "salt": salt_b64,
                },
                "nonce": nonce_b64,
                "ciphertext": ct_b64,
                "entry_count": len(entry_dicts),
                "exported_at": time.time(),
            }
            check_backup_export_limits(
                plaintext,
                len(entry_dicts),
                envelope,
                max_decoded=TOTP_BACKUP_MAX_DECODED_BYTES,
                max_count=TOTP_BACKUP_MAX_ENTRIES,
                max_wire=TOTP_BACKUP_MAX_WIRE_BYTES,
            )
            return envelope
        finally:
            _EXPENSIVE_OP_SEM.release()

    def import_totp_backup_authorized(
        self,
        vault_session: str | None,
        totp_session: str | None,
        raw_payload: bytes | str | dict[str, Any],
        passphrase: str,
    ) -> dict[str, int]:
        """Early session check, decrypt outside gate, revalidate & merge inside gate (#6, #13)."""
        with self.authorized_totp_op(vault_session, totp_session, touch=False):
            pass
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            from ..totp.vault import _BACKUP_AAD, _BACKUP_FORMAT, _parse_entry_list
            from .crypto import TOTP_BACKUP_MAX_DECODED_BYTES

            if isinstance(raw_payload, dict):
                envelope = raw_payload
            else:
                try:
                    text = (
                        raw_payload.decode("utf-8")
                        if isinstance(raw_payload, bytes)
                        else raw_payload
                    )
                    envelope = json.loads(text)
                except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                    raise VaultCorruptionError(f"Invalid encrypted backup JSON: {exc}") from exc
            if not isinstance(envelope, dict) or envelope.get("format") != _BACKUP_FORMAT:
                raise VaultCorruptionError("File is not a valid RonC 2FA encrypted backup")
            ver = envelope.get("version")
            if type(ver) is not int or ver != FORMAT_VERSION:
                raise VaultCorruptionError("Unsupported 2FA backup format version")
            if envelope.get("encrypted") is not True:
                raise VaultCorruptionError("Backup file is not marked as encrypted")
            salt, n, r, p, _salt_b64 = parse_kdf_block(envelope)
            key = derive_key(passphrase, salt, n=n, r=r, p=p)
            plaintext = decrypt_blob(
                str(envelope.get("nonce") or ""),
                str(envelope.get("ciphertext") or ""),
                key,
                _BACKUP_AAD,
            )
            if len(plaintext) > TOTP_BACKUP_MAX_DECODED_BYTES:
                raise VaultValidationError("backup_too_large", "backup")
            try:
                payload = json.loads(plaintext.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise VaultCorruptionError(f"Corrupted backup payload: {exc}") from exc
            if not isinstance(payload, dict) or "entries" not in payload:
                raise VaultCorruptionError("Corrupted backup payload")
            incoming = _parse_entry_list(payload["entries"])
            if len(incoming) > TOTP_BACKUP_MAX_ENTRIES:
                raise VaultValidationError("totp_limit_exceeded", "totp_entries")
            if "entry_count" in envelope:
                raw_count = envelope["entry_count"]
                if type(raw_count) is not int or raw_count != len(incoming):
                    raise VaultCorruptionError("Backup entry_count does not match entries")

            with self.authorized_totp_op(vault_session, totp_session, touch=True) as paired:
                return self._merge_totp_backup_locked(incoming, paired=paired)
        finally:
            _EXPENSIVE_OP_SEM.release()

    def _merge_totp_backup_locked(
        self, incoming: dict[str, TotpEntry], *, paired: bool
    ) -> dict[str, int]:
        secrets_readable = (
            paired and not self.secrets_vault._locked and self.secrets_vault._corrupt_error is None
        )
        reserved = self._referenced_totp_ids_locked() if secrets_readable else frozenset()
        with self.totp_vault._run_write_tx_locked():
            return self.totp_vault._merge_imported_entries_locked(
                incoming,
                reserved_ids=reserved,
                preserve_incoming_ids=(not paired or secrets_readable),
            )

    def _referenced_totp_ids_locked(self) -> set[str]:
        if self.secrets_vault._locked or self.secrets_vault._corrupt_error is not None:
            return set()
        return {it.totp_entry_id for it in self.secrets_vault._items.values() if it.totp_entry_id}

    def _delete_totp_entry_locked(
        self,
        entry_id: str,
        *,
        paired: bool,
        expected_version: str | None = None,
        expected_state_token: str | None = None,
    ) -> bool:
        def _check_expected_locked() -> bool:
            self.totp_vault._require_unlocked_locked()
            entry = self.totp_vault._entries.get(entry_id)
            if entry is None:
                return False
            if expected_version is not None and not hmac.compare_digest(
                entry.row_version(), expected_version
            ):
                raise VaultConflictError("2FA entry changed before delete", code="entry_changed")
            if expected_state_token is not None and not hmac.compare_digest(
                self._store_state_token_locked(), expected_state_token
            ):
                raise VaultConflictError(
                    "2FA entry or linked vault items changed before delete",
                    code="entry_changed",
                )
            return True

        if not paired:
            with self.totp_vault._run_write_tx_locked():
                if not _check_expected_locked():
                    return False
                return self.totp_vault._delete_entry_single_store_locked(entry_id)
        self.totp_vault._require_unlocked_locked()
        if self._disk_state == "missing_secrets_partner":
            raise VaultConflictError("secrets_missing", code="secrets_missing")
        if self.secrets_vault._corrupt_error is not None:
            raise VaultConflictError("vault_corrupted", code="vault_corrupted")
        if self.secrets_vault._locked:
            raise VaultLockedError("vault_locked")
        with self.totp_vault._run_write_tx_locked():
            if not _check_expected_locked():
                return False
            refs = [
                iid for iid, it in self.secrets_vault._items.items() if it.totp_entry_id == entry_id
            ]
            if not refs:
                return self.totp_vault._delete_entry_single_store_locked(entry_id)

            ts = time.time()
            new_totp = {k: v for k, v in self.totp_vault._entries.items() if k != entry_id}
            new_items = dict(self.secrets_vault._items)
            self.secrets_vault._purge_expired_trash_into(new_items, ts)
            for iid, it in list(new_items.items()):
                if it.totp_entry_id == entry_id:
                    new_items[iid] = SecretItem(
                        **{**it.to_dict(), "totp_entry_id": None, "updated_at": ts}
                    )

            assert self.secrets_vault._master_key is not None
            assert self.secrets_vault._master_kdf is not None
            assert self.totp_vault._master_key is not None
            assert self.totp_vault._master_kdf is not None
            s_bytes = self.secrets_vault._build_encrypted_bytes(
                self.secrets_vault._vaults,
                new_items,
                self.secrets_vault._master_key,
                self.secrets_vault._master_kdf,
                auto_lock_minutes=self.secrets_vault._auto_lock_minutes,
                now=ts,
                recovery_block=self.secrets_vault._recovery_block,
            )
            t_bytes = self.totp_vault._build_encrypted_bytes(
                new_totp,
                self.totp_vault._master_key,
                self.totp_vault._master_kdf,
                now=ts,
                recovery_block=self.totp_vault._recovery_block,
            )
            commit_tx_targets(
                op="delete_totp_entry",
                journal_path=self.journal_path,
                marker_path=self.marker_path,
                targets=[
                    ("secrets", self.secrets_path, s_bytes),
                    ("totp", self.totp_path, t_bytes),
                ],
                invariant_marker_sha256=sha256_file(self.marker_path),
                fault_hook=self._fault_hook,
            )
            self.totp_vault._apply_committed_encrypted_locked(
                self.totp_path,
                t_bytes,
                new_totp,
                self.totp_vault._master_key,
                self.totp_vault._master_kdf,
                recovery_block=self.totp_vault._recovery_block,
            )
            self.secrets_vault._apply_committed_encrypted_locked(
                self.secrets_path,
                s_bytes,
                self.secrets_vault._vaults,
                new_items,
                self.secrets_vault._auto_lock_minutes,
                self.secrets_vault._master_key,
                self.secrets_vault._master_kdf,
                recovery_block=self.secrets_vault._recovery_block,
            )
            return True

    def delete_totp_entry_authorized(
        self,
        vault_session: str | None,
        totp_session: str | None,
        entry_id: str,
    ) -> bool:
        """Delete a 2FA entry; when paired and linked, atomically unlink Secrets items first."""
        with self.authorized_totp_op(vault_session, totp_session, touch=True) as paired:
            return self._delete_totp_entry_locked(entry_id, paired=paired)

    def touch_session(self, session_token: str | None) -> bool:
        with self._lock, self.secrets_vault._lock, self.totp_vault._lock:
            self._expire_sessions_locked()
            if not (
                self._has_vault_session_locked(session_token)
                or self._has_totp_session_locked(session_token)
            ):
                return False
            self._touch_session_locked(session_token)
            return True

    def touch_vault_session(self, session_token: str | None) -> None:
        """Explicit user-interaction keepalive strictly for X-Vault-Session."""
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)

    def _rotate_locked(self, current_password: str, new_password: str, *, state: str) -> None:
        if not isinstance(new_password, str) or len(new_password) < MIN_MASTER_PASSWORD_LEN:
            raise VaultValidationError("password_too_short", "new_password")
        if state == "corrupted_or_unreadable":
            raise VaultConflictError(
                self._corrupt_error or "vault_corrupted", code="vault_corrupted"
            )
        if state == "missing_secrets_partner":
            raise VaultPairingError("secrets_missing")
        if state == "missing_totp_partner":
            raise VaultPairingError("totp_missing")
        if state != "paired_encrypted":
            raise VaultPairingError("Vault is not paired")

        tkey = self._throttle_key()
        self._throttle.check(tkey, self._clock())

        raw_s = self.secrets_vault._read_raw(self.secrets_path)
        raw_t = self.totp_vault._read_raw(self.totp_path)
        if raw_s is None or raw_t is None:
            raise VaultPairingError("Paired vault file missing")
        try:
            vaults, items, auto_lock, _sk, _skdf = self.secrets_vault._decrypt_bytes_with_password(
                raw_s, current_password
            )
        except VaultPassphraseError:
            self._throttle.record_failure(tkey, self._clock())
            raise
        except VaultCorruptionError as exc:
            self._record_confirmed_corruption_locked("secrets", raw_s, str(exc))
            raise VaultConflictError(str(exc), code="vault_corrupted") from exc
        try:
            entries, _tk, _tkdf = self.totp_vault._decrypt_bytes_with_password(
                raw_t, current_password
            )
        except VaultPassphraseError:
            self._throttle.record_failure(tkey, self._clock())
            raise
        except VaultCorruptionError as exc:
            self._record_confirmed_corruption_locked("totp", raw_t, str(exc))
            raise VaultConflictError(str(exc), code="vault_corrupted") from exc
        self._throttle.reset(tkey)

        inv_marker_sha = sha256_file(self.marker_path)
        now = time.time()
        self.secrets_vault._purge_expired_trash_into(items, now)
        s_salt = os.urandom(16)
        s_kdf = (
            base64.b64encode(s_salt).decode("ascii"),
            DEFAULT_SCRYPT_N,
            DEFAULT_SCRYPT_R,
            DEFAULT_SCRYPT_P,
        )
        s_key = derive_key(new_password, s_salt)
        t_salt = os.urandom(16)
        t_kdf = (
            base64.b64encode(t_salt).decode("ascii"),
            DEFAULT_SCRYPT_N,
            DEFAULT_SCRYPT_R,
            DEFAULT_SCRYPT_P,
        )
        t_key = derive_key(new_password, t_salt)

        existing_s_rec = self.secrets_vault._extract_recovery_block_from_raw(raw_s)
        s_rec: dict[str, str] | None = None
        t_rec: dict[str, str] | None = None
        if existing_s_rec is not None:
            rec_pub_bytes = base64.b64decode(existing_s_rec["pub"], validate=True)
            s_rec = seal_vault_key_for_recovery(s_key, rec_pub_bytes, aad=SECRETS_VAULT_AAD)
            t_rec = seal_vault_key_for_recovery(t_key, rec_pub_bytes, aad=TOTP_VAULT_AAD)

        s_bytes = self.secrets_vault._build_encrypted_bytes(
            vaults,
            items,
            s_key,
            s_kdf,
            auto_lock_minutes=auto_lock,
            now=now,
            recovery_block=s_rec,
        )
        t_bytes = self.totp_vault._build_encrypted_bytes(
            entries, t_key, t_kdf, now=now, recovery_block=t_rec
        )

        commit_tx_targets(
            op="rotate_master_password",
            journal_path=self.journal_path,
            marker_path=self.marker_path,
            targets=[
                ("secrets", self.secrets_path, s_bytes),
                ("totp", self.totp_path, t_bytes),
            ],
            invariant_marker_sha256=inv_marker_sha,
            fault_hook=self._fault_hook,
        )
        # §12.2 #2: Rotation revokes ALL sessions and wipes RAM keys (clean fresh unlock required).
        self._revoke_all_locked()
        self._bump_standalone_lock_epoch_locked()
        self.secrets_vault._last_store_key = (self.secrets_path, s_bytes)
        self.totp_vault._last_store_key = (self.totp_path, t_bytes)

    def rotate_master_password(
        self, session_token: str | None, current_password: str, new_password: str
    ) -> None:
        # Session check FIRST before acquiring _EXPENSIVE_OP_SEM (§20.1, P1 #1).
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            with self.paired_gate() as state:
                self._require_vault_session_locked(session_token)
                self._rotate_locked(current_password, new_password, state=state)
        finally:
            _EXPENSIVE_OP_SEM.release()

    def rotate_master_password_direct(self, current_password: str, new_password: str) -> None:
        """Direct local rotation entrypoint routed through the coordinator."""
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            with self.paired_gate() as state:
                self._rotate_locked(current_password, new_password, state=state)
        finally:
            _EXPENSIVE_OP_SEM.release()

    def resync_totp(
        self,
        session_token: str | None,
        master_password: str,
        old_totp_password: str,
    ) -> dict[str, Any]:
        """Re-key mismatched 2FA store to active unified Master Password (verified State F only)."""
        # Session check FIRST before acquiring _EXPENSIVE_OP_SEM (§20.1, P1 #1).
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            with self.paired_gate() as state:
                # Session rule FIRST (§20.1)!
                self._require_vault_session_locked(session_token)
                if state == "missing_totp_partner":
                    raise VaultConflictError("totp_missing", code="totp_missing")
                if state != "paired_encrypted" or not self._totp_password_mismatch:
                    raise VaultConflictError("totp_already_synced", code="totp_already_synced")

                tkey = self._throttle_key()
                self._throttle.check(tkey, self._clock())

                raw_s = self.secrets_vault._read_raw(self.secrets_path)
                raw_t = self.totp_vault._read_raw(self.totp_path)
                if raw_s is None or raw_t is None:
                    raise VaultConflictError("totp_missing", code="totp_missing")
                try:
                    # Verify BOTH passwords; never retain raw passwords in RAM.
                    self.secrets_vault._decrypt_bytes_with_password(raw_s, master_password)
                except VaultPassphraseError:
                    self._throttle.record_failure(tkey, self._clock())
                    raise
                except VaultCorruptionError as exc:
                    self._record_confirmed_corruption_locked("secrets", raw_s, str(exc))
                    raise VaultConflictError(str(exc), code="vault_corrupted") from exc
                try:
                    entries, _old_tk, _old_kdf = self.totp_vault._decrypt_bytes_with_password(
                        raw_t, old_totp_password
                    )
                except VaultPassphraseError:
                    self._throttle.record_failure(tkey, self._clock())
                    raise
                except VaultCorruptionError as exc:
                    self._record_confirmed_corruption_locked("totp", raw_t, str(exc))
                    raise VaultConflictError(str(exc), code="vault_corrupted") from exc
                self._throttle.reset(tkey)

                inv_marker_sha = sha256_file(self.marker_path)
                now = time.time()
                t_salt = os.urandom(16)
                t_kdf = (
                    base64.b64encode(t_salt).decode("ascii"),
                    DEFAULT_SCRYPT_N,
                    DEFAULT_SCRYPT_R,
                    DEFAULT_SCRYPT_P,
                )
                t_key = derive_key(master_password, t_salt)
                existing_s_rec = self.secrets_vault._extract_recovery_block_from_raw(raw_s)
                t_rec: dict[str, str] | None = None
                if existing_s_rec is not None:
                    rec_pub_bytes = base64.b64decode(existing_s_rec["pub"], validate=True)
                    t_rec = seal_vault_key_for_recovery(t_key, rec_pub_bytes, aad=TOTP_VAULT_AAD)
                t_bytes = self.totp_vault._build_encrypted_bytes(
                    entries, t_key, t_kdf, now=now, recovery_block=t_rec
                )

                commit_tx_targets(
                    op="resync_totp",
                    journal_path=self.journal_path,
                    marker_path=self.marker_path,
                    targets=[
                        ("secrets", self.secrets_path, raw_s),
                        ("totp", self.totp_path, t_bytes),
                    ],
                    invariant_marker_sha256=inv_marker_sha,
                    fault_hook=self._fault_hook,
                )
                self.totp_vault._apply_committed_encrypted_locked(
                    self.totp_path, t_bytes, entries, t_key, t_kdf, recovery_block=t_rec
                )
                self._totp_password_mismatch = False
                # Revoke any X-Totp-Session minted with the old mismatched password (§10.2, §12.2, P2 #2).
                self._totp_sessions.clear()
                self._touch_session_locked(session_token)
                return {"resynced": True, "entry_count": len(entries)}
        finally:
            _EXPENSIVE_OP_SEM.release()

    def generate_recovery_key_for_vault(
        self, session_token: str | None, current_password: str
    ) -> dict[str, Any]:
        """Generate or rotate the paired vault's X25519 Recovery Key while keeping caller active."""
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            with self.paired_gate() as state:
                self._require_vault_session_locked(session_token)
                if state == "corrupted_or_unreadable":
                    raise VaultConflictError(
                        self._corrupt_error or "vault_corrupted", code="vault_corrupted"
                    )
                if state == "missing_secrets_partner":
                    raise VaultPairingError("secrets_missing")
                if state == "missing_totp_partner":
                    raise VaultPairingError("totp_missing")
                if state != "paired_encrypted":
                    raise VaultPairingError("Vault is not paired")
                if self._totp_password_mismatch:
                    raise VaultConflictError(
                        "totp_password_mismatch", code="totp_password_mismatch"
                    )

                tkey = self._throttle_key()
                self._throttle.check(tkey, self._clock())

                raw_s = self.secrets_vault._read_raw(self.secrets_path)
                raw_t = self.totp_vault._read_raw(self.totp_path)
                if raw_s is None or raw_t is None:
                    raise VaultPairingError("Paired vault file missing")
                try:
                    vaults, items, auto_lock, _sk, _skdf = (
                        self.secrets_vault._decrypt_bytes_with_password(raw_s, current_password)
                    )
                except VaultPassphraseError:
                    self._throttle.record_failure(tkey, self._clock())
                    raise
                except VaultCorruptionError as exc:
                    self._record_confirmed_corruption_locked("secrets", raw_s, str(exc))
                    raise VaultConflictError(str(exc), code="vault_corrupted") from exc
                try:
                    entries, _tk, _tkdf = self.totp_vault._decrypt_bytes_with_password(
                        raw_t, current_password
                    )
                except VaultPassphraseError:
                    self._throttle.record_failure(tkey, self._clock())
                    raise
                except VaultCorruptionError as exc:
                    self._record_confirmed_corruption_locked("totp", raw_t, str(exc))
                    raise VaultConflictError(str(exc), code="vault_corrupted") from exc
                self._throttle.reset(tkey)

                inv_marker_sha = sha256_file(self.marker_path)
                now = time.time()
                self.secrets_vault._purge_expired_trash_into(items, now)

                recovery_key, rec_pub_bytes = generate_recovery_key()
                s_salt = os.urandom(16)
                s_kdf = (
                    base64.b64encode(s_salt).decode("ascii"),
                    DEFAULT_SCRYPT_N,
                    DEFAULT_SCRYPT_R,
                    DEFAULT_SCRYPT_P,
                )
                s_key = derive_key(current_password, s_salt)
                s_rec = seal_vault_key_for_recovery(s_key, rec_pub_bytes, aad=SECRETS_VAULT_AAD)

                t_salt = os.urandom(16)
                t_kdf = (
                    base64.b64encode(t_salt).decode("ascii"),
                    DEFAULT_SCRYPT_N,
                    DEFAULT_SCRYPT_R,
                    DEFAULT_SCRYPT_P,
                )
                t_key = derive_key(current_password, t_salt)
                t_rec = seal_vault_key_for_recovery(t_key, rec_pub_bytes, aad=TOTP_VAULT_AAD)

                s_bytes = self.secrets_vault._build_encrypted_bytes(
                    vaults,
                    items,
                    s_key,
                    s_kdf,
                    auto_lock_minutes=auto_lock,
                    now=now,
                    recovery_block=s_rec,
                )
                t_bytes = self.totp_vault._build_encrypted_bytes(
                    entries, t_key, t_kdf, now=now, recovery_block=t_rec
                )
                commit_tx_targets(
                    op="rotate_recovery_key",
                    journal_path=self.journal_path,
                    marker_path=self.marker_path,
                    targets=[
                        ("secrets", self.secrets_path, s_bytes),
                        ("totp", self.totp_path, t_bytes),
                    ],
                    invariant_marker_sha256=inv_marker_sha,
                    fault_hook=self._fault_hook,
                )
                self.secrets_vault._apply_committed_encrypted_locked(
                    self.secrets_path,
                    s_bytes,
                    vaults,
                    items,
                    auto_lock,
                    s_key,
                    s_kdf,
                    recovery_block=s_rec,
                )
                self.totp_vault._apply_committed_encrypted_locked(
                    self.totp_path,
                    t_bytes,
                    entries,
                    t_key,
                    t_kdf,
                    recovery_block=t_rec,
                )
                # Keep ONLY caller's session alive so they can copy/download the Emergency Kit.
                caller_rec = self._lookup_valid_session_locked(session_token, self._vault_sessions)
                self._generation += 1
                self._vault_sessions.clear()
                self._totp_sessions.clear()
                if caller_rec is not None:
                    caller_rec.generation = self._generation
                    self._vault_sessions[caller_rec.token_hash] = caller_rec
                    self._touch_session_locked(session_token)
                return {"recovery_key": recovery_key, "has_recovery_key": True}
        finally:
            _EXPENSIVE_OP_SEM.release()

    def recover_with_recovery_key(self, recovery_key: str, new_password: str) -> dict[str, Any]:
        """Reset Master Password using the X25519 Recovery Key without losing vault data."""
        if not isinstance(new_password, str) or len(new_password) < MIN_MASTER_PASSWORD_LEN:
            raise VaultValidationError("password_too_short", "new_password")
        # Validate checksum & syntax before acquiring throttle/semaphore.
        normalize_recovery_key(recovery_key)

        tkey = self._throttle_key()
        self._throttle.check(tkey, self._clock())
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            with self.paired_gate() as state:
                if state == "corrupted_or_unreadable":
                    raise VaultConflictError(
                        self._corrupt_error or "vault_corrupted", code="vault_corrupted"
                    )
                if state == "missing_secrets_partner":
                    raise VaultConflictError("secrets_missing", code="secrets_missing")
                if state in ("fresh_install", "plaintext_totp_only", "encrypted_totp_only"):
                    raise VaultConflictError("Vault is not initialized", code="needs_setup")

                raw_s = self.secrets_vault._read_raw(self.secrets_path)
                if raw_s is None:
                    raise VaultConflictError("secrets_missing", code="secrets_missing")
                try:
                    vaults, items, auto_lock, _sk, _skdf, rec_pub_bytes = (
                        self.secrets_vault._decrypt_bytes_with_recovery_key(raw_s, recovery_key)
                    )
                except VaultPassphraseError:
                    self._throttle.record_failure(tkey, self._clock())
                    raise
                except VaultCorruptionError as exc:
                    self._record_confirmed_corruption_locked("secrets", raw_s, str(exc))
                    raise VaultConflictError(str(exc), code="vault_corrupted") from exc

                now = time.time()
                self.secrets_vault._purge_expired_trash_into(items, now)
                s_salt = os.urandom(16)
                s_kdf = (
                    base64.b64encode(s_salt).decode("ascii"),
                    DEFAULT_SCRYPT_N,
                    DEFAULT_SCRYPT_R,
                    DEFAULT_SCRYPT_P,
                )
                s_key = derive_key(new_password, s_salt)
                s_rec = seal_vault_key_for_recovery(s_key, rec_pub_bytes, aad=SECRETS_VAULT_AAD)
                s_bytes = self.secrets_vault._build_encrypted_bytes(
                    vaults,
                    items,
                    s_key,
                    s_kdf,
                    auto_lock_minutes=auto_lock,
                    now=now,
                    recovery_block=s_rec,
                )

                totp_recovered = False
                if state == "paired_encrypted":
                    raw_t = self.totp_vault._read_raw(self.totp_path)
                    if raw_t is None:
                        atomic_write_bytes(self.secrets_path, s_bytes, prefix=".secrets_vault_")
                        self.secrets_vault._last_store_key = (self.secrets_path, s_bytes)
                    else:
                        t_bytes_to_write = raw_t
                        try:
                            entries, _tk, _tkdf, t_pub = (
                                self.totp_vault._decrypt_bytes_with_recovery_key(
                                    raw_t, recovery_key
                                )
                            )
                        except VaultPassphraseError:
                            # 2FA had no matching recovery block: keep raw_t untouched (State F).
                            totp_recovered = False
                        except VaultCorruptionError as exc:
                            self._record_confirmed_corruption_locked("totp", raw_t, str(exc))
                            raise VaultConflictError(str(exc), code="vault_corrupted") from exc
                        else:
                            t_salt = os.urandom(16)
                            t_kdf = (
                                base64.b64encode(t_salt).decode("ascii"),
                                DEFAULT_SCRYPT_N,
                                DEFAULT_SCRYPT_R,
                                DEFAULT_SCRYPT_P,
                            )
                            t_key = derive_key(new_password, t_salt)
                            t_rec = seal_vault_key_for_recovery(t_key, t_pub, aad=TOTP_VAULT_AAD)
                            t_bytes_to_write = self.totp_vault._build_encrypted_bytes(
                                entries, t_key, t_kdf, now=now, recovery_block=t_rec
                            )
                            totp_recovered = True

                        inv_marker_sha = sha256_file(self.marker_path)
                        commit_tx_targets(
                            op="recover_master_password",
                            journal_path=self.journal_path,
                            marker_path=self.marker_path,
                            targets=[
                                ("secrets", self.secrets_path, s_bytes),
                                ("totp", self.totp_path, t_bytes_to_write),
                            ],
                            invariant_marker_sha256=inv_marker_sha,
                            fault_hook=self._fault_hook,
                        )
                        self.secrets_vault._last_store_key = (self.secrets_path, s_bytes)
                        self.totp_vault._last_store_key = (self.totp_path, t_bytes_to_write)
                else:
                    atomic_write_bytes(self.secrets_path, s_bytes, prefix=".secrets_vault_")
                    self.secrets_vault._last_store_key = (self.secrets_path, s_bytes)

                self._throttle.reset(tkey)
                self._revoke_all_locked()
                self._bump_standalone_lock_epoch_locked()
                return {"recovered": True, "totp_recovered": bool(totp_recovered)}
        finally:
            _EXPENSIVE_OP_SEM.release()

    def _reset_clear_state_locked(self) -> None:
        self._confirmed_corrupt_files.clear()
        self._corrupt_error = None
        self.secrets_vault._corrupt_error = None
        self.totp_vault._corrupt_error = None
        self._revoke_all_locked()
        self._bump_standalone_lock_epoch_locked()
        self._disk_state = "fresh_install"
        self.secrets_vault._last_store_key = None
        self.totp_vault._last_store_key = None
        self.totp_vault._encrypted = False
        self.totp_vault._locked = False
        self.secrets_vault._disk_item_count = 0
        self.secrets_vault._disk_vault_count = 0
        self.totp_vault._disk_entry_count = 0
        self._throttle.reset(self._throttle_key())

    def _finish_pending_reset_before_fresh_write_locked(self) -> None:
        """Finish a verified last-claim pending reset before writing a fresh vault or 2FA store."""
        base_dir = Path(os.path.abspath(self.secrets_path)).parent
        try:
            self._finish_pending_reset_locked(base_dir, before_setup=True)
        except OSError as exc:
            raise VaultConflictError(
                "Cannot verify pending reset", code="reset_unverified"
            ) from exc

    def _finish_pending_reset_locked(
        self,
        base_dir: Path,
        *,
        expected: dict[str, Any] | None = None,
        paired: bool = False,
        before_setup: bool = False,
    ) -> str | None:
        """Only absence or a stale record beside a replacement pair permits a new archive."""
        pending_path = base_dir / RESET_PENDING_NAME
        conflict = VaultConflictError("Cannot verify pending reset", code="reset_unverified")
        pending_stat = _lstat_optional(pending_path)
        if pending_stat is None and expected is None:
            return None
        if pending_stat is None or not stat.S_ISREG(pending_stat.st_mode):
            raise conflict
        try:
            doc = json.loads(_read_regular_nofollow(pending_path).decode("utf-8"))
        except ValueError as exc:
            raise conflict from exc
        if (
            not isinstance(doc, dict)
            or (expected is not None and doc != expected)
            or doc.get("format") != RESET_PENDING_FORMAT
            or type(doc.get("version")) is not int
            or doc.get("version") != FORMAT_VERSION
        ):
            raise conflict
        archive_name = doc.get("archive_name")
        entries = doc.get("entries")
        if (
            not isinstance(archive_name, str)
            or not _ARCHIVE_DIR_RE.fullmatch(archive_name)
            or not isinstance(entries, list)
            or not entries
        ):
            raise conflict
        archive_dir = base_dir / archive_name

        exact_core_paths = {
            "secrets": Path(os.path.abspath(self.secrets_path)),
            "totp": Path(os.path.abspath(self.totp_path)),
            "marker": Path(os.path.abspath(self.marker_path)),
            "journal": Path(os.path.abspath(self.journal_path)),
        }
        sources: dict[str, Path] = {}
        used_dst_names: set[str] = set()
        for rec in entries:
            if not isinstance(rec, dict):
                raise conflict
            role = rec.get("role")
            raw_src = rec.get("src")
            dst_name = rec.get("dst_name")
            is_symlink = rec.get("is_symlink")
            if (
                not isinstance(role, str)
                or role in sources
                or not isinstance(raw_src, str)
                or not raw_src
                or not isinstance(dst_name, str)
                or not dst_name
                or "/" in dst_name
                or "\\" in dst_name
                or dst_name in (".", "..")
                or dst_name in used_dst_names
                or type(is_symlink) is not bool
            ):
                raise conflict
            used_dst_names.add(dst_name)
            src = Path(os.path.abspath(raw_src))
            if role in exact_core_paths:
                if not _paths_match(src, exact_core_paths[role]):
                    raise conflict
            elif role in {"stage_secrets", "stage_totp", "stage_paired_marker"}:
                target = role.removeprefix("stage_")
                core = exact_core_paths["marker" if target == "paired_marker" else target]
                if not _paths_match(src, core.parent / src.name):
                    raise conflict
                if not re.fullmatch(r"\.tx-[0-9a-f]{16}-" + target + r"\.tmp", src.name):
                    raise conflict
            else:
                raise conflict
            sources[role] = src
            if is_symlink:
                if not isinstance(rec.get("link_target"), str):
                    raise conflict
            elif not _is_hex_len(rec.get("sha256"), 64):
                raise conflict

        def matches(path: Path, rec: dict[str, Any], st: os.stat_result) -> bool:
            if rec["is_symlink"]:
                return stat.S_ISLNK(st.st_mode) and os.readlink(path) == rec["link_target"]
            return stat.S_ISREG(st.st_mode) and _sha256_regular_nofollow(path) == rec["sha256"]

        def identity(st: os.stat_result) -> tuple[int, ...]:
            return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

        def verify_archive(records) -> None:
            ast = _lstat_optional(archive_dir)
            if (
                ast is None
                or not stat.S_ISDIR(ast.st_mode)
                or (os.name != "nt" and ast.st_mode & 0o077)
            ):
                raise conflict
            for record in records:
                dst = archive_dir / record["dst_name"]
                dst_stat = _lstat_optional(dst)
                if dst_stat is None or not matches(dst, record, dst_stat):
                    raise conflict

        def verify_pending() -> None:
            if identity(os.lstat(pending_path)) != identity(pending_stat):
                raise conflict

        # A private slot beside each source works even when 2FA lives on another volume.
        # Its deterministic name also makes a crash after rename resumable.
        slots = {
            role: src.parent / f".ronc-{archive_name}-{role}" / "original"
            for role, src in sources.items()
        }
        claimed: set[str] = set()
        snapshots: dict[str, tuple[int, ...]] = {}
        empty_slot_dirs: list[Path] = []
        changed = {
            role
            for role, path in exact_core_paths.items()
            if role not in sources and _lstat_optional(path) is not None
        }
        for rec in entries:
            role = rec["role"]
            src = sources[role]
            st = _lstat_optional(src)
            slot = slots[role]
            parent = _lstat_optional(slot.parent)
            if parent is not None:
                if not stat.S_ISDIR(parent.st_mode) or (os.name != "nt" and parent.st_mode & 0o077):
                    raise conflict
                held = _lstat_optional(slot)
                if held is not None:
                    if not matches(slot, rec, held):
                        raise conflict
                    claimed.add(role)
            if st is not None:
                if not matches(src, rec, st):
                    changed.add(role)
                elif role in claimed and role != "marker":
                    # A restored copy of an old partner is not a distinct new pair.
                    raise conflict
                snapshots[role] = identity(st)
            if parent is not None and role not in claimed:
                empty_slot_dirs.append(slot.parent)

        if before_setup and (snapshots or changed):
            raise conflict
        # Only a distinct replacement pair can retire a previous reset. A
        # marker is reproducible; any old data claim still needs a verified copy.
        stale = expected is None and paired and {"secrets", "totp"} <= changed
        if changed and not stale:
            raise conflict
        require_archive = not stale or bool(claimed - {"marker"})
        if require_archive:
            verify_archive(entries)
        verify_pending()
        for slot_dir in empty_slot_dirs:
            os.rmdir(slot_dir)
            fsync_dir(slot_dir.parent)

        def priority(rec: dict[str, Any]) -> int:
            role = rec["role"]
            if role.startswith("stage_"):
                return 1
            return {"journal": 0, "secrets": 2, "totp": 2, "marker": 3}[role]

        def check_absent(paths) -> None:
            if any(_lstat_optional(path) is not None for path in paths):
                raise conflict

        ordered = sorted(entries, key=priority)
        for rec in () if stale else ordered:
            role = rec["role"]
            if role == "marker":
                check_absent([exact_core_paths["secrets"], exact_core_paths["totp"]])
            if role not in snapshots and role not in claimed:
                continue
            src, slot = sources[role], slots[role]
            if role not in claimed:
                cur_st = os.lstat(src)
                if not matches(src, rec, cur_st) or identity(cur_st) != snapshots[role]:
                    raise conflict
                _ensure_private_archive_dir(slot.parent)
                _rename_claim_file(src, slot)
                fsync_dir(slot.parent)
                fsync_dir(src.parent)
            # Never unlink a public path after a check. Verify the instance we actually
            # moved, and never overwrite a writer that has since recreated the source.
            held = os.lstat(slot)
            if not matches(slot, rec, held) or (
                role in snapshots and (held.st_dev, held.st_ino) != snapshots[role][:2]
            ):
                # Restore without clobbering. If links are unsupported or the path
                # is occupied, the private slot and pending record retain the data.
                if stat.S_ISREG(held.st_mode):
                    with contextlib.suppress(OSError):
                        os.link(slot, src, follow_symlinks=False)
                        fsync_dir(src.parent)
                raise conflict
            check_absent([src])
            if role not in claimed:
                verify_archive([rec])
                claimed.add(role)

        # Keep every original until the last (possibly retried) rename has
        # finished. A previous destination may have changed during that wait.
        public_paths = set(exact_core_paths.values()) | set(sources.values())
        if not stale:
            check_absent(public_paths)
            verify_archive(entries)
        verify_pending()
        for rec in ordered:
            role = rec["role"]
            if role not in claimed:
                continue
            slot = slots[role]
            if not matches(slot, rec, os.lstat(slot)):
                raise conflict
            if require_archive:
                verify_archive([rec])
            os.unlink(slot)
            os.rmdir(slot.parent)
            fsync_dir(slot.parent.parent)
        if require_archive:
            verify_archive(entries)
        if not stale:
            check_absent(public_paths)
        verify_pending()
        os.unlink(pending_path)
        fsync_dir(base_dir)
        return None if stale else archive_name

    def reset_archive(self, confirm_text: str) -> dict[str, Any]:
        """Archive paired vault files into a private 0700 directory before removing originals."""
        if not isinstance(confirm_text, str) or confirm_text != "RESET":
            raise VaultValidationError("invalid_confirmation", "confirm_text")
        with self.paired_gate() as state:
            base_dir = Path(os.path.abspath(self.secrets_path)).parent
            resumed_name = self._finish_pending_reset_locked(
                base_dir, paired=state == "paired_encrypted"
            )
            if resumed_name is not None:
                self._reset_clear_state_locked()
                return {"reset": True, "archive_name": resumed_name}

            if not self.is_paired_on_disk() and state in (
                "fresh_install",
                "plaintext_totp_only",
                "encrypted_totp_only",
            ):
                raise VaultConflictError("Vault is not initialized", code="needs_setup")

            candidates: list[tuple[str, Path]] = [
                ("secrets", Path(os.path.abspath(self.secrets_path))),
                ("totp", Path(os.path.abspath(self.totp_path))),
                ("marker", Path(os.path.abspath(self.marker_path))),
            ]
            jpath = Path(os.path.abspath(self.journal_path))
            if _lstat_optional(jpath) is not None:
                if not os.path.islink(jpath):
                    with contextlib.suppress(VaultCorruptionError):
                        parsed = _parse_and_validate_tx_journal(
                            journal_path=jpath,
                            secrets_path=self.secrets_path,
                            totp_path=self.totp_path,
                            marker_path=self.marker_path,
                        )
                        if parsed is not None:
                            _txid, parsed_targets, _inv_sha = parsed
                            for pt in parsed_targets:
                                s_path = pt["stage_path"]
                                if (
                                    os.path.lexists(s_path)
                                    and not os.path.islink(s_path)
                                    and _sha256_regular_nofollow(s_path) == pt["new_sha256"]
                                ):
                                    candidates.append((f"stage_{pt['role']}", s_path))
                candidates.append(("journal", jpath))

            existing_candidates = [
                (role, src) for role, src in candidates if _lstat_optional(src) is not None
            ]
            base_dir.mkdir(parents=True, exist_ok=True)
            archive_name = f"vault-archived-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
            archive_dir = base_dir / archive_name
            pending_path = base_dir / RESET_PENDING_NAME
            _ensure_private_archive_dir(archive_dir)

            # Phase 1: copy & verify EVERY file privately before removing ANY live original.
            manifest_entries: list[dict[str, Any]] = []
            used_names: set[str] = set()
            pending_published = False
            try:
                for role, src in existing_candidates:
                    dst_name = src.name if src.name not in used_names else f"{role}_{src.name}"
                    used_names.add(dst_name)
                    dst = archive_dir / dst_name
                    if os.path.islink(src):
                        link_target = os.readlink(src)
                        os.symlink(link_target, dst)
                        manifest_entries.append(
                            {
                                "role": role,
                                "src": str(src),
                                "dst_name": dst_name,
                                "is_symlink": True,
                                "link_target": link_target,
                            }
                        )
                    else:
                        digest = _copy_file_private_verified(src, dst)
                        manifest_entries.append(
                            {
                                "role": role,
                                "src": str(src),
                                "dst_name": dst_name,
                                "is_symlink": False,
                                "sha256": digest,
                            }
                        )
                fsync_dir(archive_dir)
                fsync_dir(base_dir)
                pending_payload = {
                    "format": RESET_PENDING_FORMAT,
                    "version": FORMAT_VERSION,
                    "archive_name": archive_name,
                    "entries": manifest_entries,
                }
                pending_published = True
                atomic_write_bytes(
                    pending_path,
                    json.dumps(pending_payload, indent=2, ensure_ascii=False).encode("utf-8"),
                    prefix=".ronc_reset_",
                )
            except Exception:
                # A directory sync may fail after publication. Keep any referenced archive.
                if not pending_published or _lstat_optional(pending_path) is None:
                    shutil.rmtree(archive_dir, ignore_errors=True)
                with contextlib.suppress(OSError):
                    fsync_dir(base_dir)
                raise

            self._finish_pending_reset_locked(base_dir, expected=pending_payload)
            self._reset_clear_state_locked()
            return {"reset": True, "archive_name": archive_name}

    # --- Protected Vault Operations (require valid X-Vault-Session) -------

    def list_items(
        self, session_token: str | None, *, poll: bool = False, **filters: Any
    ) -> list[dict[str, Any]]:
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            if not poll:
                self._touch_session_locked(session_token)
            return self.secrets_vault.list_items_locked(**filters)

    def get_item(self, session_token: str | None, item_id: str) -> dict[str, Any] | None:
        with self.paired_gate() as state:
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            detail = self.secrets_vault.get_item_locked(item_id)
            if detail is None:
                return None
            if detail.get("type") == "login" and detail.get("totp_entry_id"):
                tid = detail["totp_entry_id"]
                totp_usable = (
                    state == "paired_encrypted"
                    and not self.totp_vault._locked
                    and not self._totp_password_mismatch
                    and self.totp_vault._corrupt_error is None
                )
                if totp_usable:
                    entry = self.totp_vault._entries.get(tid)
                    # to_public_dict() never advances HOTP counters (§10.5.3).
                    detail["linked_totp"] = entry.to_public_dict() if entry is not None else None
                    detail["linked_totp_locked"] = False
                else:
                    detail["linked_totp"] = None
                    detail["linked_totp_locked"] = True
            return detail

    def create_item(self, session_token: str | None, data: dict[str, Any]) -> dict[str, Any]:
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            return self.secrets_vault.create_item_locked(data)

    def update_item(
        self, session_token: str | None, item_id: str, fields: dict[str, Any]
    ) -> dict[str, Any]:
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            return self.secrets_vault.update_item_locked(item_id, fields)

    def delete_item(
        self, session_token: str | None, item_id: str, *, permanent: bool = False
    ) -> bool:
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            return self.secrets_vault.delete_item_locked(item_id, permanent=permanent)

    def restore_item(self, session_token: str | None, item_id: str) -> dict[str, Any]:
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            return self.secrets_vault.restore_item_locked(item_id)

    def empty_trash(self, session_token: str | None) -> int:
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            return self.secrets_vault.empty_trash_locked()

    @staticmethod
    def reserve_settings_order() -> int:
        """Order requests before dispatch, not when they acquire the write gate."""
        return next(_SETTINGS_ORDERS)

    def last_settings_result_version(self) -> int:
        """Return the settings_version captured atomically by this thread's last settings call."""
        return int(getattr(self._settings_result_local, "version", self._settings_version))

    def set_auto_lock_minutes(
        self,
        session_token: str | None,
        minutes: int,
        *,
        save_seq: int | None = None,
        order: int | None = None,
        expected_version: int | None = None,
    ) -> int:
        if order is None:
            order = self.reserve_settings_order()
        with self.paired_gate():
            session = self._lookup_valid_session_locked(session_token, self._vault_sessions)
            if session is None:
                raise VaultLockedError("session_required")
            if type(minutes) is not int or minutes not in ALLOWED_AUTO_LOCK_MINUTES:
                raise VaultValidationError("invalid_auto_lock_minutes", "auto_lock_minutes")
            if expected_version is not None and (
                type(expected_version) is not int or not 0 <= expected_version <= MAX_SETTINGS_SEQ
            ):
                raise VaultValidationError("invalid_settings_version", "body")
            if save_seq is None:
                version_stale = (
                    expected_version is not None and expected_version != self._settings_version
                )
                stale = order <= self._last_settings_order or version_stale
            else:
                if type(save_seq) is not int or not 1 <= save_seq <= MAX_SETTINGS_SEQ:
                    raise VaultValidationError("invalid_save_seq", "body")
                version_stale = expected_version is not None and (
                    expected_version < session.other_writer_version
                    or expected_version > self._settings_version
                )
                stale = (
                    save_seq <= session.last_settings_seq
                    or order <= session.settings_barrier
                    or version_stale
                )
            if stale:
                # A retry gets a new server order, but must remain a no-op.
                if save_seq is not None:
                    session.last_settings_seq = max(session.last_settings_seq, save_seq)
                self._settings_result_local.version = self._settings_version
                self._touch_session_locked(session_token)
                return self.secrets_vault.auto_lock_minutes
            val = self.secrets_vault.set_auto_lock_minutes_locked(minutes)
            self._last_settings_order = max(self._last_settings_order, order)
            self._settings_version += 1
            if save_seq is not None:
                session.last_settings_seq = save_seq
            # Same-session numbered saves follow client order. Other writers use server order & CAS version.
            for rec in self._vault_sessions.values():
                if rec is not session or save_seq is None:
                    rec.settings_barrier = max(rec.settings_barrier, order)
                    rec.other_writer_version = self._settings_version
            self._settings_result_local.version = self._settings_version
            self._idle_policy_loaded = True
            now = self._clock()
            # Recompute idle deadline across ALL active sessions (§P2-6)
            for table in (self._vault_sessions, self._totp_sessions):
                for rec in table.values():
                    rec.idle_expires_at_mono = (
                        min(rec.abs_expires_at_mono, now + val * 60) if val > 0 else None
                    )
            self._touch_session_locked(session_token)
            return val

    def list_vaults(self, session_token: str | None, *, poll: bool = False) -> list[dict[str, Any]]:
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            if not poll:
                self._touch_session_locked(session_token)
            return self.secrets_vault.list_vaults_locked()

    def create_vault(
        self, session_token: str | None, name: str, *, icon: str = "shield"
    ) -> dict[str, Any]:
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            return self.secrets_vault.create_vault_locked(name, icon=icon)

    def update_vault(
        self,
        session_token: str | None,
        vault_id: str,
        *,
        name: str | None = None,
        icon: str | None = None,
    ) -> dict[str, Any]:
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            return self.secrets_vault.update_vault_locked(vault_id, name=name, icon=icon)

    def delete_vault(
        self,
        session_token: str | None,
        vault_id: str,
        *,
        move_to_vault_id: str | None = None,
    ) -> bool:
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            return self.secrets_vault.delete_vault_locked(
                vault_id, move_to_vault_id=move_to_vault_id
            )

    def generate_password(self, session_token: str | None, **kwargs: Any) -> dict[str, Any]:
        from .secrets_vault import generate_password as _gen_pw

        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            return _gen_pw(**kwargs)

    def watchtower(self, session_token: str | None, *, poll: bool = False) -> dict[str, Any]:
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            if not poll:
                self._touch_session_locked(session_token)
            return self.secrets_vault.watchtower_summary_locked()

    # --- Preview Token Binding (read-only, zero sidecar writes §12.4.2) ---

    def _store_state_token_locked(self) -> str:
        def _tok(path: str) -> str:
            h = sha256_file(path)
            return f"present:{h}" if h is not None else "absent"

        joined = "|".join([_tok(self.secrets_path), _tok(self.totp_path), _tok(self.marker_path)])
        return sha256_bytes(joined.encode("utf-8"))

    def _compute_preview_token_locked(self, input_sha256: str, options: dict[str, Any]) -> str:
        state_tok = self._store_state_token_locked()
        opt_json = json.dumps(options, sort_keys=True, separators=(",", ":"))
        msg = f"{state_tok}|{input_sha256}|{opt_json}".encode()
        return hmac.new(self._preview_hmac_key, msg, hashlib.sha256).hexdigest()

    # --- Bulk Import (§10.5.5) --------------------------------------------

    def import_items(
        self,
        session_token: str | None,
        fmt: str,
        text: str,
        *,
        vault_id: str | None = None,
        title: str = "Imported .env",
        environment: str = "dev",
        provider: str = "",
        dry_run: bool = True,
        skip_invalid: bool = False,
        preview_token: str | None = None,
    ) -> dict[str, Any]:
        # Session check FIRST before acquiring _EXPENSIVE_OP_SEM or parsing (§20.1, P1 #1).
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            return self._import_items_impl(
                session_token,
                fmt,
                text,
                vault_id=vault_id,
                title=title,
                environment=environment,
                provider=provider,
                dry_run=dry_run,
                skip_invalid=skip_invalid,
                preview_token=preview_token,
            )
        finally:
            _EXPENSIVE_OP_SEM.release()

    def _import_items_impl(
        self,
        session_token: str | None,
        fmt: str,
        text: str,
        *,
        vault_id: str | None = None,
        title: str = "Imported .env",
        environment: str = "dev",
        provider: str = "",
        dry_run: bool = True,
        skip_invalid: bool = False,
        preview_token: str | None = None,
    ) -> dict[str, Any]:
        parsed_items, errors, warnings = parse_import_source(
            fmt, text, title=title, environment=environment, provider=provider
        )
        input_sha = sha256_bytes(text.encode("utf-8"))
        options = {
            "fmt": fmt,
            "vault_id": vault_id,
            "title": title,
            "environment": environment,
            "provider": provider,
            "skip_invalid": bool(skip_invalid),
        }
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            self.secrets_vault._require_unlocked_locked()

            expected_tok = self._compute_preview_token_locked(input_sha, options)
            if not dry_run and not _preview_token_matches(preview_token, expected_tok):
                raise VaultConflictError("Preview token is stale or missing", code="stale_preview")
            if not dry_run and errors and not skip_invalid:
                raise VaultValidationError("import_has_invalid_rows", "text")

            explicit_vid = vault_id
            if explicit_vid is not None:
                if explicit_vid not in self.secrets_vault._vaults:
                    raise KeyError(explicit_vid)
                probe_vid = explicit_vid
            elif self.secrets_vault._vaults:
                probe_vid = next(iter(self.secrets_vault._vaults))
            else:
                probe_vid = "pending_default"
            if probe_vid != "pending_default" and not is_valid_route_segment_id(probe_vid):
                raise VaultConflictError(
                    "Local folder ID requires repair before importing items",
                    code="local_id_requires_repair",
                )

            existing_key_usable: dict[tuple[Any, ...], bool] = {}
            for it in self.secrets_vault._items.values():
                if it.deleted_at is None:
                    pk_local = it.meaningful_payload_key(include_deleted_at=False)
                    existing_key_usable[pk_local] = existing_key_usable.get(
                        pk_local, False
                    ) or is_valid_route_segment_id(it.id)
            to_import: list[dict[str, Any]] = []
            skipped = 0
            now = time.time()
            for raw_item in parsed_items:
                probe = SecretItem.from_dict(
                    {
                        **raw_item,
                        "id": "probe",
                        "vault_id": probe_vid,
                        "created_at": now,
                        "updated_at": now,
                    },
                    strict_route_ids=False,
                )
                pk = probe.meaningful_payload_key(include_deleted_at=False)
                if pk in existing_key_usable:
                    if not existing_key_usable[pk]:
                        raise VaultConflictError(
                            "Local active item ID requires repair before importing items",
                            code="local_id_requires_repair",
                        )
                    skipped += 1
                    continue
                existing_key_usable[pk] = True
                # Leave vault_id unset when creating default folder at commit (#18).
                item_payload = (
                    {**raw_item, "vault_id": explicit_vid}
                    if explicit_vid is not None
                    else {**raw_item, "vault_id": None}
                )
                to_import.append(item_payload)

            # Stable-width batch timestamp avoids preview/commit 16 MiB drift (R3 #7);
            # check_size=dry_run avoids double JSON encode on commit (R3 #8).
            batch_ts = float(int(now))
            if to_import:
                cand_vaults, cand_items, dropped = self.secrets_vault.prepare_items_batch_locked(
                    to_import,
                    default_vault_if_empty=(explicit_vid is None),
                    now=now,
                    item_ts=batch_ts,
                    check_size=dry_run,
                )
            else:
                cand_vaults = cand_items = None
                dropped = []

            if dry_run:
                return {
                    "dry_run": True,
                    "to_import": len(to_import),
                    "skipped_duplicates": skipped,
                    "errors": errors,
                    "warnings": warnings,
                    "preview_token": expected_tok,
                }

            # Single atomic batch write + optional default folder creation (#12, #18).
            if cand_vaults is not None and cand_items is not None:
                self.secrets_vault._commit_candidate_locked(
                    cand_vaults,
                    cand_items,
                    self.secrets_vault._auto_lock_minutes,
                    now=batch_ts,
                    drop_score_ids=dropped,
                )
                created = len(to_import)
            else:
                created = 0
            return {
                "dry_run": False,
                "imported": created,
                "skipped_duplicates": skipped,
                "errors": errors,
                "warnings": warnings,
            }

    # --- Unified Backup Export / Import (§10.4.2, §12.4.2-3, §14.5, §16.2, §18.2) ---

    def export_unified_backup(
        self,
        session_token: str | None,
        passphrase: str,
        *,
        include_totp: bool = True,
    ) -> dict[str, Any]:
        # Session check FIRST before acquiring _EXPENSIVE_OP_SEM or validating passphrase (§20.1, P1 #1).
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
        if not isinstance(passphrase, str) or len(passphrase) < MIN_BACKUP_PASSPHRASE_LEN:
            raise VaultValidationError("passphrase_too_short", "passphrase")
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            return self._export_unified_backup_impl(
                session_token, passphrase, include_totp=include_totp
            )
        finally:
            _EXPENSIVE_OP_SEM.release()

    def _validate_export_ids_locked(self, *, include_totp: bool) -> None:
        vault_ids = set(self.secrets_vault._vaults.keys())
        for vf in self.secrets_vault._vaults.values():
            if not is_valid_route_segment_id(vf.id):
                raise VaultConflictError(
                    "Vault folder ID requires repair before export",
                    code="vault_id_requires_repair",
                )
        for it in self.secrets_vault._items.values():
            if not is_valid_route_segment_id(it.id):
                raise VaultConflictError(
                    "Vault item ID requires repair before export",
                    code="item_id_requires_repair",
                )
            if not is_valid_route_segment_id(it.vault_id) or it.vault_id not in vault_ids:
                raise VaultConflictError(
                    "Vault item folder reference requires repair before export",
                    code="vault_id_requires_repair",
                )
            if it.totp_entry_id is not None and not is_valid_route_segment_id(it.totp_entry_id):
                raise VaultConflictError(
                    "Login 2FA link requires repair before export",
                    code="totp_link_requires_repair",
                )
        if include_totp:
            for te in self.totp_vault._entries.values():
                if not is_valid_route_segment_id(te.id):
                    raise VaultConflictError(
                        "2FA entry ID requires repair before export",
                        code="totp_entry_id_requires_repair",
                    )

    def repair_incompatible_ids(self, session_token: str | None) -> dict[str, Any]:
        """Non-destructively remap legacy IDs that violate the 64-char single-segment contract."""
        with self.paired_gate() as state:
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            self.secrets_vault._require_unlocked_locked()
            if state == "missing_totp_partner":
                raise VaultConflictError("totp_missing", code="totp_missing")
            if self.totp_vault._locked or self._totp_password_mismatch:
                raise VaultLockedError("totp_locked")

            # Reserve all valid existing IDs first so fresh IDs never collide.
            reserved_vids = {
                vf.id
                for vf in self.secrets_vault._vaults.values()
                if is_valid_route_segment_id(vf.id)
            } | {
                it.vault_id
                for it in self.secrets_vault._items.values()
                if is_valid_route_segment_id(it.vault_id)
            }
            reserved_iids = {
                it.id
                for it in self.secrets_vault._items.values()
                if is_valid_route_segment_id(it.id)
            }
            reserved_tids = {
                te.id
                for te in self.totp_vault._entries.values()
                if is_valid_route_segment_id(te.id)
            } | {
                it.totp_entry_id
                for it in self.secrets_vault._items.values()
                if it.totp_entry_id is not None and is_valid_route_segment_id(it.totp_entry_id)
            }

            new_vaults: dict[str, VaultFolder] = {}
            vault_id_remap: dict[str, str] = {}
            repaired_vaults = 0
            for vf in self.secrets_vault._vaults.values():
                if is_valid_route_segment_id(vf.id):
                    new_vaults[vf.id] = vf
                else:
                    new_vid = secrets.token_hex(6)
                    while new_vid in reserved_vids or new_vid in new_vaults:
                        new_vid = secrets.token_hex(6)
                    reserved_vids.add(new_vid)
                    vault_id_remap[vf.id] = new_vid
                    new_vaults[new_vid] = VaultFolder(**{**vf.to_dict(), "id": new_vid})
                    repaired_vaults += 1

            new_totp: dict[str, TotpEntry] = {}
            totp_id_remap: dict[str, str] = {}
            repaired_totp = 0
            for te in self.totp_vault._entries.values():
                if is_valid_route_segment_id(te.id):
                    new_totp[te.id] = te
                else:
                    new_tid = secrets.token_hex(6)
                    while new_tid in reserved_tids or new_tid in new_totp:
                        new_tid = secrets.token_hex(6)
                    reserved_tids.add(new_tid)
                    totp_id_remap[te.id] = new_tid
                    new_totp[new_tid] = TotpEntry(**{**te.to_dict(), "id": new_tid})
                    repaired_totp += 1

            now = time.time()
            missing_parent_remap: dict[str, str] = {}
            used_vault_names = {v.name.casefold() for v in new_vaults.values()}
            recovered_folders = 0
            repaired_parent_refs = 0
            new_items: dict[str, SecretItem] = {}
            repaired_items = 0
            relinked_items = 0
            cleared_invalid_links = 0
            cleared_dangling_links = 0
            changed_secrets = repaired_vaults > 0
            changed_totp = repaired_totp > 0

            for it in self.secrets_vault._items.values():
                item_changed = False
                new_iid = it.id
                if not is_valid_route_segment_id(it.id):
                    new_iid = secrets.token_hex(8)
                    while new_iid in reserved_iids or new_iid in new_items:
                        new_iid = secrets.token_hex(8)
                    reserved_iids.add(new_iid)
                    repaired_items += 1
                    item_changed = True

                orig_vid = it.vault_id
                if orig_vid in vault_id_remap:
                    new_vid = vault_id_remap[orig_vid]
                    repaired_parent_refs += 1
                    item_changed = True
                elif not is_valid_route_segment_id(orig_vid) or orig_vid not in new_vaults:
                    if orig_vid not in missing_parent_remap:
                        tag = sha256_bytes(orig_vid.encode("utf-8", errors="replace"))[:6]
                        base_name = f"Recovered ({tag})"
                        cand_name = base_name
                        suffix = 2
                        while cand_name.casefold() in used_vault_names:
                            cand_name = f"{base_name} - {suffix}"
                            suffix += 1
                        rec_vid = secrets.token_hex(6)
                        while rec_vid in reserved_vids or rec_vid in new_vaults:
                            rec_vid = secrets.token_hex(6)
                        reserved_vids.add(rec_vid)
                        used_vault_names.add(cand_name.casefold())
                        new_vaults[rec_vid] = VaultFolder(
                            id=rec_vid, name=cand_name, created_at=now
                        )
                        missing_parent_remap[orig_vid] = rec_vid
                        recovered_folders += 1
                        changed_secrets = True
                    new_vid = missing_parent_remap[orig_vid]
                    repaired_parent_refs += 1
                    item_changed = True
                else:
                    new_vid = orig_vid

                new_tid = it.totp_entry_id
                if new_tid is not None:
                    if new_tid in totp_id_remap:
                        new_tid = totp_id_remap[new_tid]
                        relinked_items += 1
                        item_changed = True
                    elif not is_valid_route_segment_id(new_tid):
                        new_tid = None
                        cleared_invalid_links += 1
                        item_changed = True
                    elif new_tid not in new_totp:
                        new_tid = None
                        cleared_dangling_links += 1
                        item_changed = True

                if item_changed:
                    changed_secrets = True
                    new_items[new_iid] = SecretItem(
                        **{
                            **it.to_dict(),
                            "id": new_iid,
                            "vault_id": new_vid,
                            "totp_entry_id": new_tid,
                        }
                    )
                else:
                    new_items[new_iid] = it

            summary = {
                "repaired_vaults": repaired_vaults,
                "recovered_folders": recovered_folders,
                "repaired_items": repaired_items,
                "repaired_parent_refs": repaired_parent_refs,
                "repaired_totp_entries": repaired_totp,
                "relinked_items": relinked_items,
                "cleared_invalid_links": cleared_invalid_links,
                "cleared_dangling_links": cleared_dangling_links,
            }
            if not changed_secrets and not changed_totp:
                return {**summary, "wrote_disk": False}

            if changed_totp:
                from ..totp.vault import _check_totp_capacity_for_write

                _check_totp_capacity_for_write([e.to_dict() for e in new_totp.values()])
            if changed_secrets:
                self.secrets_vault._serialize_payload_bytes(
                    new_vaults, new_items, self.secrets_vault._auto_lock_minutes
                )

            assert self.secrets_vault._master_key is not None
            assert self.secrets_vault._master_kdf is not None
            if changed_secrets and changed_totp:
                assert self.totp_vault._master_key is not None
                assert self.totp_vault._master_kdf is not None
                s_bytes = self.secrets_vault._build_encrypted_bytes(
                    new_vaults,
                    new_items,
                    self.secrets_vault._master_key,
                    self.secrets_vault._master_kdf,
                    auto_lock_minutes=self.secrets_vault._auto_lock_minutes,
                    now=now,
                    recovery_block=self.secrets_vault._recovery_block,
                )
                t_bytes = self.totp_vault._build_encrypted_bytes(
                    new_totp,
                    self.totp_vault._master_key,
                    self.totp_vault._master_kdf,
                    now=now,
                    recovery_block=self.totp_vault._recovery_block,
                )
                inv_marker_sha = sha256_file(self.marker_path)
                commit_tx_targets(
                    op="repair_vault_ids",
                    journal_path=self.journal_path,
                    marker_path=self.marker_path,
                    targets=[
                        ("secrets", self.secrets_path, s_bytes),
                        ("totp", self.totp_path, t_bytes),
                    ],
                    invariant_marker_sha256=inv_marker_sha,
                    fault_hook=self._fault_hook,
                )
                self.totp_vault._apply_committed_encrypted_locked(
                    self.totp_path,
                    t_bytes,
                    new_totp,
                    self.totp_vault._master_key,
                    self.totp_vault._master_kdf,
                    recovery_block=self.totp_vault._recovery_block,
                )
                self.secrets_vault._apply_committed_encrypted_locked(
                    self.secrets_path,
                    s_bytes,
                    new_vaults,
                    new_items,
                    self.secrets_vault._auto_lock_minutes,
                    self.secrets_vault._master_key,
                    self.secrets_vault._master_kdf,
                    recovery_block=self.secrets_vault._recovery_block,
                )
            elif changed_secrets:
                s_bytes = self.secrets_vault._build_encrypted_bytes(
                    new_vaults,
                    new_items,
                    self.secrets_vault._master_key,
                    self.secrets_vault._master_kdf,
                    auto_lock_minutes=self.secrets_vault._auto_lock_minutes,
                    now=now,
                    recovery_block=self.secrets_vault._recovery_block,
                )
                atomic_write_bytes(self.secrets_path, s_bytes, prefix=".secrets_vault_")
                self.secrets_vault._apply_committed_encrypted_locked(
                    self.secrets_path,
                    s_bytes,
                    new_vaults,
                    new_items,
                    self.secrets_vault._auto_lock_minutes,
                    self.secrets_vault._master_key,
                    self.secrets_vault._master_kdf,
                    recovery_block=self.secrets_vault._recovery_block,
                )
            else:
                assert self.totp_vault._master_key is not None
                assert self.totp_vault._master_kdf is not None
                t_bytes = self.totp_vault._build_encrypted_bytes(
                    new_totp,
                    self.totp_vault._master_key,
                    self.totp_vault._master_kdf,
                    now=now,
                    recovery_block=self.totp_vault._recovery_block,
                )
                atomic_write_bytes(self.totp_path, t_bytes, prefix=".totp_vault_")
                self.totp_vault._apply_committed_encrypted_locked(
                    self.totp_path,
                    t_bytes,
                    new_totp,
                    self.totp_vault._master_key,
                    self.totp_vault._master_kdf,
                    recovery_block=self.totp_vault._recovery_block,
                )
            return {**summary, "wrote_disk": True}

    def _export_unified_backup_impl(
        self,
        session_token: str | None,
        passphrase: str,
        *,
        include_totp: bool = True,
    ) -> dict[str, Any]:
        with self.paired_gate() as state:
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            self.secrets_vault._require_unlocked_locked()
            if include_totp:
                if state == "missing_totp_partner":
                    raise VaultConflictError("totp_missing", code="totp_missing")
                if self.totp_vault._locked or self._totp_password_mismatch:
                    raise VaultLockedError("totp_locked")
            self._validate_export_ids_locked(include_totp=include_totp)
            vaults = [v.to_dict() for v in self.secrets_vault._vaults.values()]
            items = [i.to_dict() for i in self.secrets_vault._items.values()]
            totp_entries = (
                [e.to_dict() for e in self.totp_vault._entries.values()] if include_totp else None
            )

        plaintext = json.dumps(
            {
                "vaults": vaults,
                "items": items,
                "include_totp": include_totp,
                "totp_entries": totp_entries,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        salt = os.urandom(16)
        salt_b64 = base64.b64encode(salt).decode("ascii")
        key = derive_key(passphrase, salt)
        nonce_b64, ct_b64 = encrypt_blob(plaintext, key, UNIFIED_BACKUP_AAD)
        envelope = {
            "format": UNIFIED_BACKUP_FORMAT,
            "version": FORMAT_VERSION,
            "encrypted": True,
            "kdf": {
                "name": "scrypt",
                "n": DEFAULT_SCRYPT_N,
                "r": DEFAULT_SCRYPT_R,
                "p": DEFAULT_SCRYPT_P,
                "salt": salt_b64,
            },
            "nonce": nonce_b64,
            "ciphertext": ct_b64,
            "item_count": len(items),
            "vault_count": len(vaults),
            "totp_count": len(totp_entries) if totp_entries is not None else 0,
            "include_totp": include_totp,
            "exported_at": time.time(),
        }
        check_backup_export_limits(
            plaintext,
            len(items),
            envelope,
            max_decoded=UNIFIED_BACKUP_MAX_DECODED_BYTES,
            max_count=MAX_SECRETS_ITEMS,
            max_wire=UNIFIED_BACKUP_MAX_WIRE_BYTES,
        )
        if totp_entries is not None and len(totp_entries) > TOTP_BACKUP_MAX_ENTRIES:
            raise VaultExportLimitError("backup_exceeds_restore_limit")
        return envelope

    def import_unified_backup(
        self,
        session_token: str | None,
        raw_payload: bytes | str | dict[str, Any],
        passphrase: str,
        *,
        dry_run: bool = True,
        conflict_policy: str = "reject",
        preview_token: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Restore unified backup with deterministic ID maps, §18.2 deleted_at, and pure max()."""
        # Session check FIRST before acquiring _EXPENSIVE_OP_SEM, parsing, or Scrypt (§20.1, P1 #1).
        with self.paired_gate():
            self._require_vault_session_locked(session_token)
        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            return self._import_unified_backup_impl(
                session_token,
                raw_payload,
                passphrase,
                dry_run=dry_run,
                conflict_policy=conflict_policy,
                preview_token=preview_token,
                now=now,
            )
        finally:
            _EXPENSIVE_OP_SEM.release()

    def _import_unified_backup_impl(
        self,
        session_token: str | None,
        raw_payload: bytes | str | dict[str, Any],
        passphrase: str,
        *,
        dry_run: bool = True,
        conflict_policy: str = "reject",
        preview_token: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Restore unified backup with deterministic ID maps, §18.2 deleted_at, and pure max()."""
        if conflict_policy not in ("reject", "keep_both"):
            raise VaultValidationError("invalid_conflict_policy", "conflict_policy")
        if isinstance(raw_payload, dict):
            raw_bytes = json.dumps(raw_payload, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
            envelope = raw_payload
        else:
            raw_bytes = (
                raw_payload if isinstance(raw_payload, bytes) else raw_payload.encode("utf-8")
            )
            try:
                envelope = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise VaultCorruptionError(f"Invalid unified backup JSON: {exc}") from exc
        if (
            not isinstance(envelope, dict)
            or envelope.get("format") != UNIFIED_BACKUP_FORMAT
            or type(envelope.get("version")) is not int
            or envelope.get("version") != FORMAT_VERSION
            or envelope.get("encrypted") is not True
        ):
            raise VaultCorruptionError("Invalid unified backup envelope")
        salt, n, r, p, _salt_b64 = parse_kdf_block(envelope)
        key = derive_key(passphrase, salt, n=n, r=r, p=p)
        plaintext = decrypt_blob(
            str(envelope.get("nonce") or ""),
            str(envelope.get("ciphertext") or ""),
            key,
            UNIFIED_BACKUP_AAD,
        )
        if len(plaintext) > UNIFIED_BACKUP_MAX_DECODED_BYTES:
            raise VaultValidationError("backup_too_large", "payload")
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptionError(f"Corrupted unified backup payload: {exc}") from exc
        if not isinstance(payload, dict):
            raise VaultCorruptionError("Corrupted unified backup payload")

        ts_now = time.time() if now is None else now
        raw_vaults = payload.get("vaults", [])
        raw_items = payload.get("items", [])
        raw_totp = payload.get("totp_entries")
        if not isinstance(raw_vaults, list) or not isinstance(raw_items, list):
            raise VaultCorruptionError("Invalid vaults/items in unified backup")
        if "include_totp" in payload:
            raw_inc = payload["include_totp"]
            if type(raw_inc) is not bool:
                raise VaultCorruptionError("Invalid include_totp in unified backup payload")
            include_totp = raw_inc
            if include_totp and raw_totp is None:
                raise VaultCorruptionError(
                    "Backup include_totp is true but totp_entries is missing"
                )
            if not include_totp and raw_totp is not None:
                raise VaultCorruptionError(
                    "Backup include_totp is false but totp_entries is present"
                )
        else:
            include_totp = raw_totp is not None
        if include_totp and not isinstance(raw_totp, list):
            raise VaultCorruptionError("Invalid totp_entries in unified backup")
        # Consistency checks for supplied outer envelope headers against decoded source (R4 #7).
        if "include_totp" in envelope and (
            type(envelope["include_totp"]) is not bool or envelope["include_totp"] != include_totp
        ):
            raise VaultCorruptionError("Backup include_totp does not match payload")
        if "item_count" in envelope and (
            type(envelope["item_count"]) is not int or envelope["item_count"] != len(raw_items)
        ):
            raise VaultCorruptionError("Backup item_count does not match items")
        if "vault_count" in envelope and (
            type(envelope["vault_count"]) is not int or envelope["vault_count"] != len(raw_vaults)
        ):
            raise VaultCorruptionError("Backup vault_count does not match vaults")
        if "totp_count" in envelope:
            expected_totp = len(raw_totp) if include_totp else 0
            if type(envelope["totp_count"]) is not int or envelope["totp_count"] != expected_totp:
                raise VaultCorruptionError("Backup totp_count does not match totp_entries")
        if len(raw_items) > MAX_SECRETS_ITEMS:
            raise VaultValidationError("vault_item_limit_exceeded", "items")

        # Pre-map validation: duplicate source IDs (§12.4.3)
        inc_vaults: list[VaultFolder] = []
        seen_vids: set[str] = set()
        for rv in raw_vaults:
            vf = VaultFolder.from_dict(rv)
            if vf.id in seen_vids:
                raise VaultValidationError("duplicate_source_id", "vaults")
            seen_vids.add(vf.id)
            inc_vaults.append(vf)

        # Pre-merge deleted_at validation with §18.2 overflow-safe int-vs-float check!
        inc_items: list[SecretItem] = []
        seen_iids: set[str] = set()
        for ri in raw_items:
            if not isinstance(ri, dict):
                raise VaultCorruptionError("Secret item must be an object")
            it = SecretItem.from_dict(ri, validate_future_now=ts_now)
            if it.vault_id not in seen_vids:
                raise VaultValidationError("unknown_source_vault_id", "vault_id")
            if it.id in seen_iids:
                raise VaultValidationError("duplicate_source_id", "items")
            seen_iids.add(it.id)
            inc_items.append(it)

        inc_totp: list[TotpEntry] = []
        seen_tids: set[str] = set()
        if include_totp:
            if not isinstance(raw_totp, list):
                raise VaultCorruptionError("Invalid totp_entries in unified backup")
            if len(raw_totp) > TOTP_BACKUP_MAX_ENTRIES:
                raise VaultValidationError("totp_limit_exceeded", "totp_entries")
            for rt in raw_totp:
                te = TotpEntry.from_dict(rt)
                if not is_valid_route_segment_id(te.id):
                    raise VaultValidationError("invalid_entry_id", "entry_id")
                if te.id in seen_tids:
                    raise VaultValidationError("duplicate_source_id", "totp_entries")
                seen_tids.add(te.id)
                inc_totp.append(te)

        input_sha = sha256_bytes(raw_bytes)
        options = {"conflict_policy": conflict_policy}

        with self.paired_gate() as state:
            self._require_vault_session_locked(session_token)
            self._touch_session_locked(session_token)
            self.secrets_vault._require_unlocked_locked()
            if include_totp:
                if state == "missing_totp_partner":
                    raise VaultConflictError("totp_missing", code="totp_missing")
                if self.totp_vault._locked or self._totp_password_mismatch:
                    raise VaultLockedError("totp_locked")

            expected_tok = self._compute_preview_token_locked(input_sha, options)
            if not dry_run and not _preview_token_matches(preview_token, expected_tok):
                raise VaultConflictError("Preview token is stale or missing", code="stale_preview")

            # Build deterministic source -> destination maps (§10.4.2)
            new_vaults = dict(self.secrets_vault._vaults)
            new_items = dict(self.secrets_vault._items)
            new_totp = dict(self.totp_vault._entries)

            occupied_vids = set(new_vaults.keys()) | {
                it.vault_id for it in self.secrets_vault._items.values() if it.vault_id
            }
            vault_id_map: dict[str, str] = {}
            by_name = {v.name.casefold(): v.id for v in new_vaults.values()}
            for vf in inc_vaults:
                ncf = vf.name.casefold()
                if ncf in by_name:
                    dest_vid = by_name[ncf]
                    if not is_valid_route_segment_id(dest_vid):
                        raise VaultConflictError(
                            "Local folder ID requires repair before restore",
                            code="local_id_requires_repair",
                        )
                    vault_id_map[vf.id] = dest_vid
                else:
                    dest_vid = vf.id if vf.id not in occupied_vids else secrets.token_hex(6)
                    while dest_vid in occupied_vids:
                        dest_vid = secrets.token_hex(6)
                    occupied_vids.add(dest_vid)
                    new_vaults[dest_vid] = VaultFolder(
                        id=dest_vid, name=vf.name, icon=vf.icon, created_at=vf.created_at or ts_now
                    )
                    by_name[ncf] = dest_vid
                    vault_id_map[vf.id] = dest_vid

            live_local_tids = set(self.totp_vault._entries.keys()) if include_totp else None
            occupied_tids = set(new_totp.keys()) | self._referenced_totp_ids_locked()
            totp_id_map: dict[str, str] = {}
            totp_conflicts: list[dict[str, Any]] = []
            totp_imported = 0
            totp_skipped = 0
            if include_totp:
                existing_by_dk: dict[tuple[Any, ...], list[TotpEntry]] = {}
                for e in new_totp.values():
                    existing_by_dk.setdefault(e.dedup_tuple(), []).append(e)
                for te in inc_totp:
                    dk = te.dedup_tuple()
                    te_sig = te.full_signature()
                    if dk in existing_by_dk:
                        exact_candidates = [
                            ex for ex in existing_by_dk[dk] if ex.full_signature() == te_sig
                        ]
                        if exact_candidates:
                            exact_match = next(
                                (ex for ex in exact_candidates if is_valid_route_segment_id(ex.id)),
                                None,
                            )
                            if exact_match is None:
                                raise VaultConflictError(
                                    "Local 2FA entry ID requires repair before restore",
                                    code="local_id_requires_repair",
                                )
                            totp_id_map[te.id] = exact_match.id
                            totp_skipped += 1
                            continue
                        ex = existing_by_dk[dk][0]
                        # HOTP counter / group / notes / favorite mismatch (§12.4.3)
                        totp_conflicts.append(
                            {
                                "source_id": te.id,
                                "existing_id": ex.id,
                                "reason": "totp_metadata_conflict",
                            }
                        )
                        if conflict_policy == "reject":
                            if not dry_run:
                                raise VaultConflictError(
                                    "TOTP metadata/HOTP counter conflict",
                                    code="totp_metadata_conflict",
                                )
                            continue
                        # keep_both: import under a fresh ID without overwriting local
                        dest_tid = secrets.token_hex(6)
                        while dest_tid in occupied_tids:
                            dest_tid = secrets.token_hex(6)
                        occupied_tids.add(dest_tid)
                        new_entry = TotpEntry(**{**te.to_dict(), "id": dest_tid})
                        new_totp[dest_tid] = new_entry
                        existing_by_dk[dk].append(new_entry)
                        totp_id_map[te.id] = dest_tid
                        totp_imported += 1
                        continue

                    dest_tid = te.id if te.id not in occupied_tids else secrets.token_hex(6)
                    while dest_tid in occupied_tids:
                        dest_tid = secrets.token_hex(6)
                    occupied_tids.add(dest_tid)
                    new_entry = TotpEntry(**{**te.to_dict(), "id": dest_tid})
                    new_totp[dest_tid] = new_entry
                    existing_by_dk.setdefault(dk, []).append(new_entry)
                    totp_id_map[te.id] = dest_tid
                    totp_imported += 1

            # Map items & handle order-independent pure max() trash merge (#14, #15, §16.2).
            # Store item IDs (never stale SecretItem objects!) and look up from new_items.
            existing_ids_by_base_key: dict[tuple[Any, ...], list[str]] = {}
            for it in new_items.values():
                if (
                    live_local_tids is not None
                    and it.totp_entry_id is not None
                    and it.totp_entry_id not in live_local_tids
                ):
                    bk = it.meaningful_payload_key(include_deleted_at=False, totp_id_override=None)
                else:
                    bk = it.meaningful_payload_key(include_deleted_at=False)
                existing_ids_by_base_key.setdefault(bk, []).append(it.id)

            unresolved_totp_links: list[dict[str, str]] = []
            trash_deadline_updated: list[dict[str, Any]] = []
            items_imported = 0
            items_skipped = 0
            changed_secrets = len(new_vaults) != len(self.secrets_vault._vaults)
            changed_totp = totp_imported > 0

            for it in inc_items:
                if (
                    it.deleted_at is not None
                    and (ts_now - it.deleted_at) >= TRASH_RETENTION_SECONDS
                ):
                    items_skipped += 1
                    continue
                dest_vid = vault_id_map[it.vault_id]

                dest_tid = it.totp_entry_id
                if dest_tid is not None:
                    if not include_totp:
                        unresolved_totp_links.append(
                            {"item_title": it.title, "reason": "totp_omitted"}
                        )
                        dest_tid = None
                    elif dest_tid in totp_id_map:
                        dest_tid = totp_id_map[dest_tid]
                    else:
                        unresolved_totp_links.append(
                            {"item_title": it.title, "reason": "totp_missing_in_backup"}
                        )
                        dest_tid = None

                if not is_valid_route_segment_id(dest_vid) or (
                    dest_tid is not None and not is_valid_route_segment_id(dest_tid)
                ):
                    raise VaultConflictError(
                        "Local target ID requires repair before restore",
                        code="local_id_requires_repair",
                    )

                bk = it.meaningful_payload_key(
                    include_deleted_at=False,
                    vault_id_override=dest_vid,
                    totp_id_override=dest_tid,
                )
                candidates = existing_ids_by_base_key.get(bk, [])
                matched_exact = False
                matched_trashed: SecretItem | None = None
                if it.deleted_at is None:
                    active_cands = [
                        new_items[cid] for cid in candidates if new_items[cid].deleted_at is None
                    ]
                    if active_cands:
                        if any(is_valid_route_segment_id(cand.id) for cand in active_cands):
                            matched_exact = True
                        else:
                            raise VaultConflictError(
                                "Local active item ID requires repair before restore",
                                code="local_id_requires_repair",
                            )
                else:
                    trashed_cands = [
                        new_items[cid]
                        for cid in candidates
                        if new_items[cid].deleted_at is not None
                    ]
                    if trashed_cands:
                        # Prefer exact matching local ID, else latest valid deletion time (R2 #8).
                        exact_id_match = next(
                            (cand for cand in trashed_cands if cand.id == it.id),
                            None,
                        )
                        matched_trashed = (
                            exact_id_match
                            if exact_id_match is not None
                            else max(trashed_cands, key=lambda c: c.deleted_at or 0.0)
                        )

                if matched_exact:
                    items_skipped += 1
                    continue

                if matched_trashed is not None:
                    if not is_valid_route_segment_id(matched_trashed.id):
                        raise VaultConflictError(
                            "Local trashed item ID requires repair before restore",
                            code="local_id_requires_repair",
                        )
                    assert matched_trashed.deleted_at is not None and it.deleted_at is not None
                    effective = max(matched_trashed.deleted_at, it.deleted_at)
                    if effective > matched_trashed.deleted_at:
                        trash_deadline_updated.append(
                            {
                                "item_title": matched_trashed.title,
                                "old_deleted_at": matched_trashed.deleted_at,
                                "new_deleted_at": effective,
                            }
                        )
                        new_items[matched_trashed.id] = SecretItem(
                            **{**matched_trashed.to_dict(), "deleted_at": effective}
                        )
                        changed_secrets = True
                    else:
                        items_skipped += 1
                    continue

                dest_iid = it.id if it.id not in new_items else secrets.token_hex(8)
                while dest_iid in new_items:
                    dest_iid = secrets.token_hex(8)
                new_item = SecretItem(
                    **{
                        **it.to_dict(),
                        "id": dest_iid,
                        "vault_id": dest_vid,
                        "totp_entry_id": dest_tid,
                    }
                )
                new_items[dest_iid] = new_item
                existing_ids_by_base_key.setdefault(bk, []).append(dest_iid)
                items_imported += 1
                changed_secrets = True

            # Purge expired local trash from candidate BEFORE sizing/publication without forcing writes (R3 #6).
            dropped_expired = self.secrets_vault._purge_expired_trash_into(new_items, ts_now)

            # Enforce merged capacity caps using exact payload shape BEFORE preview/commit (#13, R2 #7).
            if include_totp and changed_totp:
                from ..totp.vault import _check_totp_capacity_for_write

                _check_totp_capacity_for_write([e.to_dict() for e in new_totp.values()])
            if changed_secrets:
                self.secrets_vault._serialize_payload_bytes(
                    new_vaults, new_items, self.secrets_vault._auto_lock_minutes
                )
            elif len(new_items) > MAX_SECRETS_ITEMS:
                raise VaultValidationError("vault_item_limit_exceeded", "items")

            if dry_run:
                return {
                    "dry_run": True,
                    "items_to_import": items_imported,
                    "items_skipped": items_skipped,
                    "totp_to_import": totp_imported,
                    "totp_skipped": totp_skipped,
                    "totp_conflicts": totp_conflicts,
                    "unresolved_totp_links": unresolved_totp_links,
                    "trash_deadline_updated": trash_deadline_updated,
                    "preview_token": expected_tok,
                }

            # Zero disk writes when restore made zero effective changes (§16.2)!
            if not changed_secrets and not changed_totp:
                return {
                    "dry_run": False,
                    "items_imported": 0,
                    "items_skipped": items_skipped,
                    "totp_imported": 0,
                    "totp_skipped": totp_skipped,
                    "totp_conflicts": totp_conflicts,
                    "unresolved_totp_links": unresolved_totp_links,
                    "trash_deadline_updated": [],
                    "wrote_disk": False,
                }

            assert self.secrets_vault._master_key is not None
            assert self.secrets_vault._master_kdf is not None
            s_bytes = self.secrets_vault._build_encrypted_bytes(
                new_vaults,
                new_items,
                self.secrets_vault._master_key,
                self.secrets_vault._master_kdf,
                auto_lock_minutes=self.secrets_vault._auto_lock_minutes,
                now=ts_now,
                recovery_block=self.secrets_vault._recovery_block,
            )
            if include_totp and changed_totp:
                assert self.totp_vault._master_key is not None
                assert self.totp_vault._master_kdf is not None
                t_bytes = self.totp_vault._build_encrypted_bytes(
                    new_totp,
                    self.totp_vault._master_key,
                    self.totp_vault._master_kdf,
                    now=ts_now,
                    recovery_block=self.totp_vault._recovery_block,
                )
                inv_marker_sha = sha256_file(self.marker_path)
                commit_tx_targets(
                    op="restore_unified_backup",
                    journal_path=self.journal_path,
                    marker_path=self.marker_path,
                    targets=[
                        ("secrets", self.secrets_path, s_bytes),
                        ("totp", self.totp_path, t_bytes),
                    ],
                    invariant_marker_sha256=inv_marker_sha,
                    fault_hook=self._fault_hook,
                )
                self.totp_vault._apply_committed_encrypted_locked(
                    self.totp_path,
                    t_bytes,
                    new_totp,
                    self.totp_vault._master_key,
                    self.totp_vault._master_kdf,
                    recovery_block=self.totp_vault._recovery_block,
                )
            else:
                # Secrets-only change (never recreates missing totp_vault.json).
                from .crypto import atomic_write_bytes

                atomic_write_bytes(self.secrets_path, s_bytes, prefix=".secrets_vault_")

            self.secrets_vault._apply_committed_encrypted_locked(
                self.secrets_path,
                s_bytes,
                new_vaults,
                new_items,
                self.secrets_vault._auto_lock_minutes,
                self.secrets_vault._master_key,
                self.secrets_vault._master_kdf,
                recovery_block=self.secrets_vault._recovery_block,
            )
            for iid in dropped_expired:
                self.secrets_vault._drop_item_score_locked(iid)
            return {
                "dry_run": False,
                "items_imported": items_imported,
                "items_skipped": items_skipped,
                "totp_imported": totp_imported,
                "totp_skipped": totp_skipped,
                "totp_conflicts": totp_conflicts,
                "unresolved_totp_links": unresolved_totp_links,
                "trash_deadline_updated": trash_deadline_updated,
                "wrote_disk": True,
            }
