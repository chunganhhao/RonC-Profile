"""Shared AES-256-GCM + Scrypt primitives, durability helpers, clock, and backup limits."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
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

# Recovery Key (X25519 + HKDF-SHA256 + AES-256-GCM + key-bound HMAC)
RECOVERY_KEY_SCHEME = "x25519-hkdf-aes256gcm"
_RECOVERY_KEY_PREFIX = "RONC"
_RECOVERY_SEED_BYTES = 18
_RECOVERY_CHECKSUM_BYTES = 2
_RECOVERY_KEY_B32_LEN = 32  # 20 bytes * 8 / 5 = 32 exact Base32 chars (zero padding)
_RECOVERY_REQUIRED_KEYS = frozenset({"scheme", "pub", "eph_pub", "nonce", "wrapped_key", "mac"})
_RECOVERY_NON_MAC_KEYS = frozenset({"scheme", "pub", "eph_pub", "nonce", "wrapped_key"})
_RECOVERY_CLEAN_RE = re.compile(r"^[A-Z2-7]{32}$")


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


# ---------------------------------------------------------------------------
# Recovery Key (X25519 ECIES sealing + key-bound HMAC-SHA256)
# ---------------------------------------------------------------------------


def _derive_recovery_keypair(seed: bytes) -> tuple[X25519PrivateKey, bytes]:
    if not isinstance(seed, (bytes, bytearray)) or len(seed) != _RECOVERY_SEED_BYTES:
        raise VaultValidationError("invalid_recovery_key", "recovery_key")
    priv_scalar = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"ronc-vault-recovery-x25519-v1",
    ).derive(bytes(seed))
    priv = X25519PrivateKey.from_private_bytes(priv_scalar)
    return priv, priv.public_key().public_bytes_raw()


def generate_recovery_key() -> tuple[str, bytes]:
    """Generate a CSPRNG 144-bit Recovery Key with 16-bit checksum and its X25519 public key."""
    seed = os.urandom(_RECOVERY_SEED_BYTES)
    checksum = hashlib.sha256(b"ronc-recovery-chk-v1|" + seed).digest()[:_RECOVERY_CHECKSUM_BYTES]
    b32 = base64.b32encode(seed + checksum).decode("ascii")
    assert len(b32) == _RECOVERY_KEY_B32_LEN
    groups = [b32[i : i + 4] for i in range(0, _RECOVERY_KEY_B32_LEN, 4)]
    formatted = f"{_RECOVERY_KEY_PREFIX}-" + "-".join(groups)
    _priv, pub_bytes = _derive_recovery_keypair(seed)
    return formatted, pub_bytes


def normalize_recovery_key(raw: str) -> tuple[bytes, bytes, bytes]:
    """Validate and decode a user-entered Recovery Key into (seed_18b, priv_raw_32b, pub_raw_32b)."""
    if not isinstance(raw, str):
        raise VaultValidationError("invalid_recovery_key", "recovery_key")
    cleaned = re.sub(r"[\s-]+", "", raw.strip().upper())
    if cleaned.startswith(_RECOVERY_KEY_PREFIX) and len(cleaned) == (
        len(_RECOVERY_KEY_PREFIX) + _RECOVERY_KEY_B32_LEN
    ):
        cleaned = cleaned[len(_RECOVERY_KEY_PREFIX) :]
    if not _RECOVERY_CLEAN_RE.fullmatch(cleaned):
        raise VaultValidationError("invalid_recovery_key", "recovery_key")
    try:
        decoded = base64.b32decode(cleaned, casefold=False)
    except Exception as exc:
        raise VaultValidationError("invalid_recovery_key", "recovery_key") from exc
    if len(decoded) != _RECOVERY_SEED_BYTES + _RECOVERY_CHECKSUM_BYTES:
        raise VaultValidationError("invalid_recovery_key", "recovery_key")
    seed = decoded[:_RECOVERY_SEED_BYTES]
    chk = decoded[_RECOVERY_SEED_BYTES:]
    expected_chk = hashlib.sha256(b"ronc-recovery-chk-v1|" + seed).digest()[
        :_RECOVERY_CHECKSUM_BYTES
    ]
    if not hmac.compare_digest(chk, expected_chk):
        raise VaultValidationError("invalid_recovery_key", "recovery_key")
    priv, pub_bytes = _derive_recovery_keypair(seed)
    return seed, priv.private_bytes_raw(), pub_bytes


def _canonical_recovery_bytes(block: dict[str, Any]) -> bytes:
    body = {k: block[k] for k in _RECOVERY_NON_MAC_KEYS}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_recovery_binding_mac(vault_key: bytes, block: dict[str, Any], *, aad: bytes) -> str:
    mac_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"ronc-vault-recovery-mac-v1|" + aad,
    ).derive(vault_key)
    tag = hmac.new(mac_key, _canonical_recovery_bytes(block), hashlib.sha256).digest()
    return base64.b64encode(tag).decode("ascii")


def validate_recovery_block(raw_block: Any) -> dict[str, str] | None:
    """Strictly validate an optional envelope `recovery` header without raising on None."""
    if raw_block is None:
        return None
    if not isinstance(raw_block, dict) or set(raw_block.keys()) != _RECOVERY_REQUIRED_KEYS:
        raise VaultCorruptionError("Invalid vault recovery header")
    if raw_block.get("scheme") != RECOVERY_KEY_SCHEME:
        raise VaultCorruptionError("Unsupported vault recovery scheme")
    expected_lens = {
        "pub": 32,
        "eph_pub": 32,
        "nonce": 12,
        "wrapped_key": 48,  # 32-byte AES-256 key + 16-byte GCM tag
        "mac": 32,
    }
    normalized: dict[str, str] = {"scheme": RECOVERY_KEY_SCHEME}
    for field, exp_len in expected_lens.items():
        val = raw_block.get(field)
        if not isinstance(val, str) or not val:
            raise VaultCorruptionError("Malformed vault recovery header field")
        try:
            decoded = base64.b64decode(val, validate=True)
        except Exception as exc:
            raise VaultCorruptionError("Malformed vault recovery header encoding") from exc
        if len(decoded) != exp_len:
            raise VaultCorruptionError("Invalid vault recovery header field length")
        normalized[field] = val
    return normalized


def verify_recovery_block_mac(vault_key: bytes, block: dict[str, str], *, aad: bytes) -> None:
    expected = compute_recovery_binding_mac(vault_key, block, aad=aad)
    presented = block.get("mac", "")
    if not isinstance(presented, str) or not hmac.compare_digest(presented, expected):
        raise VaultCorruptionError("Vault recovery metadata failed integrity check")


def seal_vault_key_for_recovery(
    vault_key: bytes, rec_pub_bytes: bytes, *, aad: bytes
) -> dict[str, str]:
    """Seal a 32-byte vault symmetric key to the recovery X25519 public key with a key-bound MAC."""
    if len(vault_key) != 32 or len(rec_pub_bytes) != 32:
        raise ValueError("vault_key and rec_pub_bytes must be 32 bytes")
    eph_priv = X25519PrivateKey.generate()
    eph_pub = eph_priv.public_key().public_bytes_raw()
    shared = eph_priv.exchange(X25519PublicKey.from_public_bytes(rec_pub_bytes))
    wrap_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=eph_pub + rec_pub_bytes,
        info=b"ronc-vault-recovery-seal-v1|" + aad,
    ).derive(shared)
    nonce = os.urandom(12)
    wrap_aad = b"ronc-vault-recovery-wrap-v1|" + aad + b"|" + eph_pub + rec_pub_bytes
    wrapped_key = AESGCM(wrap_key).encrypt(nonce, vault_key, wrap_aad)
    block: dict[str, str] = {
        "scheme": RECOVERY_KEY_SCHEME,
        "pub": base64.b64encode(rec_pub_bytes).decode("ascii"),
        "eph_pub": base64.b64encode(eph_pub).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "wrapped_key": base64.b64encode(wrapped_key).decode("ascii"),
    }
    block["mac"] = compute_recovery_binding_mac(vault_key, block, aad=aad)
    return block


def unseal_vault_key_with_recovery(
    block: dict[str, str], recovery_key_str: str, *, aad: bytes
) -> tuple[bytes, bytes]:
    """Unseal a 32-byte vault symmetric key using the user's Recovery Key."""
    _seed, rec_priv_bytes, rec_pub_bytes = normalize_recovery_key(recovery_key_str)
    stored_pub = base64.b64decode(block["pub"], validate=True)
    if not hmac.compare_digest(stored_pub, rec_pub_bytes):
        raise VaultPassphraseError("Incorrect recovery key")
    eph_pub = base64.b64decode(block["eph_pub"], validate=True)
    nonce = base64.b64decode(block["nonce"], validate=True)
    wrapped_key = base64.b64decode(block["wrapped_key"], validate=True)
    rec_priv = X25519PrivateKey.from_private_bytes(rec_priv_bytes)
    try:
        shared = rec_priv.exchange(X25519PublicKey.from_public_bytes(eph_pub))
    except ValueError as exc:
        raise VaultCorruptionError("Invalid ephemeral recovery public key") from exc
    wrap_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=eph_pub + rec_pub_bytes,
        info=b"ronc-vault-recovery-seal-v1|" + aad,
    ).derive(shared)
    wrap_aad = b"ronc-vault-recovery-wrap-v1|" + aad + b"|" + eph_pub + rec_pub_bytes
    try:
        vault_key = AESGCM(wrap_key).decrypt(nonce, wrapped_key, wrap_aad)
    except InvalidTag as exc:
        raise VaultPassphraseError("Incorrect recovery key") from exc
    if len(vault_key) != 32:
        raise VaultCorruptionError("Unsealed vault key has invalid length")
    verify_recovery_block_mac(vault_key, block, aad=aad)
    return vault_key, rec_pub_bytes
