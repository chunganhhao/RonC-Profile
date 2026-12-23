"""RFC 6238 TOTP & RFC 4226 HOTP generator, URI/migration/export parsers using Python stdlib."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import struct
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

OTP_ALGORITHMS = ("SHA1", "SHA256", "SHA512")
OTP_TYPES = ("totp", "hotp")
OTP_DIGITS = (6, 8)
MIN_PERIOD = 15
MAX_PERIOD = 300
MAX_HOTP_COUNTER = (1 << 64) - 1

_HASH_DIGESTS = {
    "SHA1": hashlib.sha1,
    "SHA256": hashlib.sha256,
    "SHA512": hashlib.sha512,
}


@dataclass(frozen=True)
class ParsedOTP:
    """Normalized OTP account parameters extracted from manual input, URIs, or exports."""

    secret: str
    issuer: str = ""
    account: str = ""
    otp_type: str = "totp"
    algorithm: str = "SHA1"
    digits: int = 6
    period: int = 30
    counter: int = 0


def normalize_base32_secret(raw: str | None) -> str:
    """Strip whitespace/hyphens/padding and validate a Base32 secret. Return '' if invalid."""
    if not raw or not isinstance(raw, str):
        return ""
    cleaned = re.sub(r"[\s\-]+", "", raw.strip()).upper().rstrip("=")
    if not cleaned or not re.fullmatch(r"[A-Z2-7]+", cleaned):
        return ""
    pad_len = (8 - len(cleaned) % 8) % 8
    try:
        decoded = base64.b32decode(cleaned + ("=" * pad_len), casefold=True)
    except Exception:
        return ""
    if not decoded:
        return ""
    return cleaned


def format_otp_code(code: str) -> str:
    """Format 6-digit ('123 456') or 8-digit ('1234 5678') OTP codes for readability."""
    s = str(code or "").strip()
    if len(s) == 6:
        return f"{s[:3]} {s[3:]}"
    if len(s) == 8:
        return f"{s[:4]} {s[4:]}"
    return s


def _hotp_value(key: bytes, counter: int, algorithm: str, digits: int) -> str:
    digest_fn = _HASH_DIGESTS[algorithm]
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, digest_fn).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(code_int % (10**digits)).zfill(digits)


def generate_otp(
    secret: str | None,
    *,
    otp_type: str = "totp",
    algorithm: str = "SHA1",
    digits: int = 6,
    period: int = 30,
    counter: int = 0,
    now: float | None = None,
) -> tuple[str, int | None] | None:
    """Generate an OTP code for TOTP (returns (code, remaining_s)) or HOTP (returns (code, None))."""
    cleaned = normalize_base32_secret(secret)
    if not cleaned:
        return None
    norm_type = str(otp_type or "totp").strip().lower()
    norm_algo = str(algorithm or "SHA1").strip().upper().replace("-", "")
    if norm_type not in OTP_TYPES or norm_algo not in OTP_ALGORITHMS:
        return None
    if isinstance(digits, bool) or digits not in OTP_DIGITS:
        return None
    pad_len = (8 - len(cleaned) % 8) % 8
    try:
        key = base64.b32decode(cleaned + ("=" * pad_len), casefold=True)
    except Exception:
        return None
    if norm_type == "hotp":
        if (
            isinstance(counter, bool)
            or not isinstance(counter, int)
            or not (0 <= counter <= MAX_HOTP_COUNTER)
        ):
            return None
        return _hotp_value(key, counter, norm_algo, digits), None
    if (
        isinstance(period, bool)
        or not isinstance(period, int)
        or not (MIN_PERIOD <= period <= MAX_PERIOD)
    ):
        return None
    ts = int(time.time() if now is None else now)
    step = ts // period
    remaining = period - (ts % period)
    return _hotp_value(key, step, norm_algo, digits), remaining


def _split_label(label: str, query_issuer: str) -> tuple[str, str]:
    decoded = urllib.parse.unquote(label).lstrip("/")
    q_issuer = (query_issuer or "").strip()
    label_issuer = ""
    account = decoded.strip()
    if ":" in decoded:
        prefix, rest = decoded.split(":", 1)
        label_issuer = prefix.strip()
        account = rest.strip()
    issuer = q_issuer or label_issuer
    if issuer and account.casefold().startswith(f"{issuer.casefold()}:"):
        account = account[len(issuer) + 1 :].strip()
    return issuer, account


def parse_otpauth_uri(uri: str | None) -> ParsedOTP | None:
    """Parse an otpauth://totp or otpauth://hotp URI into a validated ParsedOTP."""
    if not uri or not isinstance(uri, str):
        return None
    text = uri.strip()
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() != "otpauth":
        return None
    otp_type = parsed.netloc.lower()
    if otp_type not in OTP_TYPES:
        return None
    qs: dict[str, list[str]] = {}
    for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        qs.setdefault(k.lower(), []).append(v)
    secret_vals = qs.get("secret")
    if not secret_vals or len(secret_vals) != 1:
        return None
    secret = normalize_base32_secret(secret_vals[0])
    if not secret:
        return None

    algo_raw = (qs.get("algorithm") or ["SHA1"])[0].strip().upper().replace("-", "")
    if algo_raw not in OTP_ALGORITHMS:
        return None

    digits_raw = (qs.get("digits") or ["6"])[0].strip()
    try:
        digits = int(digits_raw)
    except ValueError:
        return None
    if digits not in OTP_DIGITS:
        return None

    period = 30
    counter = 0
    if otp_type == "totp":
        period_raw = (qs.get("period") or ["30"])[0].strip()
        try:
            period = int(period_raw)
        except ValueError:
            return None
        if not (MIN_PERIOD <= period <= MAX_PERIOD):
            return None
    else:
        counter_raw = (qs.get("counter") or ["0"])[0].strip()
        try:
            counter = int(counter_raw)
        except ValueError:
            return None
        if not (0 <= counter <= MAX_HOTP_COUNTER):
            return None

    q_issuer = (qs.get("issuer") or [""])[0]
    issuer, account = _split_label(parsed.path, q_issuer)
    return ParsedOTP(
        secret=secret,
        issuer=issuer,
        account=account,
        otp_type=otp_type,
        algorithm=algo_raw,
        digits=digits,
        period=period,
        counter=counter,
    )


