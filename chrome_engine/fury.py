"""Fury 158/159 (macOS arm64 & Windows x64) bundle verification, config serialization, and launch wrappers."""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import math
import os
import platform
import re
import secrets
import shlex
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import persona as personas
from .geo import ExitGeo
from .native_bundle import bundle_sha256
from .release import (
    CHROMIUM_RUNTIME_SYMLINKS,
    FURY_158_MACOS_BUNDLE_SHA256,
    FURY_158_VERSION,
    FURY_159_MACOS_BUNDLE_SHA256,
    FURY_159_WINDOWS_BUNDLE_SHA256,
    Release,
    host_platform,
    is_guest_launch,
    is_standard_subprofile_name,
    local_state_subprofiles,
    parse_chromium_switch,
    requested_subprofiles,
    validate_subprofile_name,
)

FURY_BUNDLES: frozenset[str] = frozenset(
    {
        FURY_158_MACOS_BUNDLE_SHA256,
        FURY_159_MACOS_BUNDLE_SHA256,
        FURY_159_WINDOWS_BUNDLE_SHA256,
    }
)
_FURY_MACOS_EXEC_SUFFIX = ("Fury.app", "Contents", "MacOS", "Fury")
_FURY_WIN_EXEC_SUFFIX = ("Fury", "chrome.exe")
_FURY_EXEC_SUFFIX = _FURY_MACOS_EXEC_SUFFIX
_VALID_WEBRTC_POLICIES = frozenset({"disable_non_proxied_udp", "default_public_interface_only"})
_HEADLESS_SCREEN = (1920, 1080)
DEFAULT_HEADED_WINDOW_SCALE = 0.60
_MIN_HEADED_WINDOW_SCALE = 0.45
_MIN_HEADED_WINDOW_WIDTH = 860
_MIN_HEADED_WINDOW_HEIGHT = 600


def headed_window_scale() -> float:
    """Return the linear window scale factor for visible browsers (0.60 -> ~36% screen area)."""
    from src.core.env import env_get

    raw = env_get("WINDOW_SCALE", "").strip()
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
        headed_window_scale() if scale is None else max(_MIN_HEADED_WINDOW_SCALE, min(1.0, scale))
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

# Windows D3D11 WebGL/WebGPU/Font constants matched to upstream Fury v0.10.3 personas & fonts.rs.
_WINDOWS_10_CORE_FONTS: tuple[str, ...] = (
    "Arial",
    "Arial Black",
    "Bahnschrift",
    "Calibri",
    "Cambria",
    "Candara",
    "Comic Sans MS",
    "Consolas",
    "Constantia",
    "Corbel",
    "Courier New",
    "Ebrima",
    "Gadugi",
    "Georgia",
    "Impact",
    "Leelawadee UI",
    "MS Gothic",
    "MV Boli",
    "Malgun Gothic",
    "Microsoft JhengHei",
    "Microsoft YaHei",
    "Nirmala UI",
    "Segoe UI",
    "Segoe UI Emoji",
    "Sitka",
    "Sylfaen",
    "Tahoma",
    "Times New Roman",
    "Trebuchet MS",
    "Verdana",
    "Webdings",
    "Wingdings",
    "Yu Gothic",
)
_WINDOWS_11_CORE_FONTS: tuple[str, ...] = (
    *_WINDOWS_10_CORE_FONTS[:24],
    "Segoe UI Variable",
    *_WINDOWS_10_CORE_FONTS[24:],
)
_PROBED_FONTS: tuple[str, ...] = (
    "Bahnschrift",
    "Calibri",
    "Cambria",
    "Candara",
    "Consolas",
    "Constantia",
    "Corbel",
    "Ebrima",
    "Gadugi",
    "Leelawadee UI",
    "Malgun Gothic",
    "Microsoft JhengHei",
    "Microsoft YaHei",
    "MS Gothic",
    "MV Boli",
    "Nirmala UI",
    "Segoe UI",
    "Segoe UI Emoji",
    "Segoe UI Variable",
    "Sitka",
    "Sylfaen",
    "Tahoma",
    "Yu Gothic",
    "Al Bayan",
    "American Typewriter",
    "Apple Chancery",
    "Apple Color Emoji",
    "AppleGothic",
    "Avenir",
    "Avenir Next",
    "Baskerville",
    "Big Caslon",
    "Chalkboard",
    "Chalkduster",
    "Cochin",
    "Copperplate",
    "Didot",
    "Futura",
    "Geneva",
    "Gill Sans",
    "Helvetica Neue",
    "Herculanum",
    "Hoefler Text",
    "Lucida Grande",
    "Marker Felt",
    "Menlo",
    "Monaco",
    "Optima",
    "Papyrus",
    "Phosphate",
    "Rockwell",
    "SF Pro",
    "Skia",
    "Snell Roundhand",
    "Zapfino",
    "Arial",
    "Arial Black",
    "Comic Sans MS",
    "Courier New",
    "Georgia",
    "Impact",
    "Times New Roman",
    "Trebuchet MS",
    "Verdana",
    "Webdings",
    "Wingdings",
    "Roboto",
    "Open Sans",
    "Inter",
)
_MAC_ONLY_FONTS: tuple[str, ...] = (
    "Helvetica",
    "Times",
    "Courier",
    "PingFang SC",
    "PingFang TC",
    "PingFang HK",
    "Hiragino Sans",
    "Hiragino Kaku Gothic ProN",
    "Hiragino Mincho ProN",
    "Hiragino Sans GB",
    "Apple SD Gothic Neo",
    "Apple Symbols",
    "Heiti SC",
    "Heiti TC",
    "STHeiti",
    "Songti SC",
    "Songti TC",
    "Kaiti SC",
    "Thonburi",
    "Kohinoor Devanagari",
    "Kohinoor Bangla",
    "Kailasa",
    "Noteworthy",
    "Savoye LET",
    "Luminari",
    "Trattatello",
    "SignPainter",
    "Bradley Hand",
    "Charter",
    "Iowan Old Style",
    "Palatino",
    "Seravek",
    "Superclarendon",
    "SF Mono",
    "SF Pro Text",
    "SF Pro Display",
    "New York",
    "Galvji",
    "Academy Engraved LET",
    "Party LET",
    "Krungthep",
    "Sathu",
    "Silom",
)


def _compute_windows_hidden_fonts(present: Sequence[str]) -> list[str]:
    present_folded = {f.casefold() for f in present}
    hidden: dict[str, str] = {}
    for family in (*_PROBED_FONTS, *_MAC_ONLY_FONTS):
        folded = family.casefold()
        if folded not in present_folded and folded not in hidden:
            hidden[folded] = family
    return sorted(hidden.values())


_WIN_WEBGL_BASE_PARAMS: dict[str, Any] = {
    "ALIASED_LINE_WIDTH_RANGE": "1,1",
    "ALIASED_POINT_SIZE_RANGE": "1,1024",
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
    "MAX_VERTEX_UNIFORM_VECTORS": 4096,
    "MAX_VIEWPORT_DIMS": "32767,32767",
    "RED_BITS": 8,
    "SAMPLES": 4,
    "SAMPLE_BUFFERS": 1,
    "STENCIL_BITS": 0,
    "SUBPIXEL_BITS": 4,
    "VENDOR": "WebKit",
    "RENDERER": "WebKit WebGL",
}

