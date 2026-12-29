"""Encrypted 2FA (TOTP/HOTP) Vault service with AES-256-GCM + Scrypt and atomic storage."""

from __future__ import annotations

import base64
import bisect
import contextlib
import hashlib
import hmac
import json
import math
import os
import secrets
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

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
from ..browser.lease import multi_store_lease, replace_file
from ..vault.crypto import (
    DEFAULT_SCRYPT_N as _DEFAULT_SCRYPT_N,
)
from ..vault.crypto import (
    DEFAULT_SCRYPT_P as _DEFAULT_SCRYPT_P,
)
from ..vault.crypto import (
    DEFAULT_SCRYPT_R as _DEFAULT_SCRYPT_R,
)
from ..vault.crypto import (
    MAX_SCRYPT_MEM as _MAX_SCRYPT_MEM,
)
from ..vault.crypto import (
    MAX_SCRYPT_N as _MAX_SCRYPT_N,
)
from ..vault.crypto import (
    MAX_SCRYPT_P as _MAX_SCRYPT_P,
)
from ..vault.crypto import (
    MAX_SCRYPT_R as _MAX_SCRYPT_R,
)
from ..vault.crypto import (
    MIN_BACKUP_PASSPHRASE_LEN as _MIN_BACKUP_PASSPHRASE_LEN,
)
from ..vault.crypto import (
    MIN_LEGACY_MASTER_PASSWORD_LEN as _MIN_MASTER_PASSWORD_LEN,
)
from ..vault.crypto import (
    TOTP_BACKUP_AAD as _BACKUP_AAD,
)
from ..vault.crypto import (
    TOTP_BACKUP_MAX_DECODED_BYTES,
    TOTP_BACKUP_MAX_ENTRIES,
    TOTP_BACKUP_MAX_WIRE_BYTES,
    VaultConflictError,
    VaultCorruptionError,
    VaultLockedError,
    VaultPairingError,
    VaultPassphraseError,
    VaultValidationError,
    check_backup_export_limits,
    is_valid_route_segment_id,
)
from ..vault.crypto import (
    TOTP_VAULT_AAD as _VAULT_AAD,
)
from ..vault.crypto import (
    decrypt_blob as _decrypt_blob,
)
from ..vault.crypto import (
    derive_key as _derive_key,
)
from ..vault.crypto import (
    encrypt_blob as _encrypt_blob,
)
from ..vault.crypto import (
    parse_kdf_block as _parse_kdf_block,
)
from ..vault.crypto import (
    unseal_vault_key_with_recovery as _unseal_vault_key_with_recovery,
)
from ..vault.crypto import (
    validate_recovery_block as _validate_recovery_block,
)
from ..vault.crypto import (
    verify_recovery_block_mac as _verify_recovery_block_mac,
)

if TYPE_CHECKING:
    from ...interfaces.protocols import IProfileManager

logger = get_logger("totp.vault")

_VAULT_FORMAT = "ronc-totp-vault"
_BACKUP_FORMAT = "ronc-totp-backup"
_FORMAT_VERSION = 1
_ROW_VERSION_KEY = secrets.token_bytes(32)
_PAIRED_MARKER_NAME = ".ronc_vault_paired.json"
_TX_JOURNAL_NAME = ".ronc_vault_tx.json"
_RESET_PENDING_NAME = ".ronc_vault_reset_pending.json"
_SECRETS_SIBLING_NAME = "secrets_vault.json"

