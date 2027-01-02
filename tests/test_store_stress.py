"""Several app processes hammer one shared store at once: no write may be lost and no file corrupted."""

import collections
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.core.config import STAGING_DIR_NAME
from src.services.browser import lease
from src.services.proxy.pool import ProxyPoolService
from src.services.warming.scheduler import WarmingSchedulerService

ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(__file__).with_name("store_stress_worker.py")
PROCESSES = [2, 4]


def run_workers(kind: str, root: Path, processes: int, ops: int) -> list[dict]:
    env = {
        **{
            k: v for k, v in os.environ.items() if not k.startswith(("RONCPROFILE_", "FOXPROFILE_"))
        },
        "PYTHONPATH": str(ROOT),
        "FOXPROFILE_IGNORE_DOTENV": "1",
        "FOXPROFILE_PROFILES_FILE": str(root / "profiles.json"),
        "FOXPROFILE_DATA_DIR": str(root / "data"),
        "FOXPROFILE_LEASE_DIR": str(root / "leases"),
        "FOXPROFILE_LOG_DIR": str(root / "logs"),
        "FOXPROFILE_LOG_LEVEL": "CRITICAL",
    }
    workers = [
        subprocess.Popen(
            [sys.executable, str(WORKER), kind, str(root), str(wid), str(ops)],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for wid in range(processes)
    ]
    try:
        # Release every process at once, after its imports, so the whole run overlaps.
        deadline = time.monotonic() + 120
        while not all((root / f"ready-{wid}").exists() for wid in range(processes)):
            assert all(w.poll() is None for w in workers), [w.communicate() for w in workers]
            assert time.monotonic() < deadline, "workers did not start"
            time.sleep(0.01)
        (root / "go").touch()
        results = []
        for worker in workers:
            out, err = worker.communicate(timeout=300)
            assert worker.returncode == 0, err[-4000:]
            results.append(json.loads(out.splitlines()[-1]))
        return results
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()


def leftovers(folder: Path, *expected: str) -> list[str]:
    keep = {*expected, "go", "leases", "logs"}
    return sorted(
        p.name for p in folder.iterdir() if p.name not in keep and not p.name.startswith("ready-")
    )


@pytest.mark.parametrize("processes", PROCESSES)
def test_leases_serialize_processes_and_generations_never_repeat(tmp_path, processes):
    ops = 150
    (tmp_path / "counter.txt").write_text("0", encoding="utf-8")

    results = run_workers("lease", tmp_path, processes, ops)

    assert int((tmp_path / "counter.txt").read_text(encoding="utf-8")) == processes * ops
    generations = [g for r in results for g in r["generations"]]
    assert len(set(generations)) == processes * ops
    assert all(r["generations"] == sorted(r["generations"]) for r in results)
    assert not [v for r in results for v in r["violations"]]
    assert all(r["held"] for r in results)


@pytest.mark.parametrize("processes", PROCESSES)
def test_profile_store_survives_concurrent_edits_renames_and_sessions(tmp_path, processes):
    results = run_workers("manager", tmp_path, processes, 60)

    expected = {name: note for r in results for name, note in r["alive"].items()}
    stored = json.loads((tmp_path / "profiles.json").read_text(encoding="utf-8"))
    assert {name: row["notes"] for name, row in stored.items()} == expected
    folders = {p.name for p in (tmp_path / "data").iterdir()} - {STAGING_DIR_NAME}
    assert sorted(folders) == sorted(expected)
    sessions = [s for r in results for s in r["sessions"]]
    assert len(set(sessions)) == len(sessions)
    assert all(r["sessions"] == sorted(r["sessions"]) for r in results)
    assert sum(r["refused"] for r in results)
    assert leftovers(tmp_path, "profiles.json", "data") == []


@pytest.mark.parametrize("processes", PROCESSES)
def test_warming_store_survives_concurrent_edits_runs_and_stops(tmp_path, processes):
    path = tmp_path / "warming_tasks.json"
    seed = WarmingSchedulerService(file_path=str(path))
    shared = [
        seed.add_task(
            f"shared-{i}",
            ["warm"],
            preset="custom",
            custom_urls=["https://example.com/"],
            schedule_time="09:30" if i < 2 else "",
        ).id
        for i in range(4)
    ]

    results = run_workers("scheduler", tmp_path, processes, 40)

    assert not [v for r in results for v in r["violations"]]
    expected = {tid: [name] for r in results for tid, name in r["own"].items()}
    stored = {task["id"]: task for task in json.loads(path.read_text(encoding="utf-8"))}
    assert {tid: t["profile_names"] for tid, t in stored.items() if tid not in shared} == expected
    assert set(shared) <= set(stored)
    assert [tid for tid, task in stored.items() if task["status"] == "running"] == []
    triggers = collections.Counter(tuple(t) for r in results for t in r["triggers"])
    assert triggers, "no scheduled run was triggered"
    assert {slot: n for slot, n in triggers.items() if n > 1} == {}
    assert sum(r["runs"] for r in results)
    assert leftovers(tmp_path, path.name) == []


@pytest.mark.parametrize("processes", PROCESSES)
def test_proxy_pool_survives_concurrent_imports_checks_and_removals(tmp_path, processes):
    results = run_workers("pool", tmp_path, processes, 80)

    expected = {pid: state for r in results for pid, state in r["alive"].items()}
    stored = json.loads((tmp_path / "proxies.json").read_text(encoding="utf-8"))
    assert {e["id"]: [e["label"], e["status"]] for e in stored} == expected
    assert all(e["exit_ip"] == "203.0.113.7" for e in stored if e["status"] == "working")
    assert leftovers(tmp_path, "proxies.json") == []


@pytest.fixture
def store_open_in_a_reader(monkeypatch):
    """Windows refuses os.replace while another process, such as a peer polling for Stop, has the file open."""
    refused = []
    replace = os.replace

    def busy_then_free(src, dst):
        if len(refused) < 2:
            refused.append(dst)
            raise PermissionError(13, "Access is denied", str(dst))
        replace(src, dst)

    monkeypatch.setattr(lease.os, "replace", busy_then_free)
    monkeypatch.setattr(lease.time, "sleep", lambda _seconds: None)
    return refused


def test_warming_stop_is_saved_while_a_peer_reads_the_store(tmp_path, store_open_in_a_reader):
    path = tmp_path / "warming_tasks.json"
    svc = WarmingSchedulerService(file_path=str(path))
    task = svc.add_task("warm", ["p"], preset="custom", custom_urls=["https://example.com/"])
    store_open_in_a_reader.clear()

    assert svc.stop_task(task.id)

    assert len(store_open_in_a_reader) == 2
    assert [t["id"] for t in json.loads(path.read_text(encoding="utf-8"))] == [task.id]
    assert leftovers(tmp_path, path.name) == []


def test_proxy_is_saved_while_a_peer_reads_the_pool(tmp_path, store_open_in_a_reader):
    path = tmp_path / "proxies.json"

    entry = ProxyPoolService(file_path=str(path)).add_proxy("192.0.2.10:8080")

    assert len(store_open_in_a_reader) == 2
    assert [e["id"] for e in json.loads(path.read_text(encoding="utf-8"))] == [entry.id]
    assert leftovers(tmp_path, path.name) == []
