"""Shared AES-256-GCM + Scrypt primitives, durability helpers, clock, and backup limits."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from ..browser.lease import replace_file

# KDF & AEAD parameters (shared across TOTP, Secrets, and Unified Backup)
DEFAULT_SCRYPT_N = 32768
DEFAULT_SCRYPT_R = 8
DEFAULT_SCRYPT_P = 1
MAX_SCRYPT_N = 1 << 20
MAX_SCRYPT_R = 64
MAX_SCRYPT_P = 16
MAX_SCRYPT_MEM = 256 * 1024 * 1024  # 256 MiB cap against crafted KDF DoS

# Domain-separated AADs
TOTP_VAULT_AAD = b"ronc-totp-vault-v1"
TOTP_BACKUP_AAD = b"ronc-totp-backup-v1"
SECRETS_VAULT_AAD = b"ronc-secrets-vault-v1"
UNIFIED_BACKUP_AAD = b"ronc-unified-backup-v1"

# Password / passphrase bounds
MIN_MASTER_PASSWORD_LEN = 8
MIN_LEGACY_MASTER_PASSWORD_LEN = 6
MIN_BACKUP_PASSPHRASE_LEN = 8
MAX_PASSPHRASE_WIRE_BYTES = 512

# Aligned backup & capacity limits (§12.4.4, §14.5)
TOTP_BACKUP_MAX_DECODED_BYTES = 8 * 1024 * 1024
TOTP_BACKUP_MAX_WIRE_BYTES = 12 * 1024 * 1024
TOTP_BACKUP_MAX_ENTRIES = 5_000

UNIFIED_BACKUP_MAX_DECODED_BYTES = 16 * 1024 * 1024
UNIFIED_BACKUP_MAX_WIRE_BYTES = 24 * 1024 * 1024
MAX_SECRETS_ITEMS = 20_000
MAX_ROUTE_SEGMENT_ID_LEN = 64


def is_valid_route_segment_id(val: str) -> bool:
    """Return True iff val is safe as a single URL path segment in FastAPI/Starlette."""
    if (
        not isinstance(val, str)
        or not val
        or len(val) > MAX_ROUTE_SEGMENT_ID_LEN
        or val in (".", "..")
    ):
        return False
    return not any(
        ch in "/\\?#%" or ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val
    )


class VaultLockedError(RuntimeError):
    """Raised when accessing secrets inside a locked vault or without a valid session."""


class VaultPassphraseError(ValueError):
    """Raised when a master password or backup passphrase is incorrect."""


class VaultCorruptionError(OSError):
    """Raised when vault, journal, or backup data is malformed, corrupted, or conflicted."""


class VaultPairingError(RuntimeError):
    """Raised when an operation violates paired-vault invariants."""


class VaultConflictError(RuntimeError):
    """Raised on state conflicts (missing partner, stale preview, duplicate/HOTP conflict)."""

    def __init__(self, message: str, *, code: str = "conflict") -> None:
        super().__init__(message)
        self.code = code


class VaultExportLimitError(ValueError):
    """Raised when a generated backup would exceed the matching restore limit."""

    def __init__(self, message: str = "backup_exceeds_restore_limit") -> None:
        super().__init__(message)
        self.code = "backup_exceeds_restore_limit"


class VaultValidationError(ValueError):
    """Raised with a fixed machine code and allowlisted field name (zero raw echoes)."""

    def __init__(self, code: str, field: str = "body", message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.field = field


class VaultThrottleError(RuntimeError):
    """Raised immediately (without sleeping) when password verification is throttled."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = max(1, int(retry_after))
        super().__init__(f"Too many failed attempts; retry after {self.retry_after}s")


# Windows 64-bit unsigned tick binding (§14.4)
_WIN_GET_TICK_COUNT64 = None
if os.name == "nt":
    import ctypes

    _WIN_GET_TICK_COUNT64 = ctypes.windll.kernel32.GetTickCount64
    _WIN_GET_TICK_COUNT64.argtypes = ()
    _WIN_GET_TICK_COUNT64.restype = ctypes.c_uint64


def _win_tick_to_seconds(ticks_ms: int) -> float:
    """Convert unsigned 64-bit millisecond tick count to seconds without 32-bit sign flip."""
    return (int(ticks_ms) & 0xFFFFFFFFFFFFFFFF) / 1000.0


def elapsed_clock() -> float:
    """Return a monotonic clock that continues advancing during system sleep (§12.4.1)."""
    if sys.platform == "darwin":
        return time.clock_gettime(time.CLOCK_MONOTONIC)
    if sys.platform.startswith("linux") and hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    if _WIN_GET_TICK_COUNT64 is not None:
        return _win_tick_to_seconds(_WIN_GET_TICK_COUNT64())
    return time.monotonic()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str | None:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except FileNotFoundError:
        return None


