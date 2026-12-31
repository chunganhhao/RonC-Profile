from pydantic import BaseModel, Field, model_validator

from chrome_engine.release import host_os


class ProfileCreate(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def default_chrome_os(cls, data):
        if isinstance(data, dict) and "os_type" not in data and data.get("engine") == "chrome":
            return {**data, "os_type": host_os()}
        return data

    name: str
    proxy: str | None = None
    tunnel_id: str | None = None
    os_type: str = "windows"
    timezone: str | None = Field(
        None, description="IANA timezone, e.g. Asia/Ho_Chi_Minh. Unset = follow the IP"
    )
    locale: str | None = Field(
        None, description="language-REGION, e.g. vi-VN. Unset = follow the IP"
    )
    engine: str = Field(
        "camoufox",
        description="camoufox (Firefox) or chrome (Chromium, fingerprint-chromium). "
        "Fixed once the profile is created",
    )
    group: str | None = None
    tags: list[str] | None = Field(None, max_length=20)
    extension_ids: list[str] | None = None
    display_order: int | None = Field(None, ge=1, le=1_000_000, strict=True)
    account_uid: str | None = None
    account_password: str | None = None
    two_fa_secret: str | None = None
    recovery_email: str | None = None
    backup_codes: str | None = None
    notes: str | None = None
    start_url: str | None = None
    webrtc_mode: str = "proxy"
    canvas_mode: str = "auto"
    initial_fingerprint: dict | None = None


class ProfileUpdate(BaseModel):
    """All fields optional — only supplied fields are changed."""

    name: str | None = None
    proxy: str | None = None
    tunnel_id: str | None = None
    expected_tunnel_id: str | None = None
    os_type: str | None = None
    timezone: str | None = Field(None, description='"" switches back to automatic')
    locale: str | None = Field(None, description='"" switches back to automatic')
    engine: str | None = Field(None, description="Cannot be changed; only the current value")
    group: str | None = None
    tags: list[str] | None = Field(None, max_length=20)
    extension_ids: list[str] | None = None
    display_order: int | None = Field(None, ge=1, le=1_000_000, strict=True)
    account_uid: str | None = None
    account_password: str | None = None
    two_fa_secret: str | None = None
    recovery_email: str | None = None
    backup_codes: str | None = None
    notes: str | None = None
    start_url: str | None = None
    webrtc_mode: str | None = None
    canvas_mode: str | None = None
    initial_fingerprint: dict | None = None


class ProfileResponse(BaseModel):
    name: str
    proxy: str | None
    tunnel_id: str | None = None
    os_type: str
    timezone: str | None = None
    locale: str | None = None
    engine: str = "camoufox"
    core_version: str | None = None
    effective_core_version: str | None = None
    group: str | None = None
    tags: list[str] | None = Field(None, max_length=20)
    extension_ids: list[str] | None = None
    display_order: int | None = Field(None, ge=1, le=1_000_000, strict=True)
    account_uid: str | None = None
    recovery_email: str | None = None
    notes: str | None = None
    start_url: str | None = None
    webrtc_mode: str = "proxy"
    canvas_mode: str = "auto"
    has_password: bool = False
    has_2fa: bool = False
    has_backup_codes: bool = False
    last_launched_at: float | None = None
    last_stopped_at: float | None = None
    data_dir: str
    is_running: bool


class BackupCodesResponse(BaseModel):
    name: str
    has_backup_codes: bool = False
    backup_codes: str | None = None


class ProfilePasswordResponse(BaseModel):
    name: str
    has_password: bool = False
    account_password: str | None = None


class ProfileTotpCodeResponse(BaseModel):
    name: str
    has_2fa: bool = False
    code: str | None = None
    remaining: int | None = None


class ProfileTwoFaSecretResponse(BaseModel):
    name: str
    has_2fa: bool = False
    two_fa_secret: str | None = None


class ParseAccountRequest(BaseModel):
    text: str = ""


class ParseAccountResponse(BaseModel):
    account_uid: str = ""
    account_password: str = ""
    two_fa_secret: str = ""
    recovery_email: str = ""
    notes: str = ""


class ProfileListResponse(BaseModel):
    profiles: list[ProfileResponse]
    total: int


class DataDirResponse(BaseModel):
    name: str
    data_dir: str
    exists: bool


class ExportRequest(BaseModel):
    export_dir: str
    include_data: bool = True


class ExportResponse(BaseModel):
    success: bool
    zip_path: str | None = None
    error: str | None = None


class ImportRequest(BaseModel):
    zip_path: str
    overwrite: bool = False


class ImportResponse(BaseModel):
    success: bool
    profile_name: str | None = None
    error: str | None = None


class CookieImportRequest(BaseModel):
    """Cookies as JSON (Cookie-Editor / EditThisCookie / Playwright) or Netscape text."""

    content: str


class CookieImportResponse(BaseModel):
    success: bool
    imported: int = 0
    error: str | None = None


class FingerprintResponse(BaseModel):
    name: str
    exists: bool
    os: str | None = None
    platform: str | None = None
    screen: str | None = None
    hardware_concurrency: int | None = None
    seed: int | None = None
    gpu_vendor: str | None = None
    gpu_renderer: str | None = None
    user_agent: str | None = None
    window_inner: str | None = None
    color_depth: int | None = None
    dpr: float | None = None
    audio_sample_rate: int | None = None
    fonts_count: int | str | None = None
    trait_hash: str | None = None


class PanelProfileResponse(ProfileResponse):
    proxy_display: str
    fingerprint: FingerprintResponse | None
    pending_delete: bool = False
    pending_delete_error: str | None = None


class PanelProfileListResponse(BaseModel):
    profiles: list[PanelProfileResponse]
    total: int
    storage_offline: bool = False
    storage_error: str | None = None