def build_otpauth_uri(entry: ParsedOTP | Any) -> str:
    """Build a canonical otpauth:// URI from a ParsedOTP or TotpEntry-like object."""
    otp_type = str(getattr(entry, "otp_type", "totp") or "totp").strip().lower()
    if otp_type not in OTP_TYPES:
        otp_type = "totp"
    issuer = str(getattr(entry, "issuer", "") or "").strip()
    account = str(getattr(entry, "account", "") or "").strip()
    secret = normalize_base32_secret(getattr(entry, "secret", ""))
    algorithm = str(getattr(entry, "algorithm", "SHA1") or "SHA1").strip().upper()
    digits = int(getattr(entry, "digits", 6) or 6)
    period = int(getattr(entry, "period", 30) or 30)
    counter = int(getattr(entry, "counter", 0) or 0)

    label = f"{issuer}:{account}" if issuer and account else account or issuer or "Account"

    params: list[tuple[str, str]] = [("secret", secret)]
    if issuer:
        params.append(("issuer", issuer))
    if algorithm != "SHA1":
        params.append(("algorithm", algorithm))
    if digits != 6:
        params.append(("digits", str(digits)))
    if otp_type == "hotp":
        params.append(("counter", str(max(0, counter))))
    elif period != 30:
        params.append(("period", str(period)))

    encoded_label = urllib.parse.quote(label, safe=":@")
    query = urllib.parse.urlencode(params)
    return f"otpauth://{otp_type}/{encoded_label}?{query}"


