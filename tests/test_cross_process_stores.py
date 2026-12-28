"""Two app processes share one store: each write and lookup must see the other's changes."""

import contextlib
import datetime
import io
import json
import subprocess
import sys
import threading
import time
import unicodedata
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.dependencies import (
    get_browser_launcher,
    get_event_bus,
    get_profile_manager,
    get_warming_scheduler,
)
from src.api.routes.profiles import router as profiles_router
from src.api.routes.warming import router as warming_router
from src.core import strings
from src.models.profile import Profile
from src.services.browser import lease
from src.services.browser.extensions import ExtensionService
from src.services.browser.lease import profile_lease, store_lease
from src.services.profile import manager
from src.services.warming import scheduler
from src.services.warming.scheduler import WarmingSchedulerService

ROOT = Path(__file__).resolve().parents[1]


def test_unicode_alias_shares_cross_process_profile_lease(tmp_path):
    nfc = tmp_path / "Hồ sơ"
    nfd = tmp_path / unicodedata.normalize("NFD", nfc.name)
    nfc.mkdir()
    if not nfd.exists() or not nfd.samefile(nfc):
        pytest.skip("filesystem does not alias canonical Unicode spellings")

    script = (
        "import sys\n"
        "from src.services.browser.lease import profile_lease\n"
        "try:\n"
        "    with profile_lease(sys.argv[1]):\n"
        "        print('acquired')\n"
        "except (BlockingIOError, PermissionError):\n"
        "    print('blocked')\n"
    )

    def peer(path):
        return subprocess.check_output(
            [sys.executable, "-c", script, str(path)], cwd=ROOT, text=True, timeout=10
        ).strip()

    with profile_lease(nfc):
        assert peer(nfc) == "blocked"
        assert peer(nfd) == "blocked"
    assert peer(nfd) == "acquired"


def test_unicode_alias_reenters_same_store_lease(tmp_path):
    nfc = tmp_path / "Hồ sơ.json"
    nfd = tmp_path / unicodedata.normalize("NFD", nfc.name)
    nfc.touch()
    if not nfd.exists() or not nfd.samefile(nfc):
        pytest.skip("filesystem does not alias canonical Unicode spellings")
    with store_lease(nfc), store_lease(nfd):
        assert lease._STORE_OWNER.keys == {unicodedata.normalize("NFC", str(nfc.resolve()))}


def _archive(name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "manifest.json", json.dumps({"manifest_version": 3, "name": name, "version": "1"})
        )
    return buf.getvalue()


def test_simultaneous_extension_edits_from_two_processes_keep_both(tmp_path, monkeypatch):
    store, ext_dir = tmp_path / "extensions.json", tmp_path / "extensions"
    ext = ExtensionService(str(store), str(ext_dir))
    alpha = ext.install_from_zip(_archive("Alpha"), filename="alpha.zip")
    beta = ext.install_from_zip(_archive("Beta"), filename="beta.zip")
    peer_script = (
        "import sys\n"
        "from src.services.browser.extensions import ExtensionService\n"
        "ExtensionService(sys.argv[1], sys.argv[2]).update_extension(sys.argv[3], enabled=False)\n"
    )
    peer = None
    real_reload = ExtensionService.reload

    def reload_then_let_peer_write(self):
        nonlocal peer
        real_reload(self)
        if peer is None:
            # The other process edits Alpha after this one read the file and before it writes.
            peer = subprocess.Popen(
                [sys.executable, "-c", peer_script, str(store), str(ext_dir), alpha.id], cwd=ROOT
            )
            with contextlib.suppress(subprocess.TimeoutExpired):
                peer.wait(timeout=2)

    monkeypatch.setattr(ExtensionService, "reload", reload_then_let_peer_write)
    assert ext.update_extension(beta.id, enabled=False).enabled is False
    assert peer.wait(timeout=30) == 0

    saved = {e["name"]: e["enabled"] for e in json.loads(store.read_text())["extensions"]}
    assert saved == {"Alpha": False, "Beta": False}


class _Launcher:
    def __init__(self):
        self.visits: list[str] = []
        self.visited = threading.Event()

    def is_running(self, _name):
        return True

    def control(self, _name, action, payload, timeout=None):
        if action == "navigate":
            self.visits.append(payload["url"])
            self.visited.set()
        return {}


class _Profiles:
    profiles = {"warm": Profile(name="warm", engine="chrome")}

    def get_profile(self, name):
        return self.profiles.get(name)


