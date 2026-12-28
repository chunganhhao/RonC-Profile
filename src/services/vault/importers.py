"""Offline importers for 1Password CSV, Chrome CSV, Bitwarden JSON, and literal .env text."""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Any

from .crypto import VaultValidationError

_ENV_UNQUOTED_COMMENT_RE = re.compile(r"\s#")
_ENV_EOL_RE = re.compile(r"\r\n|[\r\n]")

MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_IMPORT_ROWS = 5_000
MAX_TITLE_LEN = 200
MAX_USERNAME_LEN = 512
MAX_PASSWORD_LEN = 4096
MAX_URL_LEN = 2048
MAX_URLS_PER_ITEM = 50
MAX_NOTES_LEN = 65_536
MAX_NOTE_CONTENT_LEN = 131_072
MAX_PROVIDER_LEN = 128
MAX_CUSTOM_FIELDS_PER_ITEM = 100
MAX_CUSTOM_FIELD_NAME_LEN = 120
MAX_CUSTOM_FIELD_VALUE_LEN = 16_384
MAX_CREDENTIALS_PER_ITEM = 200
MAX_CREDENTIAL_KEY_LEN = 120
MAX_CREDENTIAL_VALUE_LEN = 32_768
ALLOWED_IMPORT_FORMATS = ("1password_csv", "chrome_csv", "bitwarden_json", "env")


def _check_text_bounds(text: str) -> bytes:
    if not isinstance(text, str):
        raise VaultValidationError("invalid_import_text", "text")
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise VaultValidationError("invalid_unicode", "text") from exc
    if len(raw) > MAX_IMPORT_BYTES:
        raise VaultValidationError("import_too_large", "text")
    return raw


def _split_csv_rows(text: str) -> tuple[list[str], list[list[str]]]:
    text = text.removeprefix("\ufeff")
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    rows: list[list[str]] = []
    try:
        for row in reader:
            rows.append(row)
            if len(rows) > MAX_IMPORT_ROWS + 1:
                raise VaultValidationError("import_row_limit_exceeded", "text")
    except csv.Error as exc:
        raise VaultValidationError("invalid_csv", "text") from exc
    if not rows:
        return [], []
    header = [h.strip() for h in rows[0]]
    body = rows[1:]
    return header, body


def _validate_csv_header(
    header: list[str], *, aliases: dict[str, str], required: set[str]
) -> list[str]:
    """Validate duplicate normalized credential columns and required columns before row mapping."""
    known_canon = set(aliases.values())
    seen_canon: set[str] = set()
    canonical: list[str] = []
    for raw_h in header:
        key = raw_h.casefold()
        canon = aliases.get(key, key)
        if canon in known_canon:
            if canon in seen_canon:
                raise VaultValidationError("duplicate_csv_header", "text")
            seen_canon.add(canon)
        canonical.append(canon)
    if required - seen_canon:
        raise VaultValidationError("missing_required_csv_columns", "text")
    return canonical


