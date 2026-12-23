"""Pydantic schemas for the 2FA Authenticator Vault REST API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from ...utils.totp import MAX_HOTP_COUNTER


class TotpEntryCreateRequest(BaseModel):
    secret: str = Field(..., min_length=1, max_length=2048)
    issuer: str = Field("", max_length=120)
    account: str = Field("", max_length=160)
    otp_type: Literal["totp", "hotp"] = "totp"
    algorithm: Literal["SHA1", "SHA256", "SHA512"] = "SHA1"
    digits: Literal[6, 8] = 6
    period: int = Field(30, ge=15, le=300)
    counter: int = Field(0, ge=0, le=MAX_HOTP_COUNTER)
    group: str = Field("", max_length=64)
    profile_name: str | None = Field(None, max_length=128)
    notes: str = Field("", max_length=1000)
    favorite: bool = False


class TotpEntryUpdateRequest(BaseModel):
    secret: str | None = Field(None, max_length=2048)
    issuer: str | None = Field(None, max_length=120)
    account: str | None = Field(None, max_length=160)
    otp_type: Literal["totp", "hotp"] | None = None
    algorithm: Literal["SHA1", "SHA256", "SHA512"] | None = None
    digits: Literal[6, 8] | None = None
    period: int | None = Field(None, ge=15, le=300)
    counter: int | None = Field(None, ge=0, le=MAX_HOTP_COUNTER)
    group: str | None = Field(None, max_length=64)
    profile_name: str | None = Field(None, max_length=128)
    notes: str | None = Field(None, max_length=1000)
    favorite: bool | None = None


class TotpImportTextRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=512_000)
    group: str = Field("", max_length=64)
    profile_name: str | None = Field(None, max_length=128)


class TotpDecodeQRRequest(BaseModel):
    image_base64: str = Field(..., min_length=4, max_length=15_000_000)
    auto_import: bool = False
    group: str = Field("", max_length=64)
    profile_name: str | None = Field(None, max_length=128)


class TotpUnlockRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=512)


class TotpPasswordUpdateRequest(BaseModel):
    current_password: str | None = Field(None, max_length=512)
    new_password: str | None = Field(None, max_length=512)
    remove: bool = False


class TotpBackupExportRequest(BaseModel):
    passphrase: str = Field(..., min_length=8, max_length=512)


class TotpBackupImportRequest(BaseModel):
    backup: dict[str, Any] | str
    passphrase: str = Field(..., min_length=1, max_length=512)


class TotpAutofillRequest(BaseModel):
    profile_name: str | None = Field(None, max_length=128)
    submit: bool = False
