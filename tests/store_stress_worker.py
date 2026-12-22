"""One process of tests/test_store_stress.py: hammers a shared store and prints what it expects to survive."""

import datetime
import json
import os
import random
import sys
import time

from src.models.profile import Profile
from src.services.browser.lease import (
    StoreLeaseTimeout,
    next_store_generation,
    profile_lease,
    store_lease,
)
from src.services.profile.manager import ProfileManager, ProfileStoreChangedError
from src.services.proxy.pool import ProxyPoolService
from src.services.warming.scheduler import WarmingSchedulerService

BUSY = (BlockingIOError, PermissionError, ProfileStoreChangedError, StoreLeaseTimeout)
SLOT_SECONDS = 0.1


def retry(rng, fn, *args, **kwargs):
    """Repeat a write a peer process got in the way of, as a caller answering 409 would."""
    for _ in range(5000):
        try:
            return fn(*args, **kwargs)
        except BUSY:
            time.sleep(rng.random() * 0.003)
    raise RuntimeError("starved")


def wait_for_start(root: str, wid: int) -> float:
    go = os.path.join(root, "go")
    open(os.path.join(root, f"ready-{wid}"), "w").close()
    while not os.path.exists(go):
        time.sleep(0.005)
    return os.path.getmtime(go)


def lease_worker(root, wid, rng, ops):
    counter = os.path.join(root, "counter.txt")
    marker = os.path.join(root, "inside-profile-lease")
    generations, held, violations = [], 0, []
    wait_for_start(root, wid)
    for _ in range(ops):
        # An unprotected read-modify-write: every lost update shows in the final count.
        with store_lease(counter, timeout=30):
            with open(counter, encoding="utf-8") as f:
                value = int(f.read())
            with open(counter, "w", encoding="utf-8") as f:
                f.write(str(value + 1))
        generations.append(next_store_generation(counter, timeout=30))
        try:
            with profile_lease(os.path.join(root, "profile")):
                try:
                    fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:
                    violations.append("two processes held one profile lease")
                    continue
                os.close(fd)
                held += 1
                time.sleep(rng.random() * 0.002)
                os.unlink(marker)
        except (BlockingIOError, PermissionError):
            pass
    return {"generations": generations, "held": held, "violations": violations}


def manager_worker(root, wid, rng, ops):
    pm = ProfileManager()
    alive: dict[str, str] = {}
    sessions, refused = [], 0
    wait_for_start(root, wid)
    for serial in range(1, ops + 1):
        op = rng.choice(["add", "patch", "patch", "rename", "delete", "list", "session", "leased"])
        if op == "add" or not alive:
            name = f"w{wid}-{serial}"
            assert retry(rng, pm.add_profile, name, "", "windows", engine="chrome", notes="new")
            alive[name] = "new"
            continue
        name = rng.choice(list(alive))
        if op == "patch":
            note = f"note-{serial}"
            assert retry(rng, pm.patch_profile, name, notes=note)
            alive[name] = note
        elif op == "rename":
            new = f"w{wid}-{serial}"
            assert retry(rng, pm.patch_profile, name, name=new)
            alive[new] = alive.pop(name)
        elif op == "delete":
            assert retry(rng, pm.delete_profile, name)
            del alive[name]
        elif op == "list":
            seen = {p.name: p.notes for p in pm.list_profiles()}
            stale = {n: seen.get(n) for n, note in alive.items() if seen.get(n) != note}
            assert not stale, f"list_profiles lost this process's writes: {stale}"
        elif op == "session":
            session_id = retry(rng, pm.claim_timestamp_session, name)
            sessions.append(session_id)
            assert retry(rng, pm.record_launch, name, session_id=session_id)
            assert retry(rng, pm.record_stop, name, session_id=session_id)
        else:
            # A running browser holds the data-directory lease: rename and delete must be refused.
            with profile_lease(pm._data_path(name)):
                for change, changes in (
                    (pm.patch_profile, {"name": f"{name}-moved"}),
                    (pm.delete_profile, {}),
                ):
                    while True:
                        try:
                            change(name, **changes)
                        except ProfileStoreChangedError:
                            continue
                        except (BlockingIOError, PermissionError):
                            refused += 1
                            break
                        raise AssertionError(f"{name} was renamed or deleted while leased")
    return {"alive": alive, "sessions": sessions, "refused": refused}


class _Launcher:
    def is_running(self, _name):
        return True

    def control(self, _name, _action, _payload, timeout=None):
        return {}


class _Profiles:
    def get_profile(self, name):
        return Profile(name=name, engine="chrome")