def test_assigning_an_extension_lets_other_threads_write_the_profile_store(tmp_path, monkeypatch):
    ext = ExtensionService(str(tmp_path / "extensions.json"), str(tmp_path / "extensions"))
    alpha = ext.install_from_zip(_archive("Alpha"), filename="alpha.zip")
    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    pm = manager.ProfileManager()
    written = threading.Event()

    def list_profiles():
        # The extension transaction must not already hold the process-wide store mutex.
        def write():
            with store_lease(manager.PROFILES_FILE):
                written.set()

        threading.Thread(target=write, daemon=True).start()
        assert written.wait(2), "profile store write blocked by the extension assignment"
        return []

    monkeypatch.setattr(pm, "list_profiles", list_profiles)
    assert ext.assign_profiles(alpha.id, [], pm) == 0


def _running_pair(tmp_path):
    path = str(tmp_path / "warming.json")
    owner = WarmingSchedulerService(file_path=path)
    task = owner.add_task(
        "Peer", ["warm"], preset="custom", custom_urls=["https://example.com/"], duration_minutes=5
    )
    peer = WarmingSchedulerService(file_path=path)
    launcher = _Launcher()
    assert owner.run_task_async(task.id, _Profiles(), launcher)
    assert launcher.visited.wait(10)
    return path, owner, peer, task, launcher


def _shared(path, task_id):
    return next(t for t in json.loads(Path(path).read_text()) if t["id"] == task_id)


def test_stop_from_peer_process_ends_the_owners_run_before_answering(tmp_path):
    path, owner, peer, task, launcher = _running_pair(tmp_path)

    assert peer.stop_task(task.id)

    shared = _shared(path, task.id)
    assert (shared["status"], shared["last_result"]) == ("idle", "Stopped (1/1)")
    assert owner.get_task(task.id).status == "idle"
    assert task.id not in owner._cancel_flags
    visits = len(launcher.visits)
    time.sleep(1)
    assert len(launcher.visits) == visits


def test_peer_process_refuses_a_duplicate_run_and_keeps_the_owners_state(tmp_path):
    path, owner, peer, task, launcher = _running_pair(tmp_path)
    peer_launcher = _Launcher()
    try:
        assert owner.run_task_async(task.id, _Profiles(), launcher) is False
        assert peer.run_task_async(task.id, _Profiles(), peer_launcher) is False
        time.sleep(0.5)
        assert peer_launcher.visits == []
        assert _shared(path, task.id)["status"] == "running"
        assert owner.get_task(task.id).status == "running"
    finally:
        owner.stop_task(task.id)
    # The owner's lease is free once its run ends, so a peer can run the task next.
    assert peer.stop_task(task.id)
    assert peer.run_task_async(task.id, _Profiles(), peer_launcher)
    assert peer_launcher.visited.wait(10)
    assert peer.stop_task(task.id)


def _add_task(service, name):
    return service.add_task(
        name, ["warm"], preset="custom", custom_urls=["https://example.com/"], duration_minutes=5
    )


def test_warming_list_reads_under_the_store_lease(tmp_path, monkeypatch):
    service = WarmingSchedulerService(file_path=str(tmp_path / "warming.json"))
    task = _add_task(service, "Listed")
    read = service._read_tasks

    def read_with_lease_check():
        assert service._store_locked
        return read()

    monkeypatch.setattr(service, "_read_tasks", read_with_lease_check)
    assert service.list_tasks() == [task]


@pytest.mark.parametrize("action", ["list", "stop", "delete"])
def test_warming_can_manage_tasks_created_by_a_peer(tmp_path, action):
    path = str(tmp_path / "warming.json")
    desktop = WarmingSchedulerService(file_path=path)
    server = WarmingSchedulerService(file_path=path)
    task = _add_task(server, "New on server")

    if action == "list":
        assert [item.id for item in desktop.list_tasks()] == [task.id]
        assert server.delete_task(task.id)
        assert desktop.list_tasks() == []
    elif action == "stop":
        assert desktop.stop_task(task.id)
        assert server.delete_task(task.id)
        assert not desktop.stop_task(task.id)
    else:
        assert desktop.delete_task(task.id)
        assert not server.delete_task(task.id)


