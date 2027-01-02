from __future__ import annotations

import importlib
import json
import sys
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from chrome_engine import fetch
from src.api import app, auth
from src.core.container import Container
from src.services.browser import cores, fingerprint

_ALIAS_KEY = "camoucat."
_AUTH_TOKEN = "t" * 32


def _stage_fake_camoufox(tmp_path: Path, version: str, app_version: str) -> Path:
    release = cores.CAMOUFOX_RELEASES[version]
    asset = cores._host_asset("camoufox", release)
    rel_dir = tmp_path / "staging" / "camoufox" / version
    exe = rel_dir / asset.executable
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"fake camoufox binary for import race test")
    ini_dir = exe.parent.parent / "Resources" if exe.parent.name == "MacOS" else exe.parent
    ini_dir.mkdir(parents=True, exist_ok=True)
    (ini_dir / "application.ini").write_text(
        f"[App]\nVersion={app_version}\n",
        encoding="utf-8",
    )
    (rel_dir / fetch.MARKER).write_text(
        json.dumps(
            {
                "version": version,
                "sha256": asset.sha256,
                "executable": asset.executable,
            }
        ),
        encoding="utf-8",
    )
    return exe


def _alias_finders() -> list[object]:
    return [f for f in sys.meta_path if getattr(f, "camoucore_alias", None) == _ALIAS_KEY]


def _unload_camoucat() -> None:
    for name in [k for k in list(sys.modules) if k == "camoucat" or k.startswith("camoucat.")]:
        sys.modules.pop(name, None)
    sys.meta_path[:] = [
        f for f in sys.meta_path if getattr(f, "camoucore_alias", None) != _ALIAS_KEY
    ]


def _snapshot_import_state() -> tuple[dict[str, object], list[object]]:
    saved_modules = {
        k: v for k, v in sys.modules.items() if k == "camoucat" or k.startswith("camoucat.")
    }
    return saved_modules, list(sys.meta_path)


def _restore_import_state(saved_modules: dict[str, object], saved_meta_path: list[object]) -> None:
    for name in [k for k in list(sys.modules) if k == "camoucat" or k.startswith("camoucat.")]:
        sys.modules.pop(name, None)
    sys.modules.update(saved_modules)
    sys.meta_path[:] = saved_meta_path
    # Never leave duplicate _Alias finders behind even if a test mutated meta_path.
    seen = False
    deduped: list[object] = []
    for finder in sys.meta_path:
        if getattr(finder, "camoucore_alias", None) == _ALIAS_KEY:
            if seen:
                continue
            seen = True
        deduped.append(finder)
    sys.meta_path[:] = deduped


def _isolate_env(tmp_path: Path, monkeypatch) -> Path:
    cache_root = tmp_path / "empty-caches"
    cache_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FOXPROFILE_CORE_HOME", str(tmp_path / "staging"))
    monkeypatch.setenv("FOXPROFILE_CORE_BACKUP_HOME", str(tmp_path / "backups"))
    monkeypatch.delenv("RONCPROFILE_CHROME_HOME", raising=False)
    monkeypatch.setenv("FOXPROFILE_CHROME_HOME", str(tmp_path / "chrome-installed"))
    monkeypatch.delenv("CAMOUCAT_EXECUTABLE_PATH", raising=False)
    monkeypatch.delenv("CAMOUFOX_EXECUTABLE_PATH", raising=False)
    monkeypatch.setattr(fetch, "installed_executable", lambda: None)
    monkeypatch.setattr(cores, "_stack", lambda: dict(cores.PAIRED_STACK))
    monkeypatch.setattr(app, "API_TOKEN", _AUTH_TOKEN)
    monkeypatch.setattr(auth, "API_TOKEN", _AUTH_TOKEN)

    import camoucore.product as camoucore_product

    monkeypatch.setattr(
        camoucore_product,
        "user_cache_dir",
        lambda name: str(cache_root / name),
    )
    return cache_root


