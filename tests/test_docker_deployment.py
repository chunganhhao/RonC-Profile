import os
import pathlib
import runpy
import shutil
import subprocess
import time
from unittest.mock import MagicMock

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
CLEAN_LOCKS = DEPLOY / "clean-profile-locks.sh"
ENTRYPOINT = DEPLOY / "docker-entrypoint.sh"
PROBE = DEPLOY / "check-browser-assets.py"
OWNER_LOCK = ".ronc-profile-owner.lock"
STAGING_DIR = ".ronc-staged-deletes-internal-do-not-use-as-profile-name-reserved"

_SKIP_POSIX = pytest.mark.skipif(
    os.name == "nt" or shutil.which("sh") is None,
    reason="Docker entrypoint and lock cleanup run as POSIX shell scripts",
)


def _run_cleanup(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(CLEAN_LOCKS), *(str(arg) for arg in args)],
        capture_output=True,
        text=True,
        timeout=10,
    )


@_SKIP_POSIX
def test_cleanup_removes_only_stale_runtime_links(tmp_path):
    root = tmp_path / "data" / "camoufox_data"
    profile = root / "profile with space"
    default = profile / "Default"
    default.mkdir(parents=True)
    (default / "Preferences").write_text('{"keep": true}', encoding="utf-8")
    (default / "SingletonLock").symlink_to("nested-link-must-stay")
    (profile / "prefs.js").write_text("keep firefox prefs", encoding="utf-8")
    (profile / "compatibility.ini").write_text("keep browser version", encoding="utf-8")
    parentlock = profile / ".parentlock"
    parentlock.write_text("persistent native lock", encoding="utf-8")
    socket_target = tmp_path / "outside.socket"
    socket_target.write_bytes(b"do not delete this target")

    (profile / "SingletonLock").symlink_to("old-pod-host-3542")
    (profile / "SingletonCookie").symlink_to("1234567890")
    (profile / "SingletonSocket").symlink_to(socket_target)
    (profile / "lock").symlink_to("old-pod-host:+3542")

    hidden = root / ".hidden-profile"
    hidden.mkdir()
    (hidden / "SingletonLock").symlink_to("old-host-42")

    # Regular files/directories and persistent native locks are not stale links.
    regular = root / "regular-files"
    regular.mkdir()
    (regular / "SingletonCookie").write_text("not a symlink", encoding="utf-8")
    (regular / "lock").write_text("not a symlink", encoding="utf-8")
    (regular / "SingletonLock").mkdir()
    (regular / ".parentlock").write_text("keep", encoding="utf-8")
    (regular / "prefs.js").write_text("keep", encoding="utf-8")

    symlinked_parentlock = root / "symlinked-parentlock"
    symlinked_parentlock.mkdir()
    (symlinked_parentlock / ".parentlock").symlink_to(socket_target)

    # Interrupted transactions are owned by the application, not by this sweep.
    protected = [
        root / STAGING_DIR / "slot",
        root / ".deleting_0123456789abcdef0123456789abcdef",
        root / ".renaming_0123456789abcdef0123456789abcdef.json",
        root / ".importing_0123456789abcdef0123456789abcdef.json",
        root / ".import_abcdef12",
        root / ".ImPoRt_x",
        root / ".DELETING_abc",
        root / ".RONC-staged-deletes",
        root / ".RENAMING_xyz",
        root / ".importING_123",
        root / ".ronc-ſtaged-deletes-unicode",
    ]
    for directory in protected:
        directory.mkdir(parents=True)
        (directory / "SingletonLock").symlink_to("transaction-marker")
        (directory / "lock").symlink_to("transaction-marker")

    # A symlinked profile directory is never followed by the cleaner.
    outside_profile = tmp_path / "elsewhere"
    outside_profile.mkdir()
    (outside_profile / "SingletonLock").symlink_to("outside-marker")
    (outside_profile / "lock").symlink_to("outside-marker")
    linked_profile = root / "linked-profile"
    linked_profile.symlink_to(outside_profile, target_is_directory=True)

    result = _run_cleanup(root)
    assert result.returncode == 0, result.stderr
    assert f"removed {profile}/SingletonLock -> old-pod-host-3542" in result.stdout
    assert f"removed {profile}/SingletonCookie -> 1234567890" in result.stdout
    assert f"removed {profile}/SingletonSocket -> {socket_target}" in result.stdout
    assert f"removed {profile}/lock -> old-pod-host:+3542" in result.stdout
    assert "(5 removed)" in result.stdout
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lock"):
        assert not (profile / name).exists() and not (profile / name).is_symlink()
    assert not (hidden / "SingletonLock").is_symlink()

    # None of the profile data, targets, or non-runtime artifacts changed.
    assert (default / "Preferences").read_text(encoding="utf-8") == '{"keep": true}'
    assert (default / "SingletonLock").readlink() == pathlib.Path("nested-link-must-stay")
    assert (profile / "prefs.js").read_text(encoding="utf-8") == "keep firefox prefs"
    assert (profile / "compatibility.ini").read_text(encoding="utf-8") == "keep browser version"
    assert parentlock.read_text(encoding="utf-8") == "persistent native lock"
    assert socket_target.read_bytes() == b"do not delete this target"
    assert (regular / "SingletonCookie").read_text(encoding="utf-8") == "not a symlink"
    assert (regular / "lock").read_text(encoding="utf-8") == "not a symlink"
    assert (regular / "SingletonLock").is_dir()
    assert (regular / ".parentlock").read_text(encoding="utf-8") == "keep"
    assert (symlinked_parentlock / ".parentlock").is_symlink()
    assert (symlinked_parentlock / ".parentlock").readlink() == socket_target
    assert "leaving non-symlink" in result.stderr
    for directory in protected:
        assert (directory / "SingletonLock").readlink() == pathlib.Path("transaction-marker")
        assert (directory / "lock").readlink() == pathlib.Path("transaction-marker")
    assert linked_profile.is_symlink()
    assert (outside_profile / "SingletonLock").readlink() == pathlib.Path("outside-marker")
    assert (outside_profile / "lock").readlink() == pathlib.Path("outside-marker")

    second = _run_cleanup(root)
    assert second.returncode == 0, second.stderr
    assert "(0 removed)" in second.stdout
    assert "leaving non-symlink" in second.stderr
    assert "removed " not in second.stdout


