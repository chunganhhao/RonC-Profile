"""Encrypted 2FA (TOTP/HOTP) Vault service with AES-256-GCM + Scrypt and atomic storage."""

from __future__ import annotations

import base64
import contextlib
import json
import math
import os
import secrets
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from ...core import config as app_config
from ...core.logging import get_logger
from ...utils.totp import (
    MAX_HOTP_COUNTER,
    MAX_PERIOD,
    MIN_PERIOD,
    OTP_ALGORITHMS,
    OTP_DIGITS,
    OTP_TYPES,
    ParsedOTP,
    build_otpauth_uri,
    clean_totp_secret,
    format_otp_code,
    generate_otp,
    normalize_base32_secret,
    parse_import_payload,
    parse_otpauth_uri,
)
from ...utils.totp_icons import resolve_service_badge
from ..browser.lease import replace_file, store_lease

if TYPE_CHECKING:
    from ...interfaces.protocols import IProfileManager

logger = get_logger("totp.vault")

_VAULT_FORMAT = "ronc-totp-vault"
_BACKUP_FORMAT = "ronc-totp-backup"
_FORMAT_VERSION = 1
_VAULT_AAD = b"ronc-totp-vault-v1"
_BACKUP_AAD = b"ronc-totp-backup-v1"
_DEFAULT_SCRYPT_N = 32768
_DEFAULT_SCRYPT_R = 8
_DEFAULT_SCRYPT_P = 1
_MIN_MASTER_PASSWORD_LEN = 6
_MIN_BACKUP_PASSPHRASE_LEN = 8
_MAX_SCRYPT_N = 1 << 20
_MAX_SCRYPT_R = 64
_MAX_SCRYPT_P = 16
_MAX_SCRYPT_MEM = 256 * 1024 * 1024  # 256 MiB cap against crafted backup/vault KDF DoS


class VaultLockedError(RuntimeError):
    """Raised when accessing entries inside an encrypted, locked 2FA vault."""


class VaultPassphraseError(ValueError):
    """Raised when a master password or backup passphrase is incorrect."""


class VaultCorruptionError(OSError):
    """Raised when vault or backup data is malformed or corrupted."""


def _derive_key(
    passphrase: str,
    salt: bytes,
    *,
    n: int = _DEFAULT_SCRYPT_N,
    r: int = _DEFAULT_SCRYPT_R,
    p: int = _DEFAULT_SCRYPT_P,
) -> bytes:
    if not isinstance(passphrase, str) or not passphrase:
        raise VaultPassphraseError("Passphrase cannot be empty")
    if (
        isinstance(n, bool)
        or not isinstance(n, int)
        or n < 1024
        or n > _MAX_SCRYPT_N
        or (n & (n - 1)) != 0
        or isinstance(r, bool)
        or not isinstance(r, int)
        or not (1 <= r <= _MAX_SCRYPT_R)
        or isinstance(p, bool)
        or not isinstance(p, int)
        or not (1 <= p <= _MAX_SCRYPT_P)
        or (128 * n * r) > _MAX_SCRYPT_MEM
    ):
        raise VaultCorruptionError("Unsupported Scrypt KDF parameters")
    kdf = Scrypt(salt=salt, length=32, n=n, r=r, p=p)
    return kdf.derive(passphrase.encode("utf-8"))


def _encrypt_blob(plaintext: bytes, key: bytes, aad: bytes) -> tuple[str, str]:
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, plaintext, aad)
    return base64.b64encode(nonce).decode("ascii"), base64.b64encode(ct).decode("ascii")


def _decrypt_blob(nonce_b64: str, ct_b64: str, key: bytes, aad: bytes) -> bytes:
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


def _parse_kdf_block(envelope: dict[str, Any]) -> tuple[bytes, int, int, int, str]:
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
    raw_n = kdf.get("n", _DEFAULT_SCRYPT_N)
    raw_r = kdf.get("r", _DEFAULT_SCRYPT_R)
    raw_p = kdf.get("p", _DEFAULT_SCRYPT_P)
    if any(type(v) is not int for v in (raw_n, raw_r, raw_p)):
        raise VaultCorruptionError("KDF parameters must be integers")
    n, r, p = raw_n, raw_r, raw_p
    if n < 2 or (n & (n - 1)) != 0 or r < 1 or p < 1:
        raise VaultCorruptionError("Invalid Scrypt KDF parameters")
    if (128 * n * r) > _MAX_SCRYPT_MEM:
        raise VaultCorruptionError("Unsupported Scrypt KDF memory requirement")
    return salt, n, r, p, salt_b64


def _normalize_otp_params(
    *,
    secret: str,
    otp_type: str = "totp",
    algorithm: str = "SHA1",
    digits: int = 6,
    period: int = 30,
    counter: int = 0,
) -> tuple[str, str, str, int, int, int]:
    norm_secret = normalize_base32_secret(secret)
    if not norm_secret:
        raise ValueError("Invalid Base32 2FA secret")
    norm_type = str(otp_type or "totp").strip().lower()
    if norm_type not in OTP_TYPES:
        raise ValueError(f"otp_type must be one of: {', '.join(OTP_TYPES)}")
    norm_algo = str(algorithm or "SHA1").strip().upper().replace("-", "")
    if norm_algo not in OTP_ALGORITHMS:
        raise ValueError(f"algorithm must be one of: {', '.join(OTP_ALGORITHMS)}")
    if type(digits) is not int or digits not in OTP_DIGITS:
        raise ValueError("digits must be 6 or 8")
    if norm_type == "hotp":
        if type(counter) is not int or not (0 <= counter <= MAX_HOTP_COUNTER):
            raise ValueError(f"counter must be an integer between 0 and {MAX_HOTP_COUNTER}")
        return norm_secret, norm_type, norm_algo, digits, 30, counter
    if type(period) is not int or not (MIN_PERIOD <= period <= MAX_PERIOD):
        raise ValueError(f"period must be between {MIN_PERIOD} and {MAX_PERIOD} seconds")
    return norm_secret, norm_type, norm_algo, digits, period, 0