def _row_dict(header: list[str], row: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for i, key in enumerate(header):
        k = key.casefold()
        if k not in out:
            out[k] = row[i] if i < len(row) else ""
    return out


_ONEPASSWORD_ALIASES = {
    "title": "title",
    "username": "username",
    "password": "password",
    "url": "url",
    "website": "url",
    "notes": "notes",
}
_ONEPASSWORD_REQUIRED = {"title", "url", "username", "password"}

_CHROME_ALIASES = {
    "name": "title",
    "title": "title",
    "url": "url",
    "username": "username",
    "password": "password",
    "note": "notes",
    "notes": "notes",
}
_CHROME_REQUIRED = {"title", "url", "username", "password"}

_OTP_CSV_HEADER_EXACT = frozenset(
    {
        "otpauth",
        "one time password",
        "onetimepassword",
        "totp",
        "otp",
        "otp secret",
        "totp secret",
        "2fa",
        "two factor",
        "two factor authentication",
    }
)
_OTP_CSV_HEADER_PREFIXES = ("otpauth ", "one time password ", "totp ")


def _is_otp_csv_header(raw_header: str) -> bool:
    norm = re.sub(r"[\s_-]+", " ", raw_header.strip().casefold())
    return norm in _OTP_CSV_HEADER_EXACT or norm.startswith(_OTP_CSV_HEADER_PREFIXES)


def _find_eol(text: str, pos: int) -> tuple[int, int]:
    """Return (eol_index, next_line_start) for LF, CRLF, or standalone CR in one forward scan."""
    m = _ENV_EOL_RE.search(text, pos)
    if m is None:
        n = len(text)
        return n, n
    return m.start(), m.end()


def parse_1password_csv(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    _check_text_bounds(text)
    header, rows = _split_csv_rows(text)
    if not header:
        return [], [{"row_index": 0, "code": "empty_csv"}], []
    canon_header = _validate_csv_header(
        header, aliases=_ONEPASSWORD_ALIASES, required=_ONEPASSWORD_REQUIRED
    )
    otp_cols = [i for i, h in enumerate(header) if _is_otp_csv_header(h)]
    items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        if not row:
            continue
        if len(row) != len(canon_header):
            errors.append({"row_index": idx, "code": "invalid_column_count"})
            continue
        if otp_cols and any(row[i].strip() for i in otp_cols):
            errors.append({"row_index": idx, "code": "unsupported_otp_field"})
            continue
        d = _row_dict(canon_header, row)
        orig_title = d.get("title") or ""
        orig_username = d.get("username") or ""
        password = d.get("password") or ""
        orig_url = d.get("url") or ""
        notes = d.get("notes") or ""
        if len(orig_title) > MAX_TITLE_LEN:
            errors.append({"row_index": idx, "code": "title_too_long"})
            continue
        if len(orig_username) > MAX_USERNAME_LEN:
            errors.append({"row_index": idx, "code": "username_too_long"})
            continue
        if len(password) > MAX_PASSWORD_LEN:
            errors.append({"row_index": idx, "code": "password_too_long"})
            continue
        if len(orig_url) > MAX_URL_LEN:
            errors.append({"row_index": idx, "code": "url_too_long"})
            continue
        if len(notes) > MAX_NOTES_LEN:
            errors.append({"row_index": idx, "code": "notes_too_long"})
            continue
        raw_title = orig_title.strip()
        raw_username = orig_username.strip()
        raw_url = orig_url.strip()
        title = raw_title if raw_title else raw_url[:MAX_TITLE_LEN]
        if not title:
            errors.append({"row_index": idx, "code": "missing_title"})
            continue
        items.append(
            {
                "type": "login",
                "title": title,
                "username": raw_username,
                "password": password,
                "urls": [raw_url] if raw_url else [],
                "notes": notes,
            }
        )
    return items, errors, []


def parse_chrome_csv(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    _check_text_bounds(text)
    header, rows = _split_csv_rows(text)
    if not header:
        return [], [{"row_index": 0, "code": "empty_csv"}], []
    canon_header = _validate_csv_header(header, aliases=_CHROME_ALIASES, required=_CHROME_REQUIRED)
    otp_cols = [i for i, h in enumerate(header) if _is_otp_csv_header(h)]
    items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        if not row:
            continue
        if len(row) != len(canon_header):
            errors.append({"row_index": idx, "code": "invalid_column_count"})
            continue
        if otp_cols and any(row[i].strip() for i in otp_cols):
            errors.append({"row_index": idx, "code": "unsupported_otp_field"})
            continue
        d = _row_dict(canon_header, row)
        orig_title = d.get("title") or ""
        orig_url = d.get("url") or ""
        orig_username = d.get("username") or ""
        password = d.get("password") or ""
        note = d.get("notes") or ""
        if len(orig_title) > MAX_TITLE_LEN:
            errors.append({"row_index": idx, "code": "title_too_long"})
            continue
        if len(orig_url) > MAX_URL_LEN:
            errors.append({"row_index": idx, "code": "url_too_long"})
            continue
        if len(orig_username) > MAX_USERNAME_LEN:
            errors.append({"row_index": idx, "code": "username_too_long"})
            continue
        if len(password) > MAX_PASSWORD_LEN:
            errors.append({"row_index": idx, "code": "password_too_long"})
            continue
        if len(note) > MAX_NOTES_LEN:
            errors.append({"row_index": idx, "code": "notes_too_long"})
            continue
        raw_title = orig_title.strip()
        raw_url = orig_url.strip()
        raw_username = orig_username.strip()
        title = raw_title if raw_title else raw_url[:MAX_TITLE_LEN]
        if not title:
            errors.append({"row_index": idx, "code": "missing_title"})
            continue
        items.append(
            {
                "type": "login",
                "title": title,
                "username": raw_username,
                "password": password,
                "urls": [raw_url] if raw_url else [],
                "notes": note,
            }
        )
    return items, errors, []


def _has_populated_value(val: Any) -> bool:
    if val is None or val == "" or val == [] or val == {}:
        return False
    if isinstance(val, dict):
        return any(_has_populated_value(v) for v in val.values())
    if isinstance(val, list):
        return any(_has_populated_value(v) for v in val)
    return True


def parse_bitwarden_json(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    raw_bytes = _check_text_bounds(text)
    if len(raw_bytes) > MAX_IMPORT_BYTES:
        raise VaultValidationError("import_too_large", "text")
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise VaultValidationError("invalid_json", "text") from exc
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise VaultValidationError("invalid_bitwarden_json", "text")
    raw_items = data["items"]
    if len(raw_items) > MAX_IMPORT_ROWS:
        raise VaultValidationError("import_row_limit_exceeded", "text")
    try:
        encoded_decoded = json.dumps(raw_items, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    except RecursionError as exc:
        raise VaultValidationError("invalid_bitwarden_json", "text") from exc
    if len(encoded_decoded) > MAX_IMPORT_BYTES:
        raise VaultValidationError("import_too_large", "text")

    items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_items, start=1):
        if not isinstance(entry, dict):
            errors.append({"row_index": idx, "code": "invalid_item"})
            continue
        raw_name = entry.get("name")
        if raw_name is not None and not isinstance(raw_name, str):
            errors.append({"row_index": idx, "code": "invalid_title"})
            continue
        orig_title = raw_name if isinstance(raw_name, str) else ""
        if len(orig_title) > MAX_TITLE_LEN:
            errors.append({"row_index": idx, "code": "title_too_long"})
            continue
        raw_title = orig_title.strip()
        if not raw_title:
            errors.append({"row_index": idx, "code": "missing_title"})
            continue
        bw_type = entry.get("type")
        if type(bw_type) is not int or bw_type not in (1, 2):
            errors.append({"row_index": idx, "code": "unsupported_bitwarden_type"})
            continue
        raw_fav = entry.get("favorite")
        if raw_fav is None:
            favorite = False
        elif isinstance(raw_fav, bool):
            favorite = raw_fav
        else:
            errors.append({"row_index": idx, "code": "invalid_favorite"})
            continue
        raw_notes = entry.get("notes")
        if raw_notes is not None and not isinstance(raw_notes, str):
            errors.append({"row_index": idx, "code": "invalid_notes"})
            continue
        notes = raw_notes if isinstance(raw_notes, str) else ""
        raw_fields = entry.get("fields")
        if raw_fields is None:
            raw_fields = []
        elif not isinstance(raw_fields, list):
            errors.append({"row_index": idx, "code": "invalid_fields"})
            continue
        if len(raw_fields) > MAX_CUSTOM_FIELDS_PER_ITEM:
            errors.append({"row_index": idx, "code": "custom_fields_limit_exceeded"})
            continue
        custom_fields: list[dict[str, Any]] = []
        field_error: str | None = None
        for f in raw_fields:
            if not isinstance(f, dict):
                field_error = "invalid_fields"
                break
            raw_fn = f.get("name")
            raw_fv = f.get("value")
            if (raw_fn is not None and not isinstance(raw_fn, str)) or (
                raw_fv is not None and not isinstance(raw_fv, str)
            ):
                field_error = "invalid_fields"
                break
            fname = raw_fn if isinstance(raw_fn, str) else ""
            fval = raw_fv if isinstance(raw_fv, str) else ""
            if len(fname) > MAX_CUSTOM_FIELD_NAME_LEN:
                field_error = "custom_field_name_too_long"
                break
            if len(fval) > MAX_CUSTOM_FIELD_VALUE_LEN:
                field_error = "custom_field_value_too_long"
                break
            raw_ft = f.get("type")
            if raw_ft is None:
                if f.get("linkedId") is not None:
                    field_error = "unsupported_linked_field"
                    break
                concealed = False
            elif type(raw_ft) is int and raw_ft in (0, 1, 2):
                if f.get("linkedId") is not None:
                    field_error = "unsupported_linked_field"
                    break
                concealed = raw_ft == 1
            elif type(raw_ft) is int and raw_ft == 3:
                field_error = "unsupported_linked_field"
                break
            else:
                field_error = "invalid_fields"
                break
            custom_fields.append(
                {
                    "name": fname,
                    "value": fval,
                    "concealed": concealed,
                }
            )
        if field_error:
            errors.append({"row_index": idx, "code": field_error})
            continue
        if bw_type == 1:
            if len(notes) > MAX_NOTES_LEN:
                errors.append({"row_index": idx, "code": "notes_too_long"})
                continue
            raw_login = entry.get("login")
            if raw_login is None:
                login: dict[str, Any] = {}
            elif isinstance(raw_login, dict):
                login = raw_login
            else:
                errors.append({"row_index": idx, "code": "invalid_login"})
                continue
            raw_totp = login.get("totp")
            if raw_totp is not None:
                if not isinstance(raw_totp, str):
                    errors.append({"row_index": idx, "code": "invalid_login"})
                    continue
                if raw_totp.strip():
                    errors.append({"row_index": idx, "code": "unsupported_otp_field"})
                    continue
            raw_u = login.get("username")
            if raw_u is None:
                orig_username = ""
            elif isinstance(raw_u, str):
                orig_username = raw_u
            else:
                errors.append({"row_index": idx, "code": "invalid_username"})
                continue
            if len(orig_username) > MAX_USERNAME_LEN:
                errors.append({"row_index": idx, "code": "username_too_long"})
                continue
            username = orig_username.strip()
            raw_p = login.get("password")
            if raw_p is None:
                pw = ""
            elif isinstance(raw_p, str):
                pw = raw_p
            else:
                errors.append({"row_index": idx, "code": "invalid_password"})
                continue
            if len(pw) > MAX_PASSWORD_LEN:
                errors.append({"row_index": idx, "code": "password_too_long"})
                continue
            raw_uris = login.get("uris")
            if raw_uris is None:
                raw_uris = []
            elif not isinstance(raw_uris, list):
                errors.append({"row_index": idx, "code": "invalid_uris"})
                continue
            uris: list[str] = []
            uri_error: str | None = None
            for u in raw_uris:
                if not isinstance(u, dict):
                    uri_error = "invalid_uris"
                    break
                raw_uval = u.get("uri")
                if raw_uval is None:
                    continue
                if not isinstance(raw_uval, str):
                    uri_error = "invalid_uris"
                    break
                if len(raw_uval) > MAX_URL_LEN:
                    uri_error = "url_too_long"
                    break
                if raw_uval.strip():
                    uris.append(raw_uval.strip())
            if uri_error:
                errors.append({"row_index": idx, "code": uri_error})
                continue
            if len(uris) > MAX_URLS_PER_ITEM:
                errors.append({"row_index": idx, "code": "urls_limit_exceeded"})
                continue
            items.append(
                {
                    "type": "login",
                    "title": raw_title,
                    "username": username,
                    "password": pw,
                    "urls": uris,
                    "notes": notes,
                    "custom_fields": custom_fields,
                    "favorite": favorite,
                }
            )
        else:
            raw_login = entry.get("login")
            if raw_login is not None:
                if not isinstance(raw_login, dict):
                    errors.append({"row_index": idx, "code": "invalid_login"})
                    continue
                if _has_populated_value(raw_login):
                    errors.append({"row_index": idx, "code": "invalid_login_for_note"})
                    continue
            if len(notes) > MAX_NOTE_CONTENT_LEN:
                errors.append({"row_index": idx, "code": "content_too_long"})
                continue
            items.append(
                {
                    "type": "note",
                    "title": raw_title,
                    "content": notes,
                    "custom_fields": custom_fields,
                    "favorite": favorite,
                }
            )
    return items, errors, []


def parse_env_text(
    text: str, *, title: str = "Imported .env", environment: str = "dev", provider: str = ""
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Literal .env parser: supports '...' and \"...\" with embedded newlines, NO $VAR expansion."""
    _check_text_bounds(text)
    text = text.removeprefix("\ufeff")
    if text:
        crlf = text.count("\r\n")
        line_breaks = text.count("\n") + text.count("\r") - crlf
        raw_rows = line_breaks if text[-1] in "\r\n" else line_breaks + 1
        if raw_rows > MAX_IMPORT_ROWS:
            raise VaultValidationError("import_row_limit_exceeded", "text")
    credentials: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_keys: set[str] = set()

    n = len(text)
    pos = 0
    row_idx = 0
    while pos < n:
        # Skip leading spaces/tabs and blank lines
        while pos < n and text[pos] in " \t\r\n":
            pos += 1
        if pos >= n:
            break
        if text[pos] == "#":
            _, pos = _find_eol(text, pos)
            continue
        row_idx += 1
        if row_idx > MAX_IMPORT_ROWS:
            raise VaultValidationError("import_row_limit_exceeded", "text")
        eol, next_pos = _find_eol(text, pos)
        if text.startswith("export ", pos):
            pos += 7
            while pos < eol and text[pos] in " \t":
                pos += 1
        eq = text.find("=", pos, eol)
        if eq == -1:
            errors.append({"row_index": row_idx, "code": "missing_equals"})
            pos = next_pos
            continue
        key = text[pos:eq].strip()
        if not key:
            errors.append({"row_index": row_idx, "code": "empty_key"})
            pos = next_pos
            continue
        start_after_eq = eq + 1
        pos = start_after_eq
        while pos < eol and text[pos] in " \t":
            pos += 1
        ws_after_eq = pos > start_after_eq
        if pos < eol and text[pos] in ("'", '"'):
            quote = text[pos]
            pos += 1
            buf: list[str] = []
            closed = False
            while pos < n:
                ch = text[pos]
                if quote == '"' and ch == "\\" and pos + 1 < n:
                    nxt = text[pos + 1]
                    if nxt == "n":
                        buf.append("\n")
                    elif nxt == "r":
                        buf.append("\r")
                    elif nxt == "t":
                        buf.append("\t")
                    elif nxt in ('"', "\\"):
                        buf.append(nxt)
                    else:
                        buf.append(ch + nxt)
                    pos += 2
                    continue
                if ch == quote:
                    closed = True
                    pos += 1
                    break
                buf.append(ch)
                pos += 1
            if not closed:
                errors.append({"row_index": row_idx, "code": "unterminated_quote"})
                break
            value = "".join(buf)
            # Only whitespace, inline '#' comment, or EOL may follow a closing quote (R4 #4).
            tail_eol, tail_next = _find_eol(text, pos)
            tail = text[pos:tail_eol]
            pos = tail_next
            tail_stripped = tail.lstrip(" \t")
            if tail_stripped and not tail_stripped.startswith("#"):
                errors.append({"row_index": row_idx, "code": "invalid_quoted_trailing_text"})
                continue
        else:
            raw_line = text[pos:eol]
            pos = next_pos
            if ws_after_eq and raw_line.startswith("#"):
                value = ""
            else:
                if "#" in raw_line:
                    m = _ENV_UNQUOTED_COMMENT_RE.search(raw_line)
                    if m is not None:
                        raw_line = raw_line[: m.start()]
                value = raw_line.strip()

        if len(key) > MAX_CREDENTIAL_KEY_LEN:
            errors.append({"row_index": row_idx, "code": "credential_name_too_long"})
            continue
        if len(value) > MAX_CREDENTIAL_VALUE_LEN:
            errors.append({"row_index": row_idx, "code": "credential_value_too_long"})
            continue
        if len(credentials) >= MAX_CREDENTIALS_PER_ITEM:
            errors.append({"row_index": row_idx, "code": "credentials_limit_exceeded"})
            continue
        if key in seen_keys:
            warnings.append(f"duplicate_env_key:{row_idx}")
        seen_keys.add(key)
        credentials.append(
            {
                "label": key,
                "env_var": key,
                "value": value,
                "concealed": True,
            }
        )

    if not credentials:
        return [], errors, warnings
    if len(credentials) > MAX_IMPORT_ROWS:
        raise VaultValidationError("import_row_limit_exceeded", "text")
    orig_title = title if title is not None else "Imported .env"
    if len(orig_title) > MAX_TITLE_LEN:
        raise VaultValidationError("title_too_long", "title")
    orig_provider = provider or ""
    if len(orig_provider) > MAX_PROVIDER_LEN:
        raise VaultValidationError("provider_too_long", "provider")
    if environment not in ("prod", "staging", "dev", "personal"):
        raise VaultValidationError("invalid_environment", "environment")
    item = {
        "type": "api_key",
        "title": orig_title.strip() or "Imported .env",
        "provider": orig_provider.strip(),
        "environment": environment,
        "credentials": credentials,
    }
    return [item], errors, warnings


def parse_import_source(
    fmt: str,
    text: str,
    *,
    title: str = "Imported .env",
    environment: str = "dev",
    provider: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Shared parser used by both dry_run preview and commit."""
    if fmt == "1password_csv":
        return parse_1password_csv(text)
    if fmt == "chrome_csv":
        return parse_chrome_csv(text)
    if fmt == "bitwarden_json":
        return parse_bitwarden_json(text)
    if fmt == "env":
        return parse_env_text(text, title=title, environment=environment, provider=provider)
    raise VaultValidationError("unsupported_import_format", "format")
