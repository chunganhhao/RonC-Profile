"""Pydantic schemas for the Unified Secrets Vault REST API."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VaultSetupRequest(_StrictModel):
    master_password: str = Field(..., min_length=1, max_length=512)
    current_totp_password: str | None = Field(None, max_length=512)


class VaultUnlockRequest(_StrictModel):
    password: str = Field(..., min_length=1, max_length=512)


class VaultPasswordChangeRequest(_StrictModel):
    current_password: str = Field(..., min_length=1, max_length=512)
    new_password: str = Field(..., min_length=1, max_length=512)


class VaultResyncTotpRequest(_StrictModel):
    master_password: str = Field(..., min_length=1, max_length=512)
    old_totp_password: str = Field(..., min_length=1, max_length=512)


class VaultRecoveryKeyGenerateRequest(_StrictModel):
    current_password: str = Field(..., min_length=1, max_length=512)


class VaultRecoverRequest(_StrictModel):
    recovery_key: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=1, max_length=512)


class VaultResetRequest(_StrictModel):
    confirm_text: str = Field(..., min_length=1, max_length=32)


class VaultSettingsPatchRequest(_StrictModel):
    auto_lock_minutes: Literal[0, 5, 15, 30, 60]


class VaultCustomFieldSchema(_StrictModel):
    name: str = Field(..., max_length=120)
    value: str = Field("", max_length=16_384)
    concealed: bool = False


class VaultCredentialSchema(_StrictModel):
    label: str = Field("", max_length=120)
    env_var: str = Field("", max_length=120)
    value: str = Field("", max_length=32_768)
    concealed: bool = True


class VaultItemCreateRequest(_StrictModel):
    type: Literal["login", "api_key", "note"]
    title: str = Field(..., min_length=1, max_length=200)
    vault_id: str | None = Field(None, max_length=64)
    tags: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=50)
    favorite: bool = False
    archived: bool = False
    watchtower_ignored: bool = False
    notes: str = Field("", max_length=65_536)
    custom_fields: list[VaultCustomFieldSchema] = Field(default_factory=list, max_length=100)
    # login fields
    username: str = Field("", max_length=512)
    password: str = Field("", max_length=4096)
    urls: list[Annotated[str, Field(max_length=2048)]] = Field(default_factory=list, max_length=50)
    totp_entry_id: str | None = Field(None, max_length=64)
    # api_key fields
    provider: str = Field("", max_length=128)
    environment: Literal["prod", "staging", "dev", "personal"] = "dev"
    endpoint_url: str = Field("", max_length=2048)
    credentials: list[VaultCredentialSchema] = Field(default_factory=list, max_length=200)
    expires_at: float | None = Field(None, ge=0)
    # note field
    content: str = Field("", max_length=131_072)


class VaultItemUpdateRequest(_StrictModel):
    title: str | None = Field(None, min_length=1, max_length=200)
    vault_id: str | None = Field(None, max_length=64)
    tags: list[Annotated[str, Field(max_length=64)]] | None = Field(None, max_length=50)
    favorite: bool | None = None
    archived: bool | None = None
    watchtower_ignored: bool | None = None
    notes: str | None = Field(None, max_length=65_536)
    custom_fields: list[VaultCustomFieldSchema] | None = Field(None, max_length=100)
    username: str | None = Field(None, max_length=512)
    password: str | None = Field(None, max_length=4096)
    urls: list[Annotated[str, Field(max_length=2048)]] | None = Field(None, max_length=50)
    totp_entry_id: str | None = Field(None, max_length=64)
    provider: str | None = Field(None, max_length=128)
    environment: Literal["prod", "staging", "dev", "personal"] | None = None
    endpoint_url: str | None = Field(None, max_length=2048)
    credentials: list[VaultCredentialSchema] | None = Field(None, max_length=200)
    expires_at: float | None = Field(None, ge=0)
    content: str | None = Field(None, max_length=131_072)


class VaultFolderCreateRequest(_StrictModel):
    name: str = Field(..., min_length=1, max_length=64)
    icon: str = Field("shield", max_length=32)


class VaultFolderUpdateRequest(_StrictModel):
    name: str | None = Field(None, min_length=1, max_length=64)
    icon: str | None = Field(None, max_length=32)


class VaultGeneratePasswordRequest(_StrictModel):
    mode: Literal["random", "passphrase"] = "random"
    length: int = Field(20, ge=12, le=64)
    words: int = Field(4, ge=3, le=8)
    separator: str = Field("-", max_length=4)
    include_symbols: bool = True
    include_digits: bool = True
    include_upper: bool = True


class VaultImportRequest(_StrictModel):
    format: Literal["1password_csv", "chrome_csv", "bitwarden_json", "env"]
    text: str = Field(..., min_length=1, max_length=6_000_000)
    vault_id: str | None = Field(None, max_length=64)
    title: str = Field("Imported .env", max_length=200)
    environment: Literal["prod", "staging", "dev", "personal"] = "dev"
    provider: str = Field("", max_length=128)
    dry_run: bool = True
    skip_invalid: bool = False
    preview_token: str | None = Field(None, max_length=128)


class VaultBackupExportRequest(_StrictModel):
    passphrase: str = Field(..., min_length=8, max_length=512)
    include_totp: bool = True


class VaultBackupImportRequest(_StrictModel):
    backup: dict[str, Any] | str
    passphrase: str = Field(..., min_length=1, max_length=512)
    dry_run: bool = True
    conflict_policy: Literal["reject", "keep_both"] = "reject"
    preview_token: str | None = Field(None, max_length=128)