__all__ = [
    "TotpEntry",
    "TotpVaultService",
    "VaultCorruptionError",
    "VaultLockedError",
    "VaultPairingError",
    "VaultPassphraseError",
    "_DEFAULT_SCRYPT_N",
    "_DEFAULT_SCRYPT_P",
    "_DEFAULT_SCRYPT_R",
    "_MAX_SCRYPT_MEM",
    "_MAX_SCRYPT_N",
    "_MAX_SCRYPT_P",
    "_MAX_SCRYPT_R",
    "_decrypt_blob",
    "_derive_key",
    "_encrypt_blob",
    "_parse_kdf_block",
]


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

    def full_signature(self) -> tuple[Any, ...]:
        """Full content signature matching unified backup comparison."""
        return (*self.dedup_tuple(), self.counter, self.group, self.notes, bool(self.favorite))

    def hotp_progress_key(self) -> tuple[Any, ...]:
        """Full content signature excluding HOTP counter, for progressed-counter matching."""
        return (*self.dedup_tuple(), self.group, self.notes, bool(self.favorite))

    def row_version(self) -> str:
        """Opaque process-keyed digest identifying this exact stored row revision."""
        raw = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hmac.new(_ROW_VERSION_KEY, raw, hashlib.sha256).hexdigest()

    def to_public_dict(
        self, *, now: float | None = None, include_version: bool = False
    ) -> dict[str, Any]:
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
        out = {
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
        if include_version:
            out["row_version"] = self.row_version()
        return out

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


def _check_totp_capacity_for_write(entry_dicts: list[dict[str, Any]]) -> bytes:
    """Enforce 2FA backup count, decoded JSON, and projected wire limits before write (#13)."""
    if len(entry_dicts) > TOTP_BACKUP_MAX_ENTRIES:
        raise VaultValidationError("totp_limit_exceeded", "totp_entries")
    plaintext = json.dumps(
        {"entries": entry_dicts}, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    if len(plaintext) > TOTP_BACKUP_MAX_DECODED_BYTES:
        raise VaultValidationError("totp_capacity_exceeded", "totp_entries")
    # Worst-case base64(nonce+ct+tag) + JSON wrapper + 512B passphrase + margins
    projected_wire = 4 * ((len(plaintext) + 16 + 2) // 3) + 1536
    if projected_wire > TOTP_BACKUP_MAX_WIRE_BYTES:
        raise VaultValidationError("totp_capacity_exceeded", "totp_entries")
    return plaintext


def _same_configured_path(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


class TotpVaultService:
    """Thread-safe, process-leased 2FA vault supporting optional AES-256-GCM encryption."""

    def __init__(
        self,
        file_path: str | None = None,
        *,
        secrets_path: str | None = None,
        auto_load: bool = True,
    ) -> None:
        self._explicit_path = file_path
        self._explicit_secrets_path = secrets_path
        self._lock = threading.RLock()
        self._coordinator: Any = None
        self._entries: dict[str, TotpEntry] = {}
        self._encrypted = False
        self._locked = False
        self._corrupt_error: str | None = None
        self._disk_entry_count = 0
        self._master_key: bytes | None = None
        self._master_kdf: tuple[str, int, int, int] | None = None
        self._recovery_block: dict[str, str] | None = None
        self._last_store_key: tuple[str, bytes | None] | None = None
        if auto_load:
            self.reload()

    def attach_coordinator(self, coordinator: Any) -> None:
        """Attach the unified VaultCoordinator so paired operations obey one lock/journal order."""
        self._coordinator = coordinator

    @property
    def file_path(self) -> str:
        return self._explicit_path or app_config.TOTP_VAULT_FILE

    def _sibling_paired_paths(self) -> tuple[str, str, str]:
        if self._coordinator is not None:
            return (
                self._coordinator.secrets_path,
                self._coordinator.marker_path,
                self._coordinator.journal_path,
            )
        if self._explicit_secrets_path:
            secrets_path = os.path.abspath(self._explicit_secrets_path)
            parent = Path(secrets_path).parent
            return (
                secrets_path,
                str(parent / _PAIRED_MARKER_NAME),
                str(parent / _TX_JOURNAL_NAME),
            )
        if self._explicit_path is None or _same_configured_path(
            self.file_path, app_config.TOTP_VAULT_FILE
        ):
            secrets_path = os.path.abspath(app_config.SECRETS_VAULT_FILE)
            parent = Path(secrets_path).parent
            return (
                secrets_path,
                str(parent / _PAIRED_MARKER_NAME),
                str(parent / _TX_JOURNAL_NAME),
            )
        parent = Path(os.path.abspath(self.file_path)).parent
        return (
            str(parent / _SECRETS_SIBLING_NAME),
            str(parent / _PAIRED_MARKER_NAME),
            str(parent / _TX_JOURNAL_NAME),
        )

    def _paired_artifacts_exist(self) -> bool:
        secrets_path, marker_path, journal_path = self._sibling_paired_paths()
        pending_path = str(Path(secrets_path).parent / _RESET_PENDING_NAME)
        return any(
            os.path.lexists(p) for p in (secrets_path, marker_path, journal_path, pending_path)
        )

    def _check_paired_write_allowed_locked(
        self, raw: bytes | None = None, *, disallow_when_paired: bool = False
    ) -> None:
        secrets_path, marker_path, journal_path = self._sibling_paired_paths()
        pending_path = str(Path(secrets_path).parent / _RESET_PENDING_NAME)
        if os.path.lexists(pending_path):
            raise VaultCorruptionError("Vault reset is incomplete")
        secrets_exists = os.path.lexists(secrets_path)
        marker_exists = os.path.lexists(marker_path)
        totp_exists = raw is not None or os.path.exists(self.file_path)
        journal_exists = os.path.lexists(journal_path)
        paired_any = secrets_exists or marker_exists or journal_exists
        if journal_exists:
            raise VaultCorruptionError("Pending paired vault transaction must be recovered first")
        if disallow_when_paired and (secrets_exists or marker_exists):
            if marker_exists and not secrets_exists:
                raise VaultPairingError(
                    "Secrets vault file is missing while paired; restore backup before modifying password"
                )
            raise VaultPairingError(
                "Cannot modify or remove master password while paired with the Unified Secrets Vault"
            )
        if raw is None and os.path.lexists(self.file_path):
            raise VaultCorruptionError("Unreadable 2FA vault entry")
        if (secrets_exists or marker_exists) and not totp_exists:
            raise VaultPairingError("totp_missing")
        if marker_exists and not secrets_exists:
            raise VaultPairingError("secrets_missing")
        if paired_any and raw is not None:
            # Reject unexpected plaintext or corrupt partner BEFORE _apply_raw_locked clears _corrupt_error (#1)!
            try:
                envelope = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                self._corrupt_error = f"Invalid 2FA vault JSON: {exc}"
                self._locked = True
                self._clear_key_locked()
                raise VaultCorruptionError(self._corrupt_error) from exc
            if not isinstance(envelope, dict) or envelope.get("encrypted") is not True:
                self._corrupt_error = "2FA vault unexpectedly replaced with plaintext"
                self._locked = True
                self._clear_key_locked()
                raise VaultCorruptionError(self._corrupt_error)
        if self._corrupt_error and (self.file_path, raw) == self._last_store_key:
            raise VaultCorruptionError(self._corrupt_error)

    @staticmethod
    def _build_encrypted_bytes(
        entries: dict[str, TotpEntry],
        key: bytes,
        kdf_tuple: tuple[str, int, int, int],
        *,
        now: float | None = None,
        recovery_block: dict[str, str] | None = None,
    ) -> bytes:
        salt_b64, n, r, p = kdf_tuple
        entry_dicts = [e.to_dict() for e in entries.values()]
        plaintext = json.dumps(
            {"entries": entry_dicts}, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        nonce_b64, ct_b64 = _encrypt_blob(plaintext, key, _VAULT_AAD)
        envelope: dict[str, Any] = {
            "format": _VAULT_FORMAT,
            "version": _FORMAT_VERSION,
            "encrypted": True,
            "kdf": {"name": "scrypt", "n": n, "r": r, "p": p, "salt": salt_b64},
            "nonce": nonce_b64,
            "ciphertext": ct_b64,
            "entry_count": len(entry_dicts),
            "updated_at": time.time() if now is None else now,
        }
        if recovery_block is not None:
            envelope["recovery"] = dict(recovery_block)
        return json.dumps(envelope, indent=2, ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _extract_recovery_block_from_raw(raw: bytes) -> dict[str, str] | None:
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptionError(f"Invalid 2FA vault JSON: {exc}") from exc
        if not isinstance(envelope, dict):
            raise VaultCorruptionError("Invalid 2FA vault format header")
        return _validate_recovery_block(envelope.get("recovery"))

    def _decrypt_bytes_with_password(
        self, raw: bytes, password: str
    ) -> tuple[dict[str, TotpEntry], bytes, tuple[str, int, int, int]]:
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptionError(f"Invalid 2FA vault JSON: {exc}") from exc
        if not isinstance(envelope, dict) or envelope.get("format") != _VAULT_FORMAT:
            raise VaultCorruptionError("Invalid 2FA vault format header")
        ver = envelope.get("version")
        if type(ver) is not int or ver != _FORMAT_VERSION:
            raise VaultCorruptionError("Unsupported 2FA vault format version")
        if envelope.get("encrypted") is not True:
            raise VaultCorruptionError("2FA vault is not encrypted")
        rec_block = _validate_recovery_block(envelope.get("recovery"))
        salt, n, r, p, salt_b64 = _parse_kdf_block(envelope)
        key = _derive_key(password, salt, n=n, r=r, p=p)
        nonce_b64 = str(envelope.get("nonce") or "")
        ct_b64 = str(envelope.get("ciphertext") or "")
        plaintext = _decrypt_blob(nonce_b64, ct_b64, key, _VAULT_AAD)
        if rec_block is not None:
            _verify_recovery_block_mac(key, rec_block, aad=_VAULT_AAD)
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
        return parsed_entries, key, (salt_b64, n, r, p)

    def _decrypt_bytes_with_recovery_key(
        self, raw: bytes, recovery_key: str
    ) -> tuple[dict[str, TotpEntry], bytes, tuple[str, int, int, int], bytes]:
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptionError(f"Invalid 2FA vault JSON: {exc}") from exc
        if not isinstance(envelope, dict) or envelope.get("format") != _VAULT_FORMAT:
            raise VaultCorruptionError("Invalid 2FA vault format header")
        ver = envelope.get("version")
        if type(ver) is not int or ver != _FORMAT_VERSION:
            raise VaultCorruptionError("Unsupported 2FA vault format version")
        if envelope.get("encrypted") is not True:
            raise VaultCorruptionError("2FA vault is not encrypted")
        rec_block = _validate_recovery_block(envelope.get("recovery"))
        if rec_block is None:
            raise VaultPassphraseError("No recovery key configured for 2FA vault")
        _salt, n, r, p, salt_b64 = _parse_kdf_block(envelope)
        key, rec_pub_bytes = _unseal_vault_key_with_recovery(
            rec_block, recovery_key, aad=_VAULT_AAD
        )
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
        return parsed_entries, key, (salt_b64, n, r, p), rec_pub_bytes

    def _apply_committed_encrypted_locked(
        self,
        path: str,
        raw_bytes: bytes,
        entries: dict[str, TotpEntry],
        key: bytes,
        kdf_tuple: tuple[str, int, int, int],
        recovery_block: dict[str, str] | None = None,
    ) -> None:
        self._entries = dict(entries)
        self._encrypted = True
        self._locked = False
        self._corrupt_error = None
        self._master_key = key
        self._master_kdf = kdf_tuple
        self._recovery_block = dict(recovery_block) if recovery_block is not None else None
        self._disk_entry_count = len(entries)
        self._last_store_key = (path, raw_bytes)

    def _load_raw_locked(self, path: str, *, strict: bool = False) -> None:
        raw = self._read_raw(path)
        if not strict and (path, raw) == self._last_store_key:
            return
        self._apply_raw_locked(path, raw, strict=strict)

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
        self._recovery_block = None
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
                disk_recovery = _validate_recovery_block(envelope.get("recovery"))
            except VaultCorruptionError as exc:
                _fail(str(exc), exc)
                return

            raw_count = envelope.get("entry_count", 0)
            if type(raw_count) is not int or raw_count < 0:
                _fail("Invalid entry_count in vault header")
                return

            disk_kdf = (salt_b64, n, r, p)
            self._disk_entry_count = raw_count
            if (
                self._master_key is not None
                and self._master_kdf == disk_kdf
                and self._recovery_block == disk_recovery
            ):
                try:
                    nonce_b64 = str(envelope.get("nonce") or "")
                    ct_b64 = str(envelope.get("ciphertext") or "")
                    plaintext = _decrypt_blob(nonce_b64, ct_b64, self._master_key, _VAULT_AAD)
                    if disk_recovery is not None:
                        _verify_recovery_block_mac(self._master_key, disk_recovery, aad=_VAULT_AAD)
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
                self._recovery_block = dict(disk_recovery) if disk_recovery is not None else None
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
        if self._coordinator is not None:
            try:
                with self._coordinator.paired_gate():
                    return
            except VaultCorruptionError as exc:
                with self._lock:
                    self._corrupt_error = str(exc)
                    self._locked = True
                    self._clear_key_locked()
                return
        with self._lock:
            secrets_path, marker_path, journal_path = self._sibling_paired_paths()
            pending_path = str(Path(secrets_path).parent / _RESET_PENDING_NAME)
            if os.path.lexists(pending_path) and os.path.lexists(self.file_path):
                self._corrupt_error = "Vault reset is incomplete"
                self._locked = True
                self._clear_key_locked()
                self._last_store_key = None
                return
            if any(os.path.lexists(p) for p in (secrets_path, marker_path, journal_path)):
                try:
                    with multi_store_lease([secrets_path, self.file_path]):
                        from ..vault.coordinator import recover_pending_tx_on_disk

                        recover_pending_tx_on_disk(
                            journal_path=journal_path,
                            secrets_path=secrets_path,
                            totp_path=self.file_path,
                            marker_path=marker_path,
                        )
                        path = self.file_path
                        raw = self._read_raw(path)
                        if raw is None and os.path.lexists(path):
                            self._last_store_key = None
                            raise VaultCorruptionError("Unreadable 2FA vault entry")
                        store_key = (path, raw)
                        if store_key == self._last_store_key:
                            return
                        # Reject plaintext replacement of paired 2FA partner (#1)
                        if raw is not None:
                            try:
                                env = json.loads(raw.decode("utf-8"))
                            except (UnicodeDecodeError, ValueError) as exc:
                                raise VaultCorruptionError(
                                    f"Invalid 2FA vault JSON: {exc}"
                                ) from exc
                            if not isinstance(env, dict) or env.get("encrypted") is not True:
                                raise VaultCorruptionError(
                                    "2FA vault unexpectedly replaced with plaintext"
                                )
                        self._apply_raw_locked(path, raw, strict=False)
                except VaultCorruptionError as exc:
                    self._corrupt_error = str(exc)
                    self._locked = True
                    self._clear_key_locked()
                except OSError as exc:
                    logger.error("Failed to read 2FA vault from %s: %s", self.file_path, exc)
                return
            path = self.file_path
            try:
                raw = self._read_raw(path)
            except OSError as exc:
                logger.error("Failed to read 2FA vault from %s: %s", path, exc)
                return
            if raw is None and os.path.lexists(path):
                self._corrupt_error = "Unreadable 2FA vault entry"
                self._locked = True
                self._clear_key_locked()
                self._last_store_key = None
                return
            store_key = (path, raw)
            if store_key == self._last_store_key:
                return
            self._apply_raw_locked(path, raw, strict=False)

    @contextlib.contextmanager
    def _write_transaction(self, *, disallow_when_paired: bool = False):
        if self._coordinator is not None:
            with self._coordinator.paired_gate() as state:
                # Reject degraded/corrupt paired state BEFORE _run_write_tx_locked applies raw data (#1)!
                if state == "corrupted_or_unreadable":
                    raise VaultCorruptionError(
                        self._coordinator._corrupt_error
                        or self._corrupt_error
                        or "Corrupted 2FA vault"
                    )
                if state == "missing_totp_partner":
                    raise VaultPairingError("totp_missing")
                if state == "missing_secrets_partner":
                    raise VaultPairingError("secrets_missing")
                with self._run_write_tx_locked(disallow_when_paired=disallow_when_paired):
                    yield
            return
        secrets_path, marker_path, journal_path = self._sibling_paired_paths()
        with self._lock, multi_store_lease([secrets_path, self.file_path]):
            if any(os.path.lexists(p) for p in (secrets_path, marker_path, journal_path)):
                from ..vault.coordinator import recover_pending_tx_on_disk

                recover_pending_tx_on_disk(
                    journal_path=journal_path,
                    secrets_path=secrets_path,
                    totp_path=self.file_path,
                    marker_path=marker_path,
                )
            with self._run_write_tx_locked(disallow_when_paired=disallow_when_paired):
                yield

    @contextlib.contextmanager
    def _run_write_tx_locked(self, *, disallow_when_paired: bool = False):
        if self._coordinator is not None and self._coordinator._disk_state == "fresh_install":
            self._coordinator._finish_pending_reset_before_fresh_write_locked()
        prev_entries = dict(self._entries)
        prev_enc = self._encrypted
        prev_locked = self._locked
        prev_count = self._disk_entry_count
        prev_key = self._master_key
        prev_kdf = self._master_kdf
        prev_recovery = self._recovery_block
        prev_corrupt = self._corrupt_error
        prev_store_key = self._last_store_key
        path = self.file_path
        raw = self._read_raw(path)
        self._check_paired_write_allowed_locked(raw, disallow_when_paired=disallow_when_paired)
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
            self._recovery_block = prev_recovery
            self._corrupt_error = prev_corrupt
            self._last_store_key = prev_store_key
            raise

    def _save_locked(self, *, enforce_capacity: bool = True) -> None:
        path = self.file_path
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        now = time.time()
        entry_dicts = [e.to_dict() for e in self._entries.values()]
        checked_plaintext = (
            _check_totp_capacity_for_write(entry_dicts) if enforce_capacity else None
        )
        if self._encrypted:
            if self._master_key is None or self._master_kdf is None:
                raise VaultLockedError("Cannot write encrypted vault while locked")
            salt_b64, n, r, p = self._master_kdf
            plaintext = (
                checked_plaintext
                if checked_plaintext is not None
                else json.dumps(
                    {"entries": entry_dicts}, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
            )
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
            if self._recovery_block is not None:
                envelope["recovery"] = dict(self._recovery_block)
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
        self.reload()
        with self._lock:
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
        include_version: bool = False,
    ) -> list[dict[str, Any]]:
        self.reload()
        with self._lock:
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
            return [e.to_public_dict(now=now, include_version=include_version) for e in items]

    def get_entry(self, entry_id: str) -> TotpEntry | None:
        self.reload()
        with self._lock:
            self._require_unlocked_locked()
            entry = self._entries.get(entry_id)
            return TotpEntry(**asdict(entry)) if entry is not None else None

    def get_entry_code(self, entry_id: str, now: float | None = None) -> tuple[str, int | None]:
        self.reload()
        with self._lock:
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
        self.reload()
        with self._lock:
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

    def paired_state_token(self) -> str | None:
        """Return the paired store state token when coordinated, or None for standalone stores."""
        if self._coordinator is None:
            return None
        with self._coordinator.paired_gate():
            return self._coordinator._store_state_token_locked()

    def _delete_entry_single_store_locked(
        self, entry_id: str, *, expected_version: str | None = None
    ) -> bool:
        self._require_unlocked_locked()
        entry = self._entries.get(entry_id)
        if entry is None:
            return False
        if expected_version is not None and not hmac.compare_digest(
            entry.row_version(), expected_version
        ):
            raise VaultConflictError("2FA entry changed before delete", code="entry_changed")
        del self._entries[entry_id]
        # Allow trimming an already-oversized store (#13).
        self._save_locked(enforce_capacity=False)
        return True

    def delete_entry(
        self,
        entry_id: str,
        *,
        expected_version: str | None = None,
        expected_state_token: str | None = None,
    ) -> bool:
        if self._coordinator is not None:
            with self._coordinator.paired_gate() as state:
                if state == "corrupted_or_unreadable":
                    raise VaultCorruptionError(
                        self._coordinator._corrupt_error
                        or self._corrupt_error
                        or "Corrupted 2FA vault"
                    )
                if state == "missing_totp_partner":
                    raise VaultPairingError("totp_missing")
                if state == "missing_secrets_partner":
                    raise VaultPairingError("secrets_missing")
                paired = state == "paired_encrypted"
                return self._coordinator._delete_totp_entry_locked(
                    entry_id,
                    paired=paired,
                    expected_version=expected_version,
                    expected_state_token=expected_state_token,
                )
        with self._write_transaction():
            self._require_unlocked_locked()
            if self._paired_artifacts_exist():
                raise VaultLockedError("vault_locked")
            return self._delete_entry_single_store_locked(
                entry_id, expected_version=expected_version
            )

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
            existing_keys_usable: dict[tuple[Any, ...], bool] = {}
            existing_content_usable: dict[tuple[Any, ...], bool] = {}
            for e in self._entries.values():
                dk_local = e.dedup_tuple()
                usable = is_valid_route_segment_id(e.id)
                existing_keys_usable[dk_local] = existing_keys_usable.get(dk_local, False) or usable
                existing_content_usable[dk_local[:7]] = (
                    existing_content_usable.get(dk_local[:7], False) or usable
                )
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
                    if key in existing_keys_usable:
                        if not existing_keys_usable[key]:
                            raise VaultConflictError(
                                "Local 2FA entry ID requires repair before import",
                                code="local_id_requires_repair",
                            )
                        skipped += 1
                        continue
                else:
                    if key[:7] in existing_content_usable:
                        if not existing_content_usable[key[:7]]:
                            raise VaultConflictError(
                                "Local 2FA entry ID requires repair before import",
                                code="local_id_requires_repair",
                            )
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
                existing_keys_usable[key] = True
                existing_content_usable[key[:7]] = True
                imported_entries.append(entry)
            if imported_entries:
                self._save_locked()
        return {
            "imported": len(imported_entries),
            "skipped": skipped,
            "errors": errors,
            "entries": [e.to_public_dict() for e in imported_entries],
        }

    def snapshot_existing_secrets(self) -> set[str] | None:
        """Return a point-in-time snapshot of stored secrets, or None if locked/corrupt."""
        with self._lock:
            if self._corrupt_error or self._locked:
                return None
            return {e.secret for e in self._entries.values()}

    @staticmethod
    def count_unsynced_profiles_for_secrets(
        pm: IProfileManager, existing_secrets: set[str] | None
    ) -> int:
        """Count profiles whose 2FA secret is missing from `existing_secrets` without holding vault locks."""
        if existing_secrets is None:
            return 0
        count = 0
        for p in pm.list_profiles():
            raw = getattr(p, "two_fa_secret", None)
            if not raw:
                continue
            norm = normalize_base32_secret(clean_totp_secret(raw) or raw)
            if norm and norm not in existing_secrets:
                count += 1
        return count

    def count_unsynced_profiles(self, pm: IProfileManager) -> int:
        self.reload()
        existing_secrets = self.snapshot_existing_secrets()
        return self.count_unsynced_profiles_for_secrets(pm, existing_secrets)

    def import_from_profiles(
        self,
        pm: IProfileManager,
        *,
        profiles: list[Any] | None = None,
    ) -> dict[str, int]:
        if profiles is None:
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
        if self._coordinator is not None:
            from ..vault.coordinator import _EXPENSIVE_OP_SEM
            from ..vault.crypto import VaultThrottleError

            if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
                raise VaultThrottleError(1)
            try:
                with self._coordinator.paired_gate() as state:
                    if state in (
                        "paired_encrypted",
                        "missing_secrets_partner",
                        "missing_totp_partner",
                        "corrupted_or_unreadable",
                    ):
                        self._coordinator._rotate_locked(
                            current_password or "", new_password, state=state
                        )
                        return
                    with self._run_write_tx_locked(disallow_when_paired=True):
                        self._set_standalone_master_password_locked(new_password, current_password)
                        return
            finally:
                _EXPENSIVE_OP_SEM.release()
        if not isinstance(new_password, str) or len(new_password) < _MIN_MASTER_PASSWORD_LEN:
            raise ValueError(
                f"Master password must be at least {_MIN_MASTER_PASSWORD_LEN} characters"
            )
        with self._write_transaction(disallow_when_paired=True):
            self._set_standalone_master_password_locked(new_password, current_password)

    def _set_standalone_master_password_locked(
        self, new_password: str, current_password: str | None = None
    ) -> None:
        if self._corrupt_error:
            raise VaultCorruptionError(self._corrupt_error)
        if not isinstance(new_password, str) or len(new_password) < _MIN_MASTER_PASSWORD_LEN:
            raise ValueError(
                f"Master password must be at least {_MIN_MASTER_PASSWORD_LEN} characters"
            )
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
        self._recovery_block = None
        self._save_locked()

    def remove_master_password(self, current_password: str) -> None:
        with self._write_transaction(disallow_when_paired=True):
            if not self._encrypted:
                return
            if not current_password:
                raise VaultPassphraseError("Current master password is required")
            self._verify_and_decrypt_locked(current_password)
            self._encrypted = False
            self._locked = False
            self._master_key = None
            self._master_kdf = None
            self._recovery_block = None
            self._save_locked()

    def _verify_and_decrypt_locked(self, password: str) -> int:
        raw = self._read_raw(self.file_path)
        if raw is None:
            if os.path.lexists(self.file_path):
                raise VaultCorruptionError("Unreadable 2FA vault entry")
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
        rec_block = _validate_recovery_block(envelope.get("recovery"))
        salt, n, r, p, salt_b64 = _parse_kdf_block(envelope)
        key = _derive_key(password, salt, n=n, r=r, p=p)
        nonce_b64 = str(envelope.get("nonce") or "")
        ct_b64 = str(envelope.get("ciphertext") or "")
        plaintext = _decrypt_blob(nonce_b64, ct_b64, key, _VAULT_AAD)
        if rec_block is not None:
            _verify_recovery_block_mac(key, rec_block, aad=_VAULT_AAD)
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
        self._recovery_block = dict(rec_block) if rec_block is not None else None
        self._disk_entry_count = len(self._entries)
        self._last_store_key = (self.file_path, raw)
        return len(self._entries)

    def unlock(self, password: str) -> int:
        if self._coordinator is not None:
            return self._coordinator.unlock_totp_direct(password)
        self.reload()
        with self._lock:
            if self._corrupt_error:
                raise VaultCorruptionError(self._corrupt_error)
            if not self._encrypted:
                return len(self._entries)
            return self._verify_and_decrypt_locked(password)

    def lock(self, *, standalone_only: bool = False) -> None:
        if self._coordinator is not None:
            with self._coordinator.paired_gate() as state:
                if state in (
                    "paired_encrypted",
                    "missing_secrets_partner",
                    "missing_totp_partner",
                    "corrupted_or_unreadable",
                ):
                    if standalone_only and state != "corrupted_or_unreadable":
                        # Stale standalone lock arrived after pairing: never revoke paired sessions.
                        return
                    self._coordinator._revoke_all_locked()
                    self._coordinator._bump_standalone_lock_epoch_locked()
                    return
                if self._corrupt_error:
                    raise VaultCorruptionError(self._corrupt_error)
                if not self._encrypted:
                    raise ValueError("Set a master password before locking the vault")
                self._coordinator._bump_standalone_lock_epoch_locked()
                self._locked = True
                self._clear_key_locked()
            return
        self.reload()
        with self._lock:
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
        from ..vault.coordinator import _EXPENSIVE_OP_SEM
        from ..vault.crypto import VaultThrottleError

        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            return self._export_encrypted_backup_impl(passphrase)
        finally:
            _EXPENSIVE_OP_SEM.release()

    def _export_encrypted_backup_impl(self, passphrase: str) -> dict[str, Any]:
        self.reload()
        with self._lock:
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
        envelope = {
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
        check_backup_export_limits(
            plaintext,
            len(entry_dicts),
            envelope,
            max_decoded=TOTP_BACKUP_MAX_DECODED_BYTES,
            max_count=TOTP_BACKUP_MAX_ENTRIES,
            max_wire=TOTP_BACKUP_MAX_WIRE_BYTES,
        )
        return envelope

    def import_encrypted_backup(
        self, raw_payload: bytes | str | dict[str, Any], passphrase: str
    ) -> dict[str, int]:
        from ..vault.coordinator import _EXPENSIVE_OP_SEM
        from ..vault.crypto import VaultThrottleError

        if not _EXPENSIVE_OP_SEM.acquire(timeout=0.05):
            raise VaultThrottleError(1)
        try:
            return self._import_encrypted_backup_impl(raw_payload, passphrase)
        finally:
            _EXPENSIVE_OP_SEM.release()

    def _import_encrypted_backup_impl(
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

        return self._merge_imported_entries(incoming)

    def _merge_imported_entries_locked(
        self,
        incoming: dict[str, TotpEntry],
        *,
        reserved_ids: set[str] | frozenset[str] = frozenset(),
        preserve_incoming_ids: bool = True,
    ) -> dict[str, int]:
        self._require_unlocked_locked()
        # Snapshot destination before loop so distinct same-batch rows (e.g. HOTP counters) survive.
        preexisting = dict(self._entries)
        occupied = set(preexisting.keys()) | set(reserved_ids)
        usable_local_ids = {eid for eid in preexisting if is_valid_route_segment_id(eid)}

        # Pass 1a: reserve only usable stable ID + identity matches across the batch first.
        claimed_local_ids: set[str] = set()
        unusable_same_id: list[TotpEntry] = []
        remaining_after_id: list[TotpEntry] = []
        skipped = 0
        for item in incoming.values():
            existing_same_id = preexisting.get(item.id)
            if (
                existing_same_id is not None
                and existing_same_id.dedup_tuple() == item.dedup_tuple()
            ):
                if existing_same_id.id in usable_local_ids:
                    claimed_local_ids.add(existing_same_id.id)
                    skipped += 1
                else:
                    unusable_same_id.append(item)
                continue
            remaining_after_id.append(item)

        # Build O(N) per-signature pools of unclaimed usable IDs (and track unreadable leftovers).
        usable_by_sig: dict[tuple[Any, ...], list[str]] = {}
        has_unreadable_by_sig: set[tuple[Any, ...]] = set()
        for e in preexisting.values():
            if e.id in claimed_local_ids:
                continue
            sig = e.full_signature()
            if e.id in usable_local_ids:
                usable_by_sig.setdefault(sig, []).append(e.id)
            else:
                has_unreadable_by_sig.add(sig)

        pass1b_max_hotp_counter: dict[tuple[Any, ...], int] = {}

        def _claim_usable_sig(item: TotpEntry) -> bool:
            usable = usable_by_sig.get(item.full_signature())
            if not usable:
                return False
            claimed_local_ids.add(usable.pop())
            if item.otp_type == "hotp":
                pk = item.hotp_progress_key()
                prev_max = pass1b_max_hotp_counter.get(pk)
                if prev_max is None or item.counter > prev_max:
                    pass1b_max_hotp_counter[pk] = item.counter
            return True

        # Pass 1b: consume at most ONE usable unclaimed ID per exact full_signature() match in O(1).
        unmatched: list[TotpEntry] = []
        for item in remaining_after_id:
            if _claim_usable_sig(item):
                skipped += 1
                continue
            if item.full_signature() in has_unreadable_by_sig:
                raise VaultConflictError(
                    "Local 2FA entry ID requires repair before import",
                    code="local_id_requires_repair",
                )
            unmatched.append(item)

        # Resolve unusable same-ID rows from the remaining exact-match pool; never fall through to insert.
        for item in unusable_same_id:
            if not _claim_usable_sig(item):
                raise VaultConflictError(
                    "Local 2FA entry ID requires repair before import",
                    code="local_id_requires_repair",
                )
            skipped += 1

        # Pass 2: match remapped HOTP rows against unambiguous higher-counter local rows in O(N log N) / O(N).
        unclaimed_hotp_by_key: dict[tuple[Any, ...], list[TotpEntry]] = {}
        for e in preexisting.values():
            if e.id not in claimed_local_ids and e.otp_type == "hotp":
                unclaimed_hotp_by_key.setdefault(e.hotp_progress_key(), []).append(e)

        inc_hotp_by_key: dict[tuple[Any, ...], list[TotpEntry]] = {}
        for item in unmatched:
            if item.otp_type == "hotp":
                inc_hotp_by_key.setdefault(item.hotp_progress_key(), []).append(item)

        matched_progress_ids: set[int] = set()
        for pk, inc_group in inc_hotp_by_key.items():
            loc_group = unclaimed_hotp_by_key.get(pk)
            if not loc_group:
                continue
            locs = sorted(loc_group, key=lambda e: e.counter)
            loc_counters = [e.counter for e in locs]
            n_locs = len(locs)
            group_claimed: set[str] = set()
            group_matched: list[tuple[int, str]] = []
            for it in inc_group:
                idx = bisect.bisect_right(loc_counters, it.counter)
                higher = n_locs - idx
                if higher == 0:
                    continue
                if higher > 1:
                    raise VaultConflictError(
                        "Ambiguous HOTP counter match during backup import",
                        code="totp_hotp_match_ambiguous",
                    )
                loc = locs[idx]
                if loc.id in group_claimed:
                    raise VaultConflictError(
                        "Ambiguous HOTP counter match during backup import",
                        code="totp_hotp_match_ambiguous",
                    )
                group_claimed.add(loc.id)
                group_matched.append((id(it), loc.id))
            for obj_id, loc_id in group_matched:
                if loc_id not in usable_local_ids:
                    raise VaultConflictError(
                        "Local 2FA entry ID requires repair before import",
                        code="local_id_requires_repair",
                    )
                matched_progress_ids.add(obj_id)
                skipped += 1

        # Fail closed if an unmatched lower-counter HOTP row could have progressed into a Pass 1b sibling.
        for item in unmatched:
            if (
                item.otp_type == "hotp"
                and id(item) not in matched_progress_ids
                and pass1b_max_hotp_counter.get(item.hotp_progress_key(), -1) > item.counter
            ):
                raise VaultConflictError(
                    "Ambiguous HOTP counter match during backup import",
                    code="totp_hotp_match_ambiguous",
                )

        imported = 0
        for item in unmatched:
            if id(item) in matched_progress_ids:
                continue
            eid = (
                item.id
                if preserve_incoming_ids
                and is_valid_route_segment_id(item.id)
                and item.id not in occupied
                else secrets.token_hex(6)
            )
            while eid in occupied:
                eid = secrets.token_hex(6)
            item.id = eid
            self._entries[eid] = item
            occupied.add(eid)
            imported += 1
        if imported:
            self._save_locked(enforce_capacity=True)
        return {"imported": imported, "skipped": skipped, "total": len(self._entries)}

    def _merge_imported_entries(
        self,
        incoming: dict[str, TotpEntry],
        *,
        reserved_ids: set[str] | frozenset[str] = frozenset(),
        preserve_incoming_ids: bool = True,
    ) -> dict[str, int]:
        if self._coordinator is not None:
            with self._coordinator.paired_gate() as state:
                if state == "corrupted_or_unreadable":
                    raise VaultCorruptionError(
                        self._coordinator._corrupt_error
                        or self._corrupt_error
                        or "Corrupted 2FA vault"
                    )
                if state == "missing_totp_partner":
                    raise VaultPairingError("totp_missing")
                if state == "missing_secrets_partner":
                    raise VaultPairingError("secrets_missing")
                paired = state == "paired_encrypted"
                return self._coordinator._merge_totp_backup_locked(incoming, paired=paired)
        with self._write_transaction():
            paired_on_disk = self._paired_artifacts_exist()
            return self._merge_imported_entries_locked(
                incoming,
                reserved_ids=reserved_ids,
                preserve_incoming_ids=(preserve_incoming_ids and not paired_on_disk),
            )
