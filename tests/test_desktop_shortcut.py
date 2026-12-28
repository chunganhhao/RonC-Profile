"""Tests for the cross-OS 1-click desktop shortcut and icon installer."""

from __future__ import annotations

import os
import plistlib
import shutil
import stat
import subprocess
import sys
from pathlib import Path, PurePosixPath
from unittest.mock import Mock

import pytest

from src import desktop_shortcut


def test_linux_desktop_entry_and_install(tmp_path):
    posix_root = PurePosixPath("/tmp/My Repo (Test)")
    posix_py = posix_root / ".venv" / "bin" / "python"
    entry = desktop_shortcut.render_linux_desktop_entry(posix_root, posix_py, port=8000)
    assert "Name=RonC Profile\n" in entry
    assert "StartupWMClass=ronc-profile\n" in entry
    assert "Terminal=false\n" in entry
    assert f"Icon={posix_root / 'src' / 'assets' / 'icon.png'}\n" in entry
    assert f'Exec="{posix_py}" -B -m src.webview_app --port 8000\n' in entry

    for bad in ("bad\npath", "bad\rpath", "bad\x00path"):
        with pytest.raises(ValueError):
            desktop_shortcut.render_linux_desktop_entry(PurePosixPath("/tmp") / bad, posix_py)
        with pytest.raises(ValueError):
            desktop_shortcut.render_linux_desktop_entry(posix_root, PurePosixPath("/tmp") / bad)

    # FreeDesktop spec: string-level unescaping precedes Exec quote parsing (\\ -> \\\\).
    bs_entry = desktop_shortcut.render_linux_desktop_entry(
        PurePosixPath("/tmp/a\\b"), PurePosixPath("/tmp/c\\py")
    )
    assert "c\\\\\\\\py" in bs_entry

    out_dir = tmp_path / "apps"
    created = desktop_shortcut.install_linux_shortcut(posix_root, posix_py, app_dir=out_dir, port=0)
    assert created == [out_dir / "ronc-profile.desktop"]
    content = created[0].read_text(encoding="utf-8")
    assert "--port" not in content
    if os.name == "posix":
        assert stat.S_IMODE(created[0].stat().st_mode) == 0o755


def test_linux_xdg_data_home(tmp_path, monkeypatch):
    xdg = tmp_path / "xdg-data"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    created = desktop_shortcut.install_linux_shortcut(
        tmp_path, tmp_path / "py", desktop=False, dry_run=True
    )
    assert created == [xdg / "applications" / "ronc-profile.desktop"]


def test_windows_shortcut_script_and_pythonw_resolution(tmp_path, monkeypatch):
    root = tmp_path / "O'Brien Repo"
    venv = root / ".venv" / "Scripts"
    venv.mkdir(parents=True)
    py_exe = venv / "python.exe"
    pyw_exe = venv / "pythonw.exe"
    py_exe.write_bytes(b"")
    pyw_exe.write_bytes(b"")

    lnk = tmp_path / "Start Menu" / "RonC Profile.lnk"
    script = desktop_shortcut.build_windows_shortcut_script([lnk], root, py_exe, port=8000)
    assert "pythonw.exe" in script
    assert "O''Brien Repo" in script
    assert "icon.ico,0" in script
    assert "-B -m src.webview_app --port 8000" in script

    dry = desktop_shortcut.install_windows_shortcut(root, py_exe, app_dir=tmp_path, dry_run=True)
    assert dry == [tmp_path / "RonC Profile.lnk"]

    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    no_desk = desktop_shortcut.install_windows_shortcut(root, py_exe, desktop=False, dry_run=True)
    assert no_desk == [
        tmp_path
        / "Roaming"
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "RonC Profile.lnk"
    ]

    run_mock = Mock()
    monkeypatch.setattr(desktop_shortcut.subprocess, "run", run_mock)
    monkeypatch.setattr(desktop_shortcut.shutil, "which", lambda _name: "powershell.exe")
    installed = desktop_shortcut.install_windows_shortcut(root, py_exe, app_dir=tmp_path)
    assert installed == [tmp_path / "RonC Profile.lnk"]
    assert run_mock.call_count == 1
    assert run_mock.call_args.args[0][0] == "powershell.exe"


def test_macos_plist_and_c_source_generation():
    raw_plist = desktop_shortcut.render_macos_info_plist("2.6.1")
    parsed = plistlib.loads(raw_plist)
    assert parsed["CFBundleName"] == "RonC Profile"
    assert parsed["CFBundleDisplayName"] == "RonC Profile"
    assert parsed["CFBundleExecutable"] == "RonCProfile"
    assert parsed["CFBundleIconFile"] == "applet"
    assert parsed["CFBundleIdentifier"] == "com.ronc.profile.launcher"
    assert parsed["CFBundleShortVersionString"] == "2.6.1"
    assert parsed["NSHighResolutionCapable"] is True

    c_src = desktop_shortcut.render_macos_launcher_c(
        PurePosixPath('/tmp/RonC "Quoted" Repo'),
        PurePosixPath('/tmp/RonC "Quoted" Repo/.venv/bin/python'),
        port=8000,
    )
    assert 'REPO_DIR = "/tmp/RonC \\"Quoted\\" Repo";' in c_src
    assert 'VENV_PYTHON = "/tmp/RonC \\"Quoted\\" Repo/.venv/bin/python";' in c_src
    assert "is_port_listening(8000)" in c_src
    assert "Py_InitializeFromConfig(&config)" in c_src

    c_auto = desktop_shortcut.render_macos_launcher_c(
        PurePosixPath("/tmp/r"), PurePosixPath("/tmp/py"), port=0
    )
    assert '"--port"' not in c_auto


