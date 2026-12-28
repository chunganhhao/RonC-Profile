"""Encrypted Secrets Vault service (logins, API keys, secure notes, Watchtower)."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from zxcvbn import zxcvbn as _zxcvbn

from ...core import config as app_config
from ...core.logging import get_logger
from ...utils.totp_icons import resolve_service_badge
from .crypto import (
    MAX_SECRETS_ITEMS,
    SECRETS_VAULT_AAD,
    VaultConflictError,
    VaultCorruptionError,
    VaultLockedError,
    VaultPassphraseError,
    VaultValidationError,
    atomic_write_bytes,
    decrypt_blob,
    derive_key,
    encrypt_blob,
    is_valid_route_segment_id,
    parse_kdf_block,
    unseal_vault_key_with_recovery,
    validate_recovery_block,
    verify_recovery_block_mac,
)

logger = get_logger("vault.secrets")

VAULT_FORMAT = "ronc-secrets-vault"
FORMAT_VERSION = 1
ALLOWED_ITEM_TYPES = ("login", "api_key", "note")
ALLOWED_ENVIRONMENTS = ("prod", "staging", "dev", "personal")
ALLOWED_AUTO_LOCK_MINUTES = (0, 5, 15, 30, 60)
DEFAULT_AUTO_LOCK_MINUTES = 15
TRASH_RETENTION_SECONDS = 30 * 86400
EXPIRING_SOON_SECONDS = 14 * 86400
MAX_SECRETS_JSON_BYTES = 16 * 1024 * 1024
MAX_ZXCVBN_LENGTH = 72
MAX_CREDENTIALS_PER_ITEM = 200
MAX_CREDENTIAL_KEY_LEN = 120
MAX_CREDENTIAL_VALUE_LEN = 32_768
DEFAULT_VAULT_NAME = "Personal"
DEFAULT_VAULT_ICON = "shield"
_UNSET: Any = object()

_PMR_PATH = Path(__file__).resolve().parents[2] / "assets" / "vault" / "change_password_urls.json"
_PMR_CACHE: dict[str, str] | None = None
_PMR_LOCK = threading.Lock()

# Curated offline EFF-style short word list for CSPRNG passphrase generation (zero network calls).
_PASSPHRASE_WORDS: tuple[str, ...] = (
    "amber",
    "anchor",
    "apple",
    "arch",
    "atlas",
    "badge",
    "bamboo",
    "basin",
    "beacon",
    "birch",
    "bloom",
    "brass",
    "breeze",
    "bridge",
    "brook",
    "canyon",
    "canvas",
    "cedar",
    "chalk",
    "cherry",
    "cipher",
    "citrus",
    "cliff",
    "cloud",
    "clover",
    "cobalt",
    "comet",
    "copper",
    "coral",
    "crane",
    "creek",
    "crest",
    "crown",
    "crystal",
    "daisy",
    "delta",
    "drift",
    "dune",
    "eagle",
    "ember",
    "falcon",
    "fern",
    "field",
    "fjord",
    "flame",
    "flint",
    "flora",
    "forest",
    "forge",
    "frost",
    "garden",
    "garnet",
    "glacier",
    "globe",
    "grain",
    "granite",
    "grove",
    "harbor",
    "haven",
    "hazel",
    "heath",
    "heron",
    "hollow",
    "horizon",
    "indigo",
    "island",
    "ivory",
    "jade",
    "jasper",
    "juniper",
    "kernel",
    "kestrel",
    "lantern",
    "larch",
    "laurel",
    "ledge",
    "lemon",
    "linen",
    "lotus",
    "lumen",
    "maple",
    "marble",
    "meadow",
    "melon",
    "mesa",
    "mint",
    "mirror",
    "mist",
    "moss",
    "nectar",
    "nimbus",
    "north",
    "oak",
    "oasis",
    "ocean",
    "ochre",
    "olive",
    "onyx",
    "opal",
    "orbit",
    "orchid",
    "osprey",
    "otter",
    "panda",
    "paper",
    "pebble",
    "pepper",
    "petal",
    "pine",
    "planet",
    "plume",
    "poplar",
    "prism",
    "quartz",
    "quiver",
    "raven",
    "reed",
    "reef",
    "ridge",
    "ripple",
    "river",
    "robin",
    "saffron",
    "sage",
    "salmon",
    "sand",
    "satin",
    "scale",
    "scope",
    "scroll",
    "shell",
    "sierra",
    "signal",
    "silver",
    "slate",
    "solar",
    "spark",
    "spruce",
    "star",
    "stone",
    "stream",
    "summit",
    "sun",
    "swift",
    "thistle",
    "thorn",
    "timber",
    "topaz",
    "tower",
    "trail",
    "tulip",
    "umber",
    "valley",
    "velvet",
    "verge",
    "vista",
    "walnut",
    "wave",
    "willow",
    "wind",
    "wren",
    "yarrow",
    "zenith",
)


def _check_encodable(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise VaultValidationError("invalid_type", field_name)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise VaultValidationError("invalid_unicode", field_name) from exc
    return value


def validate_deleted_at(value: Any, now: float) -> float | None:
    """Validate trash timestamp with int-vs-float separation (§18.2).

    Prevents OverflowError on arbitrary-precision JSON integers like ±10**309.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise VaultValidationError("invalid_deleted_at", "deleted_at")
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            raise VaultValidationError("invalid_deleted_at", "deleted_at")
        if value > now:
            raise VaultValidationError("invalid_future_deleted_at", "deleted_at")
        return value
    # Exact arbitrary-precision int check before converting to float.
    if value < 0:
        raise VaultValidationError("invalid_deleted_at", "deleted_at")
    if value > now:
        raise VaultValidationError("invalid_future_deleted_at", "deleted_at")
    return float(value)


def _validate_https_change_password_url(raw_url: Any) -> str | None:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    candidate = raw_url.strip()
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    if parts.scheme.lower() != "https":
        return None
    if not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    return candidate