@pytest.mark.parametrize("via_api", [False, True], ids=["desktop", "api"])
def test_warming_manual_run_does_not_enroll_peer_task_for_dispatch(tmp_path, via_api):
    path = str(tmp_path / "warming.json")
    desktop = WarmingSchedulerService(file_path=path)
    server = WarmingSchedulerService(file_path=path)
    task = server.add_task(
        "Scheduled on server",
        ["warm"],
        preset="custom",
        custom_urls=["https://example.com/"],
        schedule_time="14:15",
    )
    now = datetime.datetime(2026, 11, 8, 14, 15)
    launcher = _Launcher()
    assert desktop.list_tasks() == [task]
    assert desktop.check_due_tasks(_Profiles(), launcher, now=now) == []

    if via_api:
        app = FastAPI()
        app.include_router(warming_router, prefix="/api/v1")
        app.dependency_overrides[get_warming_scheduler] = lambda: desktop
        app.dependency_overrides[get_profile_manager] = _Profiles
        app.dependency_overrides[get_browser_launcher] = lambda: launcher
        app.dependency_overrides[get_event_bus] = lambda: type(
            "EB", (), {"emit": lambda *a: None}
        )()
        response = TestClient(app).post(f"/api/v1/warming/tasks/{task.id}/run")
        assert response.status_code == 200
        assert response.json()["started"] is True
    else:
        assert desktop.run_task_async(task.id, _Profiles(), launcher)

    try:
        assert launcher.visited.wait(10)
        assert _shared(path, task.id)["status"] == "running"
        assert not server.run_task_async(task.id, _Profiles(), _Launcher())
    finally:
        assert server.stop_task(task.id)

    assert _shared(path, task.id)["last_result"] == "Stopped (1/1)"
    assert desktop.check_due_tasks(_Profiles(), launcher, now=now) == []


def test_warming_runs_with_profile_created_by_peer(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(tmp_path / "data"))
    desktop = manager.ProfileManager()
    server = manager.ProfileManager()
    warming = WarmingSchedulerService(file_path=str(tmp_path / "warming.json"))
    task = _add_task(warming, "Warming a peer profile")
    assert server.add_profile("warm", "", "macos")
    assert "warm" not in desktop.profiles

    launcher = _Launcher()
    assert warming.execute_task_sync(task.id, desktop, launcher, step_dwell_seconds=0)
    assert launcher.visits == task.custom_urls
    assert task.status == "completed"


def test_warming_runs_with_target_renamed_by_peer(tmp_path):
    path = str(tmp_path / "warming.json")
    owner = WarmingSchedulerService(file_path=path)
    task = _add_task(owner, "Renamed target")
    peer = WarmingSchedulerService(file_path=path)
    with peer.retarget_profile("warm", "renamed"):
        pass

    class RenamedProfiles(_Profiles):
        profiles = {"renamed": Profile(name="renamed", engine="chrome")}

    launcher = _Launcher()
    assert owner.list_tasks()[0].profile_names == ["renamed"]
    assert owner.execute_task_sync(task.id, RenamedProfiles(), launcher, step_dwell_seconds=0)
    assert launcher.visits == task.custom_urls


@pytest.mark.parametrize("action", ["list", "stop"])
def test_warming_can_manage_tasks_after_snapshot_failure(tmp_path, monkeypatch, action):
    path = str(tmp_path / "warming.json")
    desktop = WarmingSchedulerService(file_path=path)
    server = WarmingSchedulerService(file_path=path)
    task = _add_task(server, "New on server")

    def fail_snapshot():
        raise MemoryError

    with monkeypatch.context() as patch:
        patch.setattr(desktop, "_snapshot", fail_snapshot)
        with pytest.raises(MemoryError), desktop.retarget_profile("warm", "renamed"):
            pytest.fail("Retargeting should not proceed after a snapshot failure")

    assert desktop.get_task(task.id) is not None
    if action == "list":
        assert desktop.list_tasks() == [task]
    else:
        assert desktop.stop_task(task.id)
        assert _shared(path, task.id)["status"] == "idle"