_WIN_WEBGL1_EXTENSIONS: tuple[str, ...] = (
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

_WIN_WEBGL2_EXTENSIONS: tuple[str, ...] = (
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
    "OVR_multiview2",
    "WEBGL_blend_func_extended",
    "WEBGL_clip_cull_distance",
    "WEBGL_compressed_texture_s3tc",
    "WEBGL_compressed_texture_s3tc_srgb",
    "WEBGL_debug_renderer_info",
    "WEBGL_debug_shaders",
    "WEBGL_lose_context",
    "WEBGL_multi_draw",
    "WEBGL_polygon_mode",
    "WEBGL_provoking_vertex",
    "WEBGL_stencil_texturing",
)

_WIN_WEBGPU_LIMITS: dict[str, float] = {
    "maxBindGroups": 4.0,
    "maxBindGroupsPlusVertexBuffers": 24.0,
    "maxBindingsPerBindGroup": 1000.0,
    "maxBufferSize": 2147483648.0,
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
    "maxInterStageShaderVariables": 28.0,
    "maxSampledTexturesPerShaderStage": 16.0,
    "maxSamplersPerShaderStage": 16.0,
    "maxStorageBufferBindingSize": 2147483644.0,
    "maxStorageBuffersInFragmentStage": 16.0,
    "maxStorageBuffersInVertexStage": 16.0,
    "maxStorageBuffersPerShaderStage": 16.0,
    "maxStorageTexturesInFragmentStage": 8.0,
    "maxStorageTexturesInVertexStage": 8.0,
    "maxStorageTexturesPerShaderStage": 8.0,
    "maxTextureArrayLayers": 2048.0,
    "maxTextureDimension1D": 16384.0,
    "maxTextureDimension2D": 16384.0,
    "maxTextureDimension3D": 2048.0,
    "maxUniformBufferBindingSize": 65536.0,
    "maxUniformBuffersPerShaderStage": 12.0,
    "maxVertexAttributes": 16.0,
    "maxVertexBufferArrayStride": 2048.0,
    "maxVertexBuffers": 8.0,
    "minStorageBufferOffsetAlignment": 256.0,
    "minUniformBufferOffsetAlignment": 256.0,
}

_WIN_WEBGPU_FEATURES_BASE: tuple[str, ...] = (
    "depth-clip-control",
    "depth32float-stencil8",
    "texture-compression-bc",
    "timestamp-query",
    "indirect-first-instance",
    "rg11b10ufloat-renderable",
    "float32-filterable",
)
_WIN_WEBGPU_FEATURES_F16: tuple[str, ...] = (
    *_WIN_WEBGPU_FEATURES_BASE[:5],
    "shader-f16",
    *_WIN_WEBGPU_FEATURES_BASE[5:],
)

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
# Realistic Chromium-quantized desktop broadband/Wi-Fi NetworkInformation tuples:
# rtt in 50 ms buckets (50/100 ms), downlink in 0.05 Mbps buckets capped at 10.0 Mbps.
_DESKTOP_NETINFO_PROFILES: tuple[tuple[float, int], ...] = (
    (10.0, 50),
    (10.0, 50),
    (10.0, 100),
    (9.65, 50),
    (8.9, 100),
    (7.85, 100),
)


def _matches_exec_suffix(parts: tuple[str, ...], suffix: tuple[str, ...]) -> bool:
    if len(parts) < len(suffix):
        return False
    tail = parts[-len(suffix) :]
    if os.name == "nt":
        return tuple(p.lower() for p in tail) == tuple(s.lower() for s in suffix)
    return tail == suffix


def _fury_bundle_root_and_mode(resolved: Path) -> tuple[Path, bool] | None:
    """Return `(bundle_root, include_exec_mode)` for macOS `Fury.app` or Windows `Fury/chrome.exe`."""
    if _matches_exec_suffix(resolved.parts, _FURY_MACOS_EXEC_SUFFIX) and len(resolved.parents) > 2:
        return resolved.parents[2], True
    if _matches_exec_suffix(resolved.parts, _FURY_WIN_EXEC_SUFFIX) and len(resolved.parents) >= 1:
        return resolved.parents[0], False
    return None


def is_fury_executable_path(executable: Path) -> bool:
    """True when `executable` points to or resolves inside a Fury macOS `.app` or Windows `Fury/` bundle."""
    if _matches_exec_suffix(executable.parts, _FURY_MACOS_EXEC_SUFFIX) or _matches_exec_suffix(
        executable.parts, _FURY_WIN_EXEC_SUFFIX
    ):
        return True
    try:
        resolved = executable.resolve()
        return _matches_exec_suffix(
            resolved.parts, _FURY_MACOS_EXEC_SUFFIX
        ) or _matches_exec_suffix(resolved.parts, _FURY_WIN_EXEC_SUFFIX)
    except OSError:
        return False


def verify_fury_bundle(
    executable: Path, *, cache: dict[Path, str | None] | None = None
) -> str | None:
    """Verify pinned `bundle_sha256` for Fury executables; fail closed on mismatch."""
    if not is_fury_executable_path(executable):
        return None
    resolved = executable.resolve()
    root_info = _fury_bundle_root_and_mode(resolved)
    if root_info is None:
        raise ValueError(f"Unexpected Fury executable layout: {executable}")
    bundle_root, include_exec_mode = root_info
    if cache is not None and resolved in cache:
        digest = cache[resolved]
    else:
        digest = bundle_sha256(bundle_root, include_exec_mode=include_exec_mode)
        if cache is not None:
            cache[resolved] = digest
    if digest not in FURY_BUNDLES:
        raise ValueError(f"Unverified Fury bundle digest ({digest}); refusing launch")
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
    if len(expected_parts) < 2 or not _matches_exec_suffix(resolved.parts, expected_parts):
        raise ValueError(
            f"Executable for release {release.version} does not match {asset.executable}: {executable}"
        )
    if expected_root is not None:
        canonical = (expected_root / asset.executable).resolve()
        if resolved != canonical:
            raise ValueError(
                f"Executable for release {release.version} escaped canonical path {canonical}: {resolved}"
            )
    root_info = _fury_bundle_root_and_mode(resolved)
    if not resolved.is_file() or root_info is None:
        raise ValueError(f"Missing verified executable for release {release.version}: {executable}")
    bundle_root, include_exec_mode = root_info
    if cache is not None and resolved in cache:
        digest = cache[resolved]
    else:
        digest = bundle_sha256(bundle_root, include_exec_mode=include_exec_mode)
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
    requested = set(requested_subprofiles(extra_args))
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
) -> tuple[
    personas.AppleSiliconSlot | personas.WindowsHardwareSlot, int, int, int, int, int, float
]:
    aligned_seed = personas.align_seed_for_device_memory(persona.seed)
    if persona.platform == "windows":
        win_slot = personas.windows_slot_for_seed(aligned_seed)
        fallback_win = win_slot.displays[0]
        width = persona.screen_width or fallback_win.width
        height = persona.screen_height or fallback_win.height
        avail_top = persona.avail_top if persona.avail_top is not None else 0
        taskbar = personas.windows_taskbar_height(persona.platform_version)
        avail_height = (
            persona.avail_height
            if persona.avail_height is not None
            else max(240, height - avail_top - taskbar)
        )
        color_depth = persona.color_depth or 24
        dpr = (
            persona.device_scale_factor
            if persona.device_scale_factor is not None
            else fallback_win.dpr
        )
        return win_slot, width, height, avail_top, avail_height, color_depth, dpr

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
    if persona.platform not in ("macos", "windows"):
        raise ValueError("Fury adapter supports macos and windows personas only")
    if webrtc_policy not in _VALID_WEBRTC_POLICIES:
        raise ValueError(f"Unsupported Fury WebRTC policy: {webrtc_policy!r}")

    aligned_seed = personas.align_seed_for_device_memory(persona.seed)
    slot, width, height, avail_top, avail_height, color_depth, dpr = _fury_display_profile(persona)

    chrome_major = int(chrome_version.split(".", 1)[0])
    effective_locale = persona.locale or "en-US"
    languages = personas.accept_languages(effective_locale).split(",")
    net_downlink, net_rtt = _DESKTOP_NETINFO_PROFILES[
        _sub_seed(aligned_seed, "netinfo") % len(_DESKTOP_NETINFO_PROFILES)
    ]

    if persona.platform == "windows":
        assert isinstance(slot, personas.WindowsHardwareSlot)
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome_major}.0.0.0 Safari/537.36"
        )
        if persona.brand == "Edge":
            ua += f" Edg/{chrome_major}.0.0.0"
        win_webgl_params = dict(_WIN_WEBGL_BASE_PARAMS)
        win_webgl_params["MAX_VERTEX_UNIFORM_VECTORS"] = (
            4095 if slot.webgpu_vendor == "nvidia" else 4096
        )
        win_webgl_params["UNMASKED_VENDOR_WEBGL"] = slot.webgl_vendor
        win_webgl_params["UNMASKED_RENDERER_WEBGL"] = slot.webgl_renderer
        present_fonts = list(
            _WINDOWS_10_CORE_FONTS
            if persona.platform_version.startswith("10.")
            else _WINDOWS_11_CORE_FONTS
        )
        cfg: dict[str, Any] = {
            "schema_version": 1,
            "navigator": {
                "userAgent": ua,
                "platform": "Win32",
                "languages": languages,
                "hardwareConcurrency": persona.hardware_concurrency,
                # W3C ApproximatedDeviceMemory caps deviceMemory at 8; avoids tampering heuristics.
                "deviceMemory": 8,
                "maxTouchPoints": 0,
            },
            "clientHints": {
                "brands": _brand_list(chrome_major, str(chrome_major), False, brand=persona.brand),
                "fullVersionList": _brand_list(
                    chrome_major, chrome_version, True, brand=persona.brand
                ),
                "platform": "Windows",
                "platformVersion": persona.platform_version,
                "architecture": "x86",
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
                "availTop": 0,
                "colorDepth": 24,
                "devicePixelRatio": dpr,
                "chromeHeightDelta": 87,
                "chromeWidthDelta": 0,
                "scrollbarWidth": 15,
            },
            "gpu": {
                "webglParams": win_webgl_params,
                "webglExtensions": list(_WIN_WEBGL1_EXTENSIONS),
                "webgl1Extensions": list(_WIN_WEBGL1_EXTENSIONS),
                "webgl2Extensions": list(_WIN_WEBGL2_EXTENSIONS),
                "webgpu": {
                    "vendor": slot.webgpu_vendor,
                    "architecture": slot.webgpu_arch,
                    "device": "",
                    "description": "",
                    "limits": dict(_WIN_WEBGPU_LIMITS),
                    "features": list(
                        _WIN_WEBGPU_FEATURES_F16 if slot.webgpu_f16 else _WIN_WEBGPU_FEATURES_BASE
                    ),
                },
                "noWebgpuAdapter": False,
            },
            "audio": {
                "sampleRate": 48000,
                "baseLatency": 0.01,
                "outputLatency": 0.0,
            },
            "fonts": present_fonts,
            "fontsHidden": _compute_windows_hidden_fonts(present_fonts),
            "netinfo": {
                "effectiveType": "4g",
                "downlink": net_downlink,
                "rtt": net_rtt,
                "saveData": False,
            },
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
            "battery": {
                "charging": True,
                "level": 1.0,
                "chargingTime": 0.0,
                "dischargingTime": -1.0,
            },
        }
    else:
        assert isinstance(slot, personas.AppleSiliconSlot)
        ua = (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome_major}.0.0.0 Safari/537.36"
        )
        if persona.brand == "Edge":
            ua += f" Edg/{chrome_major}.0.0.0"

        webgl_params = dict(_WEBGL_BASE_PARAMS)
        webgl_params["UNMASKED_RENDERER_WEBGL"] = (
            f"ANGLE (Apple, ANGLE Metal Renderer: {slot.chip}, Unspecified Version)"
        )

        cfg = {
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
                "fullVersionList": _brand_list(
                    chrome_major, chrome_version, True, brand=persona.brand
                ),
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
            # shortcut: FD-5 v0.7.5 has no colorGamut or isInternal keys (srgb 1080p presets inherit host display gamut); wire persona.color_gamut and persona.is_internal_display once upstream adds them.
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
            "netinfo": {
                "effectiveType": "4g",
                "downlink": net_downlink,
                "rtt": net_rtt,
                "saveData": False,
            },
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
            "battery": {
                "charging": True,
                "level": 1.0,
                "chargingTime": 0.0,
                "dischargingTime": -1.0,
            },
        }

    locale_cfg: dict[str, str] = {"locale": effective_locale}
    if persona.timezone:
        locale_cfg["timezone"] = persona.timezone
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
                hw, hh = headed_window_size(screen_w, screen_h, avail_h, seed=persona.seed)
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
    disable_keychain_udir_protection: bool | None = None,
    prevalidated_features: tuple[bool, list[str], list[str]] | None = None,
) -> list[str]:
    """Build Chromium CLI switches for Fury 158/159 (persona traits flow via FD-5 / Win32 HANDLE)."""
    eff_disable_keychain = (
        (persona.platform == "macos")
        if disable_keychain_udir_protection is None
        else disable_keychain_udir_protection
    )
    args = [f"--lang={persona.locale or 'en-US'}"]
    if prevalidated_features is not None and prevalidated_features[0] == eff_disable_keychain:
        _, disabled_features, filtered_extra = prevalidated_features
    else:
        disabled_features, filtered_extra = resolve_fury_disable_features(
            extra_args,
            disable_keychain_udir_protection=eff_disable_keychain,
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
    if persona.platform == "windows" or sys.platform == "win32":
        has_de_elevate = any(
            (parsed := parse_chromium_switch(a)) is not None and parsed[1] == "do-not-de-elevate"
            for a in filtered_extra
        )
        if not has_de_elevate:
            # Prevent elevated Windows launches from relaunching via Explorer and dropping the handle.
            args.append("--do-not-de-elevate")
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


class WindowsFuryCarrier:
    """Win32 inheritable temporary file handle feeding Fury JSON via `--fury-fp-file-handle=`."""

    def __init__(self, handle: int, kernel32: Any) -> None:
        self.handle = handle
        self._kernel32 = kernel32
        self._closed = False

    @property
    def switch(self) -> str:
        # Never pass `--fury-fp-handle`: that collides with patch 0001's child shared-memory switch.
        return f"--fury-fp-file-handle={self.handle}"

    def startupinfo(self) -> Any:
        return subprocess.STARTUPINFO(lpAttributeList={"handle_list": [self.handle]})

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(OSError):
            self._kernel32.CloseHandle(ctypes.c_void_p(self.handle))

    def __enter__(self) -> WindowsFuryCarrier:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", ctypes.c_uint32),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", ctypes.c_int32),
    ]


