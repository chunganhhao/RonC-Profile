"""Fury 158 (macOS arm64) bundle verification, config serialization, and FD-5 launch wrapper."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import shlex
import shutil
import sqlite3
import stat
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import persona as personas
from .geo import ExitGeo
from .native_bundle import bundle_sha256
from .release import (
    CHROMIUM_RUNTIME_SYMLINKS,
    FURY_158_MACOS_BUNDLE_SHA256,
    FURY_158_VERSION,
    Release,
    host_platform,
    is_guest_launch,
    is_standard_subprofile_name,
    local_state_subprofiles,
    parse_chromium_switch,
    requested_subprofiles,
)

FURY_BUNDLES: frozenset[str] = frozenset({FURY_158_MACOS_BUNDLE_SHA256})
_FURY_EXEC_SUFFIX = ("Fury.app", "Contents", "MacOS", "Fury")
_VALID_WEBRTC_POLICIES = frozenset({"disable_non_proxied_udp", "default_public_interface_only"})
_HEADLESS_SCREEN = (1920, 1080)
DEFAULT_HEADED_WINDOW_SCALE = 0.60
_MIN_HEADED_WINDOW_SCALE = 0.45
_MIN_HEADED_WINDOW_WIDTH = 860
_MIN_HEADED_WINDOW_HEIGHT = 600


def headed_window_scale() -> float:
    """Return the linear window scale factor for visible browsers (0.60 -> ~36% screen area)."""
    raw = os.getenv("FOXPROFILE_WINDOW_SCALE", "").strip()
    if not raw:
        return DEFAULT_HEADED_WINDOW_SCALE
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_HEADED_WINDOW_SCALE
    if not math.isfinite(val):
        return DEFAULT_HEADED_WINDOW_SCALE
    return max(_MIN_HEADED_WINDOW_SCALE, min(1.0, val))


def headed_window_size(
    screen_w: int,
    screen_h: int,
    avail_h: int,
    *,
    seed: int = 0,
    scale: float | None = None,
) -> tuple[int, int]:
    """Compute compact desktop-safe window dimensions within screen/avail caps."""
    max_w = min(screen_w, max(800, screen_w - 4)) if screen_w >= 800 else max(1, screen_w)
    max_h = (
        min(avail_h, max(600, min(avail_h - 90, screen_h - 90)))
        if avail_h >= 600
        else max(1, avail_h)
    )
    eff_scale = (
        headed_window_scale()
        if scale is None
        else max(_MIN_HEADED_WINDOW_SCALE, min(1.0, scale))
    )
    if eff_scale >= 0.99:
        return (max_w, max_h)

    jitter_w = ((seed * 31) % 37) - 18
    jitter_h = (seed * 17) % 25
    min_w = min(_MIN_HEADED_WINDOW_WIDTH, max_w)
    min_h = min(_MIN_HEADED_WINDOW_HEIGHT, max_h)
    win_w = min(max_w, max(min_w, round(screen_w * eff_scale) + jitter_w))
    win_h = min(max_h, max(min_h, round(screen_h * eff_scale) + jitter_h))
    return (win_w, win_h)
# Chromium 158 macOS turns on KeychainKeyProviderUserDataDirProtection, wiping v10
# mock-keychain cookies under custom --user-data-dir; pre-fix Fury profiles hold v11 rows.
FURY_V10_KEYCHAIN_FEATURE = "KeychainKeyProviderUserDataDirProtection"

_MACOS_CORE_FONTS: tuple[str, ...] = (
    "Al Bayan",
    "American Typewriter",
    "Apple Chancery",
    "Apple Color Emoji",
    "AppleGothic",
    "Arial",
    "Arial Black",
    "Avenir",
    "Avenir Next",
    "Baskerville",
    "Big Caslon",
    "Chalkboard",
    "Chalkduster",
    "Cochin",
    "Comic Sans MS",
    "Copperplate",
    "Courier New",
    "Didot",
    "Futura",
    "Geneva",
    "Georgia",
    "Gill Sans",
    "Helvetica Neue",
    "Herculanum",
    "Hoefler Text",
    "Impact",
    "Lucida Grande",
    "Marker Felt",
    "Menlo",
    "Monaco",
    "Optima",
    "Papyrus",
    "Phosphate",
    "Rockwell",
    "Skia",
    "Snell Roundhand",
    "Tahoma",
    "Times New Roman",
    "Trebuchet MS",
    "Verdana",
    "Webdings",
    "Wingdings",
    "Zapfino",
)

_HIDDEN_NON_MACOS_FONTS: tuple[str, ...] = (
    "Bahnschrift",
    "Batang",
    "Calibri",
    "Cambria",
    "Candara",
    "Cascadia Code",
    "Cascadia Mono",
    "Consolas",
    "Constantia",
    "Corbel",
    "Dotum",
    "Ebrima",
    "FangSong",
    "Franklin Gothic Medium",
    "Gabriola",
    "Gadugi",
    "Gulim",
    "Gungsuh",
    "HoloLens MDL2 Assets",
    "Ink Free",
    "Inter",
    "Javanese Text",
    "KaiTi",
    "Leelawadee",
    "Leelawadee UI",
    "Lucida Console",
    "Lucida Sans Unicode",
    "MS Gothic",
    "MS PGothic",
    "MS Sans Serif",
    "MS Serif",
    "MS UI Gothic",
    "MV Boli",
    "Malgun Gothic",
    "Marlett",
    "Meiryo",
    "Meiryo UI",
    "Microsoft Himalaya",
    "Microsoft JhengHei",
    "Microsoft New Tai Lue",
    "Microsoft PhagsPa",
    "Microsoft Tai Le",
    "Microsoft YaHei",
    "Microsoft Yi Baiti",
    "Mongolian Baiti",
    "Myanmar Text",
    "NSimSun",
    "Nirmala UI",
    "Open Sans",
    "Palatino Linotype",
    "Roboto",
    "SF Pro",
    "Segoe Fluent Icons",
    "Segoe MDL2 Assets",
    "Segoe Print",
    "Segoe Script",
    "Segoe UI",
    "Segoe UI Emoji",
    "Segoe UI Historic",
    "Segoe UI Symbol",
    "Segoe UI Variable",
    "SimHei",
    "SimSun",
    "Sitka",
    "Sylfaen",
    "Yu Gothic",
    "Yu Mincho",
)

_WEBGL_BASE_PARAMS: dict[str, Any] = {
    "ALIASED_LINE_WIDTH_RANGE": "1,1",
    "ALIASED_POINT_SIZE_RANGE": "1,511",
    "ALPHA_BITS": 8,
    "BLUE_BITS": 8,
    "DEPTH_BITS": 24,
    "GREEN_BITS": 8,
    "MAX_COMBINED_TEXTURE_IMAGE_UNITS": 32,
    "MAX_CUBE_MAP_TEXTURE_SIZE": 16384,
    "MAX_FRAGMENT_UNIFORM_VECTORS": 1024,
    "MAX_RENDERBUFFER_SIZE": 16384,
    "MAX_TEXTURE_IMAGE_UNITS": 16,
    "MAX_TEXTURE_SIZE": 16384,
    "MAX_VARYING_VECTORS": 30,
    "MAX_VERTEX_ATTRIBS": 16,
    "MAX_VERTEX_TEXTURE_IMAGE_UNITS": 16,
    "MAX_VERTEX_UNIFORM_VECTORS": 1024,
    "MAX_VIEWPORT_DIMS": "16384,16384",
    "RED_BITS": 8,
    "SAMPLES": 4,
    "SAMPLE_BUFFERS": 1,
    "STENCIL_BITS": 0,
    "SUBPIXEL_BITS": 4,
    "VENDOR": "WebKit",
    "RENDERER": "WebKit WebGL",
    "UNMASKED_VENDOR_WEBGL": "Google Inc. (Apple)",
}

_WEBGL1_EXTENSIONS: tuple[str, ...] = (
    "ANGLE_instanced_arrays",
    "EXT_blend_minmax",
    "EXT_clip_control",
    "EXT_color_buffer_half_float",
    "EXT_depth_clamp",
    "EXT_disjoint_timer_query",
    "EXT_float_blend",
    "EXT_frag_depth",
    "EXT_polygon_offset_clamp",
    "EXT_sRGB",
    "EXT_shader_texture_lod",
    "EXT_texture_compression_bptc",
    "EXT_texture_compression_rgtc",
    "EXT_texture_filter_anisotropic",
    "EXT_texture_mirror_clamp_to_edge",
    "KHR_parallel_shader_compile",
    "OES_element_index_uint",
    "OES_fbo_render_mipmap",
    "OES_standard_derivatives",
    "OES_texture_float",
    "OES_texture_float_linear",
    "OES_texture_half_float",
    "OES_texture_half_float_linear",
    "OES_vertex_array_object",
    "WEBGL_blend_func_extended",
    "WEBGL_color_buffer_float",
    "WEBGL_compressed_texture_astc",
    "WEBGL_compressed_texture_etc",
    "WEBGL_compressed_texture_etc1",
    "WEBGL_compressed_texture_pvrtc",
    "WEBGL_compressed_texture_s3tc",
    "WEBGL_compressed_texture_s3tc_srgb",
    "WEBGL_debug_renderer_info",
    "WEBGL_debug_shaders",
    "WEBGL_depth_texture",
    "WEBGL_draw_buffers",
    "WEBGL_lose_context",
    "WEBGL_multi_draw",
    "WEBGL_polygon_mode",
)

_WEBGL2_EXTENSIONS: tuple[str, ...] = (
    "EXT_clip_control",
    "EXT_color_buffer_float",
    "EXT_color_buffer_half_float",
    "EXT_conservative_depth",
    "EXT_depth_clamp",
    "EXT_disjoint_timer_query_webgl2",
    "EXT_float_blend",
    "EXT_polygon_offset_clamp",
    "EXT_render_snorm",
    "EXT_texture_compression_bptc",
    "EXT_texture_compression_rgtc",
    "EXT_texture_filter_anisotropic",
    "EXT_texture_mirror_clamp_to_edge",
    "EXT_texture_norm16",
    "KHR_parallel_shader_compile",
    "NV_shader_noperspective_interpolation",
    "OES_draw_buffers_indexed",
    "OES_sample_variables",
    "OES_shader_multisample_interpolation",
    "OES_texture_float_linear",
    "WEBGL_blend_func_extended",
    "WEBGL_clip_cull_distance",
    "WEBGL_compressed_texture_astc",
    "WEBGL_compressed_texture_etc",
    "WEBGL_compressed_texture_etc1",
    "WEBGL_compressed_texture_pvrtc",
    "WEBGL_compressed_texture_s3tc",
    "WEBGL_compressed_texture_s3tc_srgb",
    "WEBGL_debug_renderer_info",
    "WEBGL_debug_shaders",
    "WEBGL_lose_context",
    "WEBGL_multi_draw",
    "WEBGL_polygon_mode",
    "WEBGL_provoking_vertex",
    "WEBGL_render_shared_exponent",
    "WEBGL_stencil_texturing",
)

_WEBGPU_PROFILE: dict[str, Any] = {
    "vendor": "apple",
    "architecture": "metal-3",
    "device": "",
    "description": "",
    "limits": {
        "maxBindGroups": 4.0,
        "maxBindGroupsPlusVertexBuffers": 24.0,
        "maxBindingsPerBindGroup": 1000.0,
        "maxBufferSize": 4294967292.0,
        "maxColorAttachmentBytesPerSample": 128.0,
        "maxColorAttachments": 8.0,
        "maxComputeInvocationsPerWorkgroup": 1024.0,
        "maxComputeWorkgroupSizeX": 1024.0,
        "maxComputeWorkgroupSizeY": 1024.0,
        "maxComputeWorkgroupSizeZ": 64.0,
        "maxComputeWorkgroupStorageSize": 32768.0,
        "maxComputeWorkgroupsPerDimension": 65535.0,
        "maxDynamicStorageBuffersPerPipelineLayout": 8.0,
        "maxDynamicUniformBuffersPerPipelineLayout": 10.0,
        "maxImmediateSize": 64.0,
        "maxInterStageShaderVariables": 28.0,
        "maxSampledTexturesPerShaderStage": 48.0,
        "maxSamplersPerShaderStage": 16.0,
        "maxStorageBufferBindingSize": 4294967292.0,
        "maxStorageBuffersInFragmentStage": 10.0,
        "maxStorageBuffersInVertexStage": 10.0,
        "maxStorageBuffersPerShaderStage": 10.0,
        "maxStorageTexturesInFragmentStage": 8.0,
        "maxStorageTexturesInVertexStage": 8.0,
        "maxStorageTexturesPerShaderStage": 8.0,
        "maxTextureArrayLayers": 2048.0,
        "maxTextureDimension1D": 16384.0,
        "maxTextureDimension2D": 16384.0,
        "maxTextureDimension3D": 2048.0,
        "maxUniformBufferBindingSize": 65536.0,
        "maxUniformBuffersPerShaderStage": 12.0,
        "maxVertexAttributes": 30.0,
        "maxVertexBufferArrayStride": 2048.0,
        "maxVertexBuffers": 8.0,
        "minStorageBufferOffsetAlignment": 256.0,
        "minUniformBufferOffsetAlignment": 256.0,
    },
    "features": [
        "bgra8unorm-storage",
        "clip-distances",
        "core-features-and-limits",
        "depth-clip-control",
        "depth32float-stencil8",
        "dual-source-blending",
        "float32-blendable",
        "float32-filterable",
        "indirect-first-instance",
        "primitive-index",
        "rg11b10ufloat-renderable",
        "shader-f16",
        "subgroups",
        "texture-component-swizzle",
        "texture-compression-astc",
        "texture-compression-astc-sliced-3d",
        "texture-compression-bc",
        "texture-compression-bc-sliced-3d",
        "texture-compression-etc2",
        "texture-formats-tier1",
        "texture-formats-tier2",
        "timestamp-query",
    ],
}

_GREASE_CHARS = (" ", "(", ":", "-", ".", "/", ")", ";", "=", "?", "_")
_GREASE_VERSIONS = ("8", "99", "24")
_GREASE_ORDERS = (
    (0, 1, 2),
    (0, 2, 1),
    (1, 0, 2),
    (1, 2, 0),
    (2, 0, 1),
    (2, 1, 0),
)


def is_fury_executable_path(executable: Path) -> bool:
    """True when `executable` points to or resolves inside a `Fury.app` bundle."""
    if executable.parts[-4:] == _FURY_EXEC_SUFFIX:
        return True
    try:
        return executable.resolve().parts[-4:] == _FURY_EXEC_SUFFIX
    except OSError:
        return False


def verify_fury_bundle(
    executable: Path, *, cache: dict[Path, str | None] | None = None
) -> str | None:
    """Verify pinned `bundle_sha256` for `Fury.app` executables; fail closed on mismatch."""
    if not is_fury_executable_path(executable):
        return None
    resolved = executable.resolve()
    if resolved.parts[-4:] != _FURY_EXEC_SUFFIX or len(resolved.parents) <= 2:
        raise ValueError(f"Unexpected Fury executable layout: {executable}")
    if cache is not None and resolved in cache:
        digest = cache[resolved]
    else:
        digest = bundle_sha256(resolved.parents[2])
        if cache is not None:
            cache[resolved] = digest
    if digest not in FURY_BUNDLES:
        raise ValueError(f"Unverified Fury.app bundle digest ({digest}); refusing launch")
    return digest


def verify_release_executable(
    release: Release,
    executable: Path,
    *,
    expected_root: Path | None = None,
    host: str | None = None,
    cache: dict[Path, str | None] | None = None,
) -> str | None:
    """Verify `executable` satisfies canonical path + pinned bundle digest for `release`."""
    if not any(a.bundle_sha256 is not None for a in release.assets.values()):
        if is_fury_executable_path(executable):
            raise ValueError(
                f"Fury executable does not match non-Fury release {release.version}: {executable}"
            )
        return None
    asset = release.asset_for(host or host_platform())
    if asset.bundle_sha256 is None:
        if is_fury_executable_path(executable):
            raise ValueError(
                f"Fury executable does not match non-Fury release {release.version}: {executable}"
            )
        return None
    expected_parts = Path(asset.executable).parts
    resolved = executable.resolve()
    if (
        len(expected_parts) < 4
        or len(resolved.parts) < len(expected_parts)
        or resolved.parts[-len(expected_parts) :] != expected_parts
    ):
        raise ValueError(
            f"Executable for release {release.version} does not match {asset.executable}: {executable}"
        )
    if expected_root is not None:
        canonical = (expected_root / asset.executable).resolve()
        if resolved != canonical:
            raise ValueError(
                f"Executable for release {release.version} escaped canonical path {canonical}: {resolved}"
            )
    if not resolved.is_file() or len(resolved.parents) <= 2:
        raise ValueError(f"Missing verified executable for release {release.version}: {executable}")
    if cache is not None and resolved in cache:
        digest = cache[resolved]
    else:
        digest = bundle_sha256(resolved.parents[2])
        if cache is not None:
            cache[resolved] = digest
    if digest != asset.bundle_sha256 or digest not in FURY_BUNDLES:
        raise ValueError(
            f"Bundle digest mismatch for release {release.version} ({digest}); refusing launch"
        )
    return digest


def is_verified_fury_bundle(
    executable: Path, *, cache: dict[Path, str | None] | None = None
) -> bool:
    """Boolean wrapper around `verify_fury_bundle` for native capability queries."""
    try:
        return verify_fury_bundle(executable, cache=cache) is not None
    except (OSError, ValueError, RuntimeError):
        return False


def _sub_seed(seed: int, label: str) -> int:
    digest = hashlib.sha256(f"{seed}:{label}".encode()).digest()[:4]
    return (int.from_bytes(digest, "little") & 0x7FFFFFFF) or 1


def _brand_list(major: int, version: str, full: bool, *, brand: str = "Chrome") -> list[str]:
    grease_brand = f"Not{_GREASE_CHARS[major % 11]}A{_GREASE_CHARS[(major + 1) % 11]}Brand"
    grease_ver = _GREASE_VERSIONS[major % 3] + (".0.0.0" if full else "")
    primary_brand = "Microsoft Edge" if brand == "Edge" else "Google Chrome"
    entries = (f"{grease_brand}/{grease_ver}", f"Chromium/{version}", f"{primary_brand}/{version}")
    out = ["", "", ""]
    for src_idx, dst_idx in enumerate(_GREASE_ORDERS[major % 6]):
        out[dst_idx] = entries[src_idx]
    return out


def _requested_subprofiles(extra_args: tuple[str, ...] | list[str]) -> set[str]:
    return set(requested_subprofiles(extra_args))


def _copy_nofollow_regular(src: Path, dst: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(src, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Unexpected non-regular Cookies database file: {src}")
        with os.fdopen(fd, "rb") as in_f:
            fd = -1
            with dst.open("wb") as out_f:
                shutil.copyfileobj(in_f, out_f)
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


def _inspect_cookies_db_prefixes(db: Path) -> set[bytes]:
    sidecars = tuple(db.with_name(db.name + suffix) for suffix in ("-wal", "-shm", "-journal"))
    for sidecar in sidecars:
        if sidecar.is_symlink():
            raise ValueError(f"Refusing symlinked Cookies sidecar: {sidecar}")
        if sidecar.exists() and not sidecar.is_file():
            raise ValueError(f"Unexpected non-regular Cookies sidecar: {sidecar}")

    wal, _shm, journal = sidecars
    if not db.exists():
        if wal.exists() or journal.exists():
            raise ValueError(
                f"Orphan SQLite Cookies sidecar without database ({db}); refusing launch"
            )
        return set()
    if not db.is_file():
        raise ValueError(f"Unexpected non-regular Cookies database: {db}")

    try:
        db_size = db.stat().st_size
        wal_size = wal.stat().st_size if wal.exists() else 0
    except OSError as exc:
        raise ValueError(
            f"Cannot inspect Chromium cookie key mode ({db}): {exc}; refusing launch to protect cookies"
        ) from exc
    if db_size == 0 and wal_size == 0:
        return set()

    prefixes: set[bytes] = set()
    with tempfile.TemporaryDirectory(prefix="ronc-cookie-inspect-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        tmp_db = tmp_path / db.name
        try:
            _copy_nofollow_regular(db, tmp_db)
            for sidecar in sidecars:
                if sidecar.exists():
                    _copy_nofollow_regular(sidecar, tmp_path / sidecar.name)
            con = sqlite3.connect(str(tmp_db))
            try:
                has_table = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cookies'"
                ).fetchone()
                if not has_table:
                    raise ValueError(
                        f"Cookies database missing 'cookies' table ({db}); refusing launch to protect cookies"
                    )
                rows = con.execute(
                    "SELECT DISTINCT typeof(encrypted_value), "
                    "CASE WHEN typeof(encrypted_value) = 'blob' AND length(encrypted_value) >= 3 "
                    "THEN substr(encrypted_value, 1, 3) ELSE NULL END "
                    "FROM cookies "
                    "WHERE encrypted_value IS NOT NULL AND length(encrypted_value) > 0"
                ).fetchall()
            finally:
                con.close()
        except ValueError:
            raise
        except (sqlite3.Error, OSError) as exc:
            raise ValueError(
                f"Cannot inspect Chromium cookie key mode ({db}): {exc}; refusing launch to protect cookies"
            ) from exc

    for val_type, prefix in rows:
        if val_type != "blob" or not isinstance(prefix, (bytes, bytearray)):
            raise ValueError(
                f"Malformed Chromium encrypted_value in {db} (type={val_type!r}); "
                "refusing launch to protect cookies"
            )
        prefixes.add(bytes(prefix))
    return prefixes


def detect_cookie_key_mode(
    profile_dir: Path, *, extra_args: tuple[str, ...] | list[str] = ()
) -> str:
    """Inspect all reachable Cookies DBs read-only and return `'v10'` or `'v11'`; fail closed on ambiguity."""
    requested = _requested_subprofiles(extra_args)
    if profile_dir.is_symlink():
        raise ValueError(f"Refusing symlinked profile directory: {profile_dir}")
    if not profile_dir.exists():
        return "v10"
    if not profile_dir.is_dir():
        raise ValueError(f"Unexpected non-directory profile path: {profile_dir}")

    candidates = {"Default"} | local_state_subprofiles(profile_dir) | requested
    try:
        entries = sorted(profile_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        raise ValueError(f"Cannot inspect profile directory ({profile_dir}): {exc}") from exc
    for entry in entries:
        if entry.name in candidates or is_standard_subprofile_name(entry.name):
            if entry.is_symlink():
                raise ValueError(f"Refusing symlinked Cookies directory: {entry}")
            if entry.is_dir():
                candidates.add(entry.name)
        elif entry.is_symlink():
            if entry.name in CHROMIUM_RUNTIME_SYMLINKS:
                continue
            raise ValueError(
                f"Refusing unsupported symlinked profile entry (symbolic links are not allowed): {entry}"
            )
        elif entry.is_dir() and any(
            (entry / marker).is_symlink() or (entry / marker).exists()
            for marker in ("Cookies", "Network")
        ):
            candidates.add(entry.name)

    seen: set[bytes] = set()
    for sub_name in sorted(candidates):
        sub_dir = profile_dir / sub_name
        if sub_dir.is_symlink():
            raise ValueError(f"Refusing symlinked Cookies directory: {sub_dir}")
        if not sub_dir.exists():
            continue
        if not sub_dir.is_dir():
            raise ValueError(f"Unexpected non-directory profile subprofile: {sub_dir}")
        net_dir = sub_dir / "Network"
        if net_dir.is_symlink():
            raise ValueError(f"Refusing symlinked Cookies directory: {net_dir}")
        for db in (sub_dir / "Cookies", net_dir / "Cookies"):
            if db.is_symlink():
                raise ValueError(f"Refusing symlinked Cookies database: {db}")
            seen.update(_inspect_cookies_db_prefixes(db))

    unknown = seen - {b"v10", b"v11"}
    if unknown:
        raise ValueError(
            f"Unsupported Chromium cookie encryption prefix {sorted(unknown)!r}; refusing launch"
        )
    if b"v10" in seen and b"v11" in seen:
        raise ValueError(
            "Profile Cookies database mixes v10 and v11 encrypted rows; "
            "refusing launch to prevent cookie deletion"
        )
    return "v11" if b"v11" in seen else "v10"


def _fury_display_profile(
    persona: personas.Persona,
) -> tuple[personas.AppleSiliconSlot, int, int, int, int, int, float]:
    aligned_seed = personas.align_seed_for_device_memory(persona.seed)
    slot = personas.apple_silicon_slot_for_seed(aligned_seed)
    fallback_display = slot.displays[0]
    width = persona.screen_width or fallback_display.width
    height = persona.screen_height or fallback_display.height
    avail_top = persona.avail_top if persona.avail_top is not None else fallback_display.avail_top
    avail_height = (
        persona.avail_height
        if persona.avail_height is not None
        else max(240, height - avail_top - 64)
    )
    color_depth = persona.color_depth or fallback_display.color_depth
    dpr = (
        persona.device_scale_factor
        if persona.device_scale_factor is not None
        else fallback_display.dpr
    )
    return slot, width, height, avail_top, avail_height, color_depth, dpr


def build_fury_config(
    persona: personas.Persona,
    *,
    webrtc_policy: str,
    geo: ExitGeo | None = None,
    chrome_version: str = FURY_158_VERSION,
) -> dict[str, Any]:
    """Serialize a RonCProfile `Persona` into Fury `schema_version: 1` JSON."""
    if persona.platform != "macos":
        raise ValueError("Fury 158 adapter supports macos personas only")
    if webrtc_policy not in _VALID_WEBRTC_POLICIES:
        raise ValueError(f"Unsupported Fury WebRTC policy: {webrtc_policy!r}")

    aligned_seed = personas.align_seed_for_device_memory(persona.seed)
    slot, width, height, avail_top, avail_height, color_depth, dpr = _fury_display_profile(persona)

    chrome_major = int(chrome_version.split(".", 1)[0])
    ua = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome_major}.0.0.0 Safari/537.36"
    )
    if persona.brand == "Edge":
        ua += f" Edg/{chrome_major}.0.0.0"

    languages = (
        personas.accept_languages(persona.locale).split(",") if persona.locale else ["en-US", "en"]
    )
    webgl_params = dict(_WEBGL_BASE_PARAMS)
    webgl_params["UNMASKED_RENDERER_WEBGL"] = (
        f"ANGLE (Apple, ANGLE Metal Renderer: {slot.chip}, Unspecified Version)"
    )

    cfg: dict[str, Any] = {
        "schema_version": 1,
        "navigator": {
            "userAgent": ua,
            "platform": "MacIntel",
            "languages": languages,
            "hardwareConcurrency": persona.hardware_concurrency,
            # W3C ApproximatedDeviceMemory caps deviceMemory at 8; avoids tampering heuristics.
            "deviceMemory": 8,
            "maxTouchPoints": 0,
        },
        "clientHints": {
            "brands": _brand_list(chrome_major, str(chrome_major), False, brand=persona.brand),
            "fullVersionList": _brand_list(chrome_major, chrome_version, True, brand=persona.brand),
            "platform": "macOS",
            "platformVersion": persona.platform_version,
            "architecture": "arm",
            "bitness": "64",
            "model": "",
            "mobile": False,
            "wow64": False,
            "fullVersion": chrome_version,
            "formFactors": ["Desktop"],
        },
        "screen": {
            "width": width,
            "height": height,
            "availWidth": width,
            "availHeight": avail_height,
            "availLeft": 0,
            "availTop": avail_top,
            "colorDepth": color_depth,
            "devicePixelRatio": dpr,
            "chromeHeightDelta": 87,
            "chromeWidthDelta": 0,
            "scrollbarWidth": 0,
        },
        "gpu": {
            "webglParams": webgl_params,
            "webglExtensions": list(_WEBGL1_EXTENSIONS),
            "webgl1Extensions": list(_WEBGL1_EXTENSIONS),
            "webgl2Extensions": list(_WEBGL2_EXTENSIONS),
            "webgpu": {
                **_WEBGPU_PROFILE,
                "limits": dict(_WEBGPU_PROFILE["limits"]),
                "features": list(_WEBGPU_PROFILE["features"]),
            },
            "noWebgpuAdapter": False,
        },
        "audio": {
            "sampleRate": 48000,
            "baseLatency": 0.005333333333333333,
            "outputLatency": 0,
        },
        "fonts": list(_MACOS_CORE_FONTS),
        "fontsHidden": list(_HIDDEN_NON_MACOS_FONTS),
        "netinfo": {"effectiveType": "4g", "downlink": 5.5, "rtt": 150, "saveData": False},
        "noise": {
            "canvasSeed": _sub_seed(aligned_seed, "canvas"),
            "audioSeed": _sub_seed(aligned_seed, "audio"),
            "clientRects": "real",
            "deviceIdSalt": _sub_seed(aligned_seed, "deviceId"),
        },
        "permissions": {"notifications": "prompt", "geolocation": "prompt"},
        "engine": {"jsHeapSizeLimit": 4294705152},
        "automation": {"hideTraces": True},
        "webrtc": {"ipHandlingPolicy": webrtc_policy},
        "battery": {"charging": True, "level": 1.0, "chargingTime": 0.0, "dischargingTime": -1.0},
    }

    locale_cfg: dict[str, str] = {}
    if persona.timezone:
        locale_cfg["timezone"] = persona.timezone
    if persona.locale:
        locale_cfg["locale"] = persona.locale
    if locale_cfg:
        cfg["locale"] = locale_cfg

    if geo is not None and geo.latitude is not None and geo.longitude is not None:
        cfg["geolocation"] = {
            "latitude": geo.latitude,
            "longitude": geo.longitude,
            "accuracy": 50.0,
        }
    return cfg


def common_chromium_args(
    persona: personas.Persona,
    proxy_url: str | None = None,
    headless: bool | str = False,
    extra_args: tuple[str, ...] | list[str] = (),
    extensions: tuple[str | Path, ...] | list[str | Path] = (),
    *,
    include_display_profile: bool = True,
) -> list[str]:
    """Runtime Chromium launch switches shared across 148 and Fury 158 engines."""
    args: list[str] = []
    if proxy_url:
        args.append(f"--proxy-server={proxy_url}")
    args += [
        "--no-first-run",
        "--no-default-browser-check",
        "--hide-crash-restore-bubble",
    ]
    use_preset_screen = bool(
        include_display_profile and persona.screen_width and persona.screen_height
    )
    screen_w = (persona.screen_width if use_preset_screen else None) or _HEADLESS_SCREEN[0]
    screen_h = (persona.screen_height if use_preset_screen else None) or _HEADLESS_SCREEN[1]
    avail_h = (persona.avail_height if use_preset_screen else None) or screen_h
    win_w = max(800, min(screen_w, screen_w - 4)) if use_preset_screen else screen_w
    win_h = max(600, min(avail_h - 90, screen_h - 90)) if use_preset_screen else screen_h
    if extra_args:
        requested_subprofiles(extra_args)
        is_guest_launch(extra_args)
    if headless is True:
        # Headless otherwise reports an 800x600 screen.
        args += [f"--window-size={win_w},{win_h}", f"--screen-info={{0,0 {screen_w}x{screen_h}}}"]
    elif headless == "offscreen":
        ow, oh = (win_w, win_h) if use_preset_screen else (1600, 900)
        args += ["--window-position=-32000,-32000", f"--window-size={ow},{oh}"]
    else:
        has_explicit_window = any(
            (parsed := parse_chromium_switch(a)) is not None
            and parsed[1] in ("window-size", "start-maximized")
            for a in extra_args
        )
        if not has_explicit_window:
            if headed_window_scale() >= 0.99 and not use_preset_screen:
                args.append("--start-maximized")
            else:
                hw, hh = headed_window_size(
                    screen_w, screen_h, avail_h, seed=persona.seed
                )
                args.append(f"--window-size={hw},{hh}")
    ext_paths = [str(Path(p).resolve()) for p in extensions if p]
    if ext_paths:
        joined = ",".join(ext_paths)
        args += [
            f"--disable-extensions-except={joined}",
            f"--load-extension={joined}",
        ]
    args += list(extra_args)
    return args


def resolve_fury_disable_features(
    extra_args: tuple[str, ...] | list[str] = (),
    *,
    disable_keychain_udir_protection: bool = True,
) -> tuple[list[str], list[str]]:
    """Validate and normalize --disable-features switches for Fury 158.

    Returns `(disabled_features, filtered_extra_args)`.
    """
    requested_subprofiles(extra_args)
    disabled_features = [FURY_V10_KEYCHAIN_FEATURE] if disable_keychain_udir_protection else []
    filtered_extra: list[str] = []
    for arg in extra_args:
        parsed = parse_chromium_switch(arg)
        if parsed is not None and parsed[1] == "disable-features":
            if not parsed[2]:
                raise ValueError(
                    "Unsupported '--disable-features' argument spelling; "
                    "pass '--disable-features=<features>' instead"
                )
            for feat in parsed[3].split(","):
                feat = feat.strip()
                feat_name = feat.split(":", 1)[0].split("<", 1)[0]
                if not disable_keychain_udir_protection and feat_name == FURY_V10_KEYCHAIN_FEATURE:
                    raise ValueError(
                        "Refusing to disable KeychainKeyProviderUserDataDirProtection "
                        "for a v11 cookie profile"
                    )
                if feat and feat not in disabled_features:
                    disabled_features.append(feat)
        else:
            filtered_extra.append(arg)
    return disabled_features, filtered_extra


def build_fury_args(
    persona: personas.Persona,
    proxy_url: str | None = None,
    headless: bool | str = False,
    extra_args: tuple[str, ...] | list[str] = (),
    extensions: tuple[str | Path, ...] | list[str | Path] = (),
    *,
    disable_keychain_udir_protection: bool = True,
    prevalidated_features: tuple[bool, list[str], list[str]] | None = None,
) -> list[str]:
    """Build Chromium CLI switches for Fury 158 (persona traits flow via FD-5 JSON)."""
    args = [f"--lang={persona.locale}"] if persona.locale else []
    if (
        prevalidated_features is not None
        and prevalidated_features[0] == disable_keychain_udir_protection
    ):
        _, disabled_features, filtered_extra = prevalidated_features
    else:
        disabled_features, filtered_extra = resolve_fury_disable_features(
            extra_args,
            disable_keychain_udir_protection=disable_keychain_udir_protection,
        )
    _, width, height, avail_top, avail_height, color_depth, dpr = _fury_display_profile(persona)
    resolved_persona = replace(
        persona,
        screen_width=width,
        screen_height=height,
        avail_top=avail_top,
        avail_height=avail_height,
        color_depth=color_depth,
        device_scale_factor=dpr,
    )
    args += common_chromium_args(
        resolved_persona,
        proxy_url=proxy_url,
        headless=headless,
        extra_args=filtered_extra,
        extensions=extensions,
        include_display_profile=True,
    )
    if disabled_features:
        args.append(f"--disable-features={','.join(disabled_features)}")
    return args


@dataclass(frozen=True)
class FuryLaunchWrapper:
    launch_dir: Path
    config_path: Path
    script_path: Path

    def cleanup(self) -> None:
        shutil.rmtree(self.launch_dir, ignore_errors=True)


def _write_private_file(path: Path, data: bytes, mode: int) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, mode)
    try:
        handle = os.fdopen(fd, "wb")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    with handle:
        if hasattr(os, "fchmod"):
            os.fchmod(handle.fileno(), mode)
        handle.write(data)
        handle.flush()


def prepare_fury_launch(executable: Path, config: dict[str, Any]) -> FuryLaunchWrapper:
    """Create a private 0700 per-launch wrapper feeding config over FD 5 then unlinking it."""
    launch_dir = Path(tempfile.mkdtemp(prefix="ronc-fury-"))
    try:
        os.chmod(launch_dir, 0o700)
        cfg_path = launch_dir / "config.json"
        script_path = launch_dir / "launch.sh"
        _write_private_file(cfg_path, json.dumps(config).encode("utf-8"), 0o600)
        script = (
            "#!/bin/sh\n"
            "set -eu\n"
            f"exec 5<{shlex.quote(str(cfg_path))}\n"
            f"rm -f {shlex.quote(str(cfg_path))}\n"
            f'exec {shlex.quote(str(executable))} --fury-fp-fd=5 "$@"\n'
        )
        _write_private_file(script_path, script.encode("utf-8"), 0o700)
        return FuryLaunchWrapper(
            launch_dir=launch_dir, config_path=cfg_path, script_path=script_path
        )
    except BaseException:
        shutil.rmtree(launch_dir, ignore_errors=True)
        raise
