"""Cross-OS 1-click desktop shortcut and native app-icon installer.

    python -m src.desktop_shortcut [--port N] [--app-dir DIR] [--desktop|--no-desktop] [--dry-run]

Installs:
- macOS: native `RonC Profile.app` embedding the current Python venv with RC `.icns`.
- Windows: Start Menu (and optional Desktop) `RonC Profile.lnk` using `pythonw.exe` + `icon.ico`.
- Linux: `~/.local/share/applications/ronc-profile.desktop` (X11 + Wayland) + `icon.png`.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import plistlib
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path, PurePath

APP_NAME = "RonC Profile"
APP_COMMENT = "Dual-engine anti-detect browser profile manager"
LINUX_APP_ID = "ronc-profile"
MACOS_BUNDLE_ID = "com.ronc.profile.launcher"
MACOS_EXEC_NAME = "RonCProfile"


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _app_version(root: Path) -> str:
    from .core.version import APP_VERSION

    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        text = pyproject.read_text(encoding="utf-8", errors="ignore")
        match = re.search(r'^version\s*=\s*"([^"]+)"', text, flags=re.MULTILINE)
        if match:
            return match.group(1).strip()
    return APP_VERSION


def _validate_desktop_value(value: str) -> str:
    """Reject NUL and newline characters that would break or inject .desktop keys."""
    if any(ch in value for ch in ("\x00", "\n", "\r")):
        raise ValueError("Desktop entry values cannot contain NUL or newline characters")
    return value


def _escape_desktop_exec_arg(arg: str) -> str:
    """Escape a single argument according to the FreeDesktop Exec key specification."""
    _validate_desktop_value(arg)
    doubled = arg.replace("%", "%%")
    needs_quote = not doubled or any(
        ch in doubled
        for ch in (
            " ",
            "\t",
            '"',
            "'",
            "\\",
            ">",
            "<",
            "~",
            "|",
            "&",
            ";",
            "$",
            "*",
            "?",
            "#",
            "(",
            ")",
            "`",
        )
    )
    if not needs_quote:
        return doubled
    # FreeDesktop unescapes string-level backslashes before Exec quote parsing.
    escaped = (
        doubled.replace("\\", "\\\\\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{escaped}"'


def _ps_quote(value: str) -> str:
    """Return a PowerShell single-quoted string literal."""
    return "'" + value.replace("'", "''") + "'"


def _c_escape(value: str) -> str:
    """Escape a string for safe inclusion inside a C double-quoted literal."""
    out: list[str] = []
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 32 or ord(ch) == 127:
            out.append(f"\\{ord(ch):03o}")
        else:
            out.append(ch)
    return "".join(out)


def _resolve_windows_python(python_exe: Path) -> Path:
    """Prefer sibling pythonw.exe on Windows so launching hides the console window."""
    if python_exe.name.lower() == "python.exe":
        candidate = python_exe.with_name("pythonw.exe")
        if candidate.is_file():
            return candidate
    return python_exe


def render_linux_desktop_entry(root: PurePath, python_exe: PurePath, *, port: int = 0) -> str:
    """Render FreeDesktop .desktop entry matching GLib prgname `ronc-profile`."""
    icon_path = root / "src" / "assets" / "icon.png"
    cmd_parts = [str(python_exe), "-B", "-m", "src.webview_app"]
    if port > 0:
        cmd_parts.extend(["--port", str(port)])
    exec_line = " ".join(_escape_desktop_exec_arg(part) for part in cmd_parts)
    work_dir = _validate_desktop_value(str(root))
    icon_line = _validate_desktop_value(str(icon_path))
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.0\n"
        f"Name={APP_NAME}\n"
        f"Comment={APP_COMMENT}\n"
        f"Exec={exec_line}\n"
        f"Path={work_dir}\n"
        f"Icon={icon_line}\n"
        "Terminal=false\n"
        "Categories=Network;WebBrowser;Utility;\n"
        "StartupNotify=true\n"
        f"StartupWMClass={LINUX_APP_ID}\n"
    )


def build_windows_shortcut_script(
    shortcut_paths: list[Path],
    root: Path,
    python_exe: Path,
    *,
    port: int = 0,
) -> str:
    """Build a PowerShell script that creates Windows `.lnk` shortcuts via WScript.Shell."""
    target = _resolve_windows_python(python_exe)
    args = "-B -m src.webview_app" + (f" --port {port}" if port > 0 else "")
    icon_loc = f"{root / 'src' / 'assets' / 'icon.ico'},0"
    lines = [
        "$ErrorActionPreference = 'Stop'",
        "$ws = New-Object -ComObject WScript.Shell",
    ]
    for path in shortcut_paths:
        lines.extend(
            [
                f"$lnkDir = Split-Path -Parent {_ps_quote(str(path))}",
                "if ($lnkDir -and -not (Test-Path $lnkDir)) { New-Item -ItemType Directory -Path $lnkDir -Force | Out-Null }",
                f"$s = $ws.CreateShortcut({_ps_quote(str(path))})",
                f"$s.TargetPath = {_ps_quote(str(target))}",
                f"$s.Arguments = {_ps_quote(args)}",
                f"$s.WorkingDirectory = {_ps_quote(str(root))}",
                f"$s.IconLocation = {_ps_quote(icon_loc)}",
                f"$s.Description = {_ps_quote(APP_COMMENT)}",
                "$s.Save()",
            ]
        )
    return "\n".join(lines) + "\n"


def render_macos_info_plist(version: str) -> bytes:
    """Render Info.plist XML bytes for the native RonC Profile.app bundle."""
    data = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": APP_NAME,
        "CFBundleExecutable": MACOS_EXEC_NAME,
        "CFBundleIconFile": "applet",
        "CFBundleIdentifier": MACOS_BUNDLE_ID,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": APP_NAME,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": version,
        "CFBundleVersion": version,
        "LSMinimumSystemVersion": "12.0",
        "NSHighResolutionCapable": True,
        "NSDownloadsFolderUsageDescription": (
            "RonC Profile needs access to the RonCProfile folder to start the app."
        ),
        "NSLocalNetworkUsageDescription": (
            "RonC Profile connects to its local loopback control server."
        ),
    }
    return plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=True)


def render_macos_launcher_c(root: PurePath, python_exe: PurePath, *, port: int = 8000) -> str:
    """Render a minimal CPython-embedding Mach-O launcher so macOS binds the app identity."""
    c_repo = _c_escape(str(root))
    c_python = _c_escape(str(python_exe))
    if port > 0:
        argv_block = f"""    char *py_argv_port[] = {{
        (char *)VENV_PYTHON, "-B", "-m", "src.webview_app", "--port", "{port}"
    }};
    char *py_argv_auto[] = {{
        (char *)VENV_PYTHON, "-B", "-m", "src.webview_app"
    }};
    int listening = is_port_listening({port});
    int py_argc = listening ? 4 : 6;
    char **py_argv = listening ? py_argv_auto : py_argv_port;"""
    else:
        argv_block = """    char *py_argv_auto[] = {
        (char *)VENV_PYTHON, "-B", "-m", "src.webview_app"
    };
    int py_argc = 4;
    char **py_argv = py_argv_auto;"""
    return f"""#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>