def open_windows_fury_carrier(config: dict[str, Any]) -> WindowsFuryCarrier:
    """Create an inheritable delete-on-close Win32 temp file handle carrying Fury JSON."""
    if sys.platform != "win32":
        raise RuntimeError("WindowsFuryCarrier is only supported on Windows")

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(_SecurityAttributes),
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.WriteFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    kernel32.WriteFile.restype = ctypes.c_int32
    kernel32.SetFilePointerEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int64,
        ctypes.POINTER(ctypes.c_int64),
        ctypes.c_uint32,
    ]
    kernel32.SetFilePointerEx.restype = ctypes.c_int32
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int32

    generic_read = 0x80000000
    generic_write = 0x40000000
    delete_access = 0x00010000
    create_new = 1
    file_attribute_temporary = 0x00000100
    file_flag_delete_on_close = 0x04000000
    invalid_handle_value = ctypes.c_void_p(-1).value
    file_begin = 0

    tmp_path = Path(tempfile.gettempdir()) / (
        f"ronc-fury-fp-{os.getpid()}-{secrets.token_hex(12)}.tmp"
    )
    sa = _SecurityAttributes(
        nLength=ctypes.sizeof(_SecurityAttributes),
        lpSecurityDescriptor=None,
        bInheritHandle=1,
    )
    raw_handle = kernel32.CreateFileW(
        str(tmp_path),
        generic_read | generic_write | delete_access,
        0,
        ctypes.byref(sa),
        create_new,
        file_attribute_temporary | file_flag_delete_on_close,
        None,
    )
    handle = int(raw_handle or 0)
    if raw_handle == invalid_handle_value or handle <= 0 or handle > 0xFFFFFFFF:
        err = ctypes.get_last_error()
        if raw_handle and raw_handle != invalid_handle_value:
            with contextlib.suppress(OSError):
                kernel32.CloseHandle(ctypes.c_void_p(handle))
        raise OSError(err, f"CreateFileW failed for Fury config carrier (handle={handle})")

    carrier = WindowsFuryCarrier(handle, kernel32)
    try:
        payload = json.dumps(config).encode("utf-8")
        offset = 0
        while offset < len(payload):
            chunk = payload[offset:]
            written = ctypes.c_uint32(0)
            ok = kernel32.WriteFile(
                ctypes.c_void_p(handle),
                chunk,
                len(chunk),
                ctypes.byref(written),
                None,
            )
            if not ok or written.value == 0:
                err = ctypes.get_last_error()
                raise OSError(err, "WriteFile failed for Fury config carrier")
            offset += written.value
        if not kernel32.SetFilePointerEx(ctypes.c_void_p(handle), 0, None, file_begin):
            err = ctypes.get_last_error()
            raise OSError(err, "SetFilePointerEx failed for Fury config carrier")
        return carrier
    except BaseException:
        carrier.close()
        raise