def derive_key(
    passphrase: str,
    salt: bytes,
    *,
    n: int = DEFAULT_SCRYPT_N,
    r: int = DEFAULT_SCRYPT_R,
    p: int = DEFAULT_SCRYPT_P,
) -> bytes:
    if not isinstance(passphrase, str) or not passphrase:
        raise VaultPassphraseError("Passphrase cannot be empty")
    if (
        isinstance(n, bool)
        or not isinstance(n, int)
        or n < 1024
        or n > MAX_SCRYPT_N
        or (n & (n - 1)) != 0
        or isinstance(r, bool)
        or not isinstance(r, int)
        or not (1 <= r <= MAX_SCRYPT_R)
        or isinstance(p, bool)
        or not isinstance(p, int)
        or not (1 <= p <= MAX_SCRYPT_P)
        or (128 * n * r) > MAX_SCRYPT_MEM
    ):
        raise VaultCorruptionError("Unsupported Scrypt KDF parameters")
    kdf = Scrypt(salt=salt, length=32, n=n, r=r, p=p)
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt_blob(plaintext: bytes, key: bytes, aad: bytes) -> tuple[str, str]:
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, plaintext, aad)
    return base64.b64encode(nonce).decode("ascii"), base64.b64encode(ct).decode("ascii")


def decrypt_blob(nonce_b64: str, ct_b64: str, key: bytes, aad: bytes) -> bytes:
    try:
        nonce = base64.b64decode(nonce_b64, validate=True)
        ct = base64.b64decode(ct_b64, validate=True)
    except Exception as exc:
        raise VaultCorruptionError(f"Malformed encrypted payload: {exc}") from exc
    if len(nonce) != 12:
        raise VaultCorruptionError("Invalid AES-GCM nonce length")
    try:
        return AESGCM(key).decrypt(nonce, ct, aad)
    except InvalidTag as exc:
        raise VaultPassphraseError("Incorrect password or corrupted encrypted data") from exc


def parse_kdf_block(envelope: dict[str, Any]) -> tuple[bytes, int, int, int, str]:
    kdf = envelope.get("kdf")
    if not isinstance(kdf, dict) or str(kdf.get("name", "")).lower() != "scrypt":
        raise VaultCorruptionError("Unsupported vault KDF")
    salt_b64 = kdf.get("salt")
    if not isinstance(salt_b64, str) or not salt_b64:
        raise VaultCorruptionError("Missing KDF salt")
    try:
        salt = base64.b64decode(salt_b64, validate=True)
    except Exception as exc:
        raise VaultCorruptionError(f"Invalid KDF salt: {exc}") from exc
    if len(salt) < 16:
        raise VaultCorruptionError("KDF salt too short")
    raw_n = kdf.get("n", DEFAULT_SCRYPT_N)
    raw_r = kdf.get("r", DEFAULT_SCRYPT_R)
    raw_p = kdf.get("p", DEFAULT_SCRYPT_P)
    if any(type(v) is not int for v in (raw_n, raw_r, raw_p)):
        raise VaultCorruptionError("KDF parameters must be integers")
    n, r, p = raw_n, raw_r, raw_p
    if n < 2 or (n & (n - 1)) != 0 or r < 1 or p < 1:
        raise VaultCorruptionError("Invalid Scrypt KDF parameters")
    if (128 * n * r) > MAX_SCRYPT_MEM:
        raise VaultCorruptionError("Unsupported Scrypt KDF memory requirement")
    return salt, n, r, p, salt_b64


def fsync_dir(dir_path: str | Path) -> None:
    """Flush directory entries on POSIX so renames and unlinks survive crash."""
    if os.name == "nt":
        return
    fd = os.open(str(dir_path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_staged_file(stage_path: str | Path, data: bytes) -> str:
    """Durably write a staging file (0600 + flush + fsync) and return its SHA-256."""
    target = Path(stage_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(target)
        raise
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(target, 0o600)
    return sha256_bytes(data)


def atomic_write_bytes(path: str | Path, data: bytes, *, prefix: str = ".vault_") -> None:
    """Atomically write bytes with 0600 permissions, file fsync, replace, and dir fsync."""
    target = str(path)
    parent = os.path.dirname(os.path.abspath(target))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, 0o600)
        replace_file(tmp_path, target)
        fsync_dir(parent)
    except Exception:
        if os.path.exists(tmp_path):
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
        raise


def check_backup_export_limits(
    decoded_json_bytes: bytes,
    count: int,
    envelope_dict: dict[str, Any],
    *,
    max_decoded: int,
    max_count: int,
    max_wire: int,
) -> None:
    """Enforce the 3-check pre-export gate (§14.5) so every exported file is restorable."""
    if len(decoded_json_bytes) > max_decoded:
        raise VaultExportLimitError("backup_exceeds_restore_limit")
    if count > max_count:
        raise VaultExportLimitError("backup_exceeds_restore_limit")
    worst_case_body = json.dumps(
        {
            "backup": envelope_dict,
            "passphrase": "p" * MAX_PASSPHRASE_WIRE_BYTES,
            "dry_run": False,
            "conflict_policy": "keep_both",
            "preview_token": "t" * 128,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(worst_case_body) > max_wire:
        raise VaultExportLimitError("backup_exceeds_restore_limit")
