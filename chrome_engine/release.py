"""The fingerprint-chromium / Fury builds this engine is tested against.

Builds come from https://github.com/adryfish/fingerprint-chromium (BSD-3,
based on ungoogled-chromium) and https://github.com/furyteamtop/fury-antidetect-browser.
Each one is pinned by SHA-256 because the browser is downloaded at run time and
then trusted with cookies and proxies.

150.0.7871.186 is deliberately skipped: drawing an emoji onto a 2D canvas
crashes its renderer in about half of all launches while canvas spoofing is on.
Fury 158 (`158.0.8127.89`) is the default build on macOS arm64; `148.0.7778.215`
remains pinned for legacy and cross-platform (Windows/Linux) use.
"""

from __future__ import annotations

import json
import platform
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

_BASE = "https://github.com/adryfish/fingerprint-chromium/releases/download"
_FURY_BASE = "https://github.com/furyteamtop/fury-antidetect-browser/releases/download"
LEGACY_148_VERSION = "148.0.7778.215"
FURY_158_VERSION = "158.0.8127.89"
FURY_158_MACOS_BUNDLE_SHA256 = "7d95d3767e35cab34955117d07a3370c5ce4b7aa28b799bc89db18709d686374"
FURY_159_VERSION = "159.0.8154.59"
FURY_159_WINDOWS_BUNDLE_SHA256 = "834777204c10625c7eee3242bd3da2cb09398f6c0d80d6e605d5ae9a45e06b08"
FURY_159_MACOS_BUNDLE_SHA256 = "dd375ac233801cf7a03f91e3f935929399ab6bf16769fe952cb8a786b37725ec"
FURY_VERSIONS: frozenset[str] = frozenset({FURY_158_VERSION, FURY_159_VERSION})


@dataclass(frozen=True)
class Asset:
    url: str
    sha256: str
    size: int
    # "zip", "tar.xz" or "dmg"
    kind: str
    # Path of the browser executable inside the extracted archive.
    executable: str
    # Per-platform artifact, enabled only after the native matrix + integrity review.
    native_realms: bool = False
    bundle_sha256: str | None = None


@dataclass(frozen=True)
class Release:
    version: str
    assets: dict[str, Asset]
    activation_blocked_reason: str | None = None

    def asset_for(self, host: str) -> Asset:
        try:
            return self.assets[host]
        except KeyError:
            raise UnsupportedPlatformError(
                f"fingerprint-chromium {self.version} has no build for {host}; "
                f"available: {', '.join(sorted(self.assets))}"
            ) from None


class UnsupportedPlatformError(RuntimeError):
    pass


def _release(
    version: str, windows: tuple[str, int], linux: tuple[str, int], macos: tuple[str, int]
) -> Release:
    folder = f"ungoogled-chromium_{version}-1.1_windows_x64"
    return Release(
        version=version,
        assets={
            "windows-x64": Asset(
                url=f"{_BASE}/{version}/{folder}.zip",
                sha256=windows[0],
                size=windows[1],
                kind="zip",
                executable=f"{folder}/chrome.exe",
            ),
            "linux-x64": Asset(
                url=f"{_BASE}/{version}/ungoogled-chromium-{version}-1-x86_64_linux.tar.xz",
                sha256=linux[0],
                size=linux[1],
                kind="tar.xz",
                executable=f"ungoogled-chromium-{version}-1-x86_64_linux/chrome",
            ),
            "macos": Asset(
                url=f"{_BASE}/{version}/ungoogled-chromium_{version}-1.1_macos.dmg",
                sha256=macos[0],
                size=macos[1],
                kind="dmg",
                executable="Chromium.app/Contents/MacOS/Chromium",
            ),
        },
    )