def has_visible_window(pid: int) -> bool:
    """Return True if `pid` owns at least one visible top-level window on Windows."""
    if sys.platform != "win32" or pid <= 0:
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc_t = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t)
    user32.EnumWindows.argtypes = [enum_proc_t, ctypes.c_ssize_t]
    user32.EnumWindows.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    user32.GetWindowThreadProcessId.restype = ctypes.c_uint32
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.restype = ctypes.c_int

    found = False

    def _callback(hwnd: int, _lparam: int) -> int:
        nonlocal found
        win_pid = ctypes.c_uint32(0)
        user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(win_pid))
        if int(win_pid.value) == pid and user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
            found = True
            return 0
        return 1

    user32.EnumWindows(enum_proc_t(_callback), 0)
    return found


def post_close_windows(pid: int) -> bool:
    """Post `WM_CLOSE` to every visible top-level window belonging to `pid` on Windows."""
    if sys.platform != "win32" or pid <= 0:
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc_t = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t)
    user32.EnumWindows.argtypes = [enum_proc_t, ctypes.c_ssize_t]
    user32.EnumWindows.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    user32.GetWindowThreadProcessId.restype = ctypes.c_uint32
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.restype = ctypes.c_int
    user32.PostMessageW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_size_t,
        ctypes.c_ssize_t,
    ]
    user32.PostMessageW.restype = ctypes.c_int

    wm_close = 0x0010
    posted = False

    def _callback(hwnd: int, _lparam: int) -> int:
        nonlocal posted
        win_pid = ctypes.c_uint32(0)
        user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(win_pid))
        if (
            int(win_pid.value) == pid
            and user32.IsWindowVisible(ctypes.c_void_p(hwnd))
            and user32.PostMessageW(ctypes.c_void_p(hwnd), wm_close, 0, 0)
        ):
            posted = True
        return 1

    user32.EnumWindows(enum_proc_t(_callback), 0)
    return posted


_CDM_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")
_MACHO_MAGIC_64 = 0xFEEDFACF
_MACHO_FAT_MAGICS = frozenset({0xCAFEBABE, 0xBEBAFECA})
_MACHO_MH_DYLIB = 6
_MACHO_LC_SEGMENT_64 = 0x19
_MACHO_LC_CODE_SIGNATURE = 0x1D
_MACHO_CPU_BY_PLATFORM = {"mac_arm64": 0x0100000C, "mac_x64": 0x01000007}
_PE_MACHINE_AMD64 = 0x8664
_PE_IMAGE_FILE_DLL = 0x2000
_PE32_PLUS_MAGIC = 0x020B
_WIDEVINE_REQUIRED_SYMBOLS = (b"_CreateCdmInstance", b"_InitializeCdmModule_4")
_WIDEVINE_WIN_REQUIRED_SYMBOLS = (b"CreateCdmInstance", b"InitializeCdmModule_4")
_WIDEVINE_SUPPORTED_MODULE_VERSIONS = frozenset({4})
_WIDEVINE_SUPPORTED_INTERFACE_VERSIONS = frozenset({10, 11})
_WIDEVINE_SUPPORTED_HOST_VERSIONS = frozenset({10, 11})
_WIDEVINE_KNOWN_CODECS = frozenset(
    {"vp8", "vp9", "vp09", "avc1", "av01", "hev1", "hvc1", "opus", "vorbis", "flac"}
)
_WIDEVINE_ENCRYPTION_SCHEMES = frozenset({"cenc", "cbcs"})
_MAX_CDM_INT_DIGITS = 10
_MAX_VERSION_PART_DIGITS = 10
_MAX_VERSION_COMPONENTS = 8
_SESSION_FILE_RE = re.compile(r"^Session_\d+$")
_SNSS_MAGIC = b"SNSS"
_SNSS_VALID_VERSIONS = frozenset({1, 2, 3, 4})
_SNSS_CMD_UPDATE_TAB_NAV = 6
_SNSS_CMD_INITIAL_STATE_MARKER = 255
_MACOS_CHROME_CANDIDATES: tuple[Path, ...] = (
    Path("/Applications/Google Chrome.app"),
    Path("/Applications/Google Chrome Beta.app"),
    Path.home() / "Applications" / "Google Chrome.app",
)
_GOOGLE_DEVELOPER_ID_REQUIREMENT = (
    "=anchor apple generic "
    "and certificate 1[field.1.2.840.113635.100.6.2.6] "
    "and certificate leaf[field.1.2.840.113635.100.6.1.13] "
    "and certificate leaf[subject.OU] = EQHXZ8M8AV"
)


@dataclass(frozen=True)
class WidevineSource:
    version: str
    platform_dir: str
    manifest_path: Path
    library_path: Path
    sig_path: Path | None


def _parse_version_key(version: Any) -> tuple[int, ...] | None:
    """Parse a dotted numeric version into bounded uint32 components without int() overflow."""
    if not isinstance(version, str) or not _CDM_VERSION_RE.fullmatch(version):
        return None
    parts = version.split(".")
    if len(parts) > _MAX_VERSION_COMPONENTS:
        return None
    parsed: list[int] = []
    for part in parts:
        if len(part) > _MAX_VERSION_PART_DIGITS:
            return None
        val = int(part)
        if val > 0xFFFFFFFF:
            return None
        parsed.append(val)
    return tuple(parsed)


def _parse_cdm_int_csv(raw: Any) -> set[int] | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    values: set[int] = set()
    for token in raw.split(","):
        part = token.strip()
        if not part or not (part.isascii() and part.isdigit()):
            return None
        if len(part) > _MAX_CDM_INT_DIGITS:
            continue
        val = int(part)
        if val <= 0x7FFFFFFF:
            values.add(val)
    return values or None