def _load_pmr_dataset() -> dict[str, str]:
    global _PMR_CACHE
    if _PMR_CACHE is not None:
        return _PMR_CACHE
    with _PMR_LOCK:
        if _PMR_CACHE is not None:
            return _PMR_CACHE
        mapping: dict[str, str] = {}
        try:
            raw = json.loads(_PMR_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("Apple PMR change-password dataset unavailable at %s", _PMR_PATH)
            _PMR_CACHE = {}
            return _PMR_CACHE
        if isinstance(raw, dict):
            for host, url in raw.items():
                if not isinstance(host, str):
                    continue
                safe_url = _validate_https_change_password_url(url)
                if safe_url is not None:
                    norm_host = host.strip().lower().rstrip(".")
                    if norm_host.startswith("www."):
                        norm_host = norm_host[4:]
                    if norm_host:
                        mapping[norm_host] = safe_url
        _PMR_CACHE = mapping
        return _PMR_CACHE


def lookup_change_password_url(url_or_host: str) -> str | None:
    """Exact normalized hostname lookup (+ leading www. strip only), HTTPS-only (§10.5.4)."""
    if not isinstance(url_or_host, str) or not url_or_host.strip():
        return None
    raw = url_or_host.strip()
    try:
        parts = urlsplit(raw if "://" in raw else f"https://{raw}")
    except ValueError:
        return None
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        return None
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return None
    return _load_pmr_dataset().get(host)


def score_password(password: str, user_inputs: list[str] | None = None) -> tuple[str, int | None]:
    """Offline zxcvbn==4.5.0 strength score preserving >72-char passwords intact (§10.5.2)."""
    if not password:
        return "empty", 0
    if len(password) > MAX_ZXCVBN_LENGTH:
        return "not_scored", None
    cleaned = [u for u in (user_inputs or []) if isinstance(u, str) and u]
    res = _zxcvbn(password, user_inputs=cleaned)
    return "scored", int(res["score"])


def generate_password(
    *,
    mode: str = "random",
    length: int = 20,
    words: int = 4,
    separator: str = "-",
    include_symbols: bool = True,
    include_digits: bool = True,
    include_upper: bool = True,
) -> dict[str, Any]:
    """CSPRNG password or passphrase generator with strength evaluation."""
    if mode == "passphrase":
        count = max(3, min(8, int(words)))
        sep = str(separator or "-")[:4]
        chosen = [secrets.choice(_PASSPHRASE_WORDS) for _ in range(count)]
        value = sep.join(chosen)
    else:
        n = max(12, min(64, int(length)))
        alphabet = "abcdefghijklmnopqrstuvwxyz"
        required: list[str] = [secrets.choice(alphabet)]
        if include_upper:
            upper = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            alphabet += upper
            required.append(secrets.choice(upper))
        if include_digits:
            digits = "0123456789"
            alphabet += digits
            required.append(secrets.choice(digits))
        if include_symbols:
            symbols = "!@#$%^&*()-_=+[]{}:;,.?"
            alphabet += symbols
            required.append(secrets.choice(symbols))
        chars = required + [secrets.choice(alphabet) for _ in range(max(0, n - len(required)))]
        # Fisher-Yates shuffle with CSPRNG
        for i in range(len(chars) - 1, 0, -1):
            j = secrets.randbelow(i + 1)
            chars[i], chars[j] = chars[j], chars[i]
        value = "".join(chars[:n])
    status, score = score_password(value)
    return {"password": value, "strength_status": status, "strength_score": score}


_TYPE_SPECIFIC_FIELDS: dict[str, tuple[str, ...]] = {
    "login": ("username", "password", "urls", "totp_entry_id"),
    "api_key": ("provider", "environment", "endpoint_url", "credentials", "expires_at"),
    "note": ("content",),
}


def _parse_environment(data: dict[str, Any], *, default: str = "prod") -> str:
    if "environment" not in data or data["environment"] is None:
        return default
    raw = data["environment"]
    if not isinstance(raw, str):
        raise VaultValidationError("invalid_environment", "environment")
    env = raw.strip().lower()
    if env not in ALLOWED_ENVIRONMENTS:
        raise VaultValidationError("invalid_environment", "environment")
    return env


def _validate_type_fields(item_type: str, data: dict[str, Any]) -> None:
    """Reject nonempty fields belonging to other item types (R4 #3)."""
    for other_type, field_names in _TYPE_SPECIFIC_FIELDS.items():
        if other_type == item_type:
            continue
        for fname in field_names:
            if fname not in data:
                continue
            val = data[fname]
            if val is None or val == "" or val == []:
                continue
            raise VaultValidationError("invalid_field_for_item_type", fname)


def _opt_str(data: dict[str, Any], key: str, code: str, *, field: str | None = None) -> str:
    raw = data.get(key)
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise VaultValidationError(code, field or key)
    return _check_encodable(raw, field or key)


def _opt_bool(
    data: dict[str, Any],
    key: str,
    code: str,
    *,
    default: bool = False,
    field: str | None = None,
) -> bool:
    raw = data.get(key)
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise VaultValidationError(code, field or key)
    return raw


def _check_len(val: str, limit: int, code: str, field: str) -> str:
    if len(val) > limit:
        raise VaultValidationError(code, field)
    return val


def _normalize_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise VaultValidationError("invalid_tags", "tags")
    if len(raw) > 50:
        raise VaultValidationError("tags_limit_exceeded", "tags")
    seen: set[str] = set()
    out: list[str] = []
    for t in raw:
        if not isinstance(t, str):
            raise VaultValidationError("invalid_tags", "tags")
        orig = _check_encodable(t, "tags")
        _check_len(orig, 64, "tag_too_long", "tags")
        s = orig.strip()
        if not s:
            continue
        cf = s.casefold()
        if cf not in seen:
            seen.add(cf)
            out.append(s)
    return out


def _normalize_urls(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise VaultValidationError("invalid_urls", "urls")
    if len(raw) > 50:
        raise VaultValidationError("urls_limit_exceeded", "urls")
    out: list[str] = []
    for u in raw:
        if not isinstance(u, str):
            raise VaultValidationError("invalid_urls", "urls")
        orig = _check_encodable(u, "urls")
        _check_len(orig, 2048, "url_too_long", "urls")
        s = orig.strip()
        if s:
            out.append(s)
    return out


def _normalize_custom_fields(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise VaultValidationError("invalid_custom_fields", "custom_fields")
    if len(raw) > 100:
        raise VaultValidationError("custom_fields_limit_exceeded", "custom_fields")
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise VaultValidationError("invalid_custom_fields", "custom_fields")
        orig_name = _opt_str(item, "name", "invalid_custom_fields", field="custom_fields")
        value = _opt_str(item, "value", "invalid_custom_fields", field="custom_fields")
        _check_len(orig_name, 120, "custom_field_name_too_long", "custom_fields")
        _check_len(value, 16384, "custom_field_value_too_long", "custom_fields")
        name = orig_name.strip()
        concealed = _opt_bool(
            item, "concealed", "invalid_custom_fields", default=False, field="custom_fields"
        )
        if name or value:
            out.append({"name": name, "value": value, "concealed": concealed})
    return out


def _normalize_credentials(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise VaultValidationError("invalid_credentials", "credentials")
    if len(raw) > MAX_CREDENTIALS_PER_ITEM:
        raise VaultValidationError("credentials_limit_exceeded", "credentials")
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise VaultValidationError("invalid_credentials", "credentials")
        orig_label = _opt_str(item, "label", "invalid_credentials", field="credentials")
        orig_env_var = _opt_str(item, "env_var", "invalid_credentials", field="credentials")
        raw_value = _opt_str(item, "value", "invalid_credentials", field="credentials")
        _check_len(orig_label, MAX_CREDENTIAL_KEY_LEN, "credential_name_too_long", "credentials")
        _check_len(orig_env_var, MAX_CREDENTIAL_KEY_LEN, "credential_name_too_long", "credentials")
        _check_len(raw_value, MAX_CREDENTIAL_VALUE_LEN, "credential_value_too_long", "credentials")
        raw_label = orig_label.strip()
        raw_env_var = orig_env_var.strip()
        concealed = _opt_bool(
            item, "concealed", "invalid_credentials", default=True, field="credentials"
        )
        out.append(
            {
                "label": raw_label,
                "env_var": raw_env_var,
                "value": raw_value,
                "concealed": concealed,
            }
        )
    return out


def _parse_optional_ts(val: Any, field_name: str, *, allow_zero: bool = True) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise VaultValidationError("invalid_timestamp", field_name)
    if isinstance(val, float) and not math.isfinite(val):
        raise VaultValidationError("invalid_timestamp", field_name)
    if val < 0 or (not allow_zero and val == 0):
        raise VaultValidationError("invalid_timestamp", field_name)
    try:
        out = float(val)
    except OverflowError as exc:
        raise VaultValidationError("invalid_timestamp", field_name) from exc
    if not math.isfinite(out):
        raise VaultValidationError("invalid_timestamp", field_name)
    return out


def _normalize_optional_totp_link(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise VaultValidationError("invalid_totp_entry_id", "totp_entry_id")
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not is_valid_route_segment_id(cleaned):
        raise VaultValidationError("invalid_totp_entry_id", "totp_entry_id")
    return cleaned


@dataclass
class VaultFolder:
    id: str
    name: str
    icon: str = DEFAULT_VAULT_ICON
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any, *, strict_route_ids: bool = True) -> VaultFolder:
        if not isinstance(data, dict):
            raise VaultCorruptionError("Vault folder record must be an object")
        raw_fid = data.get("id")
        if not isinstance(raw_fid, str) or not raw_fid.strip():
            raise VaultCorruptionError("Vault folder requires id and name")
        fid = raw_fid.strip()
        if strict_route_ids and not is_valid_route_segment_id(fid):
            raise VaultValidationError("invalid_vault_id", "vault_id")
        orig_name = _opt_str(data, "name", "invalid_vault_name", field="name")
        _check_len(orig_name, 64, "vault_name_too_long", "name")
        name = orig_name.strip()
        if not name:
            raise VaultCorruptionError("Vault folder requires id and name")
        orig_icon = _opt_str(data, "icon", "invalid_vault_icon", field="icon") or DEFAULT_VAULT_ICON
        _check_len(orig_icon, 32, "vault_icon_too_long", "icon")
        icon = orig_icon.strip() or DEFAULT_VAULT_ICON
        created_at = _parse_optional_ts(data.get("created_at", 0.0), "created_at") or 0.0
        return cls(id=fid, name=name, icon=icon, created_at=created_at)


@dataclass
class SecretItem:
    id: str
    type: str
    title: str
    vault_id: str
    tags: list[str] = field(default_factory=list)
    favorite: bool = False
    notes: str = ""
    custom_fields: list[dict[str, Any]] = field(default_factory=list)
    watchtower_ignored: bool = False
    archived: bool = False
    deleted_at: float | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    password_updated_at: float | None = None
    # login fields
    username: str = ""
    password: str = ""
    urls: list[str] = field(default_factory=list)
    totp_entry_id: str | None = None
    # api_key fields
    provider: str = ""
    environment: str = "prod"
    endpoint_url: str = ""
    credentials: list[dict[str, Any]] = field(default_factory=list)
    expires_at: float | None = None
    # note field
    content: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(
        cls,
        data: Any,
        *,
        validate_future_now: float | None = None,
        strict_route_ids: bool = True,
    ) -> SecretItem:
        if not isinstance(data, dict):
            raise VaultCorruptionError("Secret item must be an object")
        raw_id = data.get("id")
        raw_type = data.get("type")
        if not isinstance(raw_id, str) or not isinstance(raw_type, str):
            raise VaultCorruptionError("Invalid secret item id or type")
        item_id = raw_id.strip()
        item_type = raw_type.strip()
        if not item_id or item_type not in ALLOWED_ITEM_TYPES:
            raise VaultCorruptionError("Invalid secret item id or type")
        if strict_route_ids and not is_valid_route_segment_id(item_id):
            raise VaultValidationError("invalid_item_id", "item_id")
        orig_title = _opt_str(data, "title", "invalid_title")
        _check_len(orig_title, 200, "title_too_long", "title")
        title = orig_title.strip()
        if not title:
            raise VaultCorruptionError("Secret item requires title")
        vault_id = _opt_str(data, "vault_id", "invalid_vault_id").strip()
        if not vault_id:
            raise VaultCorruptionError("Secret item requires vault_id")
        if strict_route_ids and not is_valid_route_segment_id(vault_id):
            raise VaultValidationError("invalid_vault_id", "vault_id")
        env = _parse_environment(data, default="prod")
        raw_deleted = data.get("deleted_at")
        if validate_future_now is not None:
            deleted_at = validate_deleted_at(raw_deleted, validate_future_now)
        else:
            deleted_at = _parse_optional_ts(raw_deleted, "deleted_at")
        totp_raw = _opt_str(data, "totp_entry_id", "invalid_totp_entry_id").strip()
        totp_id = totp_raw or None
        if strict_route_ids and totp_id is not None and not is_valid_route_segment_id(totp_id):
            raise VaultValidationError("invalid_totp_entry_id", "totp_entry_id")
        notes = _check_len(
            _opt_str(data, "notes", "invalid_notes"), 65536, "notes_too_long", "notes"
        )
        orig_username = _opt_str(data, "username", "invalid_username")
        _check_len(orig_username, 512, "username_too_long", "username")
        password = _check_len(
            _opt_str(data, "password", "invalid_password"), 4096, "password_too_long", "password"
        )
        provider = _check_len(
            _opt_str(data, "provider", "invalid_provider"), 128, "provider_too_long", "provider"
        )
        endpoint_url = _check_len(
            _opt_str(data, "endpoint_url", "invalid_endpoint_url"),
            2048,
            "endpoint_url_too_long",
            "endpoint_url",
        )
        content = _check_len(
            _opt_str(data, "content", "invalid_content"), 131072, "content_too_long", "content"
        )
        favorite = _opt_bool(data, "favorite", "invalid_favorite")
        watchtower_ignored = _opt_bool(data, "watchtower_ignored", "invalid_watchtower_ignored")
        archived = _opt_bool(data, "archived", "invalid_archived")
        return cls(
            id=item_id,
            type=item_type,
            title=title,
            vault_id=vault_id,
            tags=_normalize_tags(data.get("tags")),
            favorite=favorite,
            notes=notes,
            custom_fields=_normalize_custom_fields(data.get("custom_fields")),
            watchtower_ignored=watchtower_ignored,
            archived=archived,
            deleted_at=deleted_at,
            created_at=_parse_optional_ts(data.get("created_at", 0.0), "created_at") or 0.0,
            updated_at=_parse_optional_ts(data.get("updated_at", 0.0), "updated_at") or 0.0,
            password_updated_at=_parse_optional_ts(
                data.get("password_updated_at"), "password_updated_at"
            ),
            username=orig_username.strip(),
            password=password,
            urls=_normalize_urls(data.get("urls")),
            totp_entry_id=totp_id,
            provider=provider,
            environment=env,
            endpoint_url=endpoint_url,
            credentials=_normalize_credentials(data.get("credentials")),
            expires_at=_parse_optional_ts(data.get("expires_at"), "expires_at"),
            content=content,
        )

    def meaningful_payload_key(
        self,
        *,
        include_deleted_at: bool = True,
        vault_id_override: Any = _UNSET,
        totp_id_override: Any = _UNSET,
    ) -> tuple[Any, ...]:
        """Normalized meaningful payload tuple for restore dedup (§12.4.3, §14.6).

        Excludes only generated bookkeeping: id, created_at, updated_at, password_updated_at.
        """
        norm_tags = tuple(sorted(t.casefold() for t in self.tags))
        norm_custom = tuple(
            (c.get("name", ""), c.get("value", ""), bool(c.get("concealed", False)))
            for c in self.custom_fields
        )
        vid = self.vault_id if vault_id_override is _UNSET else vault_id_override
        common: list[Any] = [
            self.type,
            self.title,
            vid,
            norm_tags,
            bool(self.favorite),
            bool(self.archived),
            bool(self.watchtower_ignored),
            self.notes,
            norm_custom,
        ]
        if include_deleted_at:
            common.append(None if self.deleted_at is None else float(self.deleted_at))
        # Compare all persisted fields regardless of declared type so mixed legacy/synthetic
        # records never collapse distinct secrets during restore (R4 #3).
        tid = self.totp_entry_id if totp_id_override is _UNSET else totp_id_override
        norm_creds = tuple(
            (
                c.get("label", ""),
                c.get("env_var", ""),
                c.get("value", ""),
                bool(c.get("concealed", True)),
            )
            for c in self.credentials
        )
        all_fields: tuple[Any, ...] = (
            self.username,
            self.password,
            tuple(self.urls),
            tid,
            self.provider,
            self.environment,
            self.endpoint_url,
            norm_creds,
            None if self.expires_at is None else float(self.expires_at),
            self.content,
        )
        return (*common, all_fields)

    def badge(self) -> dict[str, str]:
        hint = self.provider or self.title
        if not hint and self.urls:
            hint = self.urls[0]
        return resolve_service_badge(hint, self.username or self.endpoint_url)

    def subtitle(self) -> str:
        if self.type == "login":
            return self.username or (self.urls[0] if self.urls else "")
        if self.type == "api_key":
            n = len(self.credentials)
            parts = [
                p
                for p in (self.provider or self.environment, f"{n} key{'s' if n != 1 else ''}")
                if p
            ]
            return " · ".join(parts)
        return "Secure Note"

    def to_summary_dict(
        self,
        *,
        strength_status: str | None = None,
        strength_score: int | None = None,
        watchtower_flags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Metadata-only summary for list views — NEVER contains secrets."""
        return {
            "id": self.id,
            "type": self.type,
            "title": self.title,
            "subtitle": self.subtitle(),
            "vault_id": self.vault_id,
            "tags": list(self.tags),
            "favorite": self.favorite,
            "archived": self.archived,
            "deleted_at": self.deleted_at,
            "watchtower_ignored": self.watchtower_ignored,
            "badge": self.badge(),
            "has_totp": bool(self.totp_entry_id),
            "environment": self.environment if self.type == "api_key" else None,
            "credential_count": len(self.credentials) if self.type == "api_key" else 0,
            "expires_at": self.expires_at if self.type == "api_key" else None,
            "strength_status": strength_status,
            "strength_score": strength_score,
            "watchtower_flags": list(watchtower_flags or []),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "password_updated_at": self.password_updated_at,
        }

    def to_detail_dict(
        self,
        *,
        strength_status: str | None = None,
        strength_score: int | None = None,
        watchtower_flags: list[str] | None = None,
        change_password_url: str | None = None,
    ) -> dict[str, Any]:
        """Full item representation for explicit single-item open."""
        data = self.to_dict()
        data["badge"] = self.badge()
        data["subtitle"] = self.subtitle()
        data["strength_status"] = strength_status
        data["strength_score"] = strength_score
        data["watchtower_flags"] = list(watchtower_flags or [])
        data["change_password_url"] = change_password_url
        return data


def _extract_domain(url_str: str) -> str:
    if not url_str:
        return ""
    try:
        parts = urlsplit(url_str if "://" in url_str else f"https://{url_str}")
        return (parts.hostname or "").strip().lower()
    except ValueError:
        return ""


class SecretsVaultService:
    """Thread-safe encrypted Secrets Vault (Zero-Plaintext invariant on disk)."""

    def __init__(self, file_path: str | None = None) -> None:
        self._explicit_path = file_path
        self._lock = threading.RLock()
        self._vaults: dict[str, VaultFolder] = {}
        self._items: dict[str, SecretItem] = {}
        self._auto_lock_minutes: int = DEFAULT_AUTO_LOCK_MINUTES
        self._locked = True
        self._corrupt_error: str | None = None
        self._disk_item_count = 0
        self._disk_vault_count = 0
        self._master_key: bytes | None = None
        self._master_kdf: tuple[str, int, int, int] | None = None
        self._recovery_block: dict[str, str] | None = None
        self._last_store_key: tuple[str, bytes | None] | None = None
        # RAM cache: item_id -> (fingerprint_tuple, strength_status, strength_score)
        self._score_cache: dict[str, tuple[tuple[Any, ...], str, int | None]] = {}
        self._score_eval_count = 0

    @property
    def file_path(self) -> str:
        return self._explicit_path or app_config.SECRETS_VAULT_FILE

    @property
    def auto_lock_minutes(self) -> int:
        with self._lock:
            return self._auto_lock_minutes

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
        self._items = {}
        self._vaults = {}
        self._score_cache.clear()
        self._locked = True

    def _score_fingerprint(self, item: SecretItem) -> tuple[Any, ...]:
        return (item.password, item.title, item.username, tuple(item.urls), tuple(item.tags))

    def _get_item_score_locked(self, item: SecretItem) -> tuple[str | None, int | None]:
        if item.type != "login":
            return None, None
        fp = self._score_fingerprint(item)
        cached = self._score_cache.get(item.id)
        if cached is not None and cached[0] == fp:
            return cached[1], cached[2]
        domain = _extract_domain(item.urls[0]) if item.urls else ""
        user_inputs = [item.title, item.username, domain, *item.tags]
        status, score = score_password(item.password, user_inputs)
        self._score_eval_count += 1
        self._score_cache[item.id] = (fp, status, score)
        return status, score

    def _drop_item_score_locked(self, item_id: str) -> None:
        self._score_cache.pop(item_id, None)

    def _reused_item_ids_locked(self) -> set[str]:
        if self._master_key is None:
            return set()
        buckets: dict[bytes, list[str]] = {}
        for item in self._items.values():
            if item.type != "login" or item.deleted_at is not None or item.archived:
                continue
            if item.watchtower_ignored or not item.password:
                continue
            # Transient in-RAM HMAC digest keyed with master_key; never persisted or returned.
            digest = hmac.new(
                self._master_key, item.password.encode("utf-8"), hashlib.sha256
            ).digest()
            buckets.setdefault(digest, []).append(item.id)
        reused: set[str] = set()
        for ids in buckets.values():
            if len(ids) >= 2:
                reused.update(ids)
        return reused

    def _item_watchtower_flags_locked(
        self,
        item: SecretItem,
        *,
        reused_ids: set[str],
        strength_status: str | None,
        strength_score: int | None,
        now: float,
    ) -> list[str]:
        if item.deleted_at is not None or item.archived or item.watchtower_ignored:
            return []
        flags: list[str] = []
        if item.type == "login":
            if strength_status == "scored" and strength_score is not None and strength_score <= 1:
                flags.append("weak_password")
            if item.id in reused_ids:
                flags.append("reused_password")
        elif item.type == "api_key" and item.expires_at is not None:
            if item.expires_at <= now:
                flags.append("expired_api_key")
            elif item.expires_at <= now + EXPIRING_SOON_SECONDS:
                flags.append("expiring_api_key")
        return flags

    @staticmethod
    def _parse_payload(payload: Any) -> tuple[dict[str, VaultFolder], dict[str, SecretItem], int]:
        if not isinstance(payload, dict):
            raise VaultCorruptionError("Corrupted decrypted secrets vault payload")
        raw_vaults = payload.get("vaults")
        raw_items = payload.get("items")
        if not isinstance(raw_vaults, list) or not isinstance(raw_items, list):
            raise VaultCorruptionError("Secrets vault payload missing vaults or items")
        vaults: dict[str, VaultFolder] = {}
        for rv in raw_vaults:
            try:
                vf = VaultFolder.from_dict(rv, strict_route_ids=False)
            except VaultValidationError as exc:
                raise VaultCorruptionError(f"Corrupted secrets vault folder: {exc.code}") from exc
            if vf.id in vaults:
                raise VaultCorruptionError(f"Duplicate vault id '{vf.id}'")
            vaults[vf.id] = vf
        items: dict[str, SecretItem] = {}
        for ri in raw_items:
            try:
                it = SecretItem.from_dict(ri, strict_route_ids=False)
            except VaultValidationError as exc:
                raise VaultCorruptionError(f"Corrupted secrets vault item: {exc.code}") from exc
            if it.id in items:
                raise VaultCorruptionError(f"Duplicate item id '{it.id}'")
            items[it.id] = it
        settings = payload.get("settings")
        auto_lock = DEFAULT_AUTO_LOCK_MINUTES
        if isinstance(settings, dict):
            raw_al = settings.get("auto_lock_minutes", DEFAULT_AUTO_LOCK_MINUTES)
            if type(raw_al) is int and raw_al in ALLOWED_AUTO_LOCK_MINUTES:
                auto_lock = raw_al
        return vaults, items, auto_lock

    @staticmethod
    def _serialize_payload_bytes(
        vaults: dict[str, VaultFolder],
        items: dict[str, SecretItem],
        auto_lock_minutes: int = DEFAULT_AUTO_LOCK_MINUTES,
    ) -> bytes:
        if auto_lock_minutes not in ALLOWED_AUTO_LOCK_MINUTES:
            raise VaultValidationError("invalid_auto_lock_minutes", "auto_lock_minutes")
        vault_dicts = [v.to_dict() for v in vaults.values()]
        item_dicts = [i.to_dict() for i in items.values()]
        if len(item_dicts) > MAX_SECRETS_ITEMS:
            raise VaultValidationError("vault_item_limit_exceeded", "items")
        plaintext = json.dumps(
            {
                "vaults": vault_dicts,
                "items": item_dicts,
                "settings": {"auto_lock_minutes": auto_lock_minutes},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(plaintext) > MAX_SECRETS_JSON_BYTES:
            raise VaultValidationError("vault_size_limit_exceeded", "items")
        return plaintext

    @staticmethod
    def _build_encrypted_bytes(
        vaults: dict[str, VaultFolder],
        items: dict[str, SecretItem],
        key: bytes,
        kdf_tuple: tuple[str, int, int, int],
        *,
        auto_lock_minutes: int = DEFAULT_AUTO_LOCK_MINUTES,
        now: float | None = None,
        recovery_block: dict[str, str] | None = None,
    ) -> bytes:
        salt_b64, n, r, p = kdf_tuple
        plaintext = SecretsVaultService._serialize_payload_bytes(vaults, items, auto_lock_minutes)
        nonce_b64, ct_b64 = encrypt_blob(plaintext, key, SECRETS_VAULT_AAD)
        envelope: dict[str, Any] = {
            "format": VAULT_FORMAT,
            "version": FORMAT_VERSION,
            "encrypted": True,
            "kdf": {"name": "scrypt", "n": n, "r": r, "p": p, "salt": salt_b64},
            "nonce": nonce_b64,
            "ciphertext": ct_b64,
            "item_count": len(items),
            "vault_count": len(vaults),
            # Non-authoritative hint only; authoritative setting lives inside encrypted payload.
            "auto_lock_minutes": auto_lock_minutes,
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
            raise VaultCorruptionError(f"Invalid secrets vault JSON: {exc}") from exc
        if not isinstance(envelope, dict):
            raise VaultCorruptionError("Invalid secrets vault format header")
        return validate_recovery_block(envelope.get("recovery"))

    def _decrypt_bytes_with_password(
        self, raw: bytes, password: str
    ) -> tuple[
        dict[str, VaultFolder],
        dict[str, SecretItem],
        int,
        bytes,
        tuple[str, int, int, int],
    ]:
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptionError(f"Invalid secrets vault JSON: {exc}") from exc
        if not isinstance(envelope, dict) or envelope.get("format") != VAULT_FORMAT:
            raise VaultCorruptionError("Invalid secrets vault format header")
        ver = envelope.get("version")
        if type(ver) is not int or ver != FORMAT_VERSION:
            raise VaultCorruptionError("Unsupported secrets vault format version")
        if envelope.get("encrypted") is not True:
            raise VaultCorruptionError("Secrets vault must be encrypted")
        rec_block = validate_recovery_block(envelope.get("recovery"))
        salt, n, r, p, salt_b64 = parse_kdf_block(envelope)
        key = derive_key(password, salt, n=n, r=r, p=p)
        nonce_b64 = str(envelope.get("nonce") or "")
        ct_b64 = str(envelope.get("ciphertext") or "")
        plaintext = decrypt_blob(nonce_b64, ct_b64, key, SECRETS_VAULT_AAD)
        if rec_block is not None:
            verify_recovery_block_mac(key, rec_block, aad=SECRETS_VAULT_AAD)
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptionError(f"Corrupted decrypted secrets vault: {exc}") from exc
        vaults, items, auto_lock = self._parse_payload(payload)
        if "item_count" in envelope:
            raw_ic = envelope["item_count"]
            if type(raw_ic) is not int or raw_ic != len(items):
                raise VaultCorruptionError("Secrets vault item_count mismatch")
        if "vault_count" in envelope:
            raw_vc = envelope["vault_count"]
            if type(raw_vc) is not int or raw_vc != len(vaults):
                raise VaultCorruptionError("Secrets vault vault_count mismatch")
        return vaults, items, auto_lock, key, (salt_b64, n, r, p)

    def _decrypt_bytes_with_recovery_key(
        self, raw: bytes, recovery_key: str
    ) -> tuple[
        dict[str, VaultFolder],
        dict[str, SecretItem],
        int,
        bytes,
        tuple[str, int, int, int],
        bytes,
    ]:
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptionError(f"Invalid secrets vault JSON: {exc}") from exc
        if not isinstance(envelope, dict) or envelope.get("format") != VAULT_FORMAT:
            raise VaultCorruptionError("Invalid secrets vault format header")
        ver = envelope.get("version")
        if type(ver) is not int or ver != FORMAT_VERSION:
            raise VaultCorruptionError("Unsupported secrets vault format version")
        if envelope.get("encrypted") is not True:
            raise VaultCorruptionError("Secrets vault must be encrypted")
        rec_block = validate_recovery_block(envelope.get("recovery"))
        if rec_block is None:
            raise VaultPassphraseError("No recovery key configured for this vault")
        salt_b64_raw, n, r, p, salt_b64 = parse_kdf_block(envelope)
        _ = salt_b64_raw
        key, rec_pub_bytes = unseal_vault_key_with_recovery(
            rec_block, recovery_key, aad=SECRETS_VAULT_AAD
        )
        nonce_b64 = str(envelope.get("nonce") or "")
        ct_b64 = str(envelope.get("ciphertext") or "")
        plaintext = decrypt_blob(nonce_b64, ct_b64, key, SECRETS_VAULT_AAD)
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptionError(f"Corrupted decrypted secrets vault: {exc}") from exc
        vaults, items, auto_lock = self._parse_payload(payload)
        if "item_count" in envelope:
            raw_ic = envelope["item_count"]
            if type(raw_ic) is not int or raw_ic != len(items):
                raise VaultCorruptionError("Secrets vault item_count mismatch")
        if "vault_count" in envelope:
            raw_vc = envelope["vault_count"]
            if type(raw_vc) is not int or raw_vc != len(vaults):
                raise VaultCorruptionError("Secrets vault vault_count mismatch")
        return vaults, items, auto_lock, key, (salt_b64, n, r, p), rec_pub_bytes

    def _apply_committed_encrypted_locked(
        self,
        path: str,
        raw_bytes: bytes,
        vaults: dict[str, VaultFolder],
        items: dict[str, SecretItem],
        auto_lock_minutes: int,
        key: bytes,
        kdf_tuple: tuple[str, int, int, int],
        recovery_block: dict[str, str] | None = None,
    ) -> None:
        self._vaults = dict(vaults)
        self._items = dict(items)
        self._auto_lock_minutes = auto_lock_minutes
        self._locked = False
        self._corrupt_error = None
        self._master_key = key
        self._master_kdf = kdf_tuple
        self._recovery_block = dict(recovery_block) if recovery_block is not None else None
        self._disk_item_count = len(items)
        self._disk_vault_count = len(vaults)
        self._score_cache.clear()
        self._last_store_key = (path, raw_bytes)

    def _apply_raw_locked(self, path: str, raw: bytes | None, *, strict: bool = False) -> bool:
        """Apply on-disk state. Returns True if cached keys/sessions must be revoked."""
        if raw is None:
            had_key = self._master_key is not None
            self._clear_key_locked()
            self._corrupt_error = None
            self._disk_item_count = 0
            self._disk_vault_count = 0
            self._last_store_key = (path, None)
            return had_key

        def _fail(msg: str, exc: Exception | None = None) -> bool:
            if strict:
                if exc is not None:
                    raise VaultCorruptionError(msg) from exc
                raise VaultCorruptionError(msg)
            logger.error("%s (path=%s)", msg, path)
            self._corrupt_error = msg
            self._clear_key_locked()
            self._disk_item_count = 0
            self._disk_vault_count = 0
            self._last_store_key = (path, raw)
            return True

        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return _fail(f"Invalid secrets vault JSON: {exc}", exc)
        if not isinstance(envelope, dict) or envelope.get("format") != VAULT_FORMAT:
            return _fail("Invalid secrets vault format header")
        ver = envelope.get("version")
        if type(ver) is not int or ver != FORMAT_VERSION:
            return _fail("Unsupported secrets vault format version")
        if envelope.get("encrypted") is not True:
            return _fail("Secrets vault plaintext file is forbidden")
        try:
            _salt, n, r, p, salt_b64 = parse_kdf_block(envelope)
            disk_recovery = validate_recovery_block(envelope.get("recovery"))
        except VaultCorruptionError as exc:
            return _fail(str(exc), exc)
        raw_ic = envelope.get("item_count", 0)
        raw_vc = envelope.get("vault_count", 0)
        if type(raw_ic) is not int or raw_ic < 0 or type(raw_vc) is not int or raw_vc < 0:
            return _fail("Invalid item_count/vault_count in secrets vault header")
        self._disk_item_count = raw_ic
        self._disk_vault_count = raw_vc
        disk_kdf = (salt_b64, n, r, p)
        if (
            self._master_key is not None
            and self._master_kdf == disk_kdf
            and self._recovery_block == disk_recovery
        ):
            # Verify raw bytes still decrypt with cached key when file changed externally.
            try:
                nonce_b64 = str(envelope.get("nonce") or "")
                ct_b64 = str(envelope.get("ciphertext") or "")
                plaintext = decrypt_blob(nonce_b64, ct_b64, self._master_key, SECRETS_VAULT_AAD)
                if disk_recovery is not None:
                    verify_recovery_block_mac(
                        self._master_key, disk_recovery, aad=SECRETS_VAULT_AAD
                    )
                payload = json.loads(plaintext.decode("utf-8"))
                vaults, items, auto_lock = self._parse_payload(payload)
                if "item_count" in envelope and raw_ic != len(items):
                    raise VaultCorruptionError("Secrets vault item_count mismatch")
                if "vault_count" in envelope and raw_vc != len(vaults):
                    raise VaultCorruptionError("Secrets vault vault_count mismatch")
            except VaultPassphraseError:
                self._corrupt_error = None
                self._clear_key_locked()
                self._last_store_key = (path, raw)
                return True
            except (VaultCorruptionError, ValueError, UnicodeDecodeError) as exc:
                return _fail(str(exc), exc)
            self._vaults = vaults
            self._items = items
            self._auto_lock_minutes = auto_lock
            self._recovery_block = dict(disk_recovery) if disk_recovery is not None else None
            self._disk_item_count = len(items)
            self._disk_vault_count = len(vaults)
            self._locked = False
            self._corrupt_error = None
            self._score_cache.clear()
            self._last_store_key = (path, raw)
            return False

        revoked = self._master_key is not None or self._master_kdf is not None
        self._corrupt_error = None
        self._clear_key_locked()
        self._last_store_key = (path, raw)
        return revoked

    def _commit_candidate_locked(
        self,
        cand_vaults: dict[str, VaultFolder],
        cand_items: dict[str, SecretItem],
        cand_auto_lock: int,
        *,
        now: float | None = None,
        drop_score_ids: list[str] | None = None,
    ) -> bytes:
        """Persist candidate state to disk BEFORE publishing to RAM (#10)."""
        if self._corrupt_error:
            raise VaultCorruptionError(self._corrupt_error)
        if self._locked or self._master_key is None or self._master_kdf is None:
            raise VaultLockedError("Secrets vault is locked")
        if len(cand_items) > MAX_SECRETS_ITEMS:
            raise VaultValidationError("vault_item_limit_exceeded", "items")
        raw_bytes = self._build_encrypted_bytes(
            cand_vaults,
            cand_items,
            self._master_key,
            self._master_kdf,
            auto_lock_minutes=cand_auto_lock,
            now=now,
            recovery_block=self._recovery_block,
        )
        path = self.file_path
        atomic_write_bytes(path, raw_bytes, prefix=".secrets_vault_")
        self._vaults = cand_vaults
        self._items = cand_items
        self._auto_lock_minutes = cand_auto_lock
        self._disk_item_count = len(cand_items)
        self._disk_vault_count = len(cand_vaults)
        self._last_store_key = (path, raw_bytes)
        if drop_score_ids:
            for iid in drop_score_ids:
                self._drop_item_score_locked(iid)
        return raw_bytes

    def _save_locked(self, *, now: float | None = None) -> bytes:
        return self._commit_candidate_locked(
            self._vaults, self._items, self._auto_lock_minutes, now=now
        )

    def _build_item_from_data(
        self,
        data: dict[str, Any],
        *,
        item_id: str,
        vault_id: str,
        ts: float,
    ) -> SecretItem:
        item_type = str(data.get("type") or "").strip()
        if item_type not in ALLOWED_ITEM_TYPES:
            raise VaultValidationError("invalid_item_type", "type")
        _validate_type_fields(item_type, data)
        orig_title = _check_encodable(str(data.get("title") or ""), "title")
        _check_len(orig_title, 200, "title_too_long", "title")
        title = orig_title.strip()
        if not title:
            raise VaultValidationError("invalid_title", "title")
        orig_username = _check_encodable(str(data.get("username") or ""), "username")
        _check_len(orig_username, 512, "username_too_long", "username")
        pw = _check_len(
            _check_encodable(str(data.get("password") or ""), "password"),
            4096,
            "password_too_long",
            "password",
        )
        notes = _check_len(
            _check_encodable(str(data.get("notes") or ""), "notes"),
            65536,
            "notes_too_long",
            "notes",
        )
        provider = _check_len(
            _check_encodable(str(data.get("provider") or ""), "provider"),
            128,
            "provider_too_long",
            "provider",
        )
        endpoint_url = _check_len(
            _check_encodable(str(data.get("endpoint_url") or ""), "endpoint_url"),
            2048,
            "endpoint_url_too_long",
            "endpoint_url",
        )
        content = _check_len(
            _check_encodable(str(data.get("content") or ""), "content"),
            131072,
            "content_too_long",
            "content",
        )
        env = _parse_environment(data, default="prod")
        totp_id = _normalize_optional_totp_link(data.get("totp_entry_id"))
        return SecretItem(
            id=item_id,
            type=item_type,
            title=title,
            vault_id=vault_id,
            tags=_normalize_tags(data.get("tags")),
            favorite=bool(data.get("favorite", False)),
            notes=notes,
            custom_fields=_normalize_custom_fields(data.get("custom_fields")),
            watchtower_ignored=bool(data.get("watchtower_ignored", False)),
            archived=bool(data.get("archived", False)),
            deleted_at=None,
            created_at=ts,
            updated_at=ts,
            password_updated_at=ts if (item_type == "login" and pw) else None,
            username=orig_username.strip(),
            password=pw,
            urls=_normalize_urls(data.get("urls")),
            totp_entry_id=totp_id,
            provider=provider,
            environment=env,
            endpoint_url=endpoint_url,
            credentials=_normalize_credentials(data.get("credentials")),
            expires_at=_parse_optional_ts(data.get("expires_at"), "expires_at"),
            content=content,
        )

    def _purge_expired_trash_into(self, cand_items: dict[str, SecretItem], now: float) -> list[str]:
        expired = [
            iid
            for iid, it in cand_items.items()
            if it.deleted_at is not None and (now - it.deleted_at) >= TRASH_RETENTION_SECONDS
        ]
        for iid in expired:
            cand_items.pop(iid, None)
        return expired

    def _require_unlocked_locked(self) -> None:
        if self._corrupt_error:
            raise VaultCorruptionError(self._corrupt_error)
        if self._locked or self._master_key is None:
            raise VaultLockedError("Secrets vault is locked")

    # --- Vault folder CRUD (caller holds lock/paired_gate) ----------------

    def list_vaults_locked(self) -> list[dict[str, Any]]:
        self._require_unlocked_locked()
        counts: dict[str, int] = {}
        for it in self._items.values():
            if it.deleted_at is None and not it.archived:
                counts[it.vault_id] = counts.get(it.vault_id, 0) + 1
        out = [
            {**vf.to_dict(), "item_count": counts.get(vf.id, 0)}
            for vf in sorted(self._vaults.values(), key=lambda v: v.name.casefold())
        ]
        return out

    def create_vault_locked(
        self, name: str, *, icon: str = DEFAULT_VAULT_ICON, now: float | None = None
    ) -> dict[str, Any]:
        self._require_unlocked_locked()
        orig_name = _check_encodable(str(name or ""), "name")
        _check_len(orig_name, 64, "vault_name_too_long", "name")
        clean_name = orig_name.strip()
        if not clean_name:
            raise VaultValidationError("invalid_vault_name", "name")
        if any(v.name.casefold() == clean_name.casefold() for v in self._vaults.values()):
            raise VaultConflictError("Vault name already exists", code="duplicate_vault_name")
        orig_icon = _check_encodable(str(icon or DEFAULT_VAULT_ICON), "icon")
        _check_len(orig_icon, 32, "vault_icon_too_long", "icon")
        occupied_vids = set(self._vaults) | {
            it.vault_id for it in self._items.values() if it.vault_id
        }
        vid = secrets.token_hex(6)
        while vid in occupied_vids:
            vid = secrets.token_hex(6)
        ts = time.time() if now is None else now
        vf = VaultFolder(
            id=vid,
            name=clean_name,
            icon=orig_icon.strip() or DEFAULT_VAULT_ICON,
            created_at=ts,
        )
        cand_vaults = dict(self._vaults)
        cand_vaults[vid] = vf
        cand_items = dict(self._items)
        dropped = self._purge_expired_trash_into(cand_items, ts)
        self._commit_candidate_locked(
            cand_vaults, cand_items, self._auto_lock_minutes, now=ts, drop_score_ids=dropped
        )
        return vf.to_dict()

    def update_vault_locked(
        self,
        vault_id: str,
        *,
        name: str | None = None,
        icon: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        self._require_unlocked_locked()
        orig = self._vaults.get(vault_id)
        if orig is None:
            raise KeyError(vault_id)
        cand_vf = VaultFolder(**orig.to_dict())
        if name is not None:
            orig_name = _check_encodable(str(name), "name")
            _check_len(orig_name, 64, "vault_name_too_long", "name")
            clean_name = orig_name.strip()
            if not clean_name:
                raise VaultValidationError("invalid_vault_name", "name")
            if any(
                v.id != vault_id and v.name.casefold() == clean_name.casefold()
                for v in self._vaults.values()
            ):
                raise VaultConflictError("Vault name already exists", code="duplicate_vault_name")
            cand_vf.name = clean_name
        if icon is not None:
            orig_icon = _check_encodable(str(icon), "icon")
            _check_len(orig_icon, 32, "vault_icon_too_long", "icon")
            cand_vf.icon = orig_icon.strip() or DEFAULT_VAULT_ICON
        if cand_vf.name == orig.name and cand_vf.icon == orig.icon:
            return orig.to_dict()
        ts = time.time() if now is None else now
        cand_vaults = dict(self._vaults)
        cand_vaults[vault_id] = cand_vf
        cand_items = dict(self._items)
        dropped = self._purge_expired_trash_into(cand_items, ts)
        self._commit_candidate_locked(
            cand_vaults, cand_items, self._auto_lock_minutes, now=ts, drop_score_ids=dropped
        )
        return cand_vf.to_dict()

    def delete_vault_locked(
        self, vault_id: str, *, move_to_vault_id: str | None = None, now: float | None = None
    ) -> bool:
        """Delete a vault folder; refuses if ANY item (incl. archived/trashed) references it (§10.5.1)."""
        self._require_unlocked_locked()
        if vault_id not in self._vaults:
            return False
        ts = time.time() if now is None else now
        cand_vaults = dict(self._vaults)
        cand_items = dict(self._items)
        dropped = self._purge_expired_trash_into(cand_items, ts)
        # Check ALL non-expired items: active, archived, AND trashed.
        refs = [it for it in cand_items.values() if it.vault_id == vault_id]
        if refs:
            if not move_to_vault_id or move_to_vault_id == vault_id:
                raise VaultConflictError(
                    "Vault still contains items (including archived or trashed)",
                    code="vault_not_empty",
                )
            if move_to_vault_id not in cand_vaults:
                raise KeyError(move_to_vault_id)
            if not is_valid_route_segment_id(move_to_vault_id):
                raise VaultConflictError(
                    "Local folder ID requires repair before writing items",
                    code="local_id_requires_repair",
                )
            for it in refs:
                cand_items[it.id] = SecretItem(
                    **{**it.to_dict(), "vault_id": move_to_vault_id, "updated_at": ts}
                )
        del cand_vaults[vault_id]
        self._commit_candidate_locked(
            cand_vaults, cand_items, self._auto_lock_minutes, now=ts, drop_score_ids=dropped
        )
        return True

    # --- Item CRUD (caller holds lock/paired_gate) ------------------------

    def list_items_locked(
        self,
        *,
        item_type: str | None = None,
        vault_id: str | None = None,
        tag: str | None = None,
        query: str | None = None,
        favorites_only: bool = False,
        archived: bool = False,
        trash: bool = False,
        watchtower_only: bool = False,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Metadata-only listing — NEVER leaks passwords, API keys, or note bodies."""
        self._require_unlocked_locked()
        ts = time.time() if now is None else now
        reused_ids = self._reused_item_ids_locked()
        out: list[dict[str, Any]] = []
        q_cf = query.strip().casefold() if isinstance(query, str) and query.strip() else ""
        tag_cf = tag.strip().casefold() if isinstance(tag, str) and tag.strip() else ""
        for item in self._items.values():
            if trash:
                if item.deleted_at is None or (ts - item.deleted_at) >= TRASH_RETENTION_SECONDS:
                    continue
            else:
                if item.deleted_at is not None:
                    continue
                if bool(item.archived) != bool(archived):
                    continue
            if item_type and item.type != item_type:
                continue
            if vault_id and item.vault_id != vault_id:
                continue
            if favorites_only and not item.favorite:
                continue
            if tag_cf and not any(t.casefold() == tag_cf for t in item.tags):
                continue
            if q_cf:
                hay = " ".join(
                    [
                        item.title,
                        item.username,
                        item.provider,
                        item.endpoint_url,
                        " ".join(item.urls),
                        " ".join(item.tags),
                    ]
                ).casefold()
                if q_cf not in hay:
                    continue
            st_status, st_score = self._get_item_score_locked(item)
            flags = self._item_watchtower_flags_locked(
                item,
                reused_ids=reused_ids,
                strength_status=st_status,
                strength_score=st_score,
                now=ts,
            )
            if watchtower_only and not flags:
                continue
            out.append(
                item.to_summary_dict(
                    strength_status=st_status,
                    strength_score=st_score,
                    watchtower_flags=flags,
                )
            )
        out.sort(key=lambda d: (not d["favorite"], d["title"].casefold()))
        return out

    def get_item_locked(self, item_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        self._require_unlocked_locked()
        item = self._items.get(item_id)
        if item is None:
            return None
        ts = time.time() if now is None else now
        if item.deleted_at is not None and (ts - item.deleted_at) >= TRASH_RETENTION_SECONDS:
            return None
        reused_ids = self._reused_item_ids_locked()
        st_status, st_score = self._get_item_score_locked(item)
        flags = self._item_watchtower_flags_locked(
            item,
            reused_ids=reused_ids,
            strength_status=st_status,
            strength_score=st_score,
            now=ts,
        )
        cp_url = None
        if item.type == "login" and item.urls:
            cp_url = lookup_change_password_url(item.urls[0])
        return item.to_detail_dict(
            strength_status=st_status,
            strength_score=st_score,
            watchtower_flags=flags,
            change_password_url=cp_url,
        )

    def create_item_locked(
        self, data: dict[str, Any], *, now: float | None = None
    ) -> dict[str, Any]:
        self._require_unlocked_locked()
        ts = time.time() if now is None else now
        cand_vaults = dict(self._vaults)
        cand_items = dict(self._items)
        dropped = self._purge_expired_trash_into(cand_items, ts)
        if len(cand_items) >= MAX_SECRETS_ITEMS:
            raise VaultValidationError("vault_item_limit_exceeded", "items")
        vault_id = str(data.get("vault_id") or "").strip()
        if not vault_id:
            if not cand_vaults:
                occupied_vids = {it.vault_id for it in cand_items.values() if it.vault_id}
                default_id = secrets.token_hex(6)
                while default_id in occupied_vids:
                    default_id = secrets.token_hex(6)
                cand_vaults[default_id] = VaultFolder(
                    id=default_id, name=DEFAULT_VAULT_NAME, created_at=ts
                )
            vault_id = next(iter(cand_vaults))
        elif vault_id not in cand_vaults:
            raise KeyError(vault_id)
        if not is_valid_route_segment_id(vault_id):
            raise VaultConflictError(
                "Local folder ID requires repair before writing items",
                code="local_id_requires_repair",
            )
        item_id = secrets.token_hex(8)
        while item_id in cand_items:
            item_id = secrets.token_hex(8)
        cand_items[item_id] = self._build_item_from_data(
            data, item_id=item_id, vault_id=vault_id, ts=ts
        )
        self._commit_candidate_locked(
            cand_vaults, cand_items, self._auto_lock_minutes, now=ts, drop_score_ids=dropped
        )
        return self.get_item_locked(item_id, now=ts) or {}

    def prepare_items_batch_locked(
        self,
        raw_items: list[dict[str, Any]],
        *,
        default_vault_if_empty: bool = False,
        now: float | None = None,
        item_ts: float | None = None,
        check_size: bool = True,
    ) -> tuple[dict[str, VaultFolder], dict[str, SecretItem], list[str]]:
        """Build, purge expired trash, and optionally size-check a batch without mutating RAM/disk."""
        self._require_unlocked_locked()
        ts = time.time() if now is None else now
        rec_ts = float(int(ts)) if item_ts is None else item_ts
        cand_vaults = dict(self._vaults)
        cand_items = dict(self._items)
        dropped = self._purge_expired_trash_into(cand_items, ts)
        if len(cand_items) + len(raw_items) > MAX_SECRETS_ITEMS:
            raise VaultValidationError("vault_item_limit_exceeded", "items")
        for data in raw_items:
            vault_id = str(data.get("vault_id") or "").strip()
            if not vault_id:
                if not cand_vaults:
                    if not default_vault_if_empty:
                        raise KeyError("default_vault_missing")
                    occupied_vids = {it.vault_id for it in cand_items.values() if it.vault_id}
                    default_id = secrets.token_hex(6)
                    while default_id in occupied_vids:
                        default_id = secrets.token_hex(6)
                    cand_vaults[default_id] = VaultFolder(
                        id=default_id, name=DEFAULT_VAULT_NAME, created_at=rec_ts
                    )
                vault_id = next(iter(cand_vaults))
            elif vault_id not in cand_vaults:
                raise KeyError(vault_id)
            if not is_valid_route_segment_id(vault_id):
                raise VaultConflictError(
                    "Local folder ID requires repair before writing items",
                    code="local_id_requires_repair",
                )
            item_id = secrets.token_hex(8)
            while item_id in cand_items:
                item_id = secrets.token_hex(8)
            cand_items[item_id] = self._build_item_from_data(
                data, item_id=item_id, vault_id=vault_id, ts=rec_ts
            )
        if check_size:
            self._serialize_payload_bytes(cand_vaults, cand_items, self._auto_lock_minutes)
        return cand_vaults, cand_items, dropped

    def update_item_locked(
        self, item_id: str, fields: dict[str, Any], *, now: float | None = None
    ) -> dict[str, Any]:
        self._require_unlocked_locked()
        orig = self._items.get(item_id)
        if orig is None:
            raise KeyError(item_id)
        ts = time.time() if now is None else now
        cand_items = dict(self._items)
        dropped = self._purge_expired_trash_into(cand_items, ts)
        if item_id not in cand_items:
            self._commit_candidate_locked(
                self._vaults, cand_items, self._auto_lock_minutes, now=ts, drop_score_ids=dropped
            )
            raise KeyError(item_id)
        item = SecretItem(**orig.to_dict())
        _validate_type_fields(item.type, fields)
        score_dirty = False
        if "title" in fields and fields["title"] is not None:
            orig_title = _check_encodable(str(fields["title"]), "title")
            _check_len(orig_title, 200, "title_too_long", "title")
            title = orig_title.strip()
            if not title:
                raise VaultValidationError("invalid_title", "title")
            item.title = title
            score_dirty = True
        if "vault_id" in fields and fields["vault_id"] is not None:
            vid = str(fields["vault_id"]).strip()
            if vid not in self._vaults:
                raise KeyError(vid)
            if not is_valid_route_segment_id(vid):
                raise VaultConflictError(
                    "Local folder ID requires repair before writing items",
                    code="local_id_requires_repair",
                )
            item.vault_id = vid
        if "tags" in fields:
            item.tags = _normalize_tags(fields["tags"])
            score_dirty = True
        if "favorite" in fields and fields["favorite"] is not None:
            item.favorite = bool(fields["favorite"])
        if "notes" in fields and fields["notes"] is not None:
            item.notes = _check_len(
                _check_encodable(str(fields["notes"]), "notes"),
                65536,
                "notes_too_long",
                "notes",
            )
        if "custom_fields" in fields:
            item.custom_fields = _normalize_custom_fields(fields["custom_fields"])
        if "watchtower_ignored" in fields and fields["watchtower_ignored"] is not None:
            item.watchtower_ignored = bool(fields["watchtower_ignored"])
        if "archived" in fields and fields["archived"] is not None:
            item.archived = bool(fields["archived"])
        if "username" in fields and fields["username"] is not None:
            orig_username = _check_encodable(str(fields["username"]), "username")
            _check_len(orig_username, 512, "username_too_long", "username")
            item.username = orig_username.strip()
            score_dirty = True
        if "password" in fields and fields["password"] is not None:
            new_pw = _check_len(
                _check_encodable(str(fields["password"]), "password"),
                4096,
                "password_too_long",
                "password",
            )
            if new_pw != item.password:
                item.password = new_pw
                item.password_updated_at = ts
                score_dirty = True
        if "urls" in fields:
            item.urls = _normalize_urls(fields["urls"])
            score_dirty = True
        if "totp_entry_id" in fields:
            item.totp_entry_id = _normalize_optional_totp_link(fields["totp_entry_id"])
        if "provider" in fields and fields["provider"] is not None:
            item.provider = _check_len(
                _check_encodable(str(fields["provider"]), "provider"),
                128,
                "provider_too_long",
                "provider",
            )
        if "environment" in fields and fields["environment"] is not None:
            item.environment = _parse_environment(fields)
        if "endpoint_url" in fields and fields["endpoint_url"] is not None:
            item.endpoint_url = _check_len(
                _check_encodable(str(fields["endpoint_url"]), "endpoint_url"),
                2048,
                "endpoint_url_too_long",
                "endpoint_url",
            )
        if "credentials" in fields:
            item.credentials = _normalize_credentials(fields["credentials"])
        if "expires_at" in fields:
            item.expires_at = _parse_optional_ts(fields["expires_at"], "expires_at")
        if "content" in fields and fields["content"] is not None:
            item.content = _check_len(
                _check_encodable(str(fields["content"]), "content"),
                131072,
                "content_too_long",
                "content",
            )
        item.updated_at = ts
        cand_items[item_id] = item
        if score_dirty:
            dropped.append(item_id)
        self._commit_candidate_locked(
            self._vaults, cand_items, self._auto_lock_minutes, now=ts, drop_score_ids=dropped
        )
        return self.get_item_locked(item_id, now=ts) or {}

    def delete_item_locked(
        self, item_id: str, *, permanent: bool = False, now: float | None = None
    ) -> bool:
        self._require_unlocked_locked()
        orig = self._items.get(item_id)
        if orig is None:
            return False
        ts = time.time() if now is None else now
        if permanent:
            cand_items = dict(self._items)
            dropped = self._purge_expired_trash_into(cand_items, ts)
            cand_items.pop(item_id, None)
            self._commit_candidate_locked(
                self._vaults,
                cand_items,
                self._auto_lock_minutes,
                now=ts,
                drop_score_ids=[*dropped, item_id],
            )
            return True
        # Idempotent soft delete (#3): never escalate repeated soft delete to permanent!
        if orig.deleted_at is not None:
            return True
        cand_items = dict(self._items)
        dropped = self._purge_expired_trash_into(cand_items, ts)
        cand_items[item_id] = SecretItem(**{**orig.to_dict(), "deleted_at": ts, "updated_at": ts})
        self._commit_candidate_locked(
            self._vaults, cand_items, self._auto_lock_minutes, now=ts, drop_score_ids=dropped
        )
        return True

    def restore_item_locked(self, item_id: str, *, now: float | None = None) -> dict[str, Any]:
        self._require_unlocked_locked()
        orig = self._items.get(item_id)
        if orig is None:
            raise KeyError(item_id)
        ts = time.time() if now is None else now
        if orig.deleted_at is None:
            return self.get_item_locked(item_id, now=ts) or {}
        if (ts - orig.deleted_at) >= TRASH_RETENTION_SECONDS:
            cand_items = dict(self._items)
            dropped = self._purge_expired_trash_into(cand_items, ts)
            cand_items.pop(item_id, None)
            self._commit_candidate_locked(
                self._vaults,
                cand_items,
                self._auto_lock_minutes,
                now=ts,
                drop_score_ids=[*dropped, item_id],
            )
            raise KeyError(item_id)
        cand_items = dict(self._items)
        dropped = self._purge_expired_trash_into(cand_items, ts)
        cand_items[item_id] = SecretItem(**{**orig.to_dict(), "deleted_at": None, "updated_at": ts})
        self._commit_candidate_locked(
            self._vaults, cand_items, self._auto_lock_minutes, now=ts, drop_score_ids=dropped
        )
        return self.get_item_locked(item_id, now=ts) or {}

    def empty_trash_locked(self, *, now: float | None = None) -> int:
        self._require_unlocked_locked()
        ts = time.time() if now is None else now
        trashed = [iid for iid, it in self._items.items() if it.deleted_at is not None]
        if trashed:
            cand_items = dict(self._items)
            for iid in trashed:
                del cand_items[iid]
            self._commit_candidate_locked(
                self._vaults,
                cand_items,
                self._auto_lock_minutes,
                now=ts,
                drop_score_ids=trashed,
            )
        return len(trashed)

    def set_auto_lock_minutes_locked(self, minutes: int, *, now: float | None = None) -> int:
        self._require_unlocked_locked()
        if type(minutes) is not int or minutes not in ALLOWED_AUTO_LOCK_MINUTES:
            raise VaultValidationError("invalid_auto_lock_minutes", "auto_lock_minutes")
        if minutes == self._auto_lock_minutes:
            return self._auto_lock_minutes
        ts = time.time() if now is None else now
        cand_items = dict(self._items)
        dropped = self._purge_expired_trash_into(cand_items, ts)
        self._commit_candidate_locked(
            self._vaults, cand_items, minutes, now=ts, drop_score_ids=dropped
        )
        return self._auto_lock_minutes

    def watchtower_summary_locked(self, *, now: float | None = None) -> dict[str, Any]:
        self._require_unlocked_locked()
        ts = time.time() if now is None else now
        reused_ids = self._reused_item_ids_locked()
        weak: list[dict[str, Any]] = []
        reused: list[dict[str, Any]] = []
        expiring: list[dict[str, Any]] = []
        expired: list[dict[str, Any]] = []
        for item in self._items.values():
            if item.deleted_at is not None or item.archived or item.watchtower_ignored:
                continue
            st_status, st_score = self._get_item_score_locked(item)
            flags = self._item_watchtower_flags_locked(
                item,
                reused_ids=reused_ids,
                strength_status=st_status,
                strength_score=st_score,
                now=ts,
            )
            if not flags:
                continue
            summary = item.to_summary_dict(
                strength_status=st_status,
                strength_score=st_score,
                watchtower_flags=flags,
            )
            if item.type == "login" and item.urls:
                summary["change_password_url"] = lookup_change_password_url(item.urls[0])
            if "weak_password" in flags:
                weak.append(summary)
            if "reused_password" in flags:
                reused.append(summary)
            if "expired_api_key" in flags:
                expired.append(summary)
            elif "expiring_api_key" in flags:
                expiring.append(summary)
        unique_ids = {d["id"] for lst in (weak, reused, expiring, expired) for d in lst}
        return {
            "total_flagged": len(unique_ids),
            "weak_passwords": weak,
            "reused_passwords": reused,
            "expiring_api_keys": expiring,
            "expired_api_keys": expired,
        }