RELEASES: dict[str, Release] = {
    r.version: r
    for r in (
        _release(
            LEGACY_148_VERSION,
            windows=("9ef3f471b7a6641b4224532522b29141ce3746e27d55788d88e2fd951f362579", 189767686),
            linux=("70d239830332e5820aa34dfcb284161cac0429eee25da642830afe04bda717f4", 141269020),
            macos=("b72f091e2e1a7583eed389c4b8e3534ed355e568af8c8bbf8fc30a25e23ca679", 140187500),
        ),
        Release(
            version=FURY_158_VERSION,
            assets={
                "macos": Asset(
                    url=f"{_FURY_BASE}/v0.7.5/fury-core-0.7.5-macos-arm64.tar.xz",
                    sha256="8503663f768c5a9d04593e84cec8598edf1f9f9d9abc13b8489cb89c2cf0a509",
                    size=109460412,
                    kind="tar.xz",
                    executable="Fury.app/Contents/MacOS/Fury",
                    bundle_sha256=FURY_158_MACOS_BUNDLE_SHA256,
                ),
            },
        ),
        Release(
            version=FURY_159_VERSION,
            assets={
                "windows-x64": Asset(
                    url=f"{_FURY_BASE}/v0.10.3/fury-core-0.10.3-windows-x64.tar.xz",
                    sha256="3928d3e9c8d844781e70b893ddd562aeb7914a8c1a686aa141b325116e31f9c1",
                    size=157106084,
                    kind="tar.xz",
                    executable="Fury/chrome.exe",
                    bundle_sha256=FURY_159_WINDOWS_BUNDLE_SHA256,
                ),
                "macos": Asset(
                    url=f"{_FURY_BASE}/v0.10.3/fury-core-0.10.3-macos-arm64.tar.xz",
                    sha256="ffa3f378181db6986f177bc26b97659c59c8493e72e921533bf40161b7a195ae",
                    size=109902420,
                    kind="tar.xz",
                    executable="Fury.app/Contents/MacOS/Fury",
                    bundle_sha256=FURY_159_MACOS_BUNDLE_SHA256,
                ),
            },
            activation_blocked_reason=(
                "Fury 159 is staged for live Windows/macOS audit; "
                "Core Manager activation unlocks after Wave 3 signoff"
            ),
        ),
    )
}

_SUBPROFILE_MARKERS = (
    ("Cookies",),
    ("Network", "Cookies"),
    ("Web Data",),
    ("Login Data",),
    ("History",),
    ("Local Storage",),
)
_STANDARD_SUBPROFILES = frozenset({"Default", "Guest Profile", "System Profile"})
CHROMIUM_RUNTIME_SYMLINKS = frozenset(
    {"SingletonLock", "SingletonCookie", "SingletonSocket", "RunningChromeVersion"}
)
_CHROME_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$")


def validate_subprofile_name(name: str) -> str:
    """Validate a single-segment Chromium subprofile directory name."""
    if not isinstance(name, str) or not name or name in (".", ".."):
        raise ValueError(f"Invalid Chromium profile directory name: {name!r}")
    if "/" in name or "\\" in name or "\x00" in name:
        raise ValueError(f"Invalid Chromium profile directory name: {name!r}")
    return name


def parse_chromium_switch(arg: str) -> tuple[str, str, bool, str] | None:
    """Parse a Chromium CLI switch (`--`, `-`, or `/` prefix) with lowercased switch name."""
    trimmed = arg.strip()
    if trimmed == "--":
        return None
    for prefix in ("--", "-", "/"):
        if trimmed.startswith(prefix) and len(trimmed) > len(prefix):
            name, has_eq, value = trimmed[len(prefix) :].partition("=")
            return prefix, name.lower(), has_eq, value
    return None