def _is_compatible_widevine_manifest(
    data: Any,
    *,
    expected_version: str | None = None,
    platform_dir: str | None = None,
    chrome_version: str = FURY_158_VERSION,
) -> bool:
    """Validate Chromium-required CDM manifest fields before registering or preferring a Widevine dir."""
    if not isinstance(data, dict):
        return False
    version = data.get("version")
    if not isinstance(version, str) or _parse_version_key(version) is None:
        return False
    if expected_version is not None and version != expected_version:
        return False
    mv = data.get("manifest_version")
    if not isinstance(mv, int) or isinstance(mv, bool) or mv != 2:
        return False
    min_chrome = data.get("minimum_chrome_version")
    if min_chrome is not None:
        min_key = _parse_version_key(min_chrome)
        fury_key = _parse_version_key(chrome_version)
        if min_key is None or (fury_key is not None and min_key > fury_key):
            return False
    for key, supported in (
        ("x-cdm-module-versions", _WIDEVINE_SUPPORTED_MODULE_VERSIONS),
        ("x-cdm-interface-versions", _WIDEVINE_SUPPORTED_INTERFACE_VERSIONS),
        ("x-cdm-host-versions", _WIDEVINE_SUPPORTED_HOST_VERSIONS),
    ):
        parsed = _parse_cdm_int_csv(data.get(key))
        if not parsed or not (parsed & supported):
            return False
    codecs = data.get("x-cdm-codecs")
    if not isinstance(codecs, str) or not codecs.strip():
        return False
    codec_tokens = [tok.strip() for tok in codecs.split(",")]
    if any(not tok for tok in codec_tokens) or not any(
        tok in _WIDEVINE_KNOWN_CODECS for tok in codec_tokens
    ):
        return False
    if "x-cdm-supported-encryption-schemes" in data:
        schemes = data["x-cdm-supported-encryption-schemes"]
        if (
            not isinstance(schemes, list)
            or not schemes
            or not all(isinstance(s, str) for s in schemes)
            or not any(s in _WIDEVINE_ENCRYPTION_SCHEMES for s in schemes)
        ):
            return False
    if "x-cdm-persistent-license-support" in data and not isinstance(
        data["x-cdm-persistent-license-support"], bool
    ):
        return False
    if "x-cdm-supported-session-types" in data:
        stypes = data["x-cdm-supported-session-types"]
        if not isinstance(stypes, list) or not all(isinstance(s, str) for s in stypes):
            return False
    if "platforms" in data:
        plats = data["platforms"]
        if not isinstance(plats, list) or not all(isinstance(item, dict) for item in plats):
            return False
        if (
            plats
            and platform_dir
            and not any(
                isinstance(sub := item.get("sub_package_path"), str)
                and platform_dir in Path(sub).parts
                for item in plats
            )
        ):
            return False
    return True


def _macos_cdm_platform_dir() -> str:
    return "mac_arm64" if platform.machine().lower() in ("arm64", "aarch64") else "mac_x64"


def _cdm_platform_dir() -> str:
    if sys.platform == "win32":
        return "win_x64"
    return _macos_cdm_platform_dir()


def _cdm_library_name(platform_dir: str) -> str:
    return "widevinecdm.dll" if platform_dir == "win_x64" else "libwidevinecdm.dylib"


def _windows_widevine_candidates() -> list[tuple[str, Path]]:
    """Return `(layout, root)` Chrome/Widevine roots on Windows."""
    roots: list[tuple[str, Path]] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env_key, "").strip()
        if base:
            roots.append(("app", Path(base) / "Google" / "Chrome" / "Application"))
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        roots.append(
            ("user_data", Path(local_app_data) / "Google" / "Chrome" / "User Data" / "WidevineCdm")
        )
    return roots


def _validate_widevine_dir(
    wv_dir: Path,
    plat: str,
    *,
    expected_version: str | None = None,
    chrome_version: str = FURY_158_VERSION,
) -> WidevineSource | None:
    lib_name = _cdm_library_name(plat)
    plat_parent = wv_dir / "_platform_specific"
    plat_dir = plat_parent / plat
    if any(d.is_symlink() or not d.is_dir() for d in (wv_dir, plat_parent, plat_dir)):
        return None
    manifest = wv_dir / "manifest.json"
    lib = plat_dir / lib_name
    if manifest.is_symlink() or not manifest.is_file() or lib.is_symlink() or not lib.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not _is_compatible_widevine_manifest(
        data,
        expected_version=expected_version,
        platform_dir=plat,
        chrome_version=chrome_version,
    ):
        return None
    if not (_is_valid_widevine_binary(lib, platform_dir=plat) and _verify_widevine_codesign(lib)):
        return None
    sig = lib.with_name(f"{lib_name}.sig")
    sig_path = sig if (not sig.is_symlink() and sig.is_file()) else None
    return WidevineSource(
        version=data["version"],
        platform_dir=plat,
        manifest_path=manifest,
        library_path=lib,
        sig_path=sig_path,
    )


def find_system_widevine_cdm(
    *,
    chrome_candidates: Sequence[Path] | None = None,
    platform_dir: str | None = None,
    chrome_version: str = FURY_158_VERSION,
) -> WidevineSource | None:
    """Locate the newest WidevineCdm installed inside a local Google Chrome bundle."""
    plat = platform_dir or _cdm_platform_dir()
    if plat == "win_x64":
        if chrome_candidates is not None:
            typed_candidates = [("app", Path(p)) for p in chrome_candidates]
        else:
            typed_candidates = _windows_widevine_candidates()
        best: tuple[tuple[int, ...], WidevineSource] | None = None
        for layout, root in typed_candidates:
            if root.is_symlink() or not root.is_dir():
                continue
            try:
                ver_pairs = [
                    (key, entry)
                    for entry in root.iterdir()
                    if not entry.is_symlink()
                    and entry.is_dir()
                    and (key := _parse_version_key(entry.name)) is not None
                ]
            except OSError:
                continue
            ver_pairs.sort(key=lambda item: item[0], reverse=True)
            for _ver_key, ver_dir in ver_pairs:
                wv_dir = ver_dir / "WidevineCdm" if layout == "app" else ver_dir
                found = _validate_widevine_dir(wv_dir, plat, chrome_version=chrome_version)
                if found is not None:
                    cdm_key = _parse_version_key(found.version) or ()
                    if best is None or cdm_key > best[0]:
                        best = (cdm_key, found)
                    break
        return best[1] if best is not None else None

    candidates = _MACOS_CHROME_CANDIDATES if chrome_candidates is None else chrome_candidates
    for chrome in candidates:
        versions_dir = (
            chrome / "Contents" / "Frameworks" / "Google Chrome Framework.framework" / "Versions"
        )
        if versions_dir.is_symlink() or not versions_dir.is_dir():
            continue
        try:
            ver_pairs = [
                (key, entry)
                for entry in versions_dir.iterdir()
                if not entry.is_symlink()
                and entry.is_dir()
                and (key := _parse_version_key(entry.name)) is not None
            ]
        except OSError:
            continue
        ver_pairs.sort(key=lambda item: item[0], reverse=True)
        for _ver_key, ver_dir in ver_pairs:
            libs_dir = ver_dir / "Libraries"
            if libs_dir.is_symlink() or not libs_dir.is_dir():
                continue
            found = _validate_widevine_dir(
                libs_dir / "WidevineCdm", plat, chrome_version=chrome_version
            )
            if found is not None:
                return found
    return None