def test_concurrent_cold_start_api_and_fingerprint_no_alias_race(tmp_path, monkeypatch):
    cache_root = _isolate_env(tmp_path, monkeypatch)
    _stage_fake_camoufox(tmp_path, cores.CAMOUFOX_VERSION, cores.CAMOUFOX_VERSION)
    headers = {"Authorization": f"Bearer {_AUTH_TOKEN}"}

    saved_modules, saved_meta_path = _snapshot_import_state()
    real_import_module = importlib.import_module
    first_delay_done = threading.Event()
    delay_lock = threading.Lock()

    def delayed_import(name: str, package: str | None = None):
        if name == "camoucore.camoucat":
            should_sleep = False
            with delay_lock:
                if not first_delay_done.is_set():
                    first_delay_done.set()
                    should_sleep = True
            if should_sleep:
                time.sleep(0.03)
        return real_import_module(name, package)

    try:
        with TestClient(app.create_app(Container())) as client:
            monkeypatch.setattr(importlib, "import_module", delayed_import)
            _unload_camoucat()
            assert "camoucat" not in sys.modules
            assert not _alias_finders()

            num_threads = 12
            barrier = threading.Barrier(num_threads)
            errors: list[tuple[int, BaseException]] = []
            http_statuses: list[int] = []
            inv_results: list[dict] = []
            fp_results: list[tuple[list[tuple[str, str]], list[int]]] = []
            results_lock = threading.Lock()

            def worker(idx: int) -> None:
                try:
                    barrier.wait(timeout=5.0)
                    if idx < 6:
                        resp = client.get("/api/v1/cores", headers=headers)
                        with results_lock:
                            http_statuses.append(resp.status_code)
                            if resp.status_code == 200:
                                inv_results.append(resp.json())
                    elif idx < 9:
                        data = cores.inventory()
                        with results_lock:
                            inv_results.append(data)
                    else:
                        gpus = fingerprint.available_gpus("macos")
                        core_counts = fingerprint.available_cores("macos")
                        with results_lock:
                            fp_results.append((gpus, core_counts))
                except BaseException as exc:  # pragma: no cover - captured for assertion
                    with results_lock:
                        errors.append((idx, exc))

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)

            assert all(not t.is_alive() for t in threads), "worker thread hung"
            assert not errors, f"concurrent cold-start failures: {errors!r}"
            assert http_statuses == [200] * 6
            assert len(inv_results) == 9
            for data in inv_results:
                camou_row = next(r for r in data["cores"] if r["engine"] == "camoufox")
                assert camou_row["selected_version"] == cores.CAMOUFOX_VERSION
                assert camou_row["installed"] is True
                camou_cand = next(c for c in data["candidates"] if c["engine"] == "camoufox")
                assert camou_cand["staged"] is True
                assert camou_cand["blocked_reason"] is None

            assert len(fp_results) == 3
            for gpus, core_counts in fp_results:
                assert len(gpus) > 0
                assert len(core_counts) > 0

            # Strictly read-only: no shadow cache directories created.
            assert list(cache_root.iterdir()) == []
            assert len(_alias_finders()) <= 1
    finally:
        monkeypatch.undo()
        _restore_import_state(saved_modules, saved_meta_path)
    assert len(_alias_finders()) <= 1


def test_mismatched_application_ini_stays_fail_closed(tmp_path, monkeypatch):
    cache_root = _isolate_env(tmp_path, monkeypatch)
    _stage_fake_camoufox(tmp_path, cores.CAMOUFOX_VERSION, "999.0-mismatched")

    data = cores.inventory()
    camou_cand = next(c for c in data["candidates"] if c["engine"] == "camoufox")
    assert camou_cand["staged"] is False
    assert camou_cand["blocked_reason"]
    assert "999.0-mismatched" in camou_cand["blocked_reason"]
    assert cores.resolve_camoufox_executable() == (None, None)
    assert list(cache_root.iterdir()) == []


def test_lifespan_prewarms_camoucat_alias(tmp_path, monkeypatch):
    _isolate_env(tmp_path, monkeypatch)
    saved_modules, saved_meta_path = _snapshot_import_state()
    try:
        _unload_camoucat()
        assert "camoucat" not in sys.modules
        assert not _alias_finders()

        with TestClient(app.create_app(Container())):
            assert "camoucat" in sys.modules
            assert len(_alias_finders()) == 1
    finally:
        _restore_import_state(saved_modules, saved_meta_path)
    assert len(_alias_finders()) <= 1