@pytest.mark.parametrize(
    ("language", "detail"),
    [
        ("en", "Unknown warming preset"),
        ("vi", "Mẫu ngâm tài khoản không được hỗ trợ"),
    ],
)
def test_warming_api_rejects_unknown_preset_but_defaults_when_omitted(
    tmp_path, monkeypatch, language, detail
):
    monkeypatch.setattr(strings, "_ACTIVE", strings.STRINGS[language])
    service = WarmingSchedulerService(file_path=str(tmp_path / "warming.json"))
    app = FastAPI()
    app.include_router(warming_router, prefix="/api/v1")
    app.dependency_overrides[get_warming_scheduler] = lambda: service
    app.dependency_overrides[get_event_bus] = lambda: type("EB", (), {"emit": lambda *a: None})()
    client = TestClient(app)
    body = {"name": "Scout", "profile_names": ["warm"], "enabled": False}

    response = client.post("/api/v1/warming/tasks", json={**body, "preset": "not_a_preset"})

    assert response.status_code == 400
    assert response.json()["detail"] == detail
    assert service.list_tasks() == []
    response = client.post("/api/v1/warming/tasks", json=body)
    assert response.status_code == 201
    assert response.json()["preset"] == "youtube_trust"


def test_peer_stop_answers_504_while_the_owner_has_not_stopped(tmp_path, monkeypatch):
    path = str(tmp_path / "warming.json")
    owner = WarmingSchedulerService(file_path=path)
    task = _add_task(owner, "Stuck")
    owner._tasks[task.id].status = "running"
    owner._save()
    peer = WarmingSchedulerService(file_path=path)
    monkeypatch.setattr(scheduler, "PEER_STOP_WAIT_SECONDS", 0.3)
    app = FastAPI()
    app.include_router(warming_router, prefix="/api/v1")
    app.dependency_overrides[get_warming_scheduler] = lambda: peer
    app.dependency_overrides[get_event_bus] = lambda: type("EB", (), {"emit": lambda *a: None})()

    # The owner process holds the run lease and does not answer the Stop in time.
    with profile_lease(owner._run_lease_path(task.id)):
        response = TestClient(app).post(f"/api/v1/warming/tasks/{task.id}/stop")

    assert response.status_code == 504
    assert response.json()["detail"] == "Warming task is still stopping in another process"
    assert _shared(path, task.id)["status"] == "idle"


def test_deleting_a_task_removes_its_run_lease_unless_a_run_holds_it(tmp_path):
    service = WarmingSchedulerService(file_path=str(tmp_path / "warming.json"))
    idle, held = _add_task(service, "Idle"), _add_task(service, "Held")
    idle_lock = lease._lease_file(service._run_lease_path(idle.id))
    held_lock = lease._lease_file(service._run_lease_path(held.id))
    with profile_lease(service._run_lease_path(idle.id)):
        pass
    assert idle_lock.exists()

    assert service.delete_task(idle.id)
    with profile_lease(service._run_lease_path(held.id)):
        assert service.delete_task(held.id)
        assert held_lock.exists()

    assert not idle_lock.exists()


def test_named_lookup_sees_a_profile_another_process_created(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "PROFILES_FILE", str(tmp_path / "profiles.json"))
    monkeypatch.setattr(manager, "DATA_DIR", str(tmp_path / "data"))
    peer = manager.ProfileManager()
    other = manager.ProfileManager()
    assert other.add_profile("NewOnOther", "", "macos")
    app = FastAPI()
    app.include_router(profiles_router, prefix="/api/v1")
    app.dependency_overrides[get_profile_manager] = lambda: peer
    app.dependency_overrides[get_browser_launcher] = lambda: type(
        "BL", (), {"is_running": lambda self, _n: False}
    )()

    assert peer.get_profile("NewOnOther").name == "NewOnOther"
    response = TestClient(app).get("/api/v1/profiles/NewOnOther")
    assert response.status_code == 200
    assert response.json()["name"] == "NewOnOther"
    assert peer.get_profile("Missing") is None


def test_warming_scheduler_never_rewinds_last_triggered_slot(tmp_path):
    path = str(tmp_path / "warming.json")
    peer_a = WarmingSchedulerService(file_path=path)
    peer_b = WarmingSchedulerService(file_path=path)
    task = peer_a.add_task(
        "Daily",
        ["warm"],
        preset="custom",
        custom_urls=["https://example.com/"],
        schedule_time="09:30",
    )
    later = datetime.datetime(2030, 1, 2, 9, 30)
    earlier = datetime.datetime(2030, 1, 1, 9, 30)
    launcher = _Launcher()

    assert peer_a.check_due_tasks(_Profiles(), launcher, now=later) == [task.id]
    assert peer_a.stop_task(task.id)
    assert peer_b.check_due_tasks(_Profiles(), launcher, now=earlier) == []
    assert _shared(path, task.id)["last_triggered_slot"] == "2030-01-02 09:30"
    assert peer_b.check_due_tasks(_Profiles(), launcher, now=later) == []