def scheduler_worker(root, wid, rng, ops):
    path = os.path.join(root, "warming_tasks.json")
    violations, runs, unfinished = [], 0, 0

    class Scheduler(WarmingSchedulerService):
        def _execute_task(self, task, *args, **kwargs):
            nonlocal runs, unfinished
            marker = f"{path}.running-{task.id}"
            unfinished += 1
            try:
                try:
                    fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:
                    violations.append(f"task {task.id} ran in two processes at once")
                    return super()._execute_task(task, *args, **kwargs)
                os.close(fd)
                runs += 1
                try:
                    return super()._execute_task(task, *args, **kwargs)
                finally:
                    os.unlink(marker)
            finally:
                unfinished -= 1

    svc = Scheduler(file_path=path)
    shared = [t.id for t in svc.list_tasks()]
    own: dict[str, str] = {}
    triggers, slot = [], 0
    started = wait_for_start(root, wid)
    first_day = datetime.datetime(2030, 1, 1, 9, 30)
    for serial in range(1, ops + 1):
        op = rng.choice(["add", "delete", "retarget", "run", "stop", "list", "due", "due"])
        if op == "add" or not own:
            task = svc.add_task(
                f"w{wid}-{serial}",
                [f"p{wid}-{serial}"],
                preset="custom",
                custom_urls=["https://example.com/"],
            )
            own[task.id] = f"p{wid}-{serial}"
        elif op == "delete":
            tid = rng.choice(list(own))
            assert svc.delete_task(tid)
            del own[tid]
        elif op == "retarget":
            tid = rng.choice(list(own))
            with svc.retarget_profile(own[tid], f"p{wid}-{serial}"):
                pass
            own[tid] = f"p{wid}-{serial}"
        elif op == "run":
            tid = rng.choice(shared)
            if svc.run_task_async(tid, _Profiles(), _Launcher()):
                time.sleep(rng.random() * 0.03)
                assert svc.stop_task(tid)
        elif op == "stop":
            assert svc.stop_task(rng.choice(shared))
        elif op == "list":
            seen = {t.id: t.profile_names for t in svc.list_tasks()}
            stale = {tid: seen.get(tid) for tid, name in own.items() if seen.get(tid) != [name]}
            assert not stale, f"list_tasks lost this process's writes: {stale}"
            assert set(shared) <= set(seen), "a shared task vanished"
        else:
            # Every process's scheduler tick sees the same due minute at about the same moment.
            slot = max(slot + 1, int((time.time() - started) / SLOT_SECONDS) + 1)
            time.sleep(max(0.0, started + slot * SLOT_SECONDS - time.time()))
            now = first_day + datetime.timedelta(days=slot)
            fired = svc.check_due_tasks(_Profiles(), _Launcher(), now=now)
            triggers += [[tid, slot] for tid in fired]
            time.sleep(0.02)
            for tid in fired:
                svc.stop_task(tid)
    for tid in shared:
        svc.stop_task(tid)
    deadline = time.monotonic() + 30
    while (svc._cancel_flags or unfinished) and time.monotonic() < deadline:
        time.sleep(0.02)
    return {"own": own, "triggers": triggers, "runs": runs, "violations": violations}


class _ProxyChecker:
    def check_proxy_sync(self, proxy, timeout=10):
        return True, "203.0.113.7"


def pool_worker(root, wid, rng, ops):
    pool = ProxyPoolService(file_path=os.path.join(root, "proxies.json"))
    alive: dict[str, list] = {}
    wait_for_start(root, wid)
    for serial in range(1, ops + 1):
        op = rng.choice(["add", "add", "import", "relabel", "check", "remove", "list"])
        if op == "add" or not alive:
            entry = retry(rng, pool.add_proxy, f"192.0.2.{wid + 1}:{10000 + serial}", "new")
            alive[entry.id] = ["new", "untested"]
        elif op == "import":
            lines = [f"198.51.100.{wid + 1}:{10000 + serial * 4 + i}" for i in range(3)]
            added, invalid = retry(rng, pool.bulk_import, "\n".join(lines), "bulk")
            assert (added, invalid) == (3, 0)
            imported = [e.id for e in pool.list_entries() if e.proxy.endswith(tuple(lines))]
            assert len(imported) == 3, f"bulk import lost entries: {imported}"
            alive.update({pid: ["bulk", "untested"] for pid in imported})
        elif op == "list":
            seen = {e.id: [e.label, e.status] for e in pool.list_entries()}
            stale = {pid: seen.get(pid) for pid, want in alive.items() if seen.get(pid) != want}
            assert not stale, f"list_entries lost this process's writes: {stale}"
        else:
            pid = rng.choice(list(alive))
            if op == "relabel":
                proxy = pool.get_entry(pid).proxy
                assert retry(rng, pool.add_proxy, proxy, f"label-{serial}").id == pid
                alive[pid][0] = f"label-{serial}"
            elif op == "check":
                checked = retry(rng, pool.check_entry, pid, _ProxyChecker())
                assert checked.exit_ip == "203.0.113.7"
                alive[pid][1] = "working"
            else:
                assert retry(rng, pool.remove_proxy, pid)
                del alive[pid]
    return {"alive": alive}


WORKERS = {
    "lease": lease_worker,
    "manager": manager_worker,
    "scheduler": scheduler_worker,
    "pool": pool_worker,
}

if __name__ == "__main__":
    kind, root, wid, ops = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
    result = WORKERS[kind](root, wid, random.Random(f"{kind}-{wid}"), ops)
    print(json.dumps(result))