def _atomic_copy_regular(src_path: Path, dst_path: Path, mode: int) -> None:
    """Copy a regular non-symlink file into `dst_path` atomically without following symlinks."""
    if src_path.is_symlink() or not src_path.is_file():
        raise ValueError(f"Refusing non-regular Widevine source file: {src_path}")
    in_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    in_fd = os.open(src_path, in_flags)
    tmp_path: Path | None = None
    try:
        with os.fdopen(in_fd, "rb") as src_f:
            tmp_fd, tmp_name = tempfile.mkstemp(
                prefix=f".{dst_path.name}.", suffix=".tmp", dir=dst_path.parent
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(tmp_fd, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f, length=64 * 1024)
                dst_f.flush()
                if hasattr(os, "fchmod"):
                    os.fchmod(dst_f.fileno(), mode)
        os.replace(tmp_path, dst_path)
    except BaseException:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise


def _same_file_content(src_path: Path, dst_path: Path) -> bool:
    """Return True if both non-symlink regular files exist and match byte-for-byte."""
    in_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        src_fd = os.open(src_path, in_flags)
    except OSError:
        return False
    try:
        with os.fdopen(src_fd, "rb") as src_f:
            try:
                dst_fd = os.open(dst_path, in_flags)
            except OSError:
                return False
            with os.fdopen(dst_fd, "rb") as dst_f:
                src_st = os.fstat(src_f.fileno())
                dst_st = os.fstat(dst_f.fileno())
                if not (stat.S_ISREG(src_st.st_mode) and stat.S_ISREG(dst_st.st_mode)):
                    return False
                if src_st.st_size != dst_st.st_size:
                    return False
                while True:
                    chunk_a = src_f.read(64 * 1024)
                    chunk_b = dst_f.read(64 * 1024)
                    if chunk_a != chunk_b:
                        return False
                    if not chunk_a:
                        return True
    except OSError:
        return False


def _validate_macho_slice(handle: Any, offset: int, size: int, expected_cpu: int) -> bool:
    """Validate 64-bit Mach-O MH_DYLIB header, load commands, bounds, and CDM entry symbols."""
    if offset < 0 or size < 32:
        return False
    handle.seek(offset)
    hdr = handle.read(32)
    if len(hdr) != 32:
        return False
    magic, cputype, _cpusubtype, filetype, ncmds, sizeofcmds, _flags, _reserved = struct.unpack(
        "<IIIIIIII", hdr
    )
    if (
        magic != _MACHO_MAGIC_64
        or cputype != expected_cpu
        or filetype != _MACHO_MH_DYLIB
        or ncmds == 0
        or 32 + sizeofcmds > size
    ):
        return False
    cmds_buf = handle.read(sizeofcmds)
    if len(cmds_buf) != sizeofcmds:
        return False
    pos = 0
    for _ in range(ncmds):
        if pos + 8 > sizeofcmds:
            return False
        cmd, cmdsize = struct.unpack_from("<II", cmds_buf, pos)
        if cmdsize < 8 or pos + cmdsize > sizeofcmds:
            return False
        if cmd == _MACHO_LC_SEGMENT_64 and cmdsize >= 72:
            fileoff, filesize = struct.unpack_from("<QQ", cmds_buf, pos + 40)
            if fileoff + filesize > size:
                return False
        elif cmd == _MACHO_LC_CODE_SIGNATURE and cmdsize >= 16:
            dataoff, datasize = struct.unpack_from("<II", cmds_buf, pos + 8)
            if dataoff + datasize > size:
                return False
        pos += cmdsize

    remaining = size
    handle.seek(offset)
    found = [False] * len(_WIDEVINE_REQUIRED_SYMBOLS)
    tail = b""
    while remaining > 0 and not all(found):
        chunk = handle.read(min(256 * 1024, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        window = tail + chunk
        for idx, sym in enumerate(_WIDEVINE_REQUIRED_SYMBOLS):
            if not found[idx] and sym in window:
                found[idx] = True
        tail = window[-64:]
    return all(found)


def _is_valid_macho_widevine_dylib(lib: Path, *, platform_dir: str) -> bool:
    """Return True if `lib` is a non-symlink regular Mach-O dylib with CDM symbols for `platform_dir`."""
    expected_cpu = _MACHO_CPU_BY_PLATFORM.get(platform_dir)
    if expected_cpu is None:
        return False
    in_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lib, in_flags)
    except OSError:
        return False
    try:
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size < 32:
                return False
            magic_bytes = handle.read(4)
            if len(magic_bytes) != 4:
                return False
            le_magic = struct.unpack("<I", magic_bytes)[0]
            if le_magic == _MACHO_MAGIC_64:
                return _validate_macho_slice(handle, 0, st.st_size, expected_cpu)
            be_magic = struct.unpack(">I", magic_bytes)[0]
            if be_magic in _MACHO_FAT_MAGICS:
                nfat_bytes = handle.read(4)
                if len(nfat_bytes) != 4:
                    return False
                nfat = struct.unpack(">I", nfat_bytes)[0]
                if not (1 <= nfat <= 16) or 8 + nfat * 20 > st.st_size:
                    return False
                for _ in range(nfat):
                    arch_bytes = handle.read(20)
                    if len(arch_bytes) != 20:
                        return False
                    cputype, _sub, slice_off, slice_size, _align = struct.unpack(
                        ">IIIII", arch_bytes
                    )
                    if cputype == expected_cpu:
                        if slice_off + slice_size > st.st_size:
                            return False
                        return _validate_macho_slice(handle, slice_off, slice_size, expected_cpu)
            return False
    except OSError:
        return False


def _is_valid_pe64_widevine_dll(lib: Path, *, platform_dir: str) -> bool:
    """Return True if `lib` is a non-symlink regular AMD64 PE32+ DLL with CDM entry symbols."""
    if platform_dir != "win_x64":
        return False
    in_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lib, in_flags)
    except OSError:
        return False
    try:
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size < 64:
                return False
            dos_hdr = handle.read(64)
            if len(dos_hdr) != 64 or dos_hdr[:2] != b"MZ":
                return False
            e_lfanew = struct.unpack_from("<I", dos_hdr, 0x3C)[0]
            if e_lfanew < 64 or e_lfanew + 26 > st.st_size:
                return False
            handle.seek(e_lfanew)
            pe_hdr = handle.read(26)
            if len(pe_hdr) != 26 or pe_hdr[:4] != b"PE\x00\x00":
                return False
            machine, _nsections, _ts, _sym_ptr, _nsym, opt_size, characteristics = (
                struct.unpack_from("<HHIIIHH", pe_hdr, 4)
            )
            opt_magic = struct.unpack_from("<H", pe_hdr, 24)[0]
            if (
                machine != _PE_MACHINE_AMD64
                or not (characteristics & _PE_IMAGE_FILE_DLL)
                or opt_size < 2
                or opt_magic != _PE32_PLUS_MAGIC
                or e_lfanew + 24 + opt_size > st.st_size
            ):
                return False
            handle.seek(0)
            found = [False] * len(_WIDEVINE_WIN_REQUIRED_SYMBOLS)
            tail = b""
            while not all(found):
                chunk = handle.read(256 * 1024)
                if not chunk:
                    break
                window = tail + chunk
                for idx, sym in enumerate(_WIDEVINE_WIN_REQUIRED_SYMBOLS):
                    if not found[idx] and sym in window:
                        found[idx] = True
                tail = window[-64:]
            return all(found)
    except OSError:
        return False


def _is_valid_widevine_binary(lib: Path, *, platform_dir: str) -> bool:
    if platform_dir == "win_x64":
        return _is_valid_pe64_widevine_dll(lib, platform_dir=platform_dir)
    return _is_valid_macho_widevine_dylib(lib, platform_dir=platform_dir)


def _verify_widevine_codesign(lib: Path) -> bool:
    """Verify macOS codesign or Windows Authenticode signature on `lib` before trusting a CDM."""
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                [
                    "/usr/bin/codesign",
                    "--verify",
                    "--strict",
                    "-R",
                    _GOOGLE_DEVELOPER_ID_REQUIREMENT,
                    "--",
                    str(lib),
                ],
                capture_output=True,
                timeout=5,
                check=False,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    if sys.platform == "win32":
        env = dict(os.environ)
        env["RONC_WV_PATH"] = str(lib)
        script = (
            "$s = Get-AuthenticodeSignature -LiteralPath $env:RONC_WV_PATH; "
            "if ($s.Status -eq 'Valid' -and $s.SignerCertificate -and "
            '$s.SignerCertificate.Subject -match \'(^|,)\\s*O=("Google LLC"|Google LLC|"Google Inc\\.?"|Google Inc\\.?)\\s*(,|$)\') '
            "{ exit 0 } else { exit 1 }"
        )
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                env=env,
                capture_output=True,
                timeout=15,
                check=False,
                creationflags=0x08000000,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    return True


def _quarantine_invalid_widevine_dir(child: Path) -> None:
    """Move an unusable version dir to `<ver>.invalid` without deleting any user/diagnostic files."""
    if child.is_symlink() or not child.is_dir():
        return
    for suffix in ("", *(f".{idx}" for idx in range(1, 100))):
        target = child.with_name(f"{child.name}.invalid{suffix}")
        if not target.exists() and not target.is_symlink():
            with contextlib.suppress(OSError):
                child.rename(target)
            return


def _find_newer_valid_staged_widevine(
    wv_root: Path,
    *,
    min_version: str,
    platform_dir: str,
    chrome_version: str = FURY_158_VERSION,
) -> Path | None:
    """Return an existing verified Widevine library newer than `min_version`, quarantining bad ones."""
    if wv_root.is_symlink() or not wv_root.is_dir():
        return None
    min_key = _parse_version_key(min_version)
    if min_key is None:
        return None
    try:
        candidates = [
            (key, entry)
            for entry in wv_root.iterdir()
            if not entry.is_symlink()
            and entry.is_dir()
            and (key := _parse_version_key(entry.name)) is not None
            and key > min_key
        ]
    except OSError:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    lib_name = _cdm_library_name(platform_dir)
    for _key, child in candidates:
        manifest = child / "manifest.json"
        plat_parent = child / "_platform_specific"
        plat_dir = plat_parent / platform_dir
        valid = False
        lib = plat_dir / lib_name
        if not (
            manifest.is_symlink()
            or not manifest.is_file()
            or plat_parent.is_symlink()
            or not plat_parent.is_dir()
            or plat_dir.is_symlink()
            or not plat_dir.is_dir()
            or lib.is_symlink()
            or not lib.is_file()
        ):
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                data = None
            if (
                _is_compatible_widevine_manifest(
                    data,
                    expected_version=child.name,
                    platform_dir=platform_dir,
                    chrome_version=chrome_version,
                )
                and _is_valid_widevine_binary(lib, platform_dir=platform_dir)
                and _verify_widevine_codesign(lib)
            ):
                valid = True
        if valid:
            return lib
        _quarantine_invalid_widevine_dir(child)
    return None


def stage_widevine_into_profile(
    profile_dir: Path,
    *,
    chrome_candidates: Sequence[Path] | None = None,
    platform_dir: str | None = None,
    chrome_version: str = FURY_158_VERSION,
) -> Path | None:
    """Stage local Chrome's WidevineCdm into `<profile_dir>/WidevineCdm/<version>/` on macOS/Windows."""
    if sys.platform not in ("darwin", "win32") and chrome_candidates is None:
        return None
    if profile_dir.is_symlink():
        raise ValueError(f"Refusing symlinked profile directory: {profile_dir}")
    if profile_dir.exists() and not profile_dir.is_dir():
        raise ValueError(f"Unexpected non-directory profile path: {profile_dir}")

    src = find_system_widevine_cdm(
        chrome_candidates=chrome_candidates,
        platform_dir=platform_dir,
        chrome_version=chrome_version,
    )
    if src is None:
        return None

    wv_root = profile_dir / "WidevineCdm"
    if wv_root.is_symlink():
        raise ValueError(f"Refusing symlinked WidevineCdm directory: {wv_root}")
    if wv_root.exists() and not wv_root.is_dir():
        raise ValueError(f"Unexpected non-directory WidevineCdm path: {wv_root}")
    existing_newer = _find_newer_valid_staged_widevine(
        wv_root,
        min_version=src.version,
        platform_dir=src.platform_dir,
        chrome_version=chrome_version,
    )
    if existing_newer is not None:
        return existing_newer

    ver_root = wv_root / src.version
    plat_parent = ver_root / "_platform_specific"
    plat_dir = plat_parent / src.platform_dir
    for d in (ver_root, plat_parent, plat_dir):
        if d.is_symlink():
            raise ValueError(f"Refusing symlinked WidevineCdm directory: {d}")
        if d.exists() and not d.is_dir():
            raise ValueError(f"Unexpected non-directory WidevineCdm path: {d}")

    lib_name = _cdm_library_name(src.platform_dir)
    dest_manifest = ver_root / "manifest.json"
    dest_lib = plat_dir / lib_name
    dest_sig = plat_dir / f"{lib_name}.sig"
    for f in (dest_manifest, dest_lib, dest_sig):
        if f.is_symlink():
            raise ValueError(f"Refusing symlinked WidevineCdm file: {f}")
        if f.exists() and not f.is_file():
            raise ValueError(f"Unexpected non-regular WidevineCdm file: {f}")

    sig_matches = (
        _same_file_content(src.sig_path, dest_sig)
        if src.sig_path is not None
        else not dest_sig.exists()
    )
    already_staged = (
        _same_file_content(src.manifest_path, dest_manifest)
        and _same_file_content(src.library_path, dest_lib)
        and sig_matches
    )
    if not already_staged:
        plat_dir.mkdir(parents=True, exist_ok=True)
        # Invalidate manifest before replacing binaries so partial repairs are never treated as complete.
        dest_manifest.unlink(missing_ok=True)
        _atomic_copy_regular(src.library_path, dest_lib, 0o755)
        if src.sig_path is not None:
            _atomic_copy_regular(src.sig_path, dest_sig, 0o644)
        else:
            dest_sig.unlink(missing_ok=True)
        # Write manifest.json last so its presence implies all binaries match it.
        _atomic_copy_regular(src.manifest_path, dest_manifest, 0o644)

    # shortcut: keep prior WidevineCdm version dirs instead of recursive rmtree so unowned files are never deleted; add targeted cleanup only if CDM churn grows disk noticeably.
    return dest_lib


def validate_startup_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned or cleaned.startswith("-"):
        raise ValueError(f"Unsafe startup URL for native launch: {url!r}")
    try:
        parts = urlsplit(cleaned)
        hostname = parts.hostname
        _ = parts.port
    except ValueError as exc:
        raise ValueError(f"Malformed startup URL for native launch: {url!r}") from exc
    if parts.scheme.lower() not in ("http", "https") or not hostname:
        raise ValueError(f"Unsupported startup URL scheme for native launch: {url!r}")
    return cleaned


_validate_startup_url = validate_startup_url


def build_native_fury_args(
    persona: personas.Persona,
    profile_dir: Path,
    proxy_url: str | None = None,
    extra_args: tuple[str, ...] | list[str] = (),
    extensions: tuple[str | Path, ...] | list[str | Path] = (),
    *,
    sandbox: bool = True,
    restore_last_session: bool = False,
    startup_urls: tuple[str, ...] | list[str] = (),
    disable_keychain_udir_protection: bool | None = None,
    prevalidated_features: tuple[bool, list[str], list[str]] | None = None,
) -> list[str]:
    """Build Chromium CLI switches for direct No-CDP Fury 158/159 execution."""
    eff_disable_keychain = (
        (persona.platform == "macos")
        if disable_keychain_udir_protection is None
        else disable_keychain_udir_protection
    )
    base_args = build_fury_args(
        persona,
        proxy_url=proxy_url,
        headless=False,
        extra_args=extra_args,
        extensions=extensions,
        disable_keychain_udir_protection=eff_disable_keychain,
        prevalidated_features=prevalidated_features,
    )
    guest = is_guest_launch(extra_args)
    existing_switches = {
        parsed[1] for arg in extra_args if (parsed := parse_chromium_switch(arg)) is not None
    }
    native_prefix: list[str] = []
    if "user-data-dir" not in existing_switches:
        native_prefix.append(f"--user-data-dir={profile_dir}")
    default_flags = (
        (
            "--use-mock-keychain",
            "--password-store=basic",
            "--disable-breakpad",
            "--disable-search-engine-choice-screen",
        )
        if persona.platform == "macos"
        else (
            "--disable-breakpad",
            "--disable-search-engine-choice-screen",
        )
    )
    for flag in default_flags:
        parsed = parse_chromium_switch(flag)
        if parsed and parsed[1] not in existing_switches:
            native_prefix.append(flag)
    if proxy_url and "disable-quic" not in existing_switches:
        native_prefix.append("--disable-quic")
    if not sandbox and "no-sandbox" not in existing_switches:
        native_prefix.append("--no-sandbox")
    if restore_last_session and not guest and "restore-last-session" not in existing_switches:
        native_prefix.append("--restore-last-session")

    args = native_prefix + base_args
    if not guest and not restore_last_session and startup_urls:
        args.extend(_validate_startup_url(u) for u in startup_urls)
    return args


def build_windows_cdp_fury_args(
    persona: personas.Persona,
    profile_dir: Path,
    *,
    proxy_url: str | None = None,
    headless: bool | str = False,
    extra_args: tuple[str, ...] | list[str] = (),
    extensions: tuple[str | Path, ...] | list[str | Path] = (),
    sandbox: bool = True,
    disable_keychain_udir_protection: bool = False,
    prevalidated_features: tuple[bool, list[str], list[str]] | None = None,
) -> list[str]:
    """Build Chromium CLI switches for controlled Playwright CDP attach on Windows Fury.

    Controlled Windows launches use loopback `--remote-debugging-port=0` because
    Playwright `connect_over_cdp` requires an HTTP/WS endpoint when `chrome.exe` is
    spawned via Python with `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` for the inheritable
    `--fury-fp-file-handle`. Interactive desktop launches use No-CDP
    `build_native_fury_args` with no DevTools listener.
    """
    base_args = build_fury_args(
        persona,
        proxy_url=proxy_url,
        headless=headless,
        extra_args=extra_args,
        extensions=extensions,
        disable_keychain_udir_protection=disable_keychain_udir_protection,
        prevalidated_features=prevalidated_features,
    )
    existing_switches = {
        parsed[1] for arg in extra_args if (parsed := parse_chromium_switch(arg)) is not None
    }
    prefix: list[str] = []
    if "user-data-dir" not in existing_switches:
        prefix.append(f"--user-data-dir={profile_dir}")
    if "remote-debugging-port" not in existing_switches:
        prefix.append("--remote-debugging-port=0")
    for flag in ("--disable-breakpad", "--disable-search-engine-choice-screen"):
        parsed = parse_chromium_switch(flag)
        if parsed and parsed[1] not in existing_switches:
            prefix.append(flag)
    if proxy_url and "disable-quic" not in existing_switches:
        prefix.append("--disable-quic")
    if not sandbox and "no-sandbox" not in existing_switches:
        prefix.append("--no-sandbox")
    if headless is True and "headless" not in existing_switches:
        prefix.append("--headless=new")
    return prefix + base_args


def forget_unclean_exit(profile_dir: Path, *, subprofile: str) -> bool:
    """Clear `profile.exit_type == 'Crashed'` so `--restore-last-session` works without prompt."""
    safe_sub = validate_subprofile_name(subprofile)
    sub_dir = profile_dir / safe_sub
    if sub_dir.is_symlink() or not sub_dir.is_dir():
        return False
    prefs_path = sub_dir / "Preferences"
    if prefs_path.is_symlink() or not prefs_path.is_file():
        return False
    try:
        data = json.loads(prefs_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    prof = data.get("profile")
    if not isinstance(prof, dict) or prof.get("exit_type") != "Crashed":
        return False
    prof["exit_type"] = "Normal"
    prof["exited_cleanly"] = True
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".Preferences.", suffix=".tmp", dir=sub_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(tmp_fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
        os.replace(tmp_path, prefs_path)
        return True
    except OSError:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        return False


def _is_valid_tab_navigation_pickle(body: bytes) -> bool:
    """Validate mandatory SerializedNavigationEntry base::Pickle prefix for SNSS cmd 6."""
    if len(body) < 28:
        return False
    pickle_size, tab_id, nav_idx, url_len = struct.unpack_from("<IiiI", body, 0)
    if 4 + pickle_size != len(body) or tab_id <= 0 or nav_idx < 0 or url_len == 0:
        return False
    url_end = 16 + url_len
    pos = 16 + ((url_len + 3) & ~3)
    if pos + 4 > len(body):
        return False
    try:
        url_text = body[16:url_end].decode("utf-8")
        if (
            not url_text
            or url_text.strip() != url_text
            or any(ord(ch) < 0x20 for ch in url_text)
            or not urlsplit(url_text).scheme
        ):
            return False
    except (UnicodeDecodeError, ValueError):
        return False
    title_len = struct.unpack_from("<I", body, pos)[0]
    pos += 4 + ((title_len * 2 + 3) & ~3)
    if pos + 4 > len(body):
        return False
    state_len = struct.unpack_from("<I", body, pos)[0]
    pos += 4 + ((state_len + 3) & ~3)
    return pos + 4 <= len(body)


def _classify_snss_session_file(path: Path) -> str:
    """Classify a Session_* file as 'usable', 'terminal_unusable', or 'skip'."""
    in_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, in_flags)
    except OSError:
        return "skip"
    try:
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 8:
                return "skip"
            header = handle.read(8)
            if len(header) != 8 or header[:4] != _SNSS_MAGIC:
                return "skip"
            version = int.from_bytes(header[4:8], "little")
            if version not in _SNSS_VALID_VERSIONS:
                return "skip"
            pos = 8
            complete_commands = 0
            has_marker = False
            has_navigation = False
            while pos + 2 <= st.st_size:
                size_bytes = handle.read(2)
                if len(size_bytes) != 2:
                    break
                cmd_size = int.from_bytes(size_bytes, "little")
                if cmd_size < 1 or pos + 2 + cmd_size > st.st_size:
                    break
                cmd_id_bytes = handle.read(1)
                if len(cmd_id_bytes) != 1:
                    break
                cmd_id = cmd_id_bytes[0]
                if version in (1, 3) and cmd_id == _SNSS_CMD_UPDATE_TAB_NAV:
                    payload = handle.read(cmd_size - 1)
                    if len(payload) != cmd_size - 1:
                        break
                    if _is_valid_tab_navigation_pickle(payload):
                        has_navigation = True
                else:
                    if cmd_size > 1:
                        handle.seek(cmd_size - 1, os.SEEK_CUR)
                    if version in (1, 3) and cmd_id == _SNSS_CMD_INITIAL_STATE_MARKER:
                        has_marker = True
                pos += 2 + cmd_size
                complete_commands += 1
            if version == 3:
                if has_marker and has_navigation:
                    return "usable"
                # Chromium picks the newest InitialStateMarker-bearing Session_* file and stops
                # scanning older ones, so a marked session with zero valid tabs opens blank.
                return "terminal_unusable" if has_marker else "skip"
            if version == 1:
                return "usable" if has_navigation else "skip"
            # shortcut: SNSS v2/v4 command frames are checked by command count only; add navigation-entry decoding if Fury switches away from SNSS v3.
            if version == 4:
                return "usable" if complete_commands >= 2 else "skip"
            return "usable" if complete_commands >= 1 else "skip"
    except OSError:
        return "skip"


def has_native_session(profile_dir: Path, *, subprofile: str) -> bool:
    """Return True if Chromium will restore at least one usable `Session_<id>` for `subprofile`."""
    safe_sub = validate_subprofile_name(subprofile)
    sessions_dir = profile_dir / safe_sub / "Sessions"
    if sessions_dir.is_symlink() or not sessions_dir.is_dir():
        return False
    try:
        candidates = [
            entry
            for entry in sessions_dir.iterdir()
            if not entry.is_symlink() and entry.is_file() and _SESSION_FILE_RE.fullmatch(entry.name)
        ]
    except OSError:
        return False
    candidates.sort(key=lambda entry: int(entry.name.split("_", 1)[1]), reverse=True)
    for entry in candidates:
        status = _classify_snss_session_file(entry)
        if status == "usable":
            return True
        if status == "terminal_unusable":
            return False
    return False