def requested_subprofiles(extra_args: tuple[str, ...] | list[str]) -> list[str]:
    """Validate Chromium CLI args and extract canonical --profile-directory subprofile names."""
    names: list[str] = []
    for arg in extra_args:
        if not isinstance(arg, str):
            raise ValueError(f"Unsupported non-string Chromium argument: {arg!r}")
        if arg != arg.strip():
            raise ValueError(
                f"Unsupported outer whitespace in Chromium argument {arg!r}; "
                "pass trimmed arguments without leading or trailing whitespace"
            )
        if arg == "--":
            raise ValueError(
                "Unsupported '--' argument terminator in Chromium arguments; "
                "pass explicit switches only"
            )
        parsed = parse_chromium_switch(arg)
        if parsed is None or parsed[1] != "profile-directory":
            continue
        if arg.startswith("--profile-directory="):
            names.append(validate_subprofile_name(parsed[3]))
        else:
            raise ValueError(
                "Unsupported '--profile-directory' argument spelling; "
                "pass '--profile-directory=<name>' instead"
            )
    if len(set(names)) > 1:
        raise ValueError(f"Ambiguous --profile-directory arguments {names!r}; refusing launch")
    return names


def _inspect_local_state(profile_dir: Path) -> tuple[str | None, set[str]]:
    """Read last_used and all referenced subprofile names from Chromium Local State."""
    local_state = profile_dir / "Local State"
    if local_state.is_symlink():
        raise ValueError(f"Refusing symlinked Local State: {local_state}")
    if not local_state.exists():
        return None, set()
    if not local_state.is_file():
        raise ValueError(f"Unexpected non-regular Local State: {local_state}")
    try:
        data = json.loads(local_state.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"Cannot inspect Chromium Local State ({local_state}): {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Malformed Chromium Local State JSON ({local_state})")
    prof_meta = data.get("profile")
    if prof_meta is None:
        return None, set()
    if not isinstance(prof_meta, dict):
        raise ValueError(f"Malformed Chromium Local State profile metadata ({local_state})")
    names: set[str] = set()
    last_used_val: str | None = None
    last_used = prof_meta.get("last_used")
    if last_used is not None:
        if not isinstance(last_used, str):
            raise ValueError(f"Malformed Local State profile.last_used ({local_state})")
        if last_used:
            last_used_val = validate_subprofile_name(last_used)
            names.add(last_used_val)
    info_cache = prof_meta.get("info_cache")
    if info_cache is not None:
        if not isinstance(info_cache, dict):
            raise ValueError(f"Malformed Local State profile.info_cache ({local_state})")
        for key in info_cache:
            names.add(validate_subprofile_name(key))
    return last_used_val, names


def local_state_subprofiles(profile_dir: Path) -> set[str]:
    """Read subprofile names referenced by Chromium Local State; raise ValueError on corruption/symlinks."""
    return _inspect_local_state(profile_dir)[1]


def is_guest_launch(extra_args: tuple[str, ...] | list[str]) -> bool:
    """Return True when canonical `--guest` is requested; reject ambiguous/non-canonical Guest spellings."""
    guest = False
    for arg in extra_args:
        if not isinstance(arg, str):
            continue
        parsed = parse_chromium_switch(arg)
        if parsed is None or parsed[1] != "guest":
            continue
        if arg == "--guest":
            guest = True
        else:
            raise ValueError(
                f"Unsupported '--guest' argument spelling {arg!r}; pass '--guest' instead"
            )
    return guest


def active_subprofile_name(
    profile_dir: Path,
    extra_args: tuple[str, ...] | list[str] = (),
) -> str | None:
    """Resolve the active subprofile for this launch, or None for Guest / unreadable Local State."""
    req_list = requested_subprofiles(extra_args)
    if is_guest_launch(extra_args):
        return None
    if req_list:
        return req_list[0]
    try:
        last_used, _ = _inspect_local_state(profile_dir)
    except ValueError:
        return None
    return last_used or "Default"


def is_standard_subprofile_name(name: str) -> bool:
    return name in _STANDARD_SUBPROFILES or name.startswith("Profile ")


def default_version(host: str | None = None) -> str:
    """Host-aware default Chrome build: Fury 158 on macOS arm64, pinned 148 elsewhere."""
    if host is None:
        try:
            host = host_platform()
        except UnsupportedPlatformError:
            return LEGACY_148_VERSION
    return FURY_158_VERSION if host in RELEASES[FURY_158_VERSION].assets else LEGACY_148_VERSION