def test_macos_real_app_bundle_build_in_tmp(tmp_path):
    if sys.platform != "darwin":
        pytest.skip("macOS .app build test runs on darwin only")
    if not all(shutil.which(cmd) for cmd in ("clang", "sips", "iconutil", "codesign")):
        pytest.skip("macOS build tools (clang/sips/iconutil/codesign) unavailable")

    created = desktop_shortcut.install_macos_app(
        desktop_shortcut.repo_root(),
        Path(sys.executable),
        app_dir=tmp_path,
        port=8000,
    )
    app_path = tmp_path / "RonC Profile.app"
    assert created == [app_path]
    assert (app_path / "Contents" / "MacOS" / "RonCProfile").is_file()
    assert (app_path / "Contents" / "Resources" / "applet.icns").is_file()
    info = plistlib.loads((app_path / "Contents" / "Info.plist").read_bytes())
    assert info["CFBundleName"] == "RonC Profile"
    verify = subprocess.run(
        ["codesign", "--verify", "--verbose=2", str(app_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify.returncode == 0, verify.stderr


def test_macos_app_replace_rolls_back_on_rename_failure(tmp_path, monkeypatch):
    existing = tmp_path / "RonC Profile.app"
    existing.mkdir()
    sentinel = existing / "sentinel.txt"
    sentinel.write_text("KEEP_ME", encoding="utf-8")

    monkeypatch.setattr(
        desktop_shortcut,
        "_find_macos_python_build_flags",
        lambda: (tmp_path, [f"-L{tmp_path}", "-lpython3.12"]),
    )
    monkeypatch.setattr(
        desktop_shortcut, "_build_macos_icns", lambda _src, dst: dst.write_bytes(b"icns")
    )

    def _fake_run(cmd, *_a, **_kw):
        if "-o" in cmd:
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"bin")

    monkeypatch.setattr(desktop_shortcut.shutil, "which", lambda _name: None)
    monkeypatch.setattr(desktop_shortcut.subprocess, "run", _fake_run)

    real_rename = os.rename
    calls = {"n": 0}

    def _fail_second_rename(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real_rename(src, dst)

    monkeypatch.setattr(desktop_shortcut.os, "rename", _fail_second_rename)

    with pytest.raises(OSError, match="disk full"):
        desktop_shortcut.install_macos_app(
            desktop_shortcut.repo_root(),
            Path(sys.executable),
            app_dir=tmp_path,
            port=8000,
        )
    assert sentinel.read_text(encoding="utf-8") == "KEEP_ME"


def test_find_macos_python_build_flags_framework_and_relocated(tmp_path, monkeypatch):
    inc_dir = tmp_path / "Headers"
    inc_dir.mkdir()
    (inc_dir / "Python.h").write_text("", encoding="utf-8")

    fw_prefix = tmp_path / "Frameworks"
    fw_ver = fw_prefix / "Python.framework" / "Versions" / "3.12"
    fw_bin = fw_ver / "Python"
    fw_bin.parent.mkdir(parents=True)
    fw_bin.write_bytes(b"")
    fw_lib = fw_ver / "lib"
    fw_lib.mkdir()

    monkeypatch.setattr(desktop_shortcut.shutil, "which", lambda _name: "/usr/bin/clang")

    # Standard framework build via PYTHONFRAMEWORKPREFIX / LDLIBRARY.
    cfg = {
        "INCLUDEPY": str(inc_dir),
        "LIBDIR": str(fw_lib),
        "LDLIBRARY": "Python.framework/Versions/3.12/Python",
        "PYTHONFRAMEWORKPREFIX": str(fw_prefix),
    }
    monkeypatch.setattr(desktop_shortcut.sysconfig, "get_config_var", lambda k: cfg.get(k))
    got_inc, got_args = desktop_shortcut._find_macos_python_build_flags()
    assert got_inc == inc_dir
    assert got_args == [str(fw_bin), f"-Wl,-rpath,{fw_bin.parent}"]

    # Relocated framework fallback via LIBDIR.parent / Path(LDLIBRARY).name.
    cfg["PYTHONFRAMEWORKPREFIX"] = str(tmp_path / "missing")
    got_inc, got_args = desktop_shortcut._find_macos_python_build_flags()
    assert got_inc == inc_dir
    assert got_args == [str(fw_bin), f"-Wl,-rpath,{fw_bin.parent}"]

    # Static archive only must fail loudly.
    static_lib = fw_lib / "libpython3.12.a"
    static_lib.write_bytes(b"")
    cfg["LDLIBRARY"] = "libpython3.12.a"
    with pytest.raises(RuntimeError, match="does not expose a shared libpython"):
        desktop_shortcut._find_macos_python_build_flags()


def test_cli_dry_run(tmp_path, capsys):
    rc = desktop_shortcut.main(["--app-dir", str(tmp_path), "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Would install:" in out
    assert str(tmp_path) in out