# --- Minimal pure-Python protobuf decoder for Google Authenticator migration ---


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    n = len(buf)
    while True:
        if pos >= n or shift > 70:
            raise ValueError("Truncated or invalid protobuf varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7


def _iter_protobuf_fields(buf: bytes) -> list[tuple[int, int, int | bytes]]:
    pos = 0
    n = len(buf)
    fields: list[tuple[int, int, int | bytes]] = []
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            raise ValueError("Invalid protobuf field number")
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
            fields.append((field_num, wire_type, val))
        elif wire_type == 1:
            if pos + 8 > n:
                raise ValueError("Truncated 64-bit protobuf field")
            fields.append((field_num, wire_type, buf[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            if length < 0 or pos + length > n:
                raise ValueError("Truncated length-delimited protobuf field")
            fields.append((field_num, wire_type, buf[pos : pos + length]))
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                raise ValueError("Truncated 32-bit protobuf field")
            fields.append((field_num, wire_type, buf[pos : pos + 4]))
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type: {wire_type}")
    return fields


_GA_ALGO_MAP = {0: "SHA1", 1: "SHA1", 2: "SHA256", 3: "SHA512"}
_GA_DIGITS_MAP = {0: 6, 1: 6, 2: 8}
_GA_TYPE_MAP = {0: "totp", 1: "hotp", 2: "totp"}


def parse_google_migration_uri(uri: str | None) -> list[ParsedOTP]:
    """Decode a Google Authenticator otpauth-migration://offline?data=... URI."""
    if not uri or not isinstance(uri, str):
        raise ValueError("Empty Google Authenticator migration URI")
    text = uri.strip()
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() != "otpauth-migration":
        raise ValueError("URI scheme must be otpauth-migration://")
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    raw_data_list = qs.get("data")
    if not raw_data_list or not raw_data_list[0].strip():
        raise ValueError("Missing 'data' parameter in otpauth-migration URI")
    b64 = raw_data_list[0].strip().replace(" ", "+")
    pad = (4 - len(b64) % 4) % 4
    try:
        payload = base64.b64decode(b64 + ("=" * pad), validate=True)
    except Exception as exc:
        raise ValueError(f"Invalid base64 in migration URI: {exc}") from exc

    entries: list[ParsedOTP] = []
    for field_num, wire_type, value in _iter_protobuf_fields(payload):
        if field_num != 1 or wire_type != 2 or not isinstance(value, bytes):
            continue
        secret_bytes = b""
        raw_name = ""
        raw_issuer = ""
        algo_code = 0
        digits_code = 0
        type_code = 0
        counter = 0
        for sub_num, sub_wire, sub_val in _iter_protobuf_fields(value):
            if sub_num == 1 and sub_wire == 2 and isinstance(sub_val, bytes):
                secret_bytes = sub_val
            elif sub_num == 2 and sub_wire == 2 and isinstance(sub_val, bytes):
                raw_name = sub_val.decode("utf-8", errors="replace")
            elif sub_num == 3 and sub_wire == 2 and isinstance(sub_val, bytes):
                raw_issuer = sub_val.decode("utf-8", errors="replace")
            elif sub_num == 4 and sub_wire == 0 and isinstance(sub_val, int):
                algo_code = sub_val
            elif sub_num == 5 and sub_wire == 0 and isinstance(sub_val, int):
                digits_code = sub_val
            elif sub_num == 6 and sub_wire == 0 and isinstance(sub_val, int):
                type_code = sub_val
            elif sub_num == 7 and sub_wire == 0 and isinstance(sub_val, int):
                counter = sub_val

        if not secret_bytes:
            continue
        algorithm = _GA_ALGO_MAP.get(algo_code)
        digits = _GA_DIGITS_MAP.get(digits_code)
        otp_type = _GA_TYPE_MAP.get(type_code)
        if algorithm is None or digits is None or otp_type is None:
            continue
        if otp_type == "hotp" and not (0 <= counter <= MAX_HOTP_COUNTER):
            continue
        secret_b32 = base64.b32encode(secret_bytes).decode("ascii").rstrip("=")
        issuer, account = _split_label(raw_name, raw_issuer)
        entries.append(
            ParsedOTP(
                secret=secret_b32,
                issuer=issuer,
                account=account,
                otp_type=otp_type,
                algorithm=algorithm,
                digits=digits,
                period=30,
                counter=counter if otp_type == "hotp" else 0,
            )
        )
    if not entries:
        raise ValueError("No supported OTP entries found in Google migration URI")
    return entries


def _dict_to_parsed_otp(
    *,
    secret: object,
    issuer: object = "",
    account: object = "",
    otp_type: object = "totp",
    algorithm: object = "SHA1",
    digits: object = 6,
    period: object = 30,
    counter: object = 0,
) -> ParsedOTP | None:
    norm_secret = normalize_base32_secret(str(secret) if secret is not None else "")
    if not norm_secret:
        return None
    norm_type = str(otp_type or "totp").strip().lower()
    if norm_type not in OTP_TYPES:
        return None
    norm_algo = str(algorithm or "SHA1").strip().upper().replace("-", "")
    if norm_algo not in OTP_ALGORITHMS:
        return None
    if any(isinstance(v, bool) for v in (digits, period, counter)):
        return None
    try:
        norm_digits = int(digits if digits is not None else 6)
        norm_period = int(period if period is not None else 30)
        norm_counter = int(counter if counter is not None else 0)
    except (TypeError, ValueError):
        return None
    if norm_digits not in OTP_DIGITS:
        return None
    if norm_type == "totp" and not (MIN_PERIOD <= norm_period <= MAX_PERIOD):
        return None
    if norm_type == "hotp" and not (0 <= norm_counter <= MAX_HOTP_COUNTER):
        return None
    return ParsedOTP(
        secret=norm_secret,
        issuer=str(issuer or "").strip(),
        account=str(account or "").strip(),
        otp_type=norm_type,
        algorithm=norm_algo,
        digits=norm_digits,
        period=norm_period if norm_type == "totp" else 30,
        counter=norm_counter if norm_type == "hotp" else 0,
    )


def parse_external_2fa_json(text: str) -> list[ParsedOTP]:
    """Parse unencrypted Aegis JSON, 2FAS JSON, or plain RonC OTP JSON list/object."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid JSON: {exc}") from exc

    results: list[ParsedOTP] = []

    # 1. Aegis unencrypted vault export: {"db": {"entries": [...]}}
    if isinstance(data, dict) and isinstance(data.get("db"), dict):
        entries = data["db"].get("entries")
        if isinstance(entries, list):
            for item in entries:
                if not isinstance(item, dict):
                    continue
                info = item.get("info") if isinstance(item.get("info"), dict) else {}
                parsed = _dict_to_parsed_otp(
                    secret=info.get("secret"),
                    issuer=item.get("issuer") or "",
                    account=item.get("name") or "",
                    otp_type=item.get("type") or "totp",
                    algorithm=info.get("algo") or "SHA1",
                    digits=info.get("digits", 6),
                    period=info.get("period", 30),
                    counter=info.get("counter", 0),
                )
                if parsed:
                    results.append(parsed)
            return results

    # 2. 2FAS export: {"services": [...]}
    if isinstance(data, dict) and isinstance(data.get("services"), list):
        for item in data["services"]:
            if not isinstance(item, dict):
                continue
            otp = item.get("otp") if isinstance(item.get("otp"), dict) else {}
            parsed = _dict_to_parsed_otp(
                secret=item.get("secret") or otp.get("secret"),
                issuer=otp.get("issuer") or item.get("name") or "",
                account=otp.get("account") or otp.get("label") or item.get("name") or "",
                otp_type=otp.get("tokenType") or "totp",
                algorithm=otp.get("algorithm") or "SHA1",
                digits=otp.get("digits", 6),
                period=otp.get("period", 30),
                counter=otp.get("counter", 0),
            )
            if parsed:
                results.append(parsed)
        return results

    # 3. Plain RonC list or {"entries": [...]}
    raw_items: list[Any] | None = None
    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict) and isinstance(data.get("entries"), list):
        raw_items = data["entries"]
    if raw_items is not None:
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            parsed = _dict_to_parsed_otp(
                secret=item.get("secret"),
                issuer=item.get("issuer") or "",
                account=item.get("account") or item.get("name") or "",
                otp_type=item.get("otp_type") or item.get("type") or "totp",
                algorithm=item.get("algorithm") or item.get("algo") or "SHA1",
                digits=item.get("digits", 6),
                period=item.get("period", 30),
                counter=item.get("counter", 0),
            )
            if parsed:
                results.append(parsed)
        return results

    raise ValueError("Unrecognized 2FA JSON format (expected Aegis, 2FAS, or entries list)")


def parse_import_payload(text: str | None) -> tuple[list[ParsedOTP], list[str]]:
    """Parse JSON (Aegis/2FAS/RonC) or line-by-line otpauth://, migration URIs, and Base32 lines."""
    if not text or not isinstance(text, str):
        return [], ["Empty import payload"]
    stripped = text.strip()
    if not stripped:
        return [], ["Empty import payload"]
    if stripped[0] in ("{", "["):
        try:
            entries = parse_external_2fa_json(stripped)
            if not entries:
                return [], ["No valid OTP entries found in JSON"]
            return entries, []
        except ValueError as exc:
            return [], [str(exc)]

    entries = []
    errors: list[str] = []
    for idx, raw_line in enumerate(stripped.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        low = line.lower()
        if low.startswith("otpauth-migration://"):
            try:
                entries.extend(parse_google_migration_uri(line))
            except ValueError as exc:
                errors.append(f"Line {idx}: {exc}")
        elif low.startswith("otpauth://"):
            parsed = parse_otpauth_uri(line)
            if parsed:
                entries.append(parsed)
            else:
                errors.append(f"Line {idx}: Invalid otpauth:// URI")
        elif "|" in line:
            parts = [p.strip() for p in line.split("|")]
            parsed = None
            if len(parts) >= 3:
                secret = normalize_base32_secret(parts[2])
                if secret:
                    parsed = ParsedOTP(secret=secret, issuer=parts[0], account=parts[1])
            elif len(parts) == 2:
                secret = normalize_base32_secret(parts[1])
                if secret:
                    parsed = ParsedOTP(secret=secret, issuer=parts[0], account="")
            if parsed:
                entries.append(parsed)
            else:
                errors.append(f"Line {idx}: Invalid pipe-delimited OTP entry")
        else:
            secret = normalize_base32_secret(line)
            if secret and len(secret) >= 12:
                entries.append(ParsedOTP(secret=secret, issuer="Imported", account=f"Key #{idx}"))
            else:
                errors.append(f"Line {idx}: Unrecognized OTP entry")
    return entries, errors


def clean_totp_secret(raw: str | None) -> str:
    """Extract and normalize a Base32 secret from raw text or a standard SHA1/6-digit/30s otpauth://totp URI."""
    if not raw:
        return ""
    text = raw.strip()
    if "://" in text or text.lower().startswith("otpauth:"):
        parsed = urllib.parse.urlparse(text)
        if parsed.scheme.lower() != "otpauth" or parsed.netloc.lower() != "totp":
            return ""
        qs: dict[str, list[str]] = {}
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
            qs.setdefault(k.lower(), []).append(v)
        if "counter" in qs:
            return ""
        if "digits" in qs and qs["digits"] != ["6"]:
            return ""
        if "period" in qs and qs["period"] != ["30"]:
            return ""
        if "algorithm" in qs and [a.upper() for a in qs["algorithm"]] != ["SHA1"]:
            return ""
        secret_list = qs.get("secret")
        if not secret_list or len(secret_list) != 1 or not secret_list[0]:
            return ""
        text = secret_list[0]
    # Remove spaces, hyphens, and Base32 padding noise
    cleaned = re.sub(r"[\s\-]+", "", text).upper().rstrip("=")
    if not cleaned or not re.fullmatch(r"[A-Z2-7]+", cleaned):
        return ""
    pad_len = (8 - len(cleaned) % 8) % 8
    try:
        base64.b32decode(cleaned + ("=" * pad_len), casefold=True)
    except Exception:
        return ""
    return cleaned


def generate_totp(
    secret: str | None,
    period: int = 30,
    digits: int = 6,
    now: float | None = None,
) -> tuple[str, int] | None:
    """Return (6-digit OTP string, seconds remaining in window) or None if secret is invalid."""
    cleaned = clean_totp_secret(secret)
    if not cleaned:
        return None
    # Pad to multiple of 8 for base64.b32decode
    pad_len = (8 - len(cleaned) % 8) % 8
    try:
        key = base64.b32decode(cleaned + ("=" * pad_len), casefold=True)
    except Exception:
        return None

    ts = int(time.time() if now is None else now)
    counter = ts // period
    remaining = period - (ts % period)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    code = str(code_int % (10**digits)).zfill(digits)
    return code, remaining


def _split_space_account_tokens(line: str) -> list[str]:
    """Split a space/tab-delimited account line 'uid pass [2fa] [note...]' into logical slots."""
    if "\t" in line:
        tab_parts = [p.strip() for p in line.strip().split("\t") if p.strip()]
        if len(tab_parts) >= 2:
            return tab_parts
    tokens = line.strip().split()
    if len(tokens) <= 2:
        return tokens
    uid, password = tokens[0], tokens[1]
    rest = tokens[2:]
    first_cand = rest[0]
    if first_cand.lower().startswith("otpauth:") or len(clean_totp_secret(first_cand)) >= 16:
        note = " ".join(rest[1:]).strip()
        return [uid, password, first_cand, note] if note else [uid, password, first_cand]
    # Check 4-character Base32 groups (e.g. "JBSW Y3DP EHPK 3PXP")
    grp: list[str] = []
    for tok in rest:
        if re.fullmatch(r"[A-Za-z2-7]{4}", tok):
            grp.append(tok)
        else:
            break
    if len(grp) >= 4 and len(clean_totp_secret("".join(grp))) >= 16:
        secret_part = " ".join(grp)
        note = " ".join(rest[len(grp) :]).strip()
        return [uid, password, secret_part, note] if note else [uid, password, secret_part]
    return [uid, password, " ".join(rest)]


def parse_account_line(line: str) -> dict[str, str]:
    """Parse common MMO account format 'uid|password|2fa_secret|note' or space-separated 'uid password 2fa_secret note'."""
    stripped = line.strip()
    if "|" in stripped:
        parts = [p.strip() for p in stripped.split("|")]
    else:
        parts = _split_space_account_tokens(stripped)
    result = {
        "account_uid": "",
        "account_password": "",
        "two_fa_secret": "",
        "notes": "",
    }
    if len(parts) >= 1:
        result["account_uid"] = parts[0]
    if len(parts) >= 2:
        result["account_password"] = parts[1]
    if len(parts) >= 3:
        # Check if part[2] is a valid 2FA secret (otpauth:// or Base32 >= 16 chars
        # without multi-word prose sentences); otherwise treat part[2:] as notes.
        raw_p2 = parts[2].strip()
        tokens = raw_p2.split()
        is_otpauth = raw_p2.lower().startswith("otpauth:")
        looks_like_totp = is_otpauth or (
            len(clean_totp_secret(raw_p2)) >= 16
            and (len(tokens) == 1 or all(len(t) == 4 for t in tokens))
        )
        if is_otpauth:
            cleaned = clean_totp_secret(raw_p2)
            result["two_fa_secret"] = cleaned if cleaned else raw_p2
            if len(parts) >= 4:
                result["notes"] = " | ".join(parts[3:])
        elif looks_like_totp and clean_totp_secret(raw_p2):
            result["two_fa_secret"] = clean_totp_secret(raw_p2)
            if len(parts) >= 4:
                result["notes"] = " | ".join(parts[3:])
        else:
            result["notes"] = " | ".join(parts[2:])
    return result