@_SKIP_POSIX
def test_cleanup_rejects_bad_arguments_and_missing_roots(tmp_path):
    for args in ((), ("one", "two")):
        result = _run_cleanup(*args)
        assert result.returncode == 2
        assert "usage:" in result.stderr
    result = _run_cleanup(tmp_path / "does-not-exist")
    assert result.returncode == 2
    assert "missing or not writable" in result.stderr


@_SKIP_POSIX
@pytest.mark.skipif(shutil.which("flock") is None, reason="Entrypoint requires flock")
def test_entrypoint_cleans_before_exec_holds_volume_and_refuses_overlap(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for script in (ENTRYPOINT, CLEAN_LOCKS):
        shutil.copy2(script, bin_dir / script.name)
    entrypoint = bin_dir / ENTRYPOINT.name

    fake_app = bin_dir / "fake-app"
    fake_app.write_text(
        "#!/bin/sh\n"
        "printf 'started\\n' >> \"$FAKE_APP_MARKER\"\n"
        'while [ ! -e "$FAKE_APP_EXIT" ]; do sleep 0.05; done\n'
        "printf 'stopped\\n' >> \"$FAKE_APP_MARKER\"\n",
        encoding="utf-8",
    )
    fake_app.chmod(0o755)
    root = tmp_path / "data" / "camoufox_data"
    cache = tmp_path / "data" / ".cache"
    profile = root / "profile_name"
    profile.mkdir(parents=True)
    stale_lock = profile / "SingletonLock"
    stale_lock.symlink_to("old-pod-host-3542")
    (profile / "SingletonCookie").symlink_to("1234567890")
    (profile / "SingletonSocket").symlink_to("/tmp/old-placeholder/SingletonSocket")
    regular_cookie = profile / "SingletonCookie.keep"
    regular_cookie.write_text("keep", encoding="utf-8")

    marker = tmp_path / "app-marker"
    exit_first = tmp_path / "exit-first"
    env = os.environ.copy()
    env["HOME"] = str(root.parent)
    env["FOXPROFILE_DATA_DIR"] = str(root)
    env["XDG_CACHE_HOME"] = str(cache)
    env["RONC_PROFILE_PYTHON"] = shutil.which("true")
    env["FAKE_APP_MARKER"] = str(marker)
    env["FAKE_APP_EXIT"] = str(exit_first)

    first = subprocess.Popen(
        ["sh", str(entrypoint), str(fake_app)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and first.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists(), first.communicate(timeout=5)[0] if first.poll() is not None else ""
        assert first.poll() is None
        assert marker.read_text(encoding="utf-8") == "started\n"
        assert not stale_lock.exists() and not stale_lock.is_symlink()
        assert (root / OWNER_LOCK).is_file()
        assert (cache / "fpgen").is_dir()
        assert regular_cookie.read_text(encoding="utf-8") == "keep"

        marker2 = tmp_path / "second-marker"
        second_env = {**env, "FAKE_APP_MARKER": str(marker2), "FAKE_APP_EXIT": str(tmp_path / "x")}
        second = subprocess.run(
            ["sh", str(entrypoint), str(fake_app)],
            env=second_env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert second.returncode == 1
        assert "held by another running container" in second.stdout + second.stderr
        assert not marker2.exists()
        assert first.poll() is None

        exit_first.write_text("exit", encoding="utf-8")
        output, _ = first.communicate(timeout=10)
        assert first.returncode == 0
        assert output.count("[entrypoint] acquired profile data ownership:") == 1
        assert output.count("[profile-locks] done (3 removed)") == 1
        assert "stopped" in marker.read_text(encoding="utf-8").splitlines()

        exit_second = tmp_path / "exit-second"
        third_env = {
            **env,
            "FAKE_APP_MARKER": str(marker2),
            "FAKE_APP_EXIT": str(exit_second),
        }
        second_run = subprocess.Popen(
            ["sh", str(entrypoint), str(fake_app)],
            env=third_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            restart_deadline = time.monotonic() + 5
            while (
                not marker2.exists()
                and second_run.poll() is None
                and time.monotonic() < restart_deadline
            ):
                time.sleep(0.02)
            assert marker2.exists(), (
                second_run.communicate(timeout=5)[0] if second_run.poll() is not None else ""
            )
            assert second_run.poll() is None
            assert "started" in marker2.read_text(encoding="utf-8")
        finally:
            exit_second.write_text("exit", encoding="utf-8")
            if second_run.poll() is None:
                try:
                    second_run.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    second_run.kill()
                    second_run.communicate(timeout=5)
        assert second_run.returncode == 0
    finally:
        if first.poll() is None:
            exit_first.write_text("exit", encoding="utf-8")
            try:
                first.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                first.kill()
                first.communicate(timeout=5)


@_SKIP_POSIX
def test_entrypoint_refuses_missing_helper_or_symlinked_owner_lock(tmp_path):
    missing_dir = tmp_path / "missing-helper"
    missing_dir.mkdir()
    entry_without_helper = missing_dir / ENTRYPOINT.name
    shutil.copy2(ENTRYPOINT, entry_without_helper)
    root = tmp_path / "data" / "camoufox_data"
    cache = tmp_path / "data" / ".cache"
    profile = root / "profile_name"
    profile.mkdir(parents=True)
    (profile / "SingletonLock").symlink_to("old-host-42")
    env = {
        **os.environ,
        "HOME": str(root.parent),
        "FOXPROFILE_DATA_DIR": str(root),
        "XDG_CACHE_HOME": str(cache),
        "RONC_PROFILE_PYTHON": shutil.which("true"),
    }
    missing = subprocess.run(
        ["sh", str(entry_without_helper), shutil.which("true")],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if shutil.which("flock") is not None:
        assert missing.returncode == 1
        assert "profile-lock cleanup helper is missing" in missing.stdout + missing.stderr
        assert (profile / "SingletonLock").is_symlink()
    else:
        assert missing.returncode == 1
        assert "flock" in missing.stdout + missing.stderr

    unsafe_dir = tmp_path / "unsafe"
    unsafe_dir.mkdir()
    entry = unsafe_dir / ENTRYPOINT.name
    shutil.copy2(ENTRYPOINT, entry)
    shutil.copy2(CLEAN_LOCKS, unsafe_dir / CLEAN_LOCKS.name)
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched", encoding="utf-8")
    owner_link = root / OWNER_LOCK
    if owner_link.exists():
        owner_link.unlink()
    owner_link.symlink_to(outside)
    unsafe = subprocess.run(
        ["sh", str(entry), shutil.which("true")],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if shutil.which("flock") is not None:
        assert unsafe.returncode == 1
        assert "unsafe profile ownership lock path" in unsafe.stdout + unsafe.stderr
        assert outside.read_text(encoding="utf-8") == "untouched"
        assert owner_link.is_symlink()
        assert (profile / "SingletonLock").is_symlink()


@_SKIP_POSIX
def test_entrypoint_and_cleaner_refuse_redirected_root(tmp_path):
    home = tmp_path / "data"
    other = home / "other"
    profile = other / "item"
    profile.mkdir(parents=True)
    link = profile / "lock"
    link.symlink_to("keep")
    root = home / "camoufox_data"
    root.symlink_to(other, target_is_directory=True)
    for target in (str(root), f"{root}/", f"{root}/."):
        assert _run_cleanup(target).returncode == 2
    for target in (str(root), f"{root}/", str(other), ""):
        result = subprocess.run(
            ["sh", str(ENTRYPOINT), shutil.which("true")],
            env={
                **os.environ,
                "HOME": str(home),
                "FOXPROFILE_DATA_DIR": target,
                "XDG_CACHE_HOME": str(home / ".cache"),
                "RONC_PROFILE_PYTHON": shutil.which("true"),
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 1
        assert "unsafe profile root" in result.stdout
    assert not (other / OWNER_LOCK).exists()
    assert link.is_symlink()


@_SKIP_POSIX
def test_probe_checks_active_binary_model_and_database_metadata(tmp_path, monkeypatch):
    import maxminddb
    from camoucat import pkgman
    from camoucore import fpgen_model, geolocation

    # Exercise the release pin and the real launcher against an isolated Linux layout.
    pm = pkgman.PKGMAN
    monkeypatch.setattr(pm, "install_dir", tmp_path)
    monkeypatch.setattr(pm, "os_name", "lin")
    pin = pm.pins.load_pin()
    active = pm.multiversion.browsers_dir / pin.repo_name / pin.spec
    binary = active / pm.launch_files["lin"]
    model = MagicMock(return_value=True)
    monkeypatch.setattr(fpgen_model, "is_pinned", model)
    config = {"name": "example", "urls": {}}
    monkeypatch.setattr(geolocation, "MMDB_DIR", tmp_path)
    monkeypatch.setattr(geolocation, "load_geoip_config", lambda: config)
    check = runpy.run_path(str(PROBE))["main"]
    assert check() == 3
    active.mkdir(parents=True)
    (active / "version.json").write_text(
        f'{{"version":"{pin.version}","build":"{pin.build}"}}', encoding="utf-8"
    )
    with pytest.raises(SystemExit, match="Broken Camoucat"):
        check()
    binary.touch(mode=0o700)
    with pytest.raises(SystemExit, match="Broken Camoucat"):
        check()
    binary.write_bytes(b"synthetic")
    binary.chmod(0o600)
    with pytest.raises(SystemExit, match="Broken Camoucat"):
        check()
    binary.chmod(0o700)
    ini = active / "application.ini"
    valid = f"[App]\nVersion={pin.spec}\n"
    target = tmp_path / "other.ini"
    target.write_text(valid)
    ini.symlink_to(target)
    with pytest.raises(SystemExit, match="application.ini"):
        check()
    ini.unlink()
    with pytest.raises(SystemExit, match="application.ini"):
        check()
    for bad in ("bad ini", "[App]\nVersion=%", "[App]\nVersion=158.0.1-beta.41"):
        ini.write_text(bad)
        with pytest.raises(SystemExit, match="application.ini"):
            check()
    ini.write_text(valid)
    for version in ("ipv4", "ipv6"):
        geolocation.get_mmdb_path(version, config).write_bytes(b"truncated")
    assert check() == 3
    reader = MagicMock()
    monkeypatch.setattr(maxminddb, "open_database", reader)
    model.return_value = False
    assert check() == 3
    reader.assert_not_called()
    model.return_value = True
    assert check() == 0
    assert reader.return_value.__enter__.return_value.metadata.call_count == 2
    geolocation.get_mmdb_path("ipv6", config).unlink()
    assert check() == 3
    reader.reset_mock()
    config["urls"]["combined"] = "unused"
    geolocation.get_mmdb_path("ipv4", config).touch()
    assert check() == 0
    reader.assert_called_once_with(str(geolocation.get_mmdb_path("ipv4", config)))


@_SKIP_POSIX
@pytest.mark.skipif(shutil.which("flock") is None, reason="Entrypoint requires flock")
def test_entrypoint_triggers_fetch_only_when_readiness_check_fails(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for script in (ENTRYPOINT, CLEAN_LOCKS):
        shutil.copy2(script, bin_dir / script.name)
    entrypoint = bin_dir / ENTRYPOINT.name
    log_file = tmp_path / "stub-calls.log"
    stub_py = bin_dir / "stub-python"
    stub_py.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$*" >> "$STUB_LOG"\n'
        'case "$1" in\n'
        '    -m) exit "${FETCH_RC:-0}";;\n'
        "    */check-browser-assets.py)\n"
        '        if [ -e "$STUB_LOG.checked" ]; then exit "${POST_RC:-0}"; fi\n'
        '        touch "$STUB_LOG.checked"\n'
        '        exit "${CHECK_RC:-0}";;\n'
        "    *) exit 99;;\n"
        "esac\n",
        encoding="utf-8",
    )
    stub_py.chmod(0o755)

    root = tmp_path / "data" / "camoufox_data"
    cache = tmp_path / "data" / ".cache"
    root.parent.mkdir()
    base_env = {
        **os.environ,
        "HOME": str(root.parent),
        "GITHUB_TOKEN": "sentinel",
        "FOXPROFILE_DATA_DIR": str(root),
        "XDG_CACHE_HOME": str(cache),
        "RONC_PROFILE_PYTHON": str(stub_py),
        "STUB_LOG": str(log_file),
    }

    for before, fetch, after, expected in [
        (0, 0, 0, 0),  # warm
        (1, 0, 0, 1),  # broken same-version build
        (3, 0, 0, 0),  # successful repair
        (3, 0, 3, 1),  # fetch reported success but assets still missing
        (3, 0, 1, 1),  # fetch left a broken installed build (e.g. missing INI)
        (3, 7, 0, 7),  # fetch failed
    ]:
        log_file.unlink(missing_ok=True)
        log_file.with_suffix(".log.checked").unlink(missing_ok=True)
        result = subprocess.run(
            ["sh", str(entrypoint), "sh", "-c", 'test -z "${GITHUB_TOKEN+x}" && echo APP_OK'],
            env={
                **base_env,
                "CHECK_RC": str(before),
                "FETCH_RC": str(fetch),
                "POST_RC": str(after),
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == expected, result.stdout + result.stderr
        assert ("APP_OK" in result.stdout) == (expected == 0)
        calls = log_file.read_text(encoding="utf-8")
        assert calls.count("-m camoucat fetch") == int(before == 3)
        assert calls.count(PROBE.name) == 1 + int(before == 3 and fetch == 0)
    assert (cache / "fpgen").is_dir()


def test_dockerfile_persists_vault_cores_and_fpgen_and_keeps_tini_entrypoint():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for required in (
        "FOXPROFILE_TOTP_VAULT_FILE=/data/totp_vault.json",
        "FOXPROFILE_SECRETS_VAULT_FILE=/data/secrets_vault.json",
        "FOXPROFILE_CHROME_HOME=/data/.cache/foxprofile/chrome",
        "FOXPROFILE_CORE_HOME=/data/core-staging",
        "FOXPROFILE_CORE_BACKUP_HOME=/data/core-backups",
        "mkdir -p /data/.cache/fpgen",
        "ln -s /data/.cache/fpgen",
        "COPY deploy/docker-entrypoint.sh /usr/local/bin/ronc-profile-entrypoint",
        "COPY deploy/clean-profile-locks.sh /usr/local/bin/clean-profile-locks.sh",
        "RUN chmod 0755 /usr/local/bin/ronc-profile-entrypoint /usr/local/bin/clean-profile-locks.sh",
        "chmod 0644 /usr/local/bin/check-browser-assets.py",
        "RUN chmod -R a+rX /app/LICENSE /app/THIRD_PARTY_NOTICES.md /app/ronc_profile_mcp.py /app/chrome_engine /app/src",
        "\n        tini \\\n",
        "\n        util-linux \\\n",
        'ENTRYPOINT ["tini", "--", "/usr/local/bin/ronc-profile-entrypoint"]',
        'CMD ["/app/.venv/bin/python", "-m", "src.server"]',
    ):
        assert required in dockerfile, f"missing in Dockerfile: {required!r}"
    assert dockerfile.index("chmod -R a+rX") < dockerfile.index("USER ronc")
    assert "RONCPROFILE_LEASE_DIR" not in dockerfile
    assert "FOXPROFILE_LEASE_DIR" not in dockerfile
    for guide_name in ("docs/DEPLOY.md", "docs/DEPLOY.vi.md"):
        guide = (ROOT / guide_name).read_text(encoding="utf-8")
        assert "docker-buildx" in guide, f"missing docker-buildx in {guide_name}"


@_SKIP_POSIX
@pytest.mark.parametrize("guide_name", ["DEPLOY.md", "DEPLOY.vi.md"])
def test_first_install_preserves_existing_env(tmp_path, guide_name):
    guide = (ROOT / "docs" / guide_name).read_text(encoding="utf-8")
    start = guide.index("python3 - <<'PY' || exit 1")
    setup = guide[start : guide.index("\nPY\n", start) + 4]
    script = "umask 022\n" + setup + 'test "$(umask)" = 0022'
    env = tmp_path / ".env"
    subprocess.run(["sh", "-c", script], cwd=tmp_path, check=True)
    assert env.stat().st_mode & 0o777 == 0o600
    key, token = env.read_text().strip().split("=", 1)
    assert key == "RONCPROFILE_API_TOKEN" and len(token) >= 24
    env.write_text("keep me")
    env.chmod(0o644)
    assert subprocess.run(["sh", "-c", script], cwd=tmp_path).returncode != 0
    assert env.read_text() == "keep me"
    env.unlink()
    env.symlink_to("missing")
    assert subprocess.run(["sh", "-c", script], cwd=tmp_path).returncode != 0
    assert env.is_symlink() and not env.exists()


def test_docker_context_is_allowlisted():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    rules = [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert rules[0] == "**"
    assert all(rule.startswith("!") and "**" not in rule for rule in rules[1:])
    for required in (
        "requirements.txt",
        "deploy/docker-entrypoint.sh",
        "deploy/clean-profile-locks.sh",
        "deploy/check-browser-assets.py",
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
        "ronc_profile_mcp.py",
    ):
        assert f"!{required}" in rules
        assert required in dockerfile
    assert "COPY . " not in dockerfile
    for directory in ("src", "chrome_engine"):
        assert f"COPY {directory}/ ./{directory}/" in dockerfile
    assert "!src/assets/icon.png" in rules
    assert "!src/web/index.html" in rules


def test_compose_limits_exposure_and_does_not_forward_host_github_token():
    raw = (ROOT / "docker-compose.example.yml").read_text(encoding="utf-8")
    compose = yaml.safe_load(raw)
    svc = compose["services"]["ronc-profile"]
    assert svc["security_opt"] == ["no-new-privileges:true"]
    assert "ronc-data:/data" in svc["volumes"]
    assert all(p.startswith("127.0.0.1:") for p in svc["ports"])
    assert "GITHUB_TOKEN" not in str(svc)
    assert (
        'RONCPROFILE_API_TOKEN: "${RONCPROFILE_API_TOKEN-${FOXPROFILE_API_TOKEN:?Set RONCPROFILE_API_TOKEN in .env (at least 24 characters)}}"'
        in raw
    )
    assert 'RONCPROFILE_HEADLESS: "${RONCPROFILE_HEADLESS-${FOXPROFILE_HEADLESS:-virtual}}"' in raw
    assert (
        'RONCPROFILE_UPDATE_CHECK: "${RONCPROFILE_UPDATE_CHECK-${FOXPROFILE_UPDATE_CHECK:-true}}"'
        in raw
    )
    from src.api.auth import check_bind_safety
    from src.core.env import env_get

    blank_primary = env_get(
        "API_TOKEN",
        "",
        environ={
            "RONCPROFILE_API_TOKEN": "",
            "FOXPROFILE_API_TOKEN": "legacy-valid-token-at-least-24-chars",
        },
    )
    assert blank_primary == ""
    with pytest.raises(SystemExit):
        check_bind_safety("0.0.0.0", blank_primary)
    assert "env_file" not in svc


@_SKIP_POSIX
def test_compose_expressions_evaluate_dual_prefix_matrix_in_posix_sh():
    import re

    raw = (ROOT / "docker-compose.example.yml").read_text(encoding="utf-8")
    svc = yaml.safe_load(raw)["services"]["ronc-profile"]
    port_expr = svc["ports"][0]
    token_expr = svc["environment"]["RONCPROFILE_API_TOKEN"]
    headless_expr = svc["environment"]["RONCPROFILE_HEADLESS"]
    update_expr = svc["environment"]["RONCPROFILE_UPDATE_CHECK"]

    safe_expr = re.compile(r"^[A-Za-z0-9_:${}\-?. ()/]+$")
    for expr in (port_expr, token_expr, headless_expr, update_expr):
        assert safe_expr.fullmatch(expr) and "$(" not in expr, (
            f"Unexpected shell metacharacters in: {expr!r}"
        )

    def eval_expr(expr: str, **vars_map: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", "-c", f'printf "%s" "{expr}"'],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **vars_map},
            capture_output=True,
            text=True,
            timeout=5,
        )

    # RONCPROFILE_API_TOKEN: blank primary stays blank; unset primary falls back to non-empty legacy.
    res = eval_expr(token_expr, RONCPROFILE_API_TOKEN="prim-tok", FOXPROFILE_API_TOKEN="leg-tok")
    assert res.returncode == 0 and res.stdout == "prim-tok"
    res = eval_expr(token_expr, RONCPROFILE_API_TOKEN="", FOXPROFILE_API_TOKEN="leg-tok")
    assert res.returncode == 0 and res.stdout == ""
    res = eval_expr(token_expr, FOXPROFILE_API_TOKEN="leg-tok")
    assert res.returncode == 0 and res.stdout == "leg-tok"
    res = eval_expr(token_expr, FOXPROFILE_API_TOKEN="")
    assert res.returncode != 0 and "Set RONCPROFILE_API_TOKEN" in res.stderr
    res = eval_expr(token_expr)
    assert res.returncode != 0 and "Set RONCPROFILE_API_TOKEN" in res.stderr

    # RONCPROFILE_HEADLESS: blank primary stays blank instead of resurrecting legacy.
    res = eval_expr(headless_expr, RONCPROFILE_HEADLESS="false", FOXPROFILE_HEADLESS="true")
    assert res.returncode == 0 and res.stdout == "false"
    res = eval_expr(headless_expr, RONCPROFILE_HEADLESS="", FOXPROFILE_HEADLESS="true")
    assert res.returncode == 0 and res.stdout == ""
    res = eval_expr(headless_expr, FOXPROFILE_HEADLESS="true")
    assert res.returncode == 0 and res.stdout == "true"
    res = eval_expr(headless_expr)
    assert res.returncode == 0 and res.stdout == "virtual"

    # RONCPROFILE_UPDATE_CHECK: blank primary stays blank instead of resurrecting legacy.
    res = eval_expr(update_expr, RONCPROFILE_UPDATE_CHECK="false", FOXPROFILE_UPDATE_CHECK="true")
    assert res.returncode == 0 and res.stdout == "false"
    res = eval_expr(update_expr, RONCPROFILE_UPDATE_CHECK="", FOXPROFILE_UPDATE_CHECK="true")
    assert res.returncode == 0 and res.stdout == ""
    res = eval_expr(update_expr, FOXPROFILE_UPDATE_CHECK="false")
    assert res.returncode == 0 and res.stdout == "false"
    res = eval_expr(update_expr)
    assert res.returncode == 0 and res.stdout == "true"

    # ports[0]: blank primary intentionally falls back to legacy/8000 to avoid ephemeral binding.
    res = eval_expr(port_expr, RONCPROFILE_PORT="9000", FOXPROFILE_PORT="7000")
    assert res.returncode == 0 and res.stdout == "127.0.0.1:9000:8000"
    res = eval_expr(port_expr, RONCPROFILE_PORT="", FOXPROFILE_PORT="7000")
    assert res.returncode == 0 and res.stdout == "127.0.0.1:7000:8000"
    res = eval_expr(port_expr, RONCPROFILE_PORT="", FOXPROFILE_PORT="")
    assert res.returncode == 0 and res.stdout == "127.0.0.1:8000:8000"
    res = eval_expr(port_expr)
    assert res.returncode == 0 and res.stdout == "127.0.0.1:8000:8000"


@_SKIP_POSIX
def test_entrypoint_prefers_roncprofile_data_dir_with_legacy_fallback(tmp_path):
    """Entrypoint resolves RONCPROFILE_DATA_DIR first, falls back to FOXPROFILE_DATA_DIR, and rejects empty explicit values."""
    home = tmp_path / "home"
    data_dir = home / "camoufox_data"
    cache = home / ".cache"
    data_dir.mkdir(parents=True)
    (cache / "fpgen").mkdir(parents=True)
    print_env = tmp_path / "print_env.sh"
    print_env.write_text(
        '#!/bin/sh\nprintf "PRIMARY=%s\\nLEGACY_SET=%s\\n" "$RONCPROFILE_DATA_DIR" "${FOXPROFILE_DATA_DIR+yes}"\n',
        encoding="utf-8",
    )
    print_env.chmod(0o755)
    base = {
        **{
            k: v
            for k, v in os.environ.items()
            if k not in ("RONCPROFILE_DATA_DIR", "FOXPROFILE_DATA_DIR")
        },
        "HOME": str(home),
        "XDG_CACHE_HOME": str(cache),
        "RONC_PROFILE_PYTHON": shutil.which("true"),
    }

    if shutil.which("flock") is not None:
        # 1. Primary RONCPROFILE_DATA_DIR works and unsets legacy key.
        res_primary = subprocess.run(
            ["sh", str(ENTRYPOINT), str(print_env)],
            env={
                **base,
                "RONCPROFILE_DATA_DIR": str(data_dir),
                "FOXPROFILE_DATA_DIR": str(tmp_path / "ignored"),
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        assert f"PRIMARY={data_dir}" in res_primary.stdout
        assert "LEGACY_SET=\n" in res_primary.stdout

        # 2. Legacy FOXPROFILE_DATA_DIR falls back cleanly and exports RONCPROFILE_DATA_DIR.
        res_legacy = subprocess.run(
            ["sh", str(ENTRYPOINT), str(print_env)],
            env={**base, "FOXPROFILE_DATA_DIR": str(data_dir)},
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        assert f"PRIMARY={data_dir}" in res_legacy.stdout
        assert "LEGACY_SET=\n" in res_legacy.stdout

    # 3. Explicit empty RONCPROFILE_DATA_DIR wins over valid legacy path and fails closed.
    res_empty_primary = subprocess.run(
        ["sh", str(ENTRYPOINT), shutil.which("true")],
        env={**base, "RONCPROFILE_DATA_DIR": "", "FOXPROFILE_DATA_DIR": str(data_dir)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_empty_primary.returncode == 1
    assert "unsafe profile root" in res_empty_primary.stdout

    # 4. Explicit empty legacy FOXPROFILE_DATA_DIR fails closed when primary is unset.
    res_empty_legacy = subprocess.run(
        ["sh", str(ENTRYPOINT), shutil.which("true")],
        env={**base, "FOXPROFILE_DATA_DIR": ""},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_empty_legacy.returncode == 1
    assert "unsafe profile root" in res_empty_legacy.stdout


@_SKIP_POSIX
def test_dockerfile_legacy_defaults_remain_overridable_by_both_prefixes(tmp_path):
    """Baked FOXPROFILE_* defaults in Dockerfile must not shadow -e RONCPROFILE_* or -e FOXPROFILE_* overrides."""
    from src.core.env import env_get

    # Both primary and legacy overrides beat the image's baked FOXPROFILE_HEADLESS=virtual default.
    assert (
        env_get(
            "HEADLESS",
            "true",
            environ={"FOXPROFILE_HEADLESS": "virtual", "RONCPROFILE_HEADLESS": "false"},
        )
        == "false"
    )
    assert env_get("HEADLESS", "true", environ={"FOXPROFILE_HEADLESS": "false"}) == "false"

    home = tmp_path / "home"
    home.mkdir()
    cache = home / ".cache"
    cache.mkdir()
    base = {
        **{
            k: v
            for k, v in os.environ.items()
            if k not in ("RONCPROFILE_DATA_DIR", "FOXPROFILE_DATA_DIR")
        },
        "HOME": str(home),
        "XDG_CACHE_HOME": str(cache),
        "RONC_PROFILE_PYTHON": shutil.which("true"),
    }

    # Replacing the image's FOXPROFILE_DATA_DIR with an unexpected path still fails closed.
    res_legacy_redirect = subprocess.run(
        ["sh", str(ENTRYPOINT), shutil.which("true")],
        env={**base, "FOXPROFILE_DATA_DIR": str(tmp_path / "unexpected")},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_legacy_redirect.returncode == 1
    assert "unsafe profile root" in res_legacy_redirect.stdout

    # Passing RONCPROFILE_DATA_DIR=/unexpected alongside baked FOXPROFILE_DATA_DIR still fails closed.
    res_primary_redirect = subprocess.run(
        ["sh", str(ENTRYPOINT), shutil.which("true")],
        env={
            **base,
            "FOXPROFILE_DATA_DIR": str(home / "camoufox_data"),
            "RONCPROFILE_DATA_DIR": str(tmp_path / "unexpected"),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_primary_redirect.returncode == 1
    assert "unsafe profile root" in res_primary_redirect.stdout