#include <Python.h>

static const char *REPO_DIR = "{c_repo}";
static const char *VENV_PYTHON = "{c_python}";

static int is_port_listening(int port) {{
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return 0;
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    int res = connect(fd, (struct sockaddr *)&addr, sizeof(addr));
    close(fd);
    return res == 0;
}}

static void setup_path_env(void) {{
    const char *home = getenv("HOME");
    const char *cur = getenv("PATH");
    char buf[4096];
    snprintf(
        buf,
        sizeof(buf),
        "/opt/homebrew/bin:/usr/local/bin:%s/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin%s%s",
        home ? home : "",
        (cur && cur[0]) ? ":" : "",
        (cur && cur[0]) ? cur : ""
    );
    setenv("PATH", buf, 1);
}}

static void redirect_logs_if_gui(void) {{
    mkdir("logs", 0755);
    if (isatty(STDERR_FILENO)) return;
    int fd = open("logs/launcher.log", O_WRONLY | O_CREAT | O_APPEND, 0644);
    if (fd >= 0) {{
        dup2(fd, STDOUT_FILENO);
        dup2(fd, STDERR_FILENO);
        if (fd > STDERR_FILENO) close(fd);
    }}
}}

int main(int argc, char **argv) {{
    (void)argc;
    (void)argv;
    setup_path_env();
    if (chdir(REPO_DIR) != 0) {{
        fprintf(stderr, "RonC Profile: chdir(%s) failed: %s\\n", REPO_DIR, strerror(errno));
        return 1;
    }}
    redirect_logs_if_gui();

{argv_block}

    PyConfig config;
    PyConfig_InitPythonConfig(&config);
    config.write_bytecode = 0;

    PyStatus st = PyConfig_SetBytesString(&config, &config.program_name, VENV_PYTHON);
    if (!PyStatus_Exception(st)) st = PyConfig_SetBytesString(&config, &config.executable, VENV_PYTHON);
    if (!PyStatus_Exception(st)) st = PyConfig_SetBytesArgv(&config, py_argc, py_argv);
    if (!PyStatus_Exception(st)) st = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    if (PyStatus_Exception(st)) {{
        Py_ExitStatusException(st);
    }}
    return Py_RunMain();
}}
"""


def install_linux_shortcut(
    root: Path,
    python_exe: Path,
    *,
    app_dir: Path | None = None,
    desktop: bool = False,
    port: int = 0,
    dry_run: bool = False,
) -> list[Path]:
    """Write FreeDesktop `.desktop` launcher into app menu (and optionally Desktop)."""
    if app_dir is not None:
        base_dir = app_dir
    else:
        xdg_data = os.getenv("XDG_DATA_HOME")
        data_home = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
        base_dir = data_home / "applications"
    targets = [base_dir / f"{LINUX_APP_ID}.desktop"]
    if desktop and app_dir is None:
        targets.append(Path.home() / "Desktop" / f"{LINUX_APP_ID}.desktop")
    if dry_run:
        return targets

    content = render_linux_desktop_entry(root, python_exe, port=port)
    for target in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(target, 0o755)
    updater = shutil.which("update-desktop-database")
    if updater:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run([updater, str(base_dir)], check=False, capture_output=True, timeout=10)
    return targets


def install_windows_shortcut(
    root: Path,
    python_exe: Path,
    *,
    app_dir: Path | None = None,
    desktop: bool = True,
    port: int = 0,
    dry_run: bool = False,
) -> list[Path]:
    """Create Windows Start Menu (and optional Desktop) `.lnk` shortcuts via PowerShell."""
    if app_dir is not None:
        targets = [app_dir / f"{APP_NAME}.lnk"]
    else:
        appdata = os.getenv("APPDATA")
        start_menu = (
            Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
            if appdata
            else Path.home()
            / "AppData"
            / "Roaming"
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
        )
        targets = [start_menu / f"{APP_NAME}.lnk"]
        if desktop:
            targets.append(Path.home() / "Desktop" / f"{APP_NAME}.lnk")
    if dry_run:
        return targets

    ps_exe = shutil.which("powershell") or "powershell"
    script = build_windows_shortcut_script(targets, root, python_exe, port=port)
    subprocess.run(
        [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return targets


def _build_macos_icns(png_path: Path, out_icns: Path) -> None:
    sips = shutil.which("sips")
    iconutil = shutil.which("iconutil")
    if not sips or not iconutil:
        raise RuntimeError("macOS icon tools (sips/iconutil) are required to build applet.icns.")
    with tempfile.TemporaryDirectory(prefix="ronc_icns_") as tmp:
        iconset = Path(tmp) / "RonC.iconset"
        iconset.mkdir()
        for size in (16, 32, 128, 256, 512):
            for scale, suffix in ((1, ""), (2, "@2x")):
                px = size * scale
                dest = iconset / f"icon_{size}x{size}{suffix}.png"
                subprocess.run(
                    [sips, "-z", str(px), str(px), str(png_path), "--out", str(dest)],
                    check=True,
                    capture_output=True,
                    timeout=20,
                )
        subprocess.run(
            [iconutil, "-c", "icns", str(iconset), "-o", str(out_icns)],
            check=True,
            capture_output=True,
            timeout=20,
        )


def _find_macos_python_build_flags() -> tuple[Path, list[str]]:
    clang = shutil.which("clang")
    if not clang:
        raise RuntimeError("clang is required to build RonC Profile.app (xcode-select --install).")
    inc_raw = sysconfig.get_config_var("INCLUDEPY")
    lib_raw = sysconfig.get_config_var("LIBDIR")
    ldlib = sysconfig.get_config_var("LDLIBRARY") or ""
    if not inc_raw or not (Path(inc_raw) / "Python.h").is_file():
        raise RuntimeError(
            f"Missing Python embedding headers: {Path(inc_raw) / 'Python.h' if inc_raw else 'INCLUDEPY'}"
        )
    inc_dir = Path(inc_raw)

    # Case A: shared libpython*.dylib in LIBDIR (uv, conda, pyenv, etc.)
    if lib_raw and ldlib.endswith(".dylib") and (Path(lib_raw) / ldlib).is_file():
        lib_dir = Path(lib_raw)
        # Prefer a minor-version symlink sibling (e.g. uv's cpython-3.12-macos-*) over a patch path.
        py_base = lib_dir.parent
        minor_tag = f"cpython-{sys.version_info.major}.{sys.version_info.minor}-"
        if py_base.parent.is_dir():
            for sibling in py_base.parent.iterdir():
                if sibling.is_symlink() and sibling.name.startswith(minor_tag):
                    with contextlib.suppress(OSError, ValueError):
                        if sibling.resolve() == py_base.resolve():
                            cand_inc = sibling / inc_dir.relative_to(py_base)
                            cand_lib = sibling / lib_dir.relative_to(py_base)
                            if (cand_inc / "Python.h").is_file() and (cand_lib / ldlib).is_file():
                                inc_dir, lib_dir = cand_inc, cand_lib
                            break
        link_name = ldlib.removeprefix("lib").removesuffix(".dylib")
        return inc_dir, [f"-L{lib_dir}", f"-l{link_name}", f"-Wl,-rpath,{lib_dir}"]

    # Case B: macOS Python.framework build (python.org, GitHub Actions, Homebrew, Xcode)
    candidates: list[Path] = []
    fw_prefix = sysconfig.get_config_var("PYTHONFRAMEWORKPREFIX")
    if fw_prefix and ldlib:
        candidates.append(Path(fw_prefix) / ldlib)
    if lib_raw and ldlib:
        lib_dir = Path(lib_raw)
        candidates.append(lib_dir / ldlib)
        candidates.append(lib_dir.parent / Path(ldlib).name)
    if lib_raw:
        candidates.append(
            Path(lib_raw) / f"libpython{sys.version_info.major}.{sys.version_info.minor}.dylib"
        )
    seen: set[Path] = set()
    for cand in candidates:
        if cand in seen or cand.suffix == ".a":
            continue
        seen.add(cand)
        if cand.is_file():
            return inc_dir, [str(cand), f"-Wl,-rpath,{cand.parent}"]

    raise RuntimeError(
        "Current Python does not expose a shared libpython or Python.framework + headers for embedding."
    )


def install_macos_app(
    root: Path,
    python_exe: Path,
    *,
    app_dir: Path | None = None,
    port: int = 8000,
    dry_run: bool = False,
) -> list[Path]:
    """Build and register a native macOS `RonC Profile.app` bundle."""
    if app_dir is not None:
        base_dir = app_dir
    else:
        apps = Path("/Applications")
        base_dir = apps if os.access(apps, os.W_OK) else Path.home() / "Applications"
    app_path = base_dir / f"{APP_NAME}.app"
    if dry_run:
        return [app_path]

    icon_png = root / "src" / "assets" / "icon.png"
    if not icon_png.is_file():
        raise RuntimeError(f"Missing app icon: {icon_png}")

    inc_dir, link_args = _find_macos_python_build_flags()
    contents = app_path / "Contents"
    macos_dir = contents / "MacOS"
    res_dir = contents / "Resources"
    exec_path = macos_dir / MACOS_EXEC_NAME
    icns_path = res_dir / "applet.icns"

    base_dir.mkdir(parents=True, exist_ok=True)
    backup_path = base_dir / f".{APP_NAME}.app.bak.{os.getpid()}"
    with tempfile.TemporaryDirectory(prefix=".ronc_app_build_", dir=base_dir) as tmp:
        stage_app = Path(tmp) / f"{APP_NAME}.app"
        stage_contents = stage_app / "Contents"
        (stage_contents / "MacOS").mkdir(parents=True)
        (stage_contents / "Resources").mkdir(parents=True)
        c_file = Path(tmp) / "RonCProfile.c"
        c_file.write_text(render_macos_launcher_c(root, python_exe, port=port), encoding="utf-8")
        subprocess.run(
            [
                shutil.which("clang") or "clang",
                "-O2",
                "-Wall",
                "-Wextra",
                f"-I{inc_dir}",
                *link_args,
                str(c_file),
                "-o",
                str(stage_contents / "MacOS" / MACOS_EXEC_NAME),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        os.chmod(stage_contents / "MacOS" / MACOS_EXEC_NAME, 0o755)
        _build_macos_icns(icon_png, stage_contents / "Resources" / "applet.icns")
        (stage_contents / "Info.plist").write_bytes(render_macos_info_plist(_app_version(root)))
        (stage_contents / "PkgInfo").write_bytes(b"APPL????")

        codesign = shutil.which("codesign")
        if codesign:
            subprocess.run(
                [codesign, "--force", "--deep", "--sign", "-", str(stage_app)],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )

        if backup_path.is_symlink() or backup_path.is_file():
            backup_path.unlink()
        elif backup_path.exists():
            shutil.rmtree(backup_path)

        had_existing = app_path.exists() or app_path.is_symlink()
        if had_existing:
            os.rename(app_path, backup_path)
        try:
            os.rename(stage_app, app_path)
        except Exception:
            if had_existing and (backup_path.exists() or backup_path.is_symlink()):
                with contextlib.suppress(OSError):
                    os.rename(backup_path, app_path)
            raise
        if had_existing:
            if backup_path.is_symlink() or backup_path.is_file():
                backup_path.unlink()
            elif backup_path.exists():
                shutil.rmtree(backup_path)

    # Ensure expected paths exist after move.
    if not exec_path.is_file() or not icns_path.is_file():
        raise RuntimeError(f"Incomplete app bundle at {app_path}")

    lsregister = Path(
        "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
        "LaunchServices.framework/Support/lsregister"
    )
    if lsregister.is_file():
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run([str(lsregister), "-f", str(app_path)], check=False, timeout=10)
    return [app_path]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install a 1-click RonC Profile desktop shortcut/app bundle with the RC icon."
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Optional fixed loopback port (default: 8000 on macOS, auto on Windows/Linux)",
    )
    parser.add_argument(
        "--app-dir",
        type=Path,
        default=None,
        help="Custom destination directory for the .app / .desktop / .lnk output",
    )
    desk_group = parser.add_mutually_exclusive_group()
    desk_group.add_argument(
        "--desktop",
        dest="desktop",
        action="store_true",
        help="Also place a shortcut on the Desktop (default on Windows)",
    )
    desk_group.add_argument(
        "--no-desktop",
        dest="desktop",
        action="store_false",
        help="Do not place a shortcut on the Desktop",
    )
    parser.set_defaults(desktop=None)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print target shortcut path(s) without creating or modifying files",
    )
    args = parser.parse_args(argv)

    if args.port is not None and (args.port < 0 or args.port > 65535):
        parser.error("--port must be 0 or between 1 and 65535")

    root = repo_root()
    python_exe = Path(sys.executable)
    try:
        if sys.platform == "darwin":
            port = 8000 if args.port is None else args.port
            created = install_macos_app(
                root, python_exe, app_dir=args.app_dir, port=port, dry_run=args.dry_run
            )
        elif sys.platform == "win32":
            port = 0 if args.port is None else args.port
            desktop = True if args.desktop is None else args.desktop
            created = install_windows_shortcut(
                root,
                python_exe,
                app_dir=args.app_dir,
                desktop=desktop,
                port=port,
                dry_run=args.dry_run,
            )
        elif sys.platform.startswith("linux"):
            port = 0 if args.port is None else args.port
            desktop = False if args.desktop is None else args.desktop
            created = install_linux_shortcut(
                root,
                python_exe,
                app_dir=args.app_dir,
                desktop=desktop,
                port=port,
                dry_run=args.dry_run,
            )
        else:
            print(f"Unsupported platform: {sys.platform}", file=sys.stderr)
            return 1
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        msg = f"{exc}: {detail}" if detail else str(exc)
        print(f"Failed to install desktop shortcut: {msg}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Failed to install desktop shortcut: {exc}", file=sys.stderr)
        return 1

    prefix = "Would install" if args.dry_run else "Installed"
    for path in created:
        print(f"{prefix}: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