def _dedup_key(
    secret: str,
    otp_type: str,
    algorithm: str,
    digits: int,
    period: int,
    issuer: str,
    account: str,
    profile_name: str | None = None,
) -> tuple[str, str, str, int, int, str, str, str]:
    return (
        secret,
        otp_type,
        algorithm,
        digits,
        period,
        issuer.strip().casefold(),
        account.strip().casefold(),
        (profile_name or "").strip().casefold(),
    )


@dataclass
class TotpEntry:
    id: str
    issuer: str
    account: str
    secret: str
    otp_type: str = "totp"
    algorithm: str = "SHA1"
    digits: int = 6
    period: int = 30
    counter: int = 0
    group: str = ""
    profile_name: str | None = None
    notes: str = ""
    favorite: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def dedup_tuple(self) -> tuple[str, str, str, int, int, str, str, str]:
        return _dedup_key(
            self.secret,
            self.otp_type,
            self.algorithm,
            self.digits,
            self.period,
            self.issuer,
            self.account,
            self.profile_name,
        )

    def to_public_dict(self, *, now: float | None = None) -> dict[str, Any]:
        """Serialize entry with live OTP code and badge metadata — NEVER includes secret."""
        res = generate_otp(
            self.secret,
            otp_type=self.otp_type,
            algorithm=self.algorithm,
            digits=self.digits,
            period=self.period,
            counter=self.counter,
            now=now,
        )
        code = res[0] if res else ""
        remaining = res[1] if res else None
        return {
            "id": self.id,
            "issuer": self.issuer,
            "account": self.account,
            "otp_type": self.otp_type,
            "algorithm": self.algorithm,
            "digits": self.digits,
            "period": self.period,
            "counter": self.counter,
            "group": self.group,
            "profile_name": self.profile_name,
            "notes": self.notes,
            "favorite": bool(self.favorite),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "code": code,
            "formatted_code": format_otp_code(code),
            "remaining": remaining,
            "badge": resolve_service_badge(self.issuer, self.account),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TotpEntry:
        if not isinstance(data, dict):
            raise VaultCorruptionError("Vault entry must be a JSON object")
        raw_id = data.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise VaultCorruptionError("Vault entry missing valid 'id'")
        raw_secret = data.get("secret")
        if not isinstance(raw_secret, str) or not raw_secret.strip():
            raise VaultCorruptionError(f"Vault entry '{raw_id}' missing valid 'secret'")
        for req_key in ("otp_type", "algorithm", "digits"):
            if req_key not in data:
                raise VaultCorruptionError(f"Vault entry '{raw_id}' missing required '{req_key}'")
        raw_type = data["otp_type"]
        raw_algo = data["algorithm"]
        if not isinstance(raw_type, str) or not isinstance(raw_algo, str):
            raise VaultCorruptionError(f"Vault entry '{raw_id}' has invalid otp_type/algorithm")
        raw_type_norm = raw_type.strip().lower()
        if raw_type_norm == "hotp":
            if "counter" not in data:
                raise VaultCorruptionError(f"HOTP vault entry '{raw_id}' missing 'counter'")
            raw_period = data.get("period", 30)
            raw_counter = data["counter"]
        elif raw_type_norm == "totp":
            if "period" not in data:
                raise VaultCorruptionError(f"TOTP vault entry '{raw_id}' missing 'period'")
            raw_period = data["period"]
            raw_counter = data.get("counter", 0)
        else:
            raise VaultCorruptionError(f"Vault entry '{raw_id}' has invalid otp_type")
        raw_digits = data["digits"]
        try:
            secret, otp_type, algo, digits, period, counter = _normalize_otp_params(
                secret=raw_secret.strip(),
                otp_type=raw_type,
                algorithm=raw_algo,
                digits=raw_digits,
                period=raw_period,
                counter=raw_counter,
            )
        except (TypeError, ValueError) as exc:
            raise VaultCorruptionError(f"Vault entry '{raw_id}' invalid OTP params: {exc}") from exc
        for str_key in ("issuer", "account", "group", "notes"):
            val = data.get(str_key)
            if val is not None and not isinstance(val, str):
                raise VaultCorruptionError(
                    f"Vault entry '{raw_id}' field '{str_key}' must be string"
                )
        prof = data.get("profile_name")
        if prof is not None and not isinstance(prof, str):
            raise VaultCorruptionError(
                f"Vault entry '{raw_id}' field 'profile_name' must be string"
            )
        clean_prof = prof.strip() if isinstance(prof, str) and prof.strip() else None
        fav = data.get("favorite", False)
        if type(fav) is not bool:
            raise VaultCorruptionError(f"Vault entry '{raw_id}' field 'favorite' must be boolean")
        now = time.time()
        raw_created = data.get("created_at", now)
        raw_updated = data.get("updated_at", now)
        parsed_ts: dict[str, float] = {}
        for ts_key, ts_val in (("created_at", raw_created), ("updated_at", raw_updated)):
            if isinstance(ts_val, bool) or not isinstance(ts_val, (int, float)):
                raise VaultCorruptionError(f"Vault entry '{raw_id}' invalid '{ts_key}'")
            try:
                ts_float = float(ts_val)
            except OverflowError as exc:
                raise VaultCorruptionError(f"Vault entry '{raw_id}' invalid '{ts_key}'") from exc
            if not math.isfinite(ts_float):
                raise VaultCorruptionError(f"Vault entry '{raw_id}' invalid '{ts_key}'")
            parsed_ts[ts_key] = ts_float
        return cls(
            id=raw_id.strip(),
            issuer=(data.get("issuer") or "").strip()[:120],
            account=(data.get("account") or "").strip()[:160],
            secret=secret,
            otp_type=otp_type,
            algorithm=algo,
            digits=digits,
            period=period,
            counter=counter,
            group=(data.get("group") or "").strip()[:64],
            profile_name=clean_prof,
            notes=(data.get("notes") or "").strip()[:1000],
            favorite=fav,
            created_at=parsed_ts["created_at"],
            updated_at=parsed_ts["updated_at"],
        )


def _parse_entry_list(raw_entries: object) -> dict[str, TotpEntry]:
    if not isinstance(raw_entries, list):
        raise VaultCorruptionError("Vault entries must be a list")
    out: dict[str, TotpEntry] = {}
    for item in raw_entries:
        entry = TotpEntry.from_dict(item)
        if entry.id in out:
            raise VaultCorruptionError(f"Duplicate entry ID '{entry.id}' in vault")
        out[entry.id] = entry
    return out


class TotpVaultService:
    """Thread-safe, process-leased 2FA vault supporting optional AES-256-GCM encryption."""

    def __init__(self, file_path: str | None = None) -> None:
        self._explicit_path = file_path
        self._lock = threading.RLock()
        self._entries: dict[str, TotpEntry] = {}
        self._encrypted = False
        self._locked = False
        self._corrupt_error: str | None = None
        self._disk_entry_count = 0
        self._master_key: bytes | None = None
        self._master_kdf: tuple[str, int, int, int] | None = None
        self._last_store_key: tuple[str, bytes | None] | None = None
        self.reload()

    @property
    def file_path(self) -> str:
        return self._explicit_path or app_config.TOTP_VAULT_FILE

    @staticmethod
    def _read_raw(path: str) -> bytes | None:
        try:
            with open(path, "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def _clear_key_locked(self) -> None:
        self._master_key = None
        self._master_kdf = None
        self._entries = {}

    def _apply_raw_locked(self, path: str, raw: bytes | None, *, strict: bool = False) -> None:
        if raw is None:
            self._encrypted = False
            self._locked = False
            self._corrupt_error = None
            self._disk_entry_count = 0
            self._clear_key_locked()
            self._last_store_key = (path, None)
            return

        def _fail(msg: str, exc: Exception | None = None) -> None:
            if strict:
                if exc is not None:
                    raise VaultCorruptionError(msg) from exc
                raise VaultCorruptionError(msg)
            logger.error("%s (path=%s)", msg, path)
            self._corrupt_error = msg
            self._locked = False
            self._clear_key_locked()
            self._disk_entry_count = 0
            self._last_store_key = (path, raw)

        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            _fail(f"Invalid 2FA vault JSON: {exc}", exc)
            return

        if not isinstance(envelope, dict):
            _fail("2FA vault root must be a JSON object")
            return
        if envelope.get("format") != _VAULT_FORMAT:
            _fail("Invalid 2FA vault format header")
            return
        ver = envelope.get("version")
        if type(ver) is not int or ver != _FORMAT_VERSION:
            _fail("Unsupported 2FA vault format version")
            return
        is_enc = envelope.get("encrypted", False)
        if type(is_enc) is not bool:
            _fail("Invalid 'encrypted' flag in 2FA vault header")
            return

        self._encrypted = is_enc
        if is_enc:
            try:
                _salt, n, r, p, salt_b64 = _parse_kdf_block(envelope)
            except VaultCorruptionError as exc:
                _fail(str(exc), exc)
                return

            raw_count = envelope.get("entry_count", 0)
            if type(raw_count) is not int or raw_count < 0:
                _fail("Invalid entry_count in vault header")
                return

            disk_kdf = (salt_b64, n, r, p)
            self._disk_entry_count = raw_count
            if self._master_key is not None and self._master_kdf == disk_kdf:
                try:
                    nonce_b64 = str(envelope.get("nonce") or "")
                    ct_b64 = str(envelope.get("ciphertext") or "")
                    plaintext = _decrypt_blob(nonce_b64, ct_b64, self._master_key, _VAULT_AAD)
                except VaultPassphraseError:
                    self._locked = True
                    self._corrupt_error = None
                    self._clear_key_locked()
                    self._last_store_key = (path, raw)
                    return
                except VaultCorruptionError as exc:
                    _fail(str(exc), exc)
                    return
                try:
                    payload = json.loads(plaintext.decode("utf-8"))
                    if not isinstance(payload, dict) or "entries" not in payload:
                        raise VaultCorruptionError("Corrupted decrypted vault payload")
                    parsed_entries = _parse_entry_list(payload["entries"])
                    if "entry_count" in envelope and raw_count != len(parsed_entries):
                        raise VaultCorruptionError("2FA vault entry_count does not match entries")
                except (VaultCorruptionError, ValueError, UnicodeDecodeError) as exc:
                    _fail(str(exc), exc)
                    return
                self._entries = parsed_entries
                self._disk_entry_count = len(parsed_entries)
                self._locked = False
                self._corrupt_error = None
            else:
                self._locked = True
                self._corrupt_error = None
                self._clear_key_locked()
            self._last_store_key = (path, raw)
            return

        # Plain mode
        if "entries" not in envelope:
            _fail("2FA vault missing 'entries' field")
            return
        self._clear_key_locked()
        self._locked = False
        try:
            parsed_entries = _parse_entry_list(envelope["entries"])
            if "entry_count" in envelope:
                raw_count = envelope["entry_count"]
                if type(raw_count) is not int or raw_count != len(parsed_entries):
                    raise VaultCorruptionError("2FA vault entry_count does not match entries")
            self._entries = parsed_entries
            self._disk_entry_count = len(parsed_entries)
            self._corrupt_error = None
        except VaultCorruptionError as exc:
            _fail(str(exc), exc)
            return
        self._last_store_key = (path, raw)

    def reload(self) -> None:
        with self._lock:
            path = self.file_path
            try:
                raw = self._read_raw(path)
            except OSError as exc:
                logger.error("Failed to read 2FA vault from %s: %s", path, exc)
                return
            store_key = (path, raw)
            if store_key == self._last_store_key:
                return
            self._apply_raw_locked(path, raw, strict=False)

    @contextlib.contextmanager
    def _write_transaction(self):
        with self._lock, store_lease(self.file_path):
            prev_entries = dict(self._entries)
            prev_enc = self._encrypted
            prev_locked = self._locked
            prev_count = self._disk_entry_count
            prev_key = self._master_key
            prev_kdf = self._master_kdf
            path = self.file_path
            raw = self._read_raw(path)
            self._apply_raw_locked(path, raw, strict=True)
            kdf_changed = (
                self._encrypted and prev_kdf is not None and self._master_kdf != prev_kdf
            ) or (self._locked and not prev_locked)
            try:
                yield
            except BaseException:
                if kdf_changed:
                    # Do not restore stale unlocked key material when disk was externally re-keyed/locked.
                    self._last_store_key = None
                    raise
                self._entries = prev_entries
                self._encrypted = prev_enc
                self._locked = prev_locked
                self._disk_entry_count = prev_count
                self._master_key = prev_key
                self._master_kdf = prev_kdf
                self._last_store_key = None
                raise

    def _save_locked(self) -> None:
        path = self.file_path
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        now = time.time()
        entry_dicts = [e.to_dict() for e in self._entries.values()]
        if self._encrypted:
            if self._master_key is None or self._master_kdf is None:
                raise VaultLockedError("Cannot write encrypted vault while locked")
            salt_b64, n, r, p = self._master_kdf
            plaintext = json.dumps(
                {"entries": entry_dicts}, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            nonce_b64, ct_b64 = _encrypt_blob(plaintext, self._master_key, _VAULT_AAD)
            envelope: dict[str, Any] = {
                "format": _VAULT_FORMAT,
                "version": _FORMAT_VERSION,
                "encrypted": True,
                "kdf": {"name": "scrypt", "n": n, "r": r, "p": p, "salt": salt_b64},
                "nonce": nonce_b64,
                "ciphertext": ct_b64,
                "entry_count": len(entry_dicts),
                "updated_at": now,
            }
        else:
            envelope = {
                "format": _VAULT_FORMAT,
                "version": _FORMAT_VERSION,
                "encrypted": False,
                "entry_count": len(entry_dicts),
                "updated_at": now,
                "entries": entry_dicts,
            }
        payload_bytes = json.dumps(envelope, indent=2, ensure_ascii=False).encode("utf-8")
        fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".totp_vault_", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(payload_bytes)
            if os.name != "nt":
                with contextlib.suppress(OSError):
                    os.chmod(tmp_path, 0o600)
            replace_file(tmp_path, path)
            self._disk_entry_count = len(entry_dicts)
            self._last_store_key = (path, payload_bytes)
        except Exception:
            if os.path.exists(tmp_path):
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
            raise

    def _require_unlocked_locked(self) -> None:
        if self._corrupt_error:
            raise VaultCorruptionError(self._corrupt_error)
        if self._locked:
            raise VaultLockedError("2FA Vault is locked; unlock with your master password first")

    # --- Public query API -------------------------------------------------

    def status(self) -> dict[str, Any]:
        with self._lock:
            self.reload()
            if self._corrupt_error:
                return {
                    "encrypted": self._encrypted,
                    "locked": False,
                    "entry_count": 0,
                    "groups": [],
                    "corrupted": True,
                    "error": self._corrupt_error,
                }
            groups: list[str] = []
            if not self._locked:
                groups = sorted({e.group for e in self._entries.values() if e.group})
            return {
                "encrypted": self._encrypted,
                "locked": self._locked,
                "entry_count": len(self._entries) if not self._locked else self._disk_entry_count,
                "groups": groups,
            }

    def list_entries(
        self,
        *,
        profile_name: str | None = None,
        group: str | None = None,
        query: str | None = None,
        favorites_only: bool = False,
        linked_only: bool = False,
        standalone_only: bool = False,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            self.reload()
            self._require_unlocked_locked()
            items = list(self._entries.values())
            if profile_name is not None:
                target_cf = profile_name.strip().casefold()
                items = [e for e in items if (e.profile_name or "").casefold() == target_cf]
            if group is not None and group.strip():
                g_cf = group.strip().casefold()
                items = [e for e in items if e.group.casefold() == g_cf]
            if favorites_only:
                items = [e for e in items if e.favorite]
            if linked_only:
                items = [e for e in items if bool(e.profile_name)]
            if standalone_only:
                items = [e for e in items if not e.profile_name]
            if query and query.strip():
                q = query.strip().casefold()
                items = [
                    e
                    for e in items
                    if q in e.issuer.casefold()
                    or q in e.account.casefold()
                    or q in e.group.casefold()
                    or q in (e.profile_name or "").casefold()
                    or q in e.notes.casefold()
                ]
            items.sort(key=lambda e: (not e.favorite, e.issuer.casefold(), e.account.casefold()))
            return [e.to_public_dict(now=now) for e in items]

    def get_entry(self, entry_id: str) -> TotpEntry | None:
        with self._lock:
            self.reload()
            self._require_unlocked_locked()
            entry = self._entries.get(entry_id)
            return TotpEntry(**asdict(entry)) if entry is not None else None

    def get_entry_code(self, entry_id: str, now: float | None = None) -> tuple[str, int | None]:
        with self._lock:
            self.reload()
            self._require_unlocked_locked()
            entry = self._entries.get(entry_id)
            if entry is None:
                raise KeyError(f"2FA entry '{entry_id}' not found")
            res = generate_otp(
                entry.secret,
                otp_type=entry.otp_type,
                algorithm=entry.algorithm,
                digits=entry.digits,
                period=entry.period,
                counter=entry.counter,
                now=now,
            )
            if res is None:
                raise ValueError("Stored OTP secret is invalid")
            return res

    def get_entry_secret(self, entry_id: str) -> dict[str, str]:
        with self._lock:
            self.reload()
            self._require_unlocked_locked()
            entry = self._entries.get(entry_id)
            if entry is None:
                raise KeyError(f"2FA entry '{entry_id}' not found")
            return {
                "id": entry.id,
                "secret": entry.secret,
                "otpauth_uri": build_otpauth_uri(entry),
            }

    # --- Mutations --------------------------------------------------------

    def add_entry(
        self,
        *,
        secret: str,
        issuer: str = "",
        account: str = "",
        otp_type: str | None = None,
        algorithm: str | None = None,
        digits: int | None = None,
        period: int | None = None,
        counter: int | None = None,
        group: str = "",
        profile_name: str | None = None,
        notes: str = "",
        favorite: bool = False,
    ) -> TotpEntry:
        raw = str(secret or "").strip()
        if raw.lower().startswith("otpauth://"):
            parsed = parse_otpauth_uri(raw)
            if parsed is None:
                raise ValueError("Invalid otpauth:// URI")
            raw = parsed.secret
            issuer = issuer.strip() or parsed.issuer
            account = account.strip() or parsed.account
            otp_type = parsed.otp_type if otp_type is None else otp_type
            algorithm = parsed.algorithm if algorithm is None else algorithm
            digits = parsed.digits if digits is None else digits
            period = parsed.period if period is None else period
            counter = parsed.counter if counter is None else counter
        else:
            otp_type = "totp" if otp_type is None else otp_type
            algorithm = "SHA1" if algorithm is None else algorithm
            digits = 6 if digits is None else digits
            period = 30 if period is None else period
            counter = 0 if counter is None else counter

        norm_secret, norm_type, norm_algo, norm_digits, norm_period, norm_counter = (
            _normalize_otp_params(
                secret=raw,
                otp_type=otp_type,
                algorithm=algorithm,
                digits=digits,
                period=period,
                counter=counter,
            )
        )
        now = time.time()
        clean_prof = (
            profile_name.strip() if isinstance(profile_name, str) and profile_name.strip() else None
        )
        with self._write_transaction():
            self._require_unlocked_locked()
            entry_id = secrets.token_hex(6)
            while entry_id in self._entries:
                entry_id = secrets.token_hex(6)
            entry = TotpEntry(
                id=entry_id,
                issuer=str(issuer or "").strip()[:120] or "2FA",
                account=str(account or "").strip()[:160],
                secret=norm_secret,
                otp_type=norm_type,
                algorithm=norm_algo,
                digits=norm_digits,
                period=norm_period,
                counter=norm_counter,
                group=str(group or "").strip()[:64],
                profile_name=clean_prof,
                notes=str(notes or "").strip()[:1000],
                favorite=bool(favorite),
                created_at=now,
                updated_at=now,
            )
            self._entries[entry.id] = entry
            self._save_locked()
            return TotpEntry(**asdict(entry))

    def update_entry(self, entry_id: str, **fields: Any) -> TotpEntry:
        with self._write_transaction():
            self._require_unlocked_locked()
            entry = self._entries.get(entry_id)
            if entry is None:
                raise KeyError(f"2FA entry '{entry_id}' not found")

            new_secret = entry.secret
            new_type = entry.otp_type
            new_algo = entry.algorithm
            new_digits = entry.digits
            new_period = entry.period
            new_counter = entry.counter
            new_issuer = entry.issuer
            new_account = entry.account

            if "secret" in fields and fields["secret"] is not None:
                raw_s = str(fields["secret"]).strip()
                if raw_s.lower().startswith("otpauth://"):
                    parsed = parse_otpauth_uri(raw_s)
                    if parsed is None:
                        raise ValueError("Invalid otpauth:// URI")
                    new_secret = parsed.secret
                    new_type = parsed.otp_type
                    new_algo = parsed.algorithm
                    new_digits = parsed.digits
                    new_period = parsed.period
                    new_counter = parsed.counter
                    if "issuer" not in fields or fields["issuer"] in (None, ""):
                        new_issuer = parsed.issuer or new_issuer
                    if "account" not in fields or fields["account"] in (None, ""):
                        new_account = parsed.account or new_account
                elif raw_s:
                    new_secret = raw_s

            if "issuer" in fields and fields["issuer"] not in (None, ""):
                new_issuer = str(fields["issuer"]).strip()[:120]
            elif (
                "issuer" in fields
                and fields["issuer"] == ""
                and not (
                    isinstance(fields.get("secret"), str)
                    and fields["secret"].strip().lower().startswith("otpauth://")
                )
            ):
                new_issuer = ""
            if "account" in fields and fields["account"] not in (None, ""):
                new_account = str(fields["account"]).strip()[:160]
            elif (
                "account" in fields
                and fields["account"] == ""
                and not (
                    isinstance(fields.get("secret"), str)
                    and fields["secret"].strip().lower().startswith("otpauth://")
                )
            ):
                new_account = ""
            if "otp_type" in fields and fields["otp_type"] is not None:
                new_type = str(fields["otp_type"])
            if "algorithm" in fields and fields["algorithm"] is not None:
                new_algo = str(fields["algorithm"])
            if "digits" in fields and fields["digits"] is not None:
                new_digits = fields["digits"]
            if "period" in fields and fields["period"] is not None:
                new_period = fields["period"]
            if "counter" in fields and fields["counter"] is not None:
                new_counter = fields["counter"]

            norm_secret, norm_type, norm_algo, norm_digits, norm_period, norm_counter = (
                _normalize_otp_params(
                    secret=new_secret,
                    otp_type=new_type,
                    algorithm=new_algo,
                    digits=new_digits,
                    period=new_period,
                    counter=new_counter,
                )
            )
            entry.secret = norm_secret
            entry.otp_type = norm_type
            entry.algorithm = norm_algo
            entry.digits = norm_digits
            entry.period = norm_period
            entry.counter = norm_counter
            entry.issuer = new_issuer or "2FA"
            entry.account = new_account

            if "group" in fields and fields["group"] is not None:
                entry.group = str(fields["group"]).strip()[:64]
            if "profile_name" in fields:
                pv = fields["profile_name"]
                entry.profile_name = str(pv).strip() if isinstance(pv, str) and pv.strip() else None
            if "notes" in fields and fields["notes"] is not None:
                entry.notes = str(fields["notes"]).strip()[:1000]
            if "favorite" in fields and fields["favorite"] is not None:
                entry.favorite = bool(fields["favorite"])
            entry.updated_at = time.time()
            self._save_locked()
            return TotpEntry(**asdict(entry))

    def delete_entry(self, entry_id: str) -> bool:
        with self._write_transaction():
            self._require_unlocked_locked()
            if entry_id not in self._entries:
                return False
            del self._entries[entry_id]
            self._save_locked()
            return True

    def increment_hotp(self, entry_id: str) -> dict[str, Any]:
        with self._write_transaction():
            self._require_unlocked_locked()
            entry = self._entries.get(entry_id)
            if entry is None:
                raise KeyError(f"2FA entry '{entry_id}' not found")
            if entry.otp_type != "hotp":
                raise ValueError("Counter increment is only valid for HOTP entries")
            if entry.counter >= MAX_HOTP_COUNTER:
                raise ValueError("HOTP counter has reached maximum 64-bit value")
            entry.counter += 1
            entry.updated_at = time.time()
            self._save_locked()
            return entry.to_public_dict()

    # --- Import & Profile sync -------------------------------------------

    def import_text(
        self,
        raw_text: str,
        *,
        group: str = "",
        profile_name: str | None = None,
    ) -> dict[str, Any]:
        parsed_list, errors = parse_import_payload(raw_text)
        if not parsed_list:
            return {"imported": 0, "skipped": 0, "errors": errors, "entries": []}
        clean_group = str(group or "").strip()[:64]
        clean_prof = (
            profile_name.strip() if isinstance(profile_name, str) and profile_name.strip() else None
        )
        imported_entries: list[TotpEntry] = []
        skipped = 0
        now = time.time()
        with self._write_transaction():
            self._require_unlocked_locked()
            existing_keys = {e.dedup_tuple() for e in self._entries.values()}
            existing_content_keys = {e.dedup_tuple()[:7] for e in self._entries.values()}
            for item in parsed_list:
                if not isinstance(item, ParsedOTP):
                    continue
                issuer = (item.issuer or "").strip()[:120] or "2FA"
                account = (item.account or "").strip()[:160]
                key = _dedup_key(
                    item.secret,
                    item.otp_type,
                    item.algorithm,
                    item.digits,
                    item.period,
                    issuer,
                    account,
                    clean_prof,
                )
                if clean_prof is not None:
                    if key in existing_keys:
                        skipped += 1
                        continue
                else:
                    if key[:7] in existing_content_keys:
                        skipped += 1
                        continue
                eid = secrets.token_hex(6)
                while eid in self._entries:
                    eid = secrets.token_hex(6)
                entry = TotpEntry(
                    id=eid,
                    issuer=issuer,
                    account=account,
                    secret=item.secret,
                    otp_type=item.otp_type,
                    algorithm=item.algorithm,
                    digits=item.digits,
                    period=item.period,
                    counter=item.counter,
                    group=clean_group,
                    profile_name=clean_prof,
                    created_at=now,
                    updated_at=now,
                )
                self._entries[eid] = entry
                existing_keys.add(key)
                existing_content_keys.add(key[:7])
                imported_entries.append(entry)
            if imported_entries:
                self._save_locked()
        return {
            "imported": len(imported_entries),
            "skipped": skipped,
            "errors": errors,
            "entries": [e.to_public_dict() for e in imported_entries],
        }

    def count_unsynced_profiles(self, pm: IProfileManager) -> int:
        with self._lock:
            self.reload()
            if self._corrupt_error or self._locked:
                return 0
            existing_secrets = {e.secret for e in self._entries.values()}
            count = 0
            for p in pm.list_profiles():
                raw = getattr(p, "two_fa_secret", None)
                if not raw:
                    continue
                norm = normalize_base32_secret(clean_totp_secret(raw) or raw)
                if norm and norm not in existing_secrets:
                    count += 1
            return count

    def import_from_profiles(self, pm: IProfileManager) -> dict[str, int]:
        profiles = pm.list_profiles()
        imported = 0
        skipped = 0
        now = time.time()
        with self._write_transaction():
            self._require_unlocked_locked()
            existing_secrets = {e.secret for e in self._entries.values()}
            for p in profiles:
                raw = getattr(p, "two_fa_secret", None)
                if not raw:
                    continue
                norm = normalize_base32_secret(clean_totp_secret(raw) or raw)
                if not norm:
                    skipped += 1
                    continue
                if norm in existing_secrets:
                    skipped += 1
                    continue
                eid = secrets.token_hex(6)
                while eid in self._entries:
                    eid = secrets.token_hex(6)
                issuer = (getattr(p, "group", None) or "").strip() or p.name
                account = (getattr(p, "account_uid", None) or "").strip() or p.name
                entry = TotpEntry(
                    id=eid,
                    issuer=issuer[:120],
                    account=account[:160],
                    secret=norm,
                    otp_type="totp",
                    algorithm="SHA1",
                    digits=6,
                    period=30,
                    counter=0,
                    group=(getattr(p, "group", None) or "").strip()[:64],
                    profile_name=p.name,
                    created_at=now,
                    updated_at=now,
                )
                self._entries[eid] = entry
                existing_secrets.add(norm)
                imported += 1
            if imported:
                self._save_locked()
            return {"imported": imported, "skipped": skipped, "total": len(self._entries)}

    # --- Encryption / Lock / Unlock ---------------------------------------

    def set_master_password(self, new_password: str, current_password: str | None = None) -> None:
        if not isinstance(new_password, str) or len(new_password) < _MIN_MASTER_PASSWORD_LEN:
            raise ValueError(
                f"Master password must be at least {_MIN_MASTER_PASSWORD_LEN} characters"
            )
        with self._write_transaction():
            if self._encrypted:
                if not current_password:
                    raise VaultPassphraseError("Current master password is required")
                self._verify_and_decrypt_locked(current_password)
            salt = os.urandom(16)
            salt_b64 = base64.b64encode(salt).decode("ascii")
            key = _derive_key(
                new_password,
                salt,
                n=_DEFAULT_SCRYPT_N,
                r=_DEFAULT_SCRYPT_R,
                p=_DEFAULT_SCRYPT_P,
            )
            self._encrypted = True
            self._locked = False
            self._master_key = key
            self._master_kdf = (salt_b64, _DEFAULT_SCRYPT_N, _DEFAULT_SCRYPT_R, _DEFAULT_SCRYPT_P)
            self._save_locked()

    def remove_master_password(self, current_password: str) -> None:
        with self._write_transaction():
            if not self._encrypted:
                return
            if not current_password:
                raise VaultPassphraseError("Current master password is required")
            self._verify_and_decrypt_locked(current_password)
            self._encrypted = False
            self._locked = False
            self._master_key = None
            self._master_kdf = None
            self._save_locked()

    def _verify_and_decrypt_locked(self, password: str) -> int:
        raw = self._read_raw(self.file_path)
        if raw is None:
            self._encrypted = False
            self._locked = False
            self._clear_key_locked()
            return 0
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptionError(f"Invalid 2FA vault JSON: {exc}") from exc
        if not isinstance(envelope, dict) or not envelope.get("encrypted"):
            self._apply_raw_locked(self.file_path, raw, strict=True)
            return len(self._entries)
        if envelope.get("format") != _VAULT_FORMAT:
            raise VaultCorruptionError("Invalid 2FA vault format header")
        ver = envelope.get("version")
        if type(ver) is not int or ver != _FORMAT_VERSION:
            raise VaultCorruptionError("Unsupported 2FA vault format version")
        salt, n, r, p, salt_b64 = _parse_kdf_block(envelope)
        key = _derive_key(password, salt, n=n, r=r, p=p)
        nonce_b64 = str(envelope.get("nonce") or "")
        ct_b64 = str(envelope.get("ciphertext") or "")
        plaintext = _decrypt_blob(nonce_b64, ct_b64, key, _VAULT_AAD)
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptionError(f"Corrupted decrypted vault payload: {exc}") from exc
        if not isinstance(payload, dict) or "entries" not in payload:
            raise VaultCorruptionError("Corrupted decrypted vault payload")
        parsed_entries = _parse_entry_list(payload["entries"])
        if "entry_count" in envelope:
            raw_count = envelope["entry_count"]
            if type(raw_count) is not int or raw_count != len(parsed_entries):
                raise VaultCorruptionError("2FA vault entry_count does not match entries")
        self._entries = parsed_entries
        self._encrypted = True
        self._locked = False
        self._corrupt_error = None
        self._master_key = key
        self._master_kdf = (salt_b64, n, r, p)
        self._disk_entry_count = len(self._entries)
        self._last_store_key = (self.file_path, raw)
        return len(self._entries)

    def unlock(self, password: str) -> int:
        with self._lock:
            self.reload()
            if not self._encrypted:
                if self._corrupt_error:
                    raise VaultCorruptionError(self._corrupt_error)
                return len(self._entries)
            return self._verify_and_decrypt_locked(password)

    def lock(self) -> None:
        with self._lock:
            self.reload()
            if self._corrupt_error:
                raise VaultCorruptionError(self._corrupt_error)
            if not self._encrypted:
                raise ValueError("Set a master password before locking the vault")
            self._locked = True
            self._clear_key_locked()

    # --- Encrypted backup export / import ---------------------------------

    def export_encrypted_backup(self, passphrase: str) -> dict[str, Any]:
        if not isinstance(passphrase, str) or len(passphrase) < _MIN_BACKUP_PASSPHRASE_LEN:
            raise ValueError(
                f"Backup passphrase must be at least {_MIN_BACKUP_PASSPHRASE_LEN} characters"
            )
        with self._lock:
            self.reload()
            self._require_unlocked_locked()
            entry_dicts = [e.to_dict() for e in self._entries.values()]
        salt = os.urandom(16)
        salt_b64 = base64.b64encode(salt).decode("ascii")
        key = _derive_key(
            passphrase,
            salt,
            n=_DEFAULT_SCRYPT_N,
            r=_DEFAULT_SCRYPT_R,
            p=_DEFAULT_SCRYPT_P,
        )
        plaintext = json.dumps(
            {"entries": entry_dicts}, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        nonce_b64, ct_b64 = _encrypt_blob(plaintext, key, _BACKUP_AAD)
        return {
            "format": _BACKUP_FORMAT,
            "version": _FORMAT_VERSION,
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

    def import_encrypted_backup(
        self, raw_payload: bytes | str | dict[str, Any], passphrase: str
    ) -> dict[str, int]:
        if isinstance(raw_payload, dict):
            envelope = raw_payload
        else:
            try:
                text = (
                    raw_payload.decode("utf-8") if isinstance(raw_payload, bytes) else raw_payload
                )
                envelope = json.loads(text)
            except (UnicodeDecodeError, ValueError) as exc:
                raise VaultCorruptionError(f"Invalid encrypted backup JSON: {exc}") from exc
        if not isinstance(envelope, dict) or envelope.get("format") != _BACKUP_FORMAT:
            raise VaultCorruptionError("File is not a valid RonC 2FA encrypted backup")
        ver = envelope.get("version")
        if type(ver) is not int or ver != _FORMAT_VERSION:
            raise VaultCorruptionError("Unsupported 2FA backup format version")
        if envelope.get("encrypted") is not True:
            raise VaultCorruptionError("Backup file is not marked as encrypted")
        salt, n, r, p, _salt_b64 = _parse_kdf_block(envelope)
        key = _derive_key(passphrase, salt, n=n, r=r, p=p)
        nonce_b64 = str(envelope.get("nonce") or "")
        ct_b64 = str(envelope.get("ciphertext") or "")
        plaintext = _decrypt_blob(nonce_b64, ct_b64, key, _BACKUP_AAD)
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptionError(f"Corrupted backup payload: {exc}") from exc
        if not isinstance(payload, dict) or "entries" not in payload:
            raise VaultCorruptionError("Corrupted backup payload")
        incoming = _parse_entry_list(payload["entries"])
        if "entry_count" in envelope:
            raw_count = envelope["entry_count"]
            if type(raw_count) is not int or raw_count != len(incoming):
                raise VaultCorruptionError("Backup entry_count does not match entries")

        imported = 0
        skipped = 0
        with self._write_transaction():
            self._require_unlocked_locked()
            preexisting_ids = set(self._entries.keys())
            preexisting_keys = {e.dedup_tuple() for e in self._entries.values()}
            for item in incoming.values():
                dk = item.dedup_tuple()
                if item.id in preexisting_ids:
                    if self._entries[item.id].dedup_tuple() == dk:
                        skipped += 1
                        continue
                    if dk in preexisting_keys:
                        skipped += 1
                        continue
                    eid = secrets.token_hex(6)
                    while eid in self._entries:
                        eid = secrets.token_hex(6)
                else:
                    if dk in preexisting_keys:
                        skipped += 1
                        continue
                    eid = item.id if item.id not in self._entries else secrets.token_hex(6)
                    while eid in self._entries:
                        eid = secrets.token_hex(6)
                item.id = eid
                self._entries[eid] = item
                imported += 1
            if imported:
                self._save_locked()
            return {"imported": imported, "skipped": skipped, "total": len(self._entries)}