def _has_subprofile_markers(sub_dir: Path) -> bool:
    found = False
    for parts in _SUBPROFILE_MARKERS:
        if parts[0] == "Network":
            net_dir = sub_dir / "Network"
            if net_dir.is_symlink():
                raise ValueError(f"Refusing symlinked profile marker: {net_dir}")
        marker = sub_dir.joinpath(*parts)
        if marker.is_symlink():
            raise ValueError(f"Refusing symlinked profile marker: {marker}")
        if marker.exists():
            found = True
    return found


def _classify_chrome_version(ver: object) -> str:
    if not isinstance(ver, str) or not _CHROME_VERSION_RE.fullmatch(ver):
        raise ValueError(
            f"Malformed Chromium version provenance {ver!r}; refusing implicit core selection"
        )
    major = ver.split(".", 1)[0]
    if major == "159":
        return FURY_159_VERSION
    if major == "158":
        return FURY_158_VERSION
    if major == "148":
        return LEGACY_148_VERSION
    raise ValueError(
        f"Unsupported or unrecognized Chromium version provenance {ver!r}; refusing implicit core selection"
    )


def infer_unbound_chrome_version(
    profile_dir: Path,
    *,
    default: str | None = None,
    extra_args: tuple[str, ...] | list[str] = (),
) -> str:
    """Resolve the core an unbound profile already belongs to; fail closed on conflict or corruption."""
    target = default or default_version()
    req_list = requested_subprofiles(extra_args)
    if profile_dir.is_symlink():
        raise ValueError(f"Refusing symlinked profile directory: {profile_dir}")
    if not profile_dir.exists():
        return target
    if not profile_dir.is_dir():
        raise ValueError(f"Unexpected non-directory profile path: {profile_dir}")

    root_version: str | None = None
    last_ver_file = profile_dir / "Last Version"
    if last_ver_file.is_symlink():
        raise ValueError(f"Refusing symlinked Last Version file: {last_ver_file}")
    if last_ver_file.exists():
        if not last_ver_file.is_file():
            raise ValueError(f"Unexpected non-regular Last Version file: {last_ver_file}")
        try:
            ver_txt = last_ver_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"Cannot inspect Last Version ({last_ver_file}): {exc}") from exc
        if not ver_txt:
            raise ValueError(f"Empty Chromium Last Version file ({last_ver_file})")
        root_version = ver_txt

    last_used, local_names = _inspect_local_state(profile_dir)
    active_subprofile = req_list[0] if req_list else (last_used or "Default")

    candidates = {"Default", active_subprofile} | local_names
    try:
        entries = sorted(profile_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        raise ValueError(f"Cannot inspect profile directory ({profile_dir}): {exc}") from exc
    for entry in entries:
        if entry.name in candidates or is_standard_subprofile_name(entry.name):
            if entry.is_symlink():
                raise ValueError(f"Refusing symlinked subprofile directory: {entry}")
            if entry.is_dir():
                candidates.add(entry.name)
        elif entry.is_symlink():
            if entry.name in CHROMIUM_RUNTIME_SYMLINKS:
                continue
            raise ValueError(
                f"Refusing unsupported symlinked profile entry (symbolic links are not allowed): {entry}"
            )
        elif entry.is_dir() and (
            (entry / "Preferences").is_symlink()
            or (entry / "Preferences").exists()
            or _has_subprofile_markers(entry)
        ):
            candidates.add(entry.name)

    has_markers = (profile_dir / "Local State").exists()
    sub_versions: dict[str, str] = {}
    sub_families: dict[str, str] = {}
    for sub_name in sorted(candidates):
        sub_dir = profile_dir / sub_name
        if sub_dir.is_symlink():
            raise ValueError(f"Refusing symlinked subprofile directory: {sub_dir}")
        if not sub_dir.exists():
            continue
        if not sub_dir.is_dir():
            raise ValueError(f"Unexpected non-directory profile subprofile: {sub_dir}")
        prefs_path = sub_dir / "Preferences"
        if prefs_path.is_symlink():
            raise ValueError(f"Refusing symlinked Preferences file: {prefs_path}")
        if prefs_path.exists():
            if not prefs_path.is_file():
                raise ValueError(f"Unexpected non-regular Preferences file: {prefs_path}")
            try:
                prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise ValueError(
                    f"Cannot inspect Chromium Preferences ({prefs_path}): {exc}"
                ) from exc
            if not isinstance(prefs, dict):
                raise ValueError(f"Malformed Chromium Preferences JSON ({prefs_path})")
            if "extensions" in prefs:
                exts = prefs["extensions"]
                if not isinstance(exts, dict):
                    raise ValueError(
                        f"Malformed Chromium Preferences extensions metadata ({prefs_path})"
                    )
                if "last_chrome_version" in exts:
                    last_ver = exts["last_chrome_version"]
                    sub_families[sub_name] = _classify_chrome_version(last_ver)
                    sub_versions[sub_name] = last_ver
        if _has_subprofile_markers(sub_dir):
            has_markers = True

    root_family = _classify_chrome_version(root_version) if root_version is not None else None
    all_families = ({root_family} if root_family else set()) | set(sub_families.values())

    if not all_families:
        return LEGACY_148_VERSION if has_markers else target
    if all_families == {LEGACY_148_VERSION}:
        return LEGACY_148_VERSION
    if len(all_families) == 1:
        only = next(iter(all_families))
        if only in FURY_VERSIONS and (
            root_family == only or sub_families.get(active_subprofile) == only
        ):
            return only
    if root_family in FURY_VERSIONS and sub_families.get(active_subprofile) == root_family:
        return root_family
    raise ValueError(
        f"Conflicting Chromium version provenance in {profile_dir} "
        f"(root={root_version!r}, active {active_subprofile!r}={sub_versions.get(active_subprofile)!r}); "
        "refusing ambiguous unbound launch"
    )


def get_release(version: str | None = None, *, host: str | None = None) -> Release:
    version = version or default_version(host)
    try:
        return RELEASES[version]
    except KeyError:
        raise ValueError(
            f"Unknown fingerprint-chromium version {version}; pinned: {', '.join(RELEASES)}"
        ) from None


def _under_rosetta() -> bool:
    """True for an x86_64 process translated by Rosetta on an Apple Silicon Mac."""
    try:
        out = subprocess.run(
            ["sysctl", "-n", "sysctl.proc_translated"], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return out.stdout.strip() == "1"


def _host_machine() -> str:
    machine = platform.machine().lower()
    # An x86_64 Python under Rosetta still runs on an arm64 Mac.
    if sys.platform == "darwin" and machine == "x86_64" and _under_rosetta():
        return "arm64"
    return machine


def host_platform(system: str | None = None, machine: str | None = None) -> str:
    """The asset key for this machine: windows-x64, linux-x64 or macos."""
    system = (system or sys.platform).lower()
    machine = (machine or _host_machine()).lower()
    if system.startswith("win"):
        if machine in ("amd64", "x86_64"):
            return "windows-x64"
    elif system.startswith("linux"):
        if machine in ("x86_64", "amd64"):
            return "linux-x64"
    # The macOS build is arm64 only (Mach-O thin); it cannot run on Intel Macs.
    elif system == "darwin" and machine in ("arm64", "aarch64"):
        return "macos"
    raise UnsupportedPlatformError(f"No fingerprint-chromium build for {system}/{machine}")


def host_os(system: str | None = None) -> str:
    """The persona platform name of this machine: windows, macos or linux."""
    system = (system or sys.platform).lower()
    if system.startswith("win"):
        return "windows"
    if system == "darwin":
        return "macos"
    return "linux"


DEFAULT_VERSION = default_version()
